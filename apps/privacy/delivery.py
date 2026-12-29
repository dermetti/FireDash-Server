# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""One-attempt invitation and credential delivery on the database worker."""

import secrets
from datetime import timedelta
from itertools import zip_longest
from time import monotonic
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.accounts.models import User
from apps.audit.services import record_event
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department
from apps.outbound_mail.addresses import recipient_to_mail_address
from apps.outbound_mail.presentation import linked_body
from apps.outbound_mail.resolution import resolve_department_mail_provider
from apps.outbound_mail.runtime import (
    MailAttachment,
    MailSendResult,
    MessageRejectedError,
    OutboundMessage,
)
from apps.outbound_mail.services import get_department_recipient_policy
from apps.privacy.access import (
    GRANT_LIFETIME,
    IDLE,
    canonical_origin,
    canonical_portal_url,
    eligible,
    fingerprint,
    lock_access_department,
    portal_available,
    take_rate_limit,
)
from apps.privacy.evidence import applicable_information, evidence_decisions, verified_evidence
from apps.privacy.models import (
    DeliveryState,
    InvitationState,
    PrivacyAccessGrant,
    PrivacyAccessRequest,
    PrivacyChangeNotification,
    PrivacyConfirmation,
    PrivacyDeclaration,
    PrivacyInvitation,
    PrivacyPortalSession,
    PrivacyPortalVersion,
    PrivacyRateBucket,
    PrivacySubject,
)
from apps.privacy.portal_versions import _latest_portal_versions, verified_portal_snapshot
from apps.privacy.services import _lock_department_admin, _read_policy
from apps.privacy.validators import email_template_errors, privacy_mail_subject
from apps.report_transfer.transfers import digest

MAX_SELECTION = 100
INVITATION_LIFETIME = timedelta(hours=1)
UNCERTAIN_AFTER = timedelta(minutes=5)


def _template(version: PrivacyPortalVersion, *, confirmation: bool = False) -> tuple[str, str, str]:
    try:
        url = canonical_portal_url(version.department_id)
        key = "confirmation_email" if confirmation else "invitation_email"
        template = verified_portal_snapshot(version)["content"][key]
        subject, body = template["subject"], template["markdown_body"]
        if email_template_errors(subject, body, url):
            raise ValueError
    except (ValidationError, TypeError, KeyError, RuntimeError, ValueError):
        raise ValidationError(
            "Die veröffentlichte Bestätigungsvorlage ist ungültig oder fehlt."
            if confirmation
            else "Die veröffentlichte Einladungsvorlage ist ungültig oder fehlt."
        ) from None
    return privacy_mail_subject(subject, confirmation=confirmation), body, url


def invitation_message(version: PrivacyPortalVersion) -> tuple[str, str]:
    title, body, url = _template(version)
    return title, body + "\n\n" + url


def invitation_confirmation(subject: PrivacySubject) -> str:
    return fingerprint(
        "invitation-confirmation",
        str(subject.department_id),
        str(subject.id),
        str(subject.access_changed_at),
        subject.email or "",
    )


