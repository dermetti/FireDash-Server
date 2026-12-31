# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Generation-scoped grants, one-attempt mail and server-side portal sessions."""

import hashlib
import hmac
import secrets
from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.accounts.handoff import REPORT, Confirmation
from apps.audit.models import AuditEvent
from apps.audit.services import record_event
from apps.file_library.locking import lock_department_sources
from apps.outbound_mail.addresses import recipient_to_mail_address
from apps.outbound_mail.presentation import linked_body
from apps.outbound_mail.resolution import resolve_department_mail_provider
from apps.outbound_mail.runtime import MailSendResult, MessageRejectedError, OutboundMessage
from apps.report_transfer.contract import TransferError, canonical, require
from apps.report_transfer.models import ReportPortalSession, ReportSubmission, ReportTransfer
from apps.report_transfer.retention import CONTENT_RETENTION, effective_expiry, generation_expired
from apps.report_transfer.services import authorize, recipient_for
from apps.tablets.models import AppInstallation

PORTAL_IDLE_TIMEOUT = timedelta(minutes=30)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def email_digest(value):
    # A keyed fingerprint binds the grant to the recipient address at issuance.
    return hmac.new(
        settings.SECRET_KEY.encode(), ("report-recipient:" + value).encode(), hashlib.sha256
    ).hexdigest()


def lock_installation(pk):
    return AppInstallation.objects.select_for_update().get(pk=pk)


def revoke_transfers(**scope):
    """Call within the authoritative mutation transaction with a bounded scope."""
    ReportTransfer.objects.filter(revoked_at__isnull=True, **scope).update(
        revoked_at=timezone.now()
    )


def check_transfer(row):
    if row.revoked_at or row.mail_state != "SENT" or generation_expired(row, timezone.now()):
        raise TransferError("access_unavailable", 403)
    # Callers load this relation with the current transfer.
    installation = row.installation
    if (
        installation.status not in (AppInstallation.Status.ACTIVE, AppInstallation.Status.STALE)
        or installation.revoked_at is not None
        or not installation.tablet.active
        or installation.tablet.status != installation.tablet.Status.ACTIVE
        or installation.tablet.department.status != installation.tablet.department.Status.ACTIVE
    ):
        raise TransferError("access_unavailable", 403)
    recipient = recipient_for(installation, row.recipient_id)
    if not hmac.compare_digest(email_digest(recipient.email), row.recipient_email_digest):
        raise TransferError("access_unavailable", 403)
    return installation


def transfer_result(row):
    # No bearer material, mailbox or report contents in tablet responses.
    return {"transfer_id": str(row.pk), "status": "REVOKED" if row.revoked_at else row.mail_state}


def _transfer_replay(installation, request_id, fingerprint, *, locked=False):
    prior = ReportTransfer.objects.filter(
        installation=installation, transfer_request_id=request_id
    ).first()
    if prior and generation_expired(prior, timezone.now()):
        if locked:
            prior.delete()
        return None
    if prior and prior.request_digest != fingerprint:
        raise TransferError("idempotency_conflict", 409)
    return prior


def _eligible_reports(reports, installation, recipient_id, *, now):
    return reports.filter(
        installation=installation,
        recipient_id=recipient_id,
        department_id=installation.tablet.department_id,
        state="READY",
        document_schema_version=1,
        expires_at__gt=now,
        created_at__gt=now - CONTENT_RETENTION,
    )


def _check_transfer_quota(installation, person_id, *, now):
    attempts = ReportTransfer.objects.filter(installation=installation)
    if (
        attempts.filter(issued_at__gt=now - timedelta(hours=1)).count()
        >= settings.REPORT_TRANSFER_MAILS_PER_HOUR
        or attempts.filter(recipient_id=person_id, issued_at__gt=now - timedelta(minutes=1)).count()
        >= settings.REPORT_TRANSFER_MAILS_PER_MINUTE
    ):
        raise TransferError("transfer_rate_limited", 429)


def _prepare_transfer(installation, person_id):
    from apps.report_transfer.exports import load_available_payload
    from config.settings.base import validate_public_origin

    limit = min(max(settings.REPORT_TRANSFER_MAX_REPORTS, 1), 100)
    with transaction.atomic():
        # Order the snapshot against acceptance commits, then release the
        # installation lock before reading or decrypting any payload.
        lock_installation(installation.pk)
        now = timezone.now()
        eligible = _eligible_reports(ReportSubmission.objects, installation, person_id, now=now)
        rows = list(eligible.order_by("pk")[: limit + 1])
    if not rows:
        raise TransferError("no_reports_available", 409)
    _check_transfer_quota(installation, person_id, now=now)
    if len(rows) > limit:
        raise TransferError("too_many_reports", 409)
    try:
        validate_public_origin(settings.FIREDASH_PUBLIC_ORIGIN)
    except (RuntimeError, ValueError):
        raise TransferError("portal_unavailable", 503) from None
    verified = []
    for row in rows:
        try:
            load_available_payload(row)
        except TransferError as error:
            if error.code != "submission_expired":
                raise
        else:
            verified.append(row.pk)
    return verified


