# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Publication-specific change mail. No recipient data in the publication snapshot."""

from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import timedelta
from itertools import islice
from uuid import UUID
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.audit.services import record_event
from apps.outbound_mail.services import get_department_recipient_policy
from apps.privacy.access import (
    canonical_portal_url,
    eligible,
    fingerprint,
    lock_access_department,
    portal_available,
    take_rate_limit,
)
from apps.privacy.admission import official_email
from apps.privacy.decisions import (
    _applicable_purpose_decisions,
    current_individual_decisions,
    purpose_window,
    scope_state_expression,
)
from apps.privacy.invitation_planning import submitted
from apps.privacy.models import (
    DeliveryState,
    EffectiveConsent,
    NotificationReason,
    PortalMigration,
    PrivacyChangeNotification,
    PrivacyInvitation,
    PrivacyPolicy,
    PrivacyRateBucket,
    PrivacySubject,
)
from apps.privacy.portal_versions import (
    _latest_portal_versions,
    _verified_blocks,
    verified_portal_snapshot,
)
from apps.privacy.services import _lock_department_admin, _read_policy
from apps.privacy.validators import privacy_mail_subject


def _reason(information, decision):
    if information:
        return NotificationReason.COMBINED if decision else NotificationReason.INFORMATION
    return NotificationReason.DECISION_REQUIRED if decision else None


def _renewal(department, changed):
    # Every full submission covers every block. A new purpose therefore requires
    # a decision from any respondent. For revisions, only count a previously
    # answered window, including refusals and standalone withdrawals.
    if None in changed:
        return submitted(department, "pk")
    answers = current_individual_decisions(changed).filter(subject_id=OuterRef("pk"))
    result = Q(Exists(answers))
    for block in changed:
        if not block["scopes"]:
            continue
        scoped = (
            EffectiveConsent.objects.filter(
                subject_id=OuterRef("pk"),
                definition_id=block["definition_id"],
                purpose_revision=block["purpose_revision"],
                event__scopes=block["scopes"],
            )
            .alias(window=purpose_window())
            .filter(
                Q(event__declaration__portal_version__version_number__gte=block["applicable_since"])
                | Q(
                    event__declaration__portal_version__isnull=True,
                    window=block["applicable_since"],
                )
            )
        )
        granted = Q()
        for scope in block["scopes"]:
            granted &= Q(
                Exists(
                    PrivacySubject.objects.filter(pk=OuterRef("pk"))
                    .alias(state=scope_state_expression(scope, changed))
                    .filter(state="GRANTED")
                )
            )
        result |= Q(Exists(scoped.exclude(event__kind="CONSENT_GRANTED"))) | (
            Q(Exists(scoped)) & granted
        )
    return result


def _invited(department):
    # The durable stamp survives attempt retention and failed resends. A
    # short-lived attempt can only prove dispatch for the same access epoch.
    sent = PrivacyInvitation.objects.filter(
        department=department,
        subject_id=OuterRef("pk"),
        delivery=DeliveryState.SENT,
        finished_at__gte=OuterRef("access_changed_at"),
    )
    predecessor = PrivacySubject.objects.filter(
        department=department,
        merged_into_id=OuterRef("pk"),
        invitation_sent_at__isnull=False,
        closed_at=None,
    )
    return PrivacySubject.objects.filter(
        department=department,
        merged_into=None,
        closed_at=None,
        admitted_at__isnull=False,
        access_revoked_at=None,
    ).filter(Q(invitation_sent_at__isnull=False) | Exists(sent) | Exists(predecessor))


def _eligible(person, department, policy, recipients):
    if not eligible(person, department, policy, recipients=recipients):
        return False
    try:
        return official_email(person.email, recipients) == person.email
    except ValidationError:
        return False


