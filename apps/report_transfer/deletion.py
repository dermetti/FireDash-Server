# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Durable report access cutoff, spool purge and bounded terminal identity."""

import logging
from datetime import timedelta

from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.audit.services import record_event
from apps.report_transfer import storage
from apps.report_transfer.contract import TransferError
from apps.report_transfer.models import ReportPortalSession, ReportSubmission, ReportTransfer
from apps.report_transfer.retention import (
    CONTENT_RETENTION,
    TECHNICAL_RETENTION,
    TRANSFER_RETENTION,
    effective_expiry,
)
from apps.report_transfer.transfers import PORTAL_IDLE_TIMEOUT

RETENTION_EXPIRY = "retention_expiry"
RECIPIENT_COMPLETED = "recipient_completed"
LEGACY_EXPIRED = "legacy_expired"
PURGED_ACTION = "report_transfer.content_purged"
logger = logging.getLogger(__name__)


def mark_for_deletion(pk, *, reason, now):
    """Call in a transaction. Commit the cutoff before touching spool files."""
    row = ReportSubmission.objects.select_for_update().filter(pk=pk).first()
    if row is None or row.state != "READY":
        if reason == RECIPIENT_COMPLETED:
            raise TransferError("report_unavailable", 404)
        return
    deadline = effective_expiry(row)
    if reason == RECIPIENT_COMPLETED and deadline <= timezone.now():
        raise TransferError("report_unavailable", 404)
    if reason == RETENTION_EXPIRY and deadline > now:
        return
    row.state = "EXPIRED"
    row.expires_at = min(deadline, now)
    row.deletion_reason = reason
    row.recipient_id = row.document_schema_version = None
    row.key_version = row.document_digest = ""
    row.save(
        update_fields=(
            "state",
            "expires_at",
            "deletion_reason",
            "recipient",
            "document_schema_version",
            "key_version",
            "document_digest",
        )
    )
    ReportTransfer.submissions.through.objects.filter(reportsubmission_id=row.pk).delete()


def record_download(row, completed_at, audit):
    if (
        audit
        and row.department_id
        and not AuditEvent.objects.filter(
            action="report_transfer.download_completed",
            target_uuid=row.submission_id,
            metadata__installation_id=str(row.installation_id),
            metadata__download_id=audit["download_id"],
        ).exists()
    ):
        record_event(
            action="report_transfer.download_completed",
            department=row.department,
            target_type="report_submission",
            target_uuid=row.submission_id,
            metadata={
                **audit,
                "installation_id": str(row.installation_id),
                "completed_at": completed_at.isoformat(),
            },
        )


def reconcile_receipt(path):
    # Commit recovered audit before removing its journal. The lock also
    # deduplicates replay when the original stream committed its own audit.
    try:
        pk, completed_at, audit = storage.read_download_receipt(path, include_audit=True)
    except FileNotFoundError:
        return
    except TransferError:
        # A malformed journal cannot establish download evidence. Retire it
        # without an audit event. Actual I/O errors still propagate and retry.
        logger.warning("An invalid report download receipt was discarded.")
        path.unlink(missing_ok=True)
        return
    with transaction.atomic(durable=True):
        row = ReportSubmission.objects.select_for_update().filter(pk=pk).first()
        if row and row.created_at <= completed_at:
            record_download(row, completed_at, audit)
    path.unlink(missing_ok=True)


