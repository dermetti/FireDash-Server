# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.accounts.models import User
from apps.authorization.models import DepartmentMembership
from apps.ingestion.maintenance import cleanup_expired_staging
from apps.ingestion.models import ImportBatch
from apps.ingestion.storage import stage_upload
from apps.organizations.models import Department


@pytest.mark.django_db(transaction=True)
def test_credential_free_cleanup_expires_preview_staging_without_canonical_mutation(
    settings, tmp_path
):
    settings.INGESTION_STAGING_ROOT = tmp_path / "private-import-staging"
    actor = User.objects.create_user("cleanup-admin@example.test", "Cleanup Admin", "safe-password")
    department = Department.objects.create(name="Cleanup", short_code="CLN", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    batch = ImportBatch.objects.create(
        domain=ImportBatch.Domain.HYDRANTS,
        department=department,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.MERGE,
        original_filename="old.csv",
        upload_sha256="0" * 64,
        staging_key="pending-cleanup.source",
        actor=actor,
        status=ImportBatch.Status.PREVIEW_READY,
    )
    key, digest = stage_upload(batch_id=batch.id, payload=b"old preview")
    batch.staging_key = key
    batch.upload_sha256 = digest
    batch.created_at = timezone.now() - timedelta(days=settings.IMPORT_PREVIEW_RETENTION_DAYS + 1)
    batch.save(update_fields=("staging_key", "upload_sha256", "created_at"))

    assert cleanup_expired_staging() == 1
    batch.refresh_from_db()
    assert batch.status == ImportBatch.Status.EXPIRED
    assert not (settings.INGESTION_STAGING_ROOT / key).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (ImportBatch.Status.APPLIED, ImportBatch.Status.APPLIED),
        (ImportBatch.Status.CANCELLED, ImportBatch.Status.CANCELLED),
        (ImportBatch.Status.FAILED, ImportBatch.Status.FAILED),
        (ImportBatch.Status.PREVIEW_READY, ImportBatch.Status.EXPIRED),
    ],
)
def test_personal_import_cleanup_removes_files_and_database_payload(
    settings, tmp_path, status, expected
):
    settings.INGESTION_STAGING_ROOT = tmp_path / "private-import-staging"
    actor = User.objects.create_user("cleanup-personal@example.test", "Cleanup Admin")
    department = Department.objects.create(name="Cleanup", short_code="CLN", created_by=actor)
    batch = ImportBatch(
        domain=ImportBatch.Domain.PHONEBOOK,
        department=department,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.MERGE,
        original_filename="personal-contact.csv",
        actor=actor,
        status=status,
        baseline={"personal": ["contact"]},
        validation_errors=[{"row": "contact"}],
        validation_summary={"personal": ["contact"], "skipped_update_count": 1},
        add_count=3,
    )
    key, digest = stage_upload(batch_id=batch.id, payload=b"private preview")
    sanitized = settings.INGESTION_STAGING_ROOT / f"{batch.id}.sanitized.pdf"
    sanitized.write_bytes(b"private sanitized data")
    batch.staging_key = key
    batch.upload_sha256 = digest
    batch.normalized_intent = {
        "rows": [{"sanitized_staging_key": sanitized.name, "name": "contact"}]
    }
    batch.save()
    if status == ImportBatch.Status.PREVIEW_READY:
        assert cleanup_expired_staging() == 0
        batch.refresh_from_db()
        assert batch.baseline and batch.validation_errors and sanitized.exists()
        ImportBatch.objects.filter(pk=batch.pk).update(
            created_at=timezone.now() - timedelta(days=settings.IMPORT_PREVIEW_RETENTION_DAYS)
        )
    assert cleanup_expired_staging() == 1
    assert cleanup_expired_staging() == 0
    batch.refresh_from_db()
    assert batch.status == expected
    assert batch.add_count == 3 and batch.validation_summary == {"skipped_update_count": 1}
    assert not batch.baseline and not batch.normalized_intent and not batch.validation_errors
    assert not batch.original_filename and not batch.upload_sha256
    assert not sanitized.exists()
    assert not (settings.INGESTION_STAGING_ROOT / key).exists()


@pytest.mark.django_db(transaction=True)
def test_expired_import_file_failure_can_retry_after_payload_is_scrubbed(
    settings, tmp_path, monkeypatch
):
    from apps.ingestion import maintenance

    settings.INGESTION_STAGING_ROOT = tmp_path / "private-import-staging"
    actor = User.objects.create_user("cleanup-retry@example.test", "Cleanup Admin")
    department = Department.objects.create(name="Cleanup", short_code="CLN", created_by=actor)
    batch = ImportBatch(
        domain=ImportBatch.Domain.PERSONNEL,
        department=department,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.MERGE,
        original_filename="personal-contact.csv",
        actor=actor,
        status=ImportBatch.Status.APPLIED,
        normalized_intent={"rows": [{"name": "contact"}]},
    )
    batch.staging_key, batch.upload_sha256 = stage_upload(batch_id=batch.id, payload=b"private")
    batch.save()
    source = settings.INGESTION_STAGING_ROOT / batch.staging_key

    def fail_removal(**kwargs):
        raise OSError("private diagnostic")

    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "remove_staged", fail_removal)
        with pytest.raises(OSError, match=r"^Import staging cleanup failed for 1 batch"):
            cleanup_expired_staging()
    batch.refresh_from_db()
    assert not batch.original_filename and not batch.upload_sha256 and not batch.normalized_intent
    assert source.exists()
    assert cleanup_expired_staging() == 1
    assert not source.exists()