@sensitive_variables()
def request_transfer(*, installation, data):
    require(
        isinstance(data, dict) and set(data) == {"transfer_request_id", "recipient_personnel_id"}
    )
    try:
        request_id = UUID(data["transfer_request_id"])
        person_id = UUID(data["recipient_personnel_id"])
    except (ValueError, TypeError, AttributeError):
        raise TransferError("invalid_package", 400) from None
    fingerprint = hashlib.sha256(canonical({"recipient_personnel_id": str(person_id)})).hexdigest()
    installation, _ = authorize(installation)
    prior = _transfer_replay(installation, request_id, fingerprint)
    if prior:
        return transfer_result(prior), False
    preparation_error: TransferError | OSError | None = None
    try:
        verified = _prepare_transfer(installation, person_id)
    except (TransferError, OSError) as error:
        # Keep recipient denials and a concurrent exact replay authoritative.
        preparation_error = error
        verified = []

    with transaction.atomic():
        lock_department_sources(installation.tablet.department_id, shared=True)
        lock_installation(installation.pk)
        installation, _ = authorize(installation)
        prior = _transfer_replay(installation, request_id, fingerprint, locked=True)
        if prior:
            return transfer_result(prior), False
        recipient = recipient_for(installation, person_id)
        if preparation_error is not None:
            raise preparation_error
        now = timezone.now()
        rows = list(
            _eligible_reports(
                ReportSubmission.objects.filter(pk__in=verified), installation, person_id, now=now
            )
            .select_for_update()
            .order_by("pk")
        )
        now = timezone.now()
        rows = [row for row in rows if effective_expiry(row) > now]
        if not rows:
            raise TransferError("no_reports_available", 409)
        _check_transfer_quota(installation, person_id, now=now)
        token = secrets.token_urlsafe(32)
        previous = ReportTransfer.objects.filter(
            installation=installation, recipient_id=recipient.personnel_id, revoked_at__isnull=True
        )
        previous_ids = list(previous.values_list("pk", flat=True))
        previous.update(revoked_at=now)
        for previous_id in previous_ids:
            record_event(
                action="report_transfer.revoked",
                actor_installation_uuid=installation.installation_uuid,
                department=installation.tablet.department,
                target_type="report_transfer",
                target_uuid=previous_id,
                metadata={"source": "replacement", "revoked_at": now.isoformat()},
            )
        transfer = ReportTransfer.objects.create(
            installation=installation,
            recipient_id=recipient.personnel_id,
            transfer_request_id=request_id,
            request_digest=fingerprint,
            recipient_email_digest=email_digest(recipient.email),
            token_digest=digest(token),
            issued_at=now,
            token_expires_at=now + timedelta(minutes=60),
        )
        transfer.submissions.set(rows)
        record_event(
            action="report_transfer.created",
            actor_installation_uuid=installation.installation_uuid,
            department=installation.tablet.department,
            target_type="report_transfer",
            target_uuid=transfer.pk,
            metadata={"issued_at": now.isoformat()},
        )
    # Claim committed before any provider I/O. A crash remains PROCESSING;
    # neither replay nor a worker may retry this uncertain send.
    state, code = send_link(transfer.pk, token)
    with transaction.atomic():
        ReportTransfer.objects.filter(pk=transfer.pk).update(mail_state=state, mail_code=code)
        record_event(
            action="report_transfer.link_issued",
            actor_installation_uuid=installation.installation_uuid,
            department=installation.tablet.department,
            target_type="report_transfer",
            target_uuid=transfer.pk,
            metadata={"result": state, "code": code},
        )
    persisted = ReportTransfer.objects.filter(pk=transfer.pk).first()
    if persisted is None:
        raise TransferError("access_unavailable", 403)
    return transfer_result(persisted), True