def purge(pk, *, now):
    """Finish an already committed cutoff. Return only after durable unlink."""
    # Do not let a receipt or audit failure postpone removing report bytes.
    # A missing file on retry means a previous attempt already unlinked it.
    with transaction.atomic(durable=True):
        row = ReportSubmission.objects.select_for_update().filter(pk=pk).first()
        if row is None or not row.deletion_reason:
            return False
        with storage.lock_spool_directory() as directory:
            if row.payload_key:
                storage.remove_payload(row.payload_key)
            storage.sync_directory(directory)

    for path in directory.iterdir():
        if path.name.startswith(f"{pk}-") and path.suffix == ".receipt":
            reconcile_receipt(path)

    with transaction.atomic(durable=True):
        row = ReportSubmission.objects.select_for_update().filter(pk=pk).first()
        if row is None or not row.deletion_reason:
            return False
        # Once the payload is gone, no completion worker can publish a receipt.
        with storage.lock_spool_directory() as directory:
            for path in directory.iterdir():
                if path.name.startswith(f"{pk}-") and path.suffix == ".receipt-tmp":
                    path.unlink(missing_ok=True)
            storage.sync_directory(directory)
        if (
            row.deletion_reason != LEGACY_EXPIRED
            or not AuditEvent.objects.filter(
                action=PURGED_ACTION,
                target_uuid=row.submission_id,
                metadata__installation_id=str(row.installation_id),
                timestamp__gte=row.created_at,
            ).exists()
        ):
            record_event(
                action=PURGED_ACTION,
                department=row.department,
                station=row.station,
                target_type="report_submission",
                target_uuid=row.submission_id,
                metadata={
                    "reason": (
                        RETENTION_EXPIRY
                        if row.deletion_reason == LEGACY_EXPIRED
                        else row.deletion_reason
                    ),
                    "installation_id": str(row.installation_id),
                },
            )
        if row.created_at + TECHNICAL_RETENTION <= now:
            row.delete()
        else:
            row.payload_key = row.deletion_reason = ""
            row.department_id = row.station_id = None
            row.save(update_fields=("payload_key", "deletion_reason", "department", "station"))
        return True


def cleanup_transfer_generations(now, *, limit=500):
    with transaction.atomic():
        ids = list(
            ReportTransfer.objects.filter(issued_at__lte=now - TRANSFER_RETENTION)
            .order_by("issued_at", "pk")
            .select_for_update(skip_locked=True)
            .values_list("pk", flat=True)[:limit]
        )
        _, counts = ReportTransfer.objects.filter(pk__in=ids).delete()
    return counts.get(ReportTransfer._meta.label, 0)


def cleanup(*, now=None):
    now = now or timezone.now()
    expired = failed = orphans = 0
    due = (
        ReportSubmission.objects.filter(
            Q(state="READY", expires_at__lte=now)
            | Q(state="READY", created_at__lte=now - CONTENT_RETENTION)
            | ~Q(deletion_reason="")
        )
        .values_list("pk", flat=True)
        .order_by("pk")
    )
    for pk in due.iterator():
        try:
            with transaction.atomic(durable=True):
                mark_for_deletion(pk, reason=RETENTION_EXPIRY, now=now)
            expired += purge(pk, now=now)
        except (DatabaseError, OSError, TransferError):
            failed += 1

    directory = storage.root()
    for path in directory.iterdir():
        if path.suffix != ".receipt":
            continue
        try:
            reconcile_receipt(path)
        except (DatabaseError, OSError, TransferError):
            failed += 1

    with transaction.atomic():
        storage.lock_spool()
        referenced = set(
            ReportSubmission.objects.exclude(payload_key="").values_list("payload_key", flat=True)
        )
        for path in directory.iterdir():
            if path.suffix == ".jwe" and path.name not in referenced:
                try:
                    with storage.lock_spool_directory():
                        storage.remove_payload(path.name)
                        storage.sync_directory(directory)
                    orphans += 1
                except (OSError, TransferError):
                    failed += 1

    for path in directory.iterdir():
        if path.suffix != ".receipt-tmp":
            continue
        try:
            if sweep_temporary_receipt(path, now=now):
                orphans += 1
        except (OSError, TransferError):
            failed += 1

    ReportSubmission.objects.filter(
        state="EXPIRED",
        deletion_reason="",
        created_at__lte=now - TECHNICAL_RETENTION,
    ).delete()
    # Independent idle-session cleanup also applies within the replay window.
    ReportPortalSession.objects.filter(
        Q(logged_out_at__isnull=False) | Q(last_seen_at__lte=now - PORTAL_IDLE_TIMEOUT)
    ).delete()
    from apps.personnel.services import cleanup_removed_personnel

    return {
        "expired": expired,
        "orphans": orphans,
        "failed": failed,
        "transfers": cleanup_transfer_generations(now),
        "removed_personnel": cleanup_removed_personnel(),
    }


def sweep_temporary_receipt(path, *, now):
    # Recheck after a concurrent publisher has finished its rename.
    with storage.lock_spool_directory() as directory:
        try:
            if path.stat().st_mtime >= (now - timedelta(hours=1)).timestamp():
                return False
            path.unlink()
        except FileNotFoundError:
            return False
        storage.sync_directory(directory)
        return True