@transaction.atomic
def queue_invitations(
    *,
    actor: User,
    department: Department,
    subjects: list[UUID],
    batch_id: UUID,
    confirm: bool,
    resend: bool,
    expected: dict[UUID, str],
    reviewed_resends: set[UUID] | None = None,
    reviewed_version: UUID | None = None,
) -> int:
    if confirm is not True or not 1 <= len(set(subjects)) == len(subjects) <= MAX_SELECTION:
        raise ValidationError("Wählen und bestätigen Sie höchstens 100 Datenschutzidentitäten.")
    lock_department_sources(department.id)
    department = _lock_department_admin(actor, department)
    policy = _read_policy(department, lock=True)
    if not portal_available(department, policy):
        raise ValidationError(
            "Das Datenschutzportal ist deaktiviert oder seine Adresse ist ungültig."
        )
    version = _latest_portal_versions(department.id).first()
    if version is None:
        raise ValidationError("Veröffentlichen Sie zuerst eine Einladungsvorlage.")
    if reviewed_version is not None and version.pk != reviewed_version:
        raise ValidationError("Die Veröffentlichung hat sich geändert.")
    _template(version)
    if not resolve_department_mail_provider(department=department).is_usable:
        raise ValidationError("Für dieses Department ist kein geprüfter E-Mail-Versand verfügbar.")
    identities = list(
        PrivacySubject.objects.select_for_update()
        .filter(department=department, id__in=subjects)
        .order_by("pk")
    )
    recipients = get_department_recipient_policy(department=department)
    if len(identities) != len(subjects) or not all(
        eligible(s, department, policy, recipients=recipients) for s in identities
    ):
        raise ValidationError(
            "Mindestens eine ausgewählte Identität ist nicht für den Versand zugelassen."
        )
    if any(expected.get(subject.id) != invitation_confirmation(subject) for subject in identities):
        raise ValidationError("Die Zuordnung hat sich geändert. Prüfen Sie die Auswahl erneut.")
    # The immutable attempt identity makes a browser replay a no-op even if
    # delivery finished or another batch subsequently ran.
    if PrivacyInvitation.objects.filter(department=department, batch_id=batch_id).exists():
        return 0
    now = timezone.now()
    attempts = PrivacyInvitation.objects.filter(department=department)
    if attempts.filter(queued_at__gt=now - INVITATION_LIFETIME).count() + len(identities) > (
        settings.PRIVACY_INVITATION_DEPARTMENT_HOUR
    ):
        raise ValidationError("Das stündliche Limit für Einladungen ist erreicht.")
    if attempts.filter(
        subject_id__in=subjects, delivery__in=(DeliveryState.PENDING, DeliveryState.SENDING)
    ).exists():
        raise ValidationError("Für mindestens eine Identität läuft bereits ein Versand.")
    repeated = {s.pk for s in identities if s.invitation_state != InvitationState.UNSENT}
    # Legacy single-recipient service callers cannot authorize a mixed group.
    if reviewed_resends is None:
        reviewed_resends = set(subjects) if resend and len(subjects) == 1 else set()
    if repeated != reviewed_resends:
        raise ValidationError(
            "Bestätigen Sie ausdrücklich, dass Sie Einladungen erneut versenden möchten."
        )
    PrivacyInvitation.objects.bulk_create(
        PrivacyInvitation(
            department=department,
            subject=subject,
            actor=actor,
            batch_id=batch_id,
            requested_version=version,
            queued_at=now,
        )
        for subject in identities
    )
    PrivacySubject.objects.filter(department=department, id__in=subjects).update(
        invitation_state=InvitationState.SENDING,
        invitation_attempted_at=now,
    )
    record_event(
        action="privacy.invitations_queued",
        actor_user=actor,
        department=department,
        target_type="privacy_invitation",
        target_uuid=batch_id,
        metadata={"count": len(subjects)},
    )
    return len(subjects)


@sensitive_variables()
def _send(
    department: Department,
    email: str,
    subject: str,
    body: str,
    url: str,
    attachments: tuple[MailAttachment, ...] = (),
) -> DeliveryState:
    # Same finite one-attempt outcomes as the report portal. An adapter failure
    # after invocation is ambiguous. Never retry or propagate its diagnostics.
    try:
        resolution = resolve_department_mail_provider(department=department)
        if not resolution.is_usable or resolution.provider is None:
            return DeliveryState.FAILED
        provider = resolution.provider
        plain, html = linked_body(body, url, "Zum Datenschutzportal")
        message = OutboundMessage(
            provider.sender_identity,
            recipient_to_mail_address(email),
            subject,
            plain,
            attachments,
            html_body=html,
        )
    except Exception:
        return DeliveryState.FAILED
    try:
        result = provider.send(message)
    except MessageRejectedError:
        return DeliveryState.FAILED
    except Exception:
        return DeliveryState.UNKNOWN
    return DeliveryState.SENT if isinstance(result, MailSendResult) else DeliveryState.UNKNOWN