@sensitive_variables()
def send_link(transfer_id, token):
    try:
        row = ReportTransfer.objects.select_related("installation__tablet__department").get(
            pk=transfer_id
        )
        if (
            row.revoked_at
            or row.token_expires_at <= timezone.now()
            or generation_expired(row, timezone.now())
        ):
            return "FAILED", "access_unavailable"
        installation, _ = authorize(row.installation)
        recipient = recipient_for(installation, row.recipient_id)
        if email_digest(recipient.email) != row.recipient_email_digest:
            return "FAILED", "recipient_changed"
        resolution = resolve_department_mail_provider(department=installation.tablet.department)
        if not resolution.is_usable or resolution.provider is None:
            return "FAILED", "provider_unavailable"
        provider = resolution.provider
        body, html = linked_body(
            "Mit diesem persönlichen Link können Sie sich einmalig für den Zugriff auf Ihre "
            "Einsatzberichte anmelden. "
            "Der Link ist 60 Minuten gültig. Geben Sie ihn nicht weiter.",
            settings.FIREDASH_PUBLIC_ORIGIN.rstrip("/") + "/reports/access/" + token + "/",
            "Zu den Einsatzberichten",
        )
        message = OutboundMessage(
            sender=provider.sender_identity,
            recipient=recipient_to_mail_address(recipient.email),
            subject="FireDash – Einsatzberichte – Persönlicher Anmeldelink",
            body=body,
            html_body=html,
        )
        try:
            result = provider.send(message)
        except MessageRejectedError:
            return "FAILED", "message_rejected"
        except Exception:
            return "UNKNOWN", "delivery_indeterminate"
        if not isinstance(result, MailSendResult):
            return "UNKNOWN", "delivery_indeterminate"
        return "SENT", "delivered"
    except Exception:
        # Never log adapter exception text (possibly containing link/credentials).
        return "FAILED", "delivery_unavailable"


def revoke_tablet(*, installation, transfer_id):
    installation, _ = authorize(installation)
    with transaction.atomic():
        lock_installation(installation.pk)
        installation, _ = authorize(installation)
        row = ReportTransfer.objects.filter(pk=transfer_id, installation=installation).first()
        if row is None:
            raise TransferError("transfer_not_found", 404)
        if row.revoked_at is None:
            row.revoked_at = timezone.now()
            if ReportTransfer.objects.filter(pk=row.pk, revoked_at__isnull=True).update(
                revoked_at=row.revoked_at
            ):
                record_event(
                    action="report_transfer.revoked",
                    actor_installation_uuid=installation.installation_uuid,
                    department=installation.tablet.department,
                    target_type="report_transfer",
                    target_uuid=row.pk,
                    metadata={"source": "tablet", "revoked_at": row.revoked_at.isoformat()},
                )
        return transfer_result(row)


@sensitive_variables()
def token_transfer(token, *, authorize_recipient=True):
    if isinstance(token, Confirmation) and token.valid(REPORT.purpose):
        lookup = {"pk": token.reference, "installation__tablet__department_id": token.department}
    elif isinstance(token, str) and len(token) == 43:
        lookup = {"token_digest": digest(token)}
    else:
        raise TransferError("access_unavailable", 403)
    row = (
        ReportTransfer.objects.select_related("installation__tablet__department")
        .filter(**lookup)
        .first()
    )
    if (
        row is None
        or row.token_expires_at <= timezone.now()
        or generation_expired(row, timezone.now())
        or row.revoked_at
        or row.mail_state != "SENT"
    ):
        raise TransferError("access_unavailable", 403)
    # Possession of a used token remains sufficient to revoke this generation
    # even when recipient eligibility or the installation lease has changed.
    if authorize_recipient and row.consumed_at is None:
        check_transfer(row)
    return row


@sensitive_variables()
def redeem(request, token):
    try:
        return _redeem(request, token)
    except TransferError as error:
        # No attacker-chosen token, IP, UA or arbitrary text is retained. Known
        # generations get at most one failure; unknown tokens share a global
        # one-minute audit window across workers, without blocking on its lock.
        record_login_failure(token, error.code)
        raise


@sensitive_variables()
def record_login_failure(token, code):
    candidate = None
    if isinstance(token, Confirmation) and token.purpose == REPORT.purpose:
        candidate = ReportTransfer.objects.filter(pk=token.reference).first()
    elif isinstance(token, str) and len(token) == 43:
        candidate = ReportTransfer.objects.filter(token_digest=digest(token)).first()
    if candidate:
        with transaction.atomic():
            lock_installation(candidate.installation_id)
            if not AuditEvent.objects.filter(
                action="report_transfer.login_failed", target_uuid=candidate.pk
            ).exists():
                record_event(
                    action="report_transfer.login_failed",
                    target_type="report_transfer",
                    target_uuid=candidate.pk,
                    metadata={"code": code},
                )
    else:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [7361031002])
                acquired = cursor.fetchone()[0]
            if (
                acquired
                and not AuditEvent.objects.filter(
                    action="report_transfer.login_failed",
                    target_uuid__isnull=True,
                    timestamp__gte=timezone.now() - timedelta(minutes=1),
                ).exists()
            ):
                record_event(
                    action="report_transfer.login_failed",
                    target_type="report_transfer",
                    metadata={"code": "unidentified_token"},
                )