def _recipients(department, policy, information, changed):
    if not information and not changed:
        return
    recipients = get_department_recipient_policy(department=department)
    people = _invited(department)
    if changed:
        # A pending attempt is evidence only for its own purposes and window.
        # Before 0018, a pending row carried only the aggregate reason. For those
        # windows reconstruct the specific trigger from their direct predecessor.
        windows = {b["applicable_since"] for b in changed if b}
        legacy_windows = (
            PrivacyChangeNotification.objects.filter(
                department=department,
                delivery="PENDING",
                renewal_ids=None,
                publication__version_number__in=windows,
                reason__in=["DECISION_REQUIRED", "COMBINED"],
            )
            .values_list("publication__version_number", flat=True)
            .distinct()
        )
        predecessors = {
            v.version_number + 1: {b["definition_id"]: b for b in _verified_blocks(v)}
            for v in _latest_portal_versions(department.pk).filter(
                version_number__in=[w - 1 for w in legacy_windows]
            )
        }
        annotations = {}
        for index, block in enumerate(changed):
            needs = Q(_renewal(department, [block]))
            if block:
                pending = PrivacyChangeNotification.objects.filter(
                    department=department,
                    subject_id=OuterRef("pk"),
                    delivery="PENDING",
                    publication__version_number=block["applicable_since"],
                    reason__in=["DECISION_REQUIRED", "COMBINED"],
                )
                needs |= Q(
                    Exists(pending.filter(renewal_ids__contains=[UUID(block["definition_id"])]))
                )
                if block["applicable_since"] in predecessors:
                    prior = predecessors[block["applicable_since"]].get(block["definition_id"])
                    needs |= Q(Exists(pending.filter(renewal_ids=None))) & Q(
                        _renewal(department, [prior])
                    )
            annotations[f"renew_{index}"] = needs
        people = people.annotate(**annotations)
    for person in people.iterator(chunk_size=250):
        if _eligible(person, department, policy, recipients):
            renewals = [i for i in range(len(changed)) if getattr(person, f"renew_{i}")]
            if reason := _reason(information, bool(renewals)):
                yield person, reason, renewals


def estimate(department, draft, plan):
    policy = _read_policy(department)
    available = portal_available(department, policy)
    counts: Counter[str] = Counter()
    if available and draft.base:
        changed = [item.prior for item in plan if item.change == "SEMANTIC"]
        counts.update(
            reason
            for _, reason, _ in _recipients(
                department, policy, draft.information_change == "SEMANTIC", changed
            )
        )
    return {
        "available": available,
        "total": counts.total(),
        "decisions": counts["COMBINED"] + counts["DECISION_REQUIRED"],
    }


def save_and_schedule(portal, previous_blocks):
    snapshot = verified_portal_snapshot(portal)
    information = snapshot["information_revision"]["change"] == "SEMANTIC"
    keys = [
        b["definition_id"]
        for b in snapshot["blocks"]
        if b["applicable_since"] == portal.version_number
    ]
    changed = [previous_blocks.get(key) for key in keys]
    portal.notification_plan = "NONE"
    candidates: Iterator[tuple[PrivacySubject, str, list[int]]] = iter(())
    if portal.version_number > 1 and (information or changed):
        policy = _read_policy(portal.department, lock=True)
        portal.notification_plan = "DISABLED"
        if portal_available(portal.department, policy):
            candidates = _recipients(portal.department, policy, information, changed)
            portal.notification_plan = "EMPTY"
    batch = list(islice(candidates, 250))
    if batch:
        portal.notification_plan = "QUEUED"
    portal.save()
    total = 0
    while batch:
        items = []
        for person, reason, renewals in batch:
            if person.access_changed_at is None or person.access_email_digest is None:
                raise ValidationError("Die Zugangsbindung fehlt.")
            items.append(
                PrivacyChangeNotification(
                    department=portal.department,
                    subject=person,
                    publication=portal,
                    renewal_ids=[keys[i] for i in renewals],
                    reason=reason,
                    queued_at=portal.published_at,
                    access_epoch=person.access_changed_at,
                    address_digest=person.access_email_digest,
                )
            )
        PrivacyChangeNotification.objects.bulk_create(items)
        total += len(batch)
        batch = list(islice(candidates, 250))
    return total