@transaction.atomic
@sensitive_variables()
def _claim_magic(request_id: int, department_id: UUID):
    department = lock_access_department(department_id)
    if department is None:
        return None
    queued = PrivacyAccessRequest.objects.filter(pk=request_id, department=department).first()
    if queued is None:
        return None
    # Remove work before calling the provider. A stopped worker cannot retry.
    queued.delete()
    now = timezone.now()
    policy = _read_policy(department, lock=True)
    if queued.expires_at <= now or not portal_available(department, policy):
        return None
    subject = (
        PrivacySubject.objects.select_for_update()
        .filter(
            department=department,
            access_email_digest=queued.email_digest,
            access_changed_at__lt=queued.requested_at,
        )
        .first()
    )
    if subject is None or not subject.email or not eligible(subject, department, policy):
        return None
    if not take_rate_limit(
        fingerprint("magic-delivery", str(department_id)),
        ((timedelta(hours=1), settings.PRIVACY_MAGIC_DEPARTMENT_HOUR),),
    ):
        return None
    token = secrets.token_urlsafe(32)
    grant = PrivacyAccessGrant.objects.create(
        department=department,
        subject=subject,
        request_sequence=request_id,
        token_digest=digest(token),
        email_digest=queued.email_digest,
        issued_at=now,
        expires_at=now + GRANT_LIFETIME,
    )
    return grant.id, subject.email, token, department


@transaction.atomic
def _finish_magic(grant_id: int, department_id: UUID, state: DeliveryState) -> None:
    department = lock_access_department(department_id)
    if department is None:
        return
    policy = _read_policy(department, lock=True)
    candidate = PrivacyAccessGrant.objects.filter(pk=grant_id, department=department).first()
    if candidate is None:
        return
    subject = PrivacySubject.objects.select_for_update().get(
        pk=candidate.subject_id, department=department
    )
    grant = PrivacyAccessGrant.objects.select_for_update().get(pk=grant_id, department=department)
    if grant.delivery != DeliveryState.SENDING:
        return
    now = timezone.now()
    if (
        state == DeliveryState.SENT
        and not grant.revoked_at
        and eligible(subject, department, policy)
    ):
        same_identity = PrivacyAccessGrant.objects.filter(
            department=department,
            subject=subject,
            email_digest=grant.email_digest,
            delivery=DeliveryState.SENT,
        )
        if same_identity.filter(request_sequence__gt=grant.request_sequence).exists():
            grant.revoked_at = now
        else:
            same_identity.filter(
                request_sequence__lt=grant.request_sequence,
                revoked_at__isnull=True,
                consumed_at__isnull=True,
            ).update(revoked_at=now)
    elif grant.revoked_at is None:
        grant.revoked_at = now
    grant.delivery = state
    grant.save(update_fields=("delivery", "revoked_at"))


@sensitive_variables()
def deliver_magic(request_id: int, department_id: UUID) -> None:
    claimed = _claim_magic(request_id, department_id)
    if claimed is None:
        return
    grant_id, email, token, department = claimed
    url = canonical_origin() + reverse("privacy-activate", args=(department.id, token))
    state = _send(
        department,
        email,
        "FireDash – Datenschutzportal – Persönlicher Anmeldelink",
        "Mit diesem persönlichen Link können Sie sich einmalig am Datenschutzportal anmelden. "
        "Der Link ist 60 Minuten gültig. Geben Sie ihn nicht weiter.",
        url,
    )
    _finish_magic(grant_id, department_id, state)


def _finish_invitation(
    attempt: PrivacyInvitation, subject: PrivacySubject, state: DeliveryState
) -> None:
    now = timezone.now()
    attempt.delivery = state
    attempt.finished_at = now
    attempt.save(update_fields=("delivery", "finished_at"))
    subject.invitation_state = InvitationState(state.value)
    if state == DeliveryState.SENT:
        subject.invitation_sent_at = now
    subject.save(update_fields=("invitation_state", "invitation_sent_at"))
    record_event(
        action="privacy.invitation_delivery",
        actor_user=attempt.actor,
        department=subject.department,
        target_type="privacy_subject",
        target_uuid=subject.id,
        metadata={"result": state.value},
    )


