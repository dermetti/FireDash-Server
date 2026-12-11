# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Authorized payload loading and shared integrity checks."""

import hashlib

from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.report_transfer import storage
from apps.report_transfer.contract import (
    TransferError,
    decrypt_and_validate,
    inspect_envelope,
    parse_json,
)
from apps.report_transfer.models import ReportSubmission
from apps.report_transfer.retention import effective_expiry


@sensitive_variables()
def load_verified_payload(row):
    """Internal primitive: caller MUST authorize the row and guard cleanup/read."""
    if row.document_schema_version != 1:
        raise TransferError("legacy_report_document", 409)
    raw = storage.payload_path(row.payload_key).read_bytes()
    if hashlib.sha256(raw).hexdigest() != row.payload_digest:
        raise TransferError("report_integrity_failure", 409)
    envelope = parse_json(raw)
    header = inspect_envelope(envelope)
    # Historical scope is bound to authenticated ciphertext, never today's
    # station assignment. A changed database reference must fail closed too.
    for field, expected in (
        ("installation_id", row.installation_id),
        ("department_id", row.department_id),
        ("station_id", row.station_id),
        ("recipient_personnel_id", row.recipient_id),
        ("submission_id", row.submission_id),
        ("report_id", row.report_id),
    ):
        if header[field] != str(expected):
            raise TransferError("report_integrity_failure", 409)
    document, attachments, digest = decrypt_and_validate(envelope, header)
    if digest != row.document_digest or document["report_id"] != str(row.report_id):
        raise TransferError("report_integrity_failure", 409)
    return row, document, attachments


@sensitive_variables()
def load_portal_submission(request, report_id):
    from apps.report_transfer.transfers import portal_context

    with transaction.atomic():
        _, rows = portal_context(request, report_id=report_id)
        row = ReportSubmission.objects.select_for_update().filter(pk=rows[0].pk).first()
        if row is None or row.state != "READY" or effective_expiry(row) <= timezone.now():
            raise TransferError("submission_expired", 410)
        return load_verified_payload(row)