@sensitive_variables()
def _redeem(request, token):
    candidate = token_transfer(token, authorize_recipient=False)
    with transaction.atomic():
        lock_department_sources(candidate.installation.tablet.department_id, shared=True)
        lock_installation(candidate.installation_id)
        row = token_transfer(token, authorize_recipient=False)
        if row.consumed_at:
            raise TransferError("access_used", 409)
        installation = check_transfer(row)
        available = _eligible_reports(
            row.submissions, installation, row.recipient_id, now=timezone.now()
        ).exists()
        # Flush also removes any administrator identity: portal grants never carry
        # general FireDash rights. Dedicated server-side session key is rotated.
        request.session.flush()
        if available:
            request.session.create()
            portal = ReportPortalSession.objects.create(
                transfer=row,
                session_digest=digest(request.session.session_key),
                last_seen_at=timezone.now(),
            )
            request.session["report_portal"] = str(portal.pk)
            request.session.set_expiry(int(PORTAL_IDLE_TIMEOUT.total_seconds()))
        row.consumed_at = timezone.now()
        row.save(update_fields=("consumed_at",))
        record_event(
            action="report_transfer.login_succeeded",
            department=installation.tablet.department,
            target_type="report_transfer",
            target_uuid=row.pk,
            metadata={"consumed_at": row.consumed_at.isoformat()},
        )
        return available


@sensitive_variables()
def revoke_token(token):
    candidate = token_transfer(token, authorize_recipient=False)
    with transaction.atomic():
        lock_installation(candidate.installation_id)
        row = token_transfer(token, authorize_recipient=False)
        if row.consumed_at is None:
            raise TransferError("access_unavailable", 403)
        row.revoked_at = timezone.now()
        if not ReportTransfer.objects.filter(pk=row.pk, revoked_at__isnull=True).update(
            revoked_at=row.revoked_at
        ):
            raise TransferError("access_unavailable", 403)
        record_event(
            action="report_transfer.revoked",
            target_type="report_transfer",
            target_uuid=row.pk,
            metadata={"source": "consumed_token", "revoked_at": row.revoked_at.isoformat()},
        )


def portal_context(request, *, report_id=None, end_if_empty=False, lock=False):
    """Authorize a request once. Destructive callers hold locks until commit."""
    key = request.session.get("report_portal")
    try:
        pk = UUID(key) if isinstance(key, str) else None
    except ValueError:
        pk = None
    if pk is None or not request.session.session_key:
        raise TransferError("access_unavailable", 403)
    sessions = ReportPortalSession.objects.filter(pk=pk)
    if lock:
        candidate = sessions.values_list(
            "transfer__installation_id", "transfer__installation__tablet__department_id"
        ).first()
        if candidate is None:
            raise TransferError("access_unavailable", 403)
        installation_id, department_id = candidate
        lock_department_sources(department_id, shared=True)
        lock_installation(installation_id)
        sessions = sessions.select_for_update(of=("self",))
    portal = sessions.select_related("transfer__installation__tablet__department").first()
    now = timezone.now()
    if (
        portal is None
        or portal.logged_out_at
        or portal.last_seen_at + PORTAL_IDLE_TIMEOUT <= now
        or not hmac.compare_digest(portal.session_digest, digest(request.session.session_key))
    ):
        raise TransferError("access_unavailable", 403)
    transfer = portal.transfer
    if transfer.consumed_at is None:
        raise TransferError("access_unavailable", 403)
    installation = check_transfer(transfer)
    reports = transfer.submissions.all()
    if report_id is not None:
        reports = reports.filter(report_id=report_id)
    available = list(_eligible_reports(reports, installation, transfer.recipient_id, now=now))
    if report_id is not None and not available:
        raise TransferError("report_unavailable", 404)
    if end_if_empty and not available:
        logout(request)
    else:
        sessions.filter(logged_out_at__isnull=True, last_seen_at__lt=now).update(last_seen_at=now)
        request.session.set_expiry(int(PORTAL_IDLE_TIMEOUT.total_seconds()))
    return transfer, available


def revoke_portal(request):
    # Keep the installation and session locks acquired during authorization
    # through the revocation and its audit commit.
    with transaction.atomic(durable=True):
        transfer, _ = portal_context(request, lock=True)
        now = timezone.now()
        if not ReportTransfer.objects.filter(pk=transfer.pk, revoked_at__isnull=True).update(
            revoked_at=now
        ):
            raise TransferError("access_unavailable", 403)
        record_event(
            action="report_transfer.revoked",
            target_type="report_transfer",
            target_uuid=transfer.pk,
            metadata={"source": "portal", "revoked_at": now.isoformat()},
        )


def logout(request):
    pk = request.session.get("report_portal")
    if pk:
        ReportPortalSession.objects.filter(pk=pk).update(logged_out_at=timezone.now())
    request.session.flush()