@transaction.atomic
@sensitive_variables()
def _claim_invitation(attempt_id: int, department_id: UUID):
    department = lock_access_department(department_id)
    if department is None:
        return None
    policy = _read_policy(department, lock=True)
    candidate = PrivacyInvitation.objects.filter(
        pk=attempt_id, department=department, delivery=DeliveryState.PENDING
    ).first()
    if candidate is None:
        return None
    subject = PrivacySubject.objects.select_for_update().get(
        pk=candidate.subject_id, department=department
    )
    attempt = PrivacyInvitation.objects.select_for_update().get(
        pk=attempt_id, department=department
    )
    if attempt.delivery != DeliveryState.PENDING:
        return None
    if (
        not subject.email
        or not eligible(subject, department, policy)
        or candidate.queued_at <= timezone.now() - INVITATION_LIFETIME
    ):
        _finish_invitation(attempt, subject, DeliveryState.FAILED)
        return None
    try:
        title, body, url = _template(attempt.requested_version)
    except (ValidationError, RuntimeError, ValueError):
        _finish_invitation(attempt, subject, DeliveryState.FAILED)
        return None
    PrivacySubject.objects.filter(pk=subject.pk, department=department).update(
        invitation_attempted_at=timezone.now()
    )
    attempt.delivery = DeliveryState.SENDING
    attempt.save(update_fields=("delivery",))
    return department, subject.email, title, body, url


@transaction.atomic
def _finish_invitation_delivery(attempt_id: int, department_id: UUID, state: DeliveryState) -> None:
    department = lock_access_department(department_id)
    if department is None:
        return
    candidate = PrivacyInvitation.objects.filter(
        pk=attempt_id, department=department, delivery=DeliveryState.SENDING
    ).first()
    if candidate is not None:
        subject = PrivacySubject.objects.select_for_update().get(
            pk=candidate.subject_id, department=department
        )
        attempt = PrivacyInvitation.objects.select_for_update().get(
            pk=attempt_id, department=department
        )
        if attempt.delivery == DeliveryState.SENDING:
            _finish_invitation(attempt, subject, state)


@sensitive_variables()
def deliver_invitation(attempt_id: int, department_id: UUID) -> None:
    claimed = _claim_invitation(attempt_id, department_id)
    if claimed is not None:
        _finish_invitation_delivery(attempt_id, department_id, _send(*claimed))


CONFIRMATION_QUOTA = 5
CONFIRMATION_WINDOW = timedelta(hours=24)


def queue_confirmation(
    *,
    declaration: PrivacyDeclaration,
    subject: PrivacySubject,
    session: PrivacyPortalSession,
    template: PrivacyPortalVersion | None,
) -> str:
    """Reserve one slot while the caller still owns the Department source lock."""
    if template is None:
        return "unavailable"
    try:
        _template(template, confirmation=True)
    except ValidationError:
        return "unavailable"
    cutoff = timezone.now() - CONFIRMATION_WINDOW
    attempts = PrivacyConfirmation.objects.filter(
        department_id=subject.department_id,
    ).filter(Q(subject=subject) | Q(subject__merged_into=subject))
    if (
        attempts.filter(Q(queued_at__gt=cutoff) | Q(claimed_at__gt=cutoff)).count()
        >= CONFIRMATION_QUOTA
    ):
        return "quota"
    PrivacyConfirmation.objects.create(
        department_id=subject.department_id,
        subject=subject,
        declaration=declaration,
        grant_id=session.grant_id,
        template_version=template,
        queued_at=timezone.now(),
    )
    return "queued"