def history(page):
    versions = list(page.object_list)
    page.object_list = versions
    counts: dict[UUID, dict[str, int]] = defaultdict(dict)
    ids = [v.id for v in versions if v.notification_plan == "QUEUED"]
    for row in (
        PrivacyChangeNotification.objects.filter(publication_id__in=ids)
        .values("publication_id", "delivery")
        .annotate(n=Count("pk"))
    ):
        counts[row["publication_id"]][row["delivery"]] = row["n"]
    for version in versions:
        states = counts[version.id]
        version.problems = states.get("FAILED") or states.get("UNKNOWN")
        states["PENDING"] = states.get("PENDING", 0) + states.get("SENDING", 0)
        version.summary = " · ".join(
            f"{states[key]} {label}"
            for key, label in (
                ("SENT", "versendet"),
                ("PENDING", "ausstehend"),
                ("FAILED", "fehlgeschlagen"),
                ("UNKNOWN", "Versandstatus unklar"),
                ("OBSOLETE", "entfallen"),
            )
            if states.get(key)
        ) or {
            "NONE": "Keine Benachrichtigung erforderlich",
            "EMPTY": "Keine berechtigten Empfänger",
            "DISABLED": "Portal nicht verfügbar",
            "QUEUED": "Versanddaten gelöscht",
        }.get(version.notification_plan, "Keine historischen Versanddaten")
    return page


def _current_reason(item, person):
    if item.migration_id:
        latest_migration = PortalMigration.objects.order_by("-scheduled_at").first()
        if (
            latest_migration == item.migration
            and item.migration.new_origin == settings.FIREDASH_PUBLIC_ORIGIN
        ):
            return NotificationReason.DOMAIN
        return None
    source = item.publication
    snapshot = verified_portal_snapshot(source)
    latest = _latest_portal_versions(item.department_id).first()
    if latest is None:
        return None
    blocks = _verified_blocks(latest)
    information = (
        item.reason != NotificationReason.DECISION_REQUIRED
        and snapshot["information_revision"]["change"] == "SEMANTIC"
        and (
            source.pk == latest.pk
            or not _latest_portal_versions(item.department_id)
            .filter(
                version_number__gt=source.version_number,
                content_snapshot__information_revision__change="SEMANTIC",
            )
            .exists()
        )
    )
    decision = False
    if item.reason != NotificationReason.INFORMATION:
        # A later editorial change preserves the original applicability window.
        relevant = [b for b in blocks if b["applicable_since"] == source.version_number]
        if relevant:
            answers = _applicable_purpose_decisions(person, relevant)
            remaining = {b["definition_id"] for b in relevant if b["definition_id"] not in answers}
            decision = bool(remaining)
            # If only some changed blocks survive, the outstanding ones might
            # already have been unanswered before this publication. Recheck
            # that these particular blocks caused a renewal for this person.
            changed = [
                b for b in snapshot["blocks"] if b["applicable_since"] == source.version_number
            ]
            if item.renewal_ids is not None:
                decision = bool(remaining.intersection(map(str, item.renewal_ids)))
            elif decision and len(remaining) < len(changed):
                previous = _latest_portal_versions(item.department_id).get(
                    version_number=source.version_number - 1
                )
                prior = {b["definition_id"]: b for b in _verified_blocks(previous)}
                decision = PrivacySubject.objects.filter(
                    _renewal(item.department, [prior.get(key) for key in remaining]), pk=person.pk
                ).exists()
    return _reason(information, decision)


