# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Credential-free retention of private import staging sources."""

from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import F, Q
from django.db.models.fields import CharField
from django.db.models.functions import Cast
from django.utils import timezone

from apps.ingestion.models import ImportBatch
from apps.ingestion.storage import remove_staged

PERSONAL_DOMAINS = (ImportBatch.Domain.PERSONNEL, ImportBatch.Domain.PHONEBOOK)
PREVIEW_STATES = (
    ImportBatch.Status.UPLOADED,
    ImportBatch.Status.PREVIEW_READY,
    ImportBatch.Status.INVALID,
)
TERMINAL_STATES = (
    ImportBatch.Status.APPLIED,
    ImportBatch.Status.CANCELLED,
    ImportBatch.Status.FAILED,
    ImportBatch.Status.EXPIRED,
)


def staging_keys(batch: ImportBatch) -> list[str]:
    return [
        batch.staging_key,
        *[
            row["sanitized_staging_key"]
            for row in batch.normalized_intent.get("rows", [])
            if isinstance(row, dict) and row.get("sanitized_staging_key")
        ],
    ]


def _remove_terminal_files(batch_id, keys: list[str], *, personal: bool) -> int:
    for key in keys:
        remove_staged(key=key)
    values: dict[str, Any] = {"staging_key": str(batch_id)}
    if personal:
        values["normalized_intent"] = {}
    return (
        ImportBatch.objects.filter(pk=batch_id, status__in=TERMINAL_STATES)
        .exclude(staging_key=str(batch_id))
        .update(**values)
    )


def _scrub_personal_import(batch: ImportBatch) -> list[str]:
    keys = staging_keys(batch)
    # Keep only opaque filenames for the maintenance retry. They are generated
    # by staging and carry no uploaded filename or row content.
    batch.normalized_intent = (
        {"rows": [{"sanitized_staging_key": key} for key in keys[1:]]} if keys[1:] else {}
    )
    batch.baseline = {}
    batch.original_filename = ""
    batch.upload_sha256 = ""
    batch.validation_errors = []
    batch.validation_summary = {
        field: batch.validation_summary[field]
        for field in ("skipped_update_count",)
        if type(batch.validation_summary.get(field)) is int
    }
    batch.save(
        update_fields=(
            "baseline",
            "normalized_intent",
            "original_filename",
            "upload_sha256",
            "validation_errors",
            "validation_summary",
        )
    )

    return keys


def minimize_personal_import(batch: ImportBatch) -> None:
    """Scrub terminal content in the caller's transaction, then unlink private files."""
    keys = _scrub_personal_import(batch)

    def remove_files() -> None:
        try:
            _remove_terminal_files(batch.pk, keys, personal=True)
        except (DatabaseError, OSError):
            # Leave the staging keys in place for the maintenance command.
            return

    transaction.on_commit(remove_files)


def cleanup_expired_staging(*, now=None) -> int:
    now = now or timezone.now()
    preview_cutoff = now - timedelta(days=settings.IMPORT_PREVIEW_RETENTION_DAYS)
    applied_cutoff = now - timedelta(days=settings.IMPORT_APPLIED_SOURCE_RETENTION_DAYS)
    eligible = ImportBatch.objects.exclude(staging_key=Cast(F("id"), CharField())).filter(
        Q(status__in=PREVIEW_STATES, created_at__lte=preview_cutoff)
        | Q(domain__in=PERSONAL_DOMAINS, status__in=TERMINAL_STATES)
        | Q(status=ImportBatch.Status.CANCELLED, created_at__lte=preview_cutoff)
        | Q(status=ImportBatch.Status.EXPIRED)
        | Q(status=ImportBatch.Status.APPLIED, applied_at__lt=applied_cutoff)
    )
    removed = failed = 0
    for batch_id in list(eligible.order_by("created_at", "pk").values_list("pk", flat=True)[:100]):
        with transaction.atomic():
            batch = eligible.select_for_update(skip_locked=True).filter(pk=batch_id).first()
            if batch is None:
                continue
            personal = batch.domain in PERSONAL_DOMAINS
            if batch.status in PREVIEW_STATES or (
                not personal and batch.status == ImportBatch.Status.CANCELLED
            ):
                batch.status = ImportBatch.Status.EXPIRED
                batch.save(update_fields=("status",))
            keys = _scrub_personal_import(batch) if personal else staging_keys(batch)
        try:
            removed += _remove_terminal_files(batch.pk, keys, personal=personal)
        except OSError:
            failed += 1
    if failed:
        raise OSError(
            f"Import staging cleanup failed for {failed} batch(es) after cleaning {removed}."
        )
    return removed
