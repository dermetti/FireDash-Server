# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Private ciphertext-only spool. Never a Django public/media storage backend."""

import fcntl
import json
import os
import shutil
import stat
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

from django.conf import settings
from django.db import connection
from django.utils import timezone

from apps.report_transfer.contract import TransferError


def lock_spool():
    # Acceptance and orphan sweeping share this transaction lock. No sweeper can
    # mistake an in-flight file for an orphan, even after a long process pause.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [7361031001])


def root():
    path = Path(settings.REPORT_TRANSFER_ROOT).resolve()
    for setting in (
        "PUBLICATION_ARTIFACT_ROOT",
        "MEDIA_ROOT",
        "INGESTION_STAGING_ROOT",
        "REFERENCE_DATA_ACCEPTED_ROOT",
    ):
        other = getattr(settings, setting, None)
        if other:
            other = Path(other).resolve()
            if path == other or path.is_relative_to(other) or other.is_relative_to(path):
                raise TransferError("report_storage_unavailable", 503)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


@contextmanager
def lock_spool_directory():
    """Serialize spool mutations with a fresh Linux directory descriptor."""
    directory = root()
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # Closing this independently opened descriptor releases the lock.
        # Callers may hold database locks but must do no database work here.
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield directory
    finally:
        os.close(descriptor)


def payload_path(key):
    try:
        if key != f"{UUID(key.removesuffix('.jwe'))}.jwe":
            raise ValueError
    except (ValueError, AttributeError):
        raise TransferError("report_storage_unavailable", 503) from None
    path = root() / key
    if path.is_symlink():
        raise TransferError("report_storage_unavailable", 503)
    return path


def write_payload(raw):
    # Caller holds the transaction-scoped spool lock through write and commit.
    check_capacity(len(raw))
    key = f"{uuid4()}.jwe"
    path = payload_path(key)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        sync_directory(path.parent)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return key


def check_capacity(incoming_bytes):
    """Count physical spool files, including orphans, without reading ciphertext."""
    try:
        directory = root()
        used = 0
        for path in directory.iterdir():
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise OSError("Unexpected spool entry")
            used += info.st_size
        budget = settings.REPORT_TRANSFER_SPOOL_MAX_BYTES
        reserve = settings.REPORT_TRANSFER_MIN_FREE_BYTES
        if (
            type(budget) is not int
            or type(reserve) is not int
            or budget <= 0
            or reserve < 0
            or used + incoming_bytes > budget
            or shutil.disk_usage(directory).free - incoming_bytes < reserve
        ):
            raise TransferError("report_storage_unavailable", 503)
    except OSError:
        raise TransferError("report_storage_unavailable", 503) from None


def sync_directory(path):
    if not hasattr(os, "O_DIRECTORY"):
        raise OSError("POSIX report storage requires directory fsync support.")
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def remove_payload(key):
    payload_path(key).unlink(missing_ok=True)


def journal_download(payload_key, submission_pk, completed_at, *, download_audit):
    with lock_spool_directory():
        try:
            info = payload_path(payload_key).lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise TransferError("report_storage_unavailable", 503)
        return write_download_receipt(submission_pk, completed_at, download_audit=download_audit)


def write_download_receipt(submission_pk, completed_at, *, download_audit=None):
    """Publish completion metadata while the caller holds the spool directory lock."""
    path = root() / f"{submission_pk}-{uuid4()}.receipt"
    temporary = path.with_suffix(".receipt-tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as output:
        json.dump(
            {
                "submission_pk": submission_pk,
                "completed_at": completed_at.isoformat(),
                "audit": download_audit,
            },
            output,
        )
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)
    sync_directory(path.parent)
    return path


def read_download_receipt(path, *, include_audit=False):
    try:
        if path.is_symlink() or path.stat().st_size > 512:
            raise ValueError
        receipt = json.loads(path.read_text(encoding="ascii"))
        pk = receipt["submission_pk"]
        completed_at = datetime.fromisoformat(receipt["completed_at"])
        if (
            type(pk) is not int
            or pk <= 0
            or not path.name.startswith(f"{pk}-")
            or timezone.is_naive(completed_at)
            or completed_at > timezone.now()
        ):
            raise ValueError
        audit = receipt.get("audit")
        if audit is not None:
            if (
                not isinstance(audit, dict)
                or set(audit) != {"download_id", "transfer_id", "file_type"}
                or audit["file_type"] not in ("pdf", "jpeg")
            ):
                raise ValueError
            for field in ("download_id", "transfer_id"):
                if str(UUID(audit[field])) != audit[field]:
                    raise ValueError
        return (pk, completed_at, audit) if include_audit else (pk, completed_at)
    except (ValueError, KeyError, TypeError, AttributeError, UnicodeError):
        raise TransferError("report_storage_unavailable", 503) from None