def _message(department, publication, reason):
    if reason == NotificationReason.DOMAIN:
        return (
            privacy_mail_subject("Neue Portaladresse"),
            f"Das Datenschutzportal von {department.name} ist ab sofort "
            "unter einer neuen Adresse erreichbar.\n\n"
            f"Bisherige Adresse: {publication.previous_origin[8:]}\n"
            f"Neue Adresse: {publication.new_origin[8:]}\n\n"
            "Bitte aktualisieren Sie gegebenenfalls Ihre gespeicherten Lesezeichen. "
            "Ihre bisherigen Entscheidungen und Einwilligungen bleiben durch "
            "den Wechsel der Portaladresse unverändert.\n\n"
            "Diese Nachricht wurde automatisch von FireDash versendet.",
            canonical_portal_url(department.pk),
        )
    titles = {
        NotificationReason.INFORMATION: "Aktualisierte Datenschutzinformationen",
        NotificationReason.DECISION_REQUIRED: "Erneute Entscheidung erforderlich",
        NotificationReason.COMBINED: "Aktualisierung und erneute Entscheidung",
    }
    parts = []
    if reason != NotificationReason.DECISION_REQUIRED:
        version = publication.content_snapshot["content"]["privacy_information_version"]
        date = publication.published_at.astimezone(ZoneInfo(department.timezone))
        parts.extend(
            [
                f"Die Datenschutzinformationen von {department.name} "
                "wurden inhaltlich aktualisiert.",
                f"Neue Version: {version}\nVeröffentlicht am: {date:%d.%m.%Y}",
                "Die aktuellen Datenschutzinformationen können "
                "im Datenschutzportal eingesehen werden.",
            ]
        )
    if reason != NotificationReason.INFORMATION:
        parts.extend(
            [
                f"Im Datenschutzportal von {department.name} "
                "wurden Einwilligungszwecke geändert oder ergänzt.",
                "Bitte überprüfen Sie die aktuellen Angaben und treffen Sie "
                "Ihre Entscheidung zu den betroffenen Zwecken. Eine Zustimmung ist freiwillig.",
            ]
        )
    parts.append("Diese Nachricht wurde automatisch von FireDash versendet.")
    return (
        privacy_mail_subject(titles[reason]),
        "\n\n".join(parts),
        canonical_portal_url(department.pk),
    )


def _audit(item, actor=None):
    record_event(
        action="privacy.change_retry" if actor else "privacy.change_delivery",
        actor_user=actor,
        department=item.department,
        target_type="portal_migration" if item.migration_id else "privacy_portal_version",
        target_uuid=item.publication_id or item.migration_id,
        metadata={
            "notification": item.pk,
            "attempt": item.attempt,
            "reason": item.reason,
            "result": item.delivery,
        },
    )


def _complete(item, state):
    item.delivery = state
    item.finished_at = timezone.now()
    item.save(update_fields=["delivery", "finished_at"])
    _audit(item)


@transaction.atomic
@sensitive_variables()
def prepare(pk, department_id, *, actor=None, publication_id=None, expected_attempt=None):
    department = lock_access_department(department_id)
    if department is None:
        return None
    if actor is not None:
        department = _lock_department_admin(actor, department)
    policy = _read_policy(department, lock=True)
    candidates = PrivacyChangeNotification.objects.filter(pk=pk, department=department)
    if actor is not None:
        candidates = candidates.filter(
            publication_id=publication_id, delivery=DeliveryState.FAILED, attempt=expected_attempt
        )
    else:
        candidates = candidates.filter(delivery=DeliveryState.PENDING)
    candidate = candidates.only("subject_id").first()
    if not candidate:
        return None
    person = _invited(department).select_for_update().filter(pk=candidate.subject_id).first()
    item = (
        candidates.select_for_update(of=("self",))
        .select_related("publication", "migration")
        .first()
    )
    if not item:
        return None
    item.department = department
    if (
        not person
        or person.pk != item.subject_id
        or person.access_changed_at != item.access_epoch
        or person.access_email_digest != item.address_digest
        or not _eligible(
            person, department, policy, get_department_recipient_policy(department=department)
        )
    ):
        _complete(item, "OBSOLETE")
        return None
    try:
        reason = _current_reason(item, person)
    except ValidationError:
        # Invalid evidence cannot authorize a request for a new decision.
        reason = None
    if not reason:
        _complete(item, "OBSOLETE")
        return None
    item.reason = reason
    if actor is not None:
        item.attempt += 1
        item.queued_at = timezone.now()
        item.claimed_at = item.finished_at = None
        item.delivery = DeliveryState.PENDING
        item.save()
        _audit(item, actor)
        return True
    if not take_rate_limit(
        fingerprint("change-hour", str(department.pk)),
        ((timedelta(hours=1), settings.PRIVACY_INVITATION_DEPARTMENT_HOUR),),
    ):
        return None
    item.claimed_at = timezone.now()
    item.delivery = DeliveryState.SENDING
    item.save(update_fields=["reason", "claimed_at", "delivery"])
    return item.attempt, (
        department,
        person.email,
        *_message(department, item.publication or item.migration, reason),
    )