@transaction.atomic
@sensitive_variables()
def _claim_confirmation(
    attempt_id: int, department_id: UUID
) -> tuple[Department, str, str, str, str, tuple[MailAttachment, ...]] | None:
    department = lock_access_department(department_id)
    if department is None:
        return None
    policy = _read_policy(department, lock=True)
    candidate = PrivacyConfirmation.objects.filter(
        pk=attempt_id, department=department, delivery=DeliveryState.PENDING
    ).first()
    if candidate is None:
        return None
    subject = PrivacySubject.objects.select_for_update().get(
        pk=candidate.subject_id, department=department
    )
    grant = PrivacyAccessGrant.objects.select_for_update().get(
        pk=candidate.grant_id, department=department, subject=subject
    )
    attempt = PrivacyConfirmation.objects.select_for_update().get(pk=candidate.pk)
    if attempt.delivery != DeliveryState.PENDING:
        return None
    now = timezone.now()
    # Claim time is also charged, including uncertain or failed provider attempts.
    # This prevents delayed reservations or a newly consolidated family from
    # sending more than five in any rolling day.
    over_quota = (
        PrivacyConfirmation.objects.filter(
            Q(subject=subject) | Q(subject__merged_into=subject),
            department=department,
            claimed_at__gt=now - CONFIRMATION_WINDOW,
        ).count()
        >= CONFIRMATION_QUOTA
    )
    if (
        not subject.email
        or not eligible(subject, department, policy)
        or grant.revoked_at is not None
        or not grant.consumed_at
        or grant.email_digest != subject.access_email_digest
        or (
            attempt.declaration.portal_version_id is not None
            and attempt.template_version_id != attempt.declaration.portal_version_id
        )
        or attempt.queued_at <= now - INVITATION_LIFETIME
        or over_quota
    ):
        _finish_confirmation(attempt, DeliveryState.FAILED)
        return None
    try:
        title, body, url = _template(attempt.template_version, confirmation=True)
        snapshot = verified_evidence(attempt.declaration)
        versions = applicable_information(
            attempt.declaration, snapshot, evidence_decisions(snapshot)
        )
        attachment = MailAttachment(
            filename="Datenschutzinformationen.txt",
            mime_type="text/plain",
            content=(
                "\n\n".join(f"{version}\n\n{content}" for version, content in versions) + "\n"
            ).encode("utf-8"),
        )
    except (ValidationError, RuntimeError, ValueError, KeyError, TypeError):
        _finish_confirmation(attempt, DeliveryState.FAILED)
        return None
    attempt.delivery = DeliveryState.SENDING
    attempt.claimed_at = now
    attempt.save(update_fields=("delivery", "claimed_at"))
    return department, subject.email, title, body, url, (attachment,)


def _finish_confirmation(attempt: PrivacyConfirmation, state: DeliveryState) -> None:
    attempt.delivery = state
    attempt.finished_at = timezone.now()
    attempt.save(update_fields=("delivery", "finished_at"))


@transaction.atomic
def _finish_confirmation_delivery(
    attempt_id: int, department_id: UUID, state: DeliveryState
) -> None:
    attempt = (
        PrivacyConfirmation.objects.select_for_update()
        .filter(pk=attempt_id, department_id=department_id, delivery=DeliveryState.SENDING)
        .first()
    )
    if attempt is not None:
        _finish_confirmation(attempt, state)


@sensitive_variables()
def deliver_confirmation(attempt_id: int, department_id: UUID) -> None:
    claimed = _claim_confirmation(attempt_id, department_id)
    if claimed is None:
        return
    state = _send(*claimed)
    _finish_confirmation_delivery(attempt_id, department_id, state)


@sensitive_variables()
def deliver_change(pk: int, department_id: UUID) -> None:
    from apps.privacy import notifications

    claimed = notifications.prepare(pk, department_id)
    if claimed:
        attempt, message = claimed
        notifications.finish(pk, department_id, attempt, _send(*message))


def _delete_transient(query) -> int:
    with transaction.atomic():
        ids = list(
            query.select_for_update(skip_locked=True, of=("self",))
            .order_by("pk")
            .values_list("pk", flat=True)[:500]
        )
        return int(query.model.objects.filter(pk__in=ids).delete()[0])


