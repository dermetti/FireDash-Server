# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Preview and commit exactly one reviewed group. No provider I/O."""

from datetime import timedelta
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.utils import timezone

from apps.outbound_mail.models import DepartmentMailConfiguration, SystemMailConfiguration
from apps.privacy import delivery
from apps.privacy.access import portal_available
from apps.privacy.admission import _admit_locked
from apps.privacy.invitation_drafts import STALE, advance, locked_draft
from apps.privacy.invitation_planning import Plan, identity_stamp
from apps.privacy.models import IdentityReconciliation, PrivacySubject
from apps.privacy.portal_versions import _digest, _latest_portal_versions
from apps.privacy.reconciliation import _Inventory

REVIEW = "Vorschau veraltet oder abgelaufen. Bitte prüfen Sie den Versand erneut."


def review(department, policy, draft):
    if not portal_available(department, policy):
        raise ValidationError(
            "Das Datenschutzportal ist deaktiviert oder seine Adresse ist ungültig."
        )
    version = _latest_portal_versions(department.pk).first()
    if not version:
        raise ValidationError("Veröffentlichen Sie zuerst eine Einladungsvorlage.")
    title, body = delivery.invitation_message(version)
    config = (
        DepartmentMailConfiguration.objects.select_for_update()
        .filter(department=department)
        .values_list("delivery_mode", "updated_at")
        .first()
    )
    system = None
    if config and config[0] == DepartmentMailConfiguration.DeliveryMode.SYSTEM:
        system = (
            SystemMailConfiguration.objects.select_for_update()
            .values_list("updated_at", flat=True)
            .first()
        )
    resolution = delivery.resolve_department_mail_provider(department=department)
    if not resolution.is_usable or not resolution.provider:
        raise ValidationError("Für dieses Department ist kein geprüfter E-Mail-Versand verfügbar.")
    sender = resolution.provider.sender_identity
    plan = Plan(department, policy, draft["items"])
    ready = [row for row in plan.rows if row.ready]
    group = ready[: delivery.MAX_SELECTION]
    if not group:
        raise ValidationError("Keine versandbereiten Einladungen. Bitte prüfen Sie die Liste.")
    digest = _digest(
        [
            draft["revision"],
            str(version.pk),
            version.content_digest,
            title,
            body,
            str(config),
            str(system),
            getattr(resolution, "provider_id", ""),
            sender.display_name,
            sender.email,
            str(policy.updated_at),
            plan.recipients.restriction_enabled,
            plan.recipients.approved_domains,
            [row.stamp for row in group],
        ]
    )
    return (
        {
            "group": group,
            "remaining": len(ready) - len(group),
            "excluded": [row for row in plan.rows if not row.ready],
            "sender": sender,
            "version": version,
            "title": title,
            "body": body,
        },
        digest,
        plan,
    )


def preview(department, policy, draft):
    advance(draft)
    details, digest, _ = review(department, policy, draft)
    draft["preview"] = {
        "id": uuid4().hex,
        "batch": str(uuid4()),
        "digest": digest,
        "expires": (timezone.now() + timedelta(minutes=15)).timestamp(),
    }
    return details


def _commit(actor, department, policy, draft, staged):
    details, digest, plan = review(department, policy, draft)
    if digest != staged["digest"] or timezone.now().timestamp() >= staged["expires"]:
        raise ValidationError(REVIEW)
    addresses = {}
    repeats = set()
    consumed = set()
    inventory = plan.inventory
    # Lock the reviewed owners in stable order. Admission still resolves the
    # address and locks its current operational target after earlier group edits.
    owners = {
        subject.email: subject
        for subject in PrivacySubject.objects.select_for_update()
        .filter(department=department, email__in=[r.admission.email for r in details["group"]])
        .order_by("pk")
    }
    for row in details["group"]:
        current = owners.get(row.admission.email)
        if identity_stamp(current) != identity_stamp(row.subject):
            raise ValidationError(REVIEW)
        if (
            current
            and current.admitted_at
            and (
                not row.admission.target
                or plan.sources[row.entry["kind"], row.entry["pk"]].subject_id
            )
        ):
            subject = current
        else:
            if row.admission.target and inventory is None:
                inventory = _Inventory(department)
            subject = _admit_locked(
                actor=actor,
                department=department,
                row=row.admission,
                policy=plan.recipients,
                batch_inventory=inventory,
            )
            if not row.admission.target and row.admission.first_name and row.admission.last_name:
                # A named manual admission may have reconciled other records.
                inventory = None
        if (
            subject.pk in addresses
            or subject.email != row.admission.email
            or (row.subject and subject.pk != row.subject.pk)
        ):
            raise ValidationError(REVIEW)
        addresses[subject.pk] = subject.email
        if row.repeat:
            repeats.add(subject.pk)
        consumed.add(row.entry["id"])
    # PostgreSQL assigns access_changed_at in a trigger. Read the persisted epoch
    # once for the whole group before generating queue confirmation fingerprints.
    expected = {
        subject.pk: delivery.invitation_confirmation(subject)
        for subject in PrivacySubject.objects.select_for_update()
        .filter(department=department, pk__in=addresses)
        .order_by("pk")
        if subject.email == addresses[subject.pk]
    }
    if expected.keys() != addresses.keys():
        raise ValidationError(REVIEW)
    if IdentityReconciliation.objects.filter(
        department=department, subject_id__in=expected, status__in=("CONFLICT", "PROPOSED")
    ).exists():
        raise ValidationError(REVIEW)
    count = delivery.queue_invitations(
        actor=actor,
        department=department,
        subjects=list(expected),
        batch_id=UUID(staged["batch"]),
        confirm=True,
        resend=False,
        expected=expected,
        reviewed_version=details["version"].pk,
        reviewed_resends=repeats,
    )
    if count != len(consumed):
        raise ValidationError(REVIEW)
    draft["items"] = [entry for entry in draft["items"] if entry["id"] not in consumed]
    return count


def confirm(request, department):
    failure = None
    with locked_draft(request, department, mutate=True) as (draft, locked, policy):
        staged = draft.get("preview")
        if not staged or request.POST.get("preview") != staged["id"]:
            raise ValidationError(STALE)
        if request.POST.get("confirm") != "yes":
            raise ValidationError("Bestätigen Sie die angezeigten E-Mail-Adressen.")
        try:
            # Roll back every business write together, consuming stale reviews only.
            with transaction.atomic():
                count = _commit(request.user, locked, policy, draft, staged)
        except ValidationError as error:
            failure = error
        except (DatabaseError, RuntimeError):
            failure = ValidationError(
                "Die Gruppe konnte nicht vorgemerkt werden. Bitte prüfen Sie den Versand erneut."
            )
        advance(draft)
    if failure:
        raise failure
    return count
