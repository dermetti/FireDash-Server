# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Atomic tablet acceptance and terminal status."""

import hashlib

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.audit.services import record_event
from apps.outbound_mail.recipients import ReportRecipientError, resolve_report_recipient
from apps.publications.manifests import ManifestError, control_plane_context
from apps.report_transfer import storage
from apps.report_transfer.contract import (
    TransferError,
    canonical,
    decrypt_and_validate,
    inspect_envelope,
)
from apps.report_transfer.models import ReportSubmission
from apps.report_transfer.retention import CONTENT_RETENTION, effective_expiry
from apps.tablets.models import AppInstallation


def authorize(installation):
    try:
        installation, vehicle = control_plane_context(installation=installation, now=timezone.now())
    except ManifestError:
        raise TransferError("installation_not_authorized", 403) from None
    if (
        installation.tablet.status != installation.tablet.Status.ACTIVE
        or vehicle is None
        or vehicle.station.department_id != installation.tablet.department_id
    ):
        raise TransferError("installation_not_authorized", 403)
    return installation, vehicle


def recipient_for(installation, person_id):
    try:
        return resolve_report_recipient(
            department=installation.tablet.department, recipient_personnel_id=person_id
        )
    except ReportRecipientError:
        raise TransferError("recipient_not_authorized", 403) from None


def _check_scope(installation, vehicle, header):
    if (
        header["installation_id"] != str(installation.pk)
        or header["department_id"] != str(installation.tablet.department_id)
        or header["station_id"] != str(vehicle.station_id)
    ):
        raise TransferError("scope_not_authorized", 403)


def _submission_replay(installation, header, digest):
    existing = (
        ReportSubmission.objects.filter(installation=installation)
        .filter(Q(submission_id=header["submission_id"]) | Q(report_id=header["report_id"]))
        .first()
    )
    if existing is not None and (
        str(existing.submission_id) != header["submission_id"] or existing.payload_digest != digest
    ):
        raise TransferError("idempotency_conflict", 409)
    return existing


@sensitive_variables()
def submit(*, installation, envelope):
    header = inspect_envelope(envelope)
    installation, vehicle = authorize(installation)
    _check_scope(installation, vehicle, header)
    raw = canonical(envelope)
    digest = hashlib.sha256(raw).hexdigest()
    if len(raw) > settings.REPORT_TRANSFER_MAX_REQUEST_BYTES:
        raise TransferError("package_too_large", 413)
    existing = _submission_replay(installation, header, digest)
    if existing is not None:
        return result(existing), False
    # Keep cryptography and document validation outside the acceptance locks.
    # write_payload checks capacity again under the spool lock.
    storage.check_capacity(len(raw))
    _, _, document_digest = decrypt_and_validate(envelope, header)
    # The spool lock spans write and commit. If commit fails ambiguously, the
    # sweeper can distinguish an orphan from a committed reference.
    with transaction.atomic():
        from apps.file_library.locking import lock_department_sources

        lock_department_sources(installation.tablet.department_id, shared=True)
        AppInstallation.objects.select_for_update().get(pk=installation.pk)
        installation, vehicle = authorize(installation)
        _check_scope(installation, vehicle, header)
        existing = _submission_replay(installation, header, digest)
        if existing is not None:
            return result(existing), False
        recipient_for(installation, header["recipient_personnel_id"])
        storage.lock_spool()
        payload_key = storage.write_payload(raw)
        try:
            accepted_at = timezone.now()
            row = ReportSubmission.objects.create(
                installation=installation,
                submission_id=header["submission_id"],
                report_id=header["report_id"],
                recipient_id=header["recipient_personnel_id"],
                department_id=installation.tablet.department_id,
                station_id=vehicle.station_id,
                payload_digest=digest,
                document_digest=document_digest,
                document_schema_version=1,
                payload_key=payload_key,
                key_version=header["kid"],
                created_at=accepted_at,
                expires_at=accepted_at + CONTENT_RETENTION,
            )
            record_event(
                action="report_transfer.submission_accepted",
                actor_installation_uuid=installation.installation_uuid,
                department=row.department,
                station=row.station,
                target_type="report_submission",
                target_uuid=row.submission_id,
                metadata={
                    "report_id": str(row.report_id),
                    "installation_id": str(row.installation_id),
                    "accepted_at": row.created_at.isoformat(),
                },
            )
        except BaseException:
            # This transaction never reached commit. No accepted row can
            # reference the file. The sweeper retries a failed compensation.
            storage.remove_payload(payload_key)
            raise
    return result(row), True


def result(row):
    state = "EXPIRED" if effective_expiry(row) <= timezone.now() else row.state
    return {
        "submission_id": str(row.submission_id),
        "report_id": str(row.report_id),
        "state": state,
        "expires_at": effective_expiry(row).isoformat(),
    }


def status(*, installation, submission_id):
    installation, _ = authorize(installation)
    row = (
        ReportSubmission.objects.filter(
            installation=installation,
            submission_id=submission_id,
        )
        .filter(
            Q(department_id=installation.tablet.department_id)
            | Q(state="EXPIRED", department__isnull=True)
        )
        .first()
    )
    if row is None:
        raise TransferError("submission_not_found", 404)
    return result(row)