def cleanup_transient() -> int:
    now = timezone.now()
    credentials_cutoff = now - timedelta(hours=24)
    delivery_cutoff = now - timedelta(days=7)
    sessions = PrivacyPortalSession.objects.filter(
        Q(last_seen_at__lte=credentials_cutoff - IDLE)
        | Q(revoked_at__lte=credentials_cutoff)
        | Q(grant__revoked_at__lte=credentials_cutoff)
        | Q(subject__closed_at__lte=credentials_cutoff)
    )
    grants = PrivacyAccessGrant.objects.filter(
        Q(expires_at__lte=credentials_cutoff)
        | Q(revoked_at__lte=credentials_cutoff)
        | Q(consumed_at__lte=credentials_cutoff)
        | Q(subject__closed_at__lte=credentials_cutoff)
    ).filter(
        ~Exists(PrivacyPortalSession.objects.filter(grant_id=OuterRef("pk"))),
        ~Exists(PrivacyConfirmation.objects.filter(grant_id=OuterRef("pk"))),
    )
    return sum(
        _delete_transient(query)
        for query in (
            PrivacyRateBucket.objects.filter(expires_at__lte=now),
            PrivacyAccessRequest.objects.filter(expires_at__lte=now),
            PrivacyConfirmation.objects.filter(finished_at__lte=delivery_cutoff),
            PrivacyChangeNotification.objects.filter(finished_at__lte=delivery_cutoff),
            PrivacyInvitation.objects.filter(finished_at__lte=delivery_cutoff),
            sessions,
            grants,
        )
    )


def run_delivery_batch(limit: int = 50) -> None:
    from apps.privacy.cleanup import retry_cleanup_batch

    retry_cleanup_batch(limit, deadline=monotonic() + 15)
    deadline = monotonic() + 75
    now = timezone.now()
    for attempt_id, department_id in list(
        PrivacyInvitation.objects.filter(
            delivery=DeliveryState.SENDING,
            subject__invitation_attempted_at__lte=now - UNCERTAIN_AFTER,
        )
        .order_by("pk")
        .values_list("pk", "department_id")[:limit]
    ):
        _finish_invitation_delivery(attempt_id, department_id, DeliveryState.UNKNOWN)
    magic = list(
        PrivacyAccessRequest.objects.filter(expires_at__gt=now)
        .order_by("pk")
        .values_list("pk", "department_id")[:limit]
    )
    invitations = list(
        PrivacyInvitation.objects.filter(delivery=DeliveryState.PENDING)
        .order_by("pk")
        .values_list("pk", "department_id")[:limit]
    )
    for attempt_id, department_id in (
        PrivacyConfirmation.objects.filter(
            delivery=DeliveryState.SENDING, claimed_at__lte=now - UNCERTAIN_AFTER
        )
        .order_by("pk")
        .values_list("pk", "department_id")[:limit]
    ):
        _finish_confirmation_delivery(attempt_id, department_id, DeliveryState.UNKNOWN)
    confirmations = list(
        PrivacyConfirmation.objects.filter(delivery=DeliveryState.PENDING)
        .order_by("pk")
        .values_list("pk", "department_id")[:limit]
    )
    from apps.privacy import notifications

    for pk, tenant, attempt in (
        PrivacyChangeNotification.objects.filter(
            delivery=DeliveryState.SENDING, claimed_at__lte=now - UNCERTAIN_AFTER
        )
        .order_by("claimed_at")
        .values_list("pk", "department_id", "attempt")[:limit]
    ):
        if monotonic() >= deadline:
            return
        notifications.finish(pk, tenant, attempt, DeliveryState.UNKNOWN)
    changes = list(
        PrivacyChangeNotification.objects.filter(delivery=DeliveryState.PENDING)
        .order_by("pk")
        .values_list("pk", "department_id")[: min(limit, 10)]
    )
    for request, invitation, confirmation, change in zip_longest(
        magic, invitations, confirmations, changes
    ):
        if request is not None and monotonic() < deadline:
            deliver_magic(*request)
        if invitation is not None and monotonic() < deadline:
            deliver_invitation(*invitation)
        if confirmation is not None and monotonic() < deadline:
            deliver_confirmation(*confirmation)
        if change is not None and monotonic() < deadline:
            deliver_change(*change)
        if monotonic() >= deadline:
            return