@transaction.atomic
def finish(pk, department_id, attempt, state):
    item = (
        PrivacyChangeNotification.objects.select_for_update()
        .filter(pk=pk, department_id=department_id, attempt=attempt, delivery=DeliveryState.SENDING)
        .first()
    )
    if item:
        _complete(item, state)


@transaction.atomic
def domain_recipients(transition=None):
    """Only the committed transition command supplies an identity. None estimates."""
    if transition:
        event, created = PortalMigration.objects.get_or_create(
            pk=transition.migration_id,
            previous_origin=transition.previous_origin,
            new_origin=transition.new_origin,
        )
        if not created:
            return event.recipients
    total = 0
    for policy in (
        PrivacyPolicy.objects.filter(portal_enabled=True)
        .select_related("department")
        .order_by("department_id")
        .iterator()
    ):
        department = policy.department
        if transition:
            locked = lock_access_department(department.pk)
            if not locked:
                continue
            department = locked
            policy = _read_policy(department, lock=True)
        if not portal_available(department, policy):
            continue
        candidates = _recipients(department, policy, True, [])
        while batch := list(islice(candidates, 250)):
            total += len(batch)
            if transition:
                PrivacyChangeNotification.objects.bulk_create(
                    [
                        PrivacyChangeNotification(
                            department=department,
                            subject=p,
                            migration=event,
                            access_epoch=p.access_changed_at,
                            address_digest=p.access_email_digest,
                            queued_at=timezone.now(),
                            reason=NotificationReason.DOMAIN,
                        )
                        for p, _, _ in batch
                    ]
                )
    if transition:
        event.recipients = total
        event.save(update_fields=["recipients"])
        record_event(
            action="privacy.domain_scheduled",
            target_type="portal_migration",
            target_uuid=event.pk,
            metadata={"count": total},
        )
    return total


def fair_work(limit, deadline):
    from itertools import zip_longest
    from time import monotonic

    from django.contrib.postgres.expressions import ArraySubquery

    pending = PrivacyChangeNotification.objects.filter(
        department_id=OuterRef("department_id"), delivery="PENDING"
    ).order_by("pk")
    # Limit the index probe itself. A semi-join could hash the entire backlog.
    heads = (
        PrivacyPolicy.objects.annotate(work=ArraySubquery(pending.values("pk")[:limit]))
        .exclude(work=[])
        .values_list("department_id", "work")
        .order_by("work")
    )
    cutoff = timezone.now() - timedelta(hours=1)
    queues: list[list[tuple[int, UUID]]] = []
    rows = heads.iterator(chunk_size=50)
    while len(queues) < limit and monotonic() < deadline and (batch := list(islice(rows, 50))):
        work_by_key = {
            fingerprint("change-hour", str(tenant)): (tenant, work) for tenant, work in batch
        }
        buckets = PrivacyRateBucket.objects.in_bulk(work_by_key)
        for key, (tenant, work) in work_by_key.items():
            stamps = buckets[key].timestamps if key in buckets else []
            available = settings.PRIVACY_INVITATION_DEPARTMENT_HOUR - sum(
                t > cutoff for t in stamps
            )
            if available > 0:
                queues.append([(pk, tenant) for pk in work[:available]])
            if len(queues) >= limit:
                break
    return list(islice((item for row in zip_longest(*queues) for item in row if item), limit))
