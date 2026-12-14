# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from datetime import timedelta
from uuid import uuid4

import pytest
from django.db.migrations.executor import MigrationExecutor
from django.test import override_settings
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.report_transfer import deletion, storage
from apps.report_transfer.models import ReportSubmission, ReportTransfer
from apps.report_transfer.retention import effective_expiry
from tools.migration_catalog import disposable_database


@pytest.mark.django_db(transaction=True)
def test_cutover_clamps_legacy_deadlines_and_reconciles_spool_and_history(tmp_path):
    migration = ("report_transfer", "0004_report_deletion_lifecycle")
    baseline = ("report_transfer", "0001_squashed_0003_beta")
    with disposable_database() as db, override_settings(REPORT_TRANSFER_ROOT=tmp_path / "spool"):
        executor = MigrationExecutor(db)
        targets = executor.loader.graph.leaf_nodes()
        previous = [key for key in targets if key[0] not in {"report_transfer", "personnel"}] + [
            baseline,
            ("personnel", "0005_person_official_email"),
        ]
        executor.migrate(previous)
        old = executor.loader.project_state(previous).apps
        now = timezone.now()
        user = old.get_model("accounts", "User").objects.create(email="admin@example.test")
        department = old.get_model("organizations", "Department").objects.create(
            name="Migration Department",
            short_code="MIG",
            created_by_id=user.pk,
        )
        station = old.get_model("organizations", "Station").objects.create(
            name="Test Station",
            short_code="S",
            department_id=department.pk,
        )
        person = old.get_model("personnel", "Person").objects.create(
            display_name="Test Commander",
            department_id=department.pk,
        )
        tablet = old.get_model("tablets", "Tablet").objects.create(
            display_name="Test Tablet",
            department_id=department.pk,
        )
        installation = old.get_model("tablets", "AppInstallation").objects.create(
            tablet_id=tablet.pk,
            installation_uuid=uuid4(),
            adopted_by_id=user.pk,
            app_version="1.0.0",
            adopted_app_version="1.0.0",
            app_version_seen_at=now,
            hpke_public_key=b"fixture",
            hpke_key_verified_at=now,
            adopted_at=now,
            authorization_valid_until=now + timedelta(days=1),
        )
        submissions = old.get_model("report_transfer", "ReportSubmission")

        def legacy_record(age, *, deadline, expired=False):
            row = submissions.objects.create(
                installation_id=installation.pk,
                recipient_id=person.pk,
                department_id=department.pk,
                station_id=station.pk,
                report_id=uuid4(),
                submission_id=uuid4(),
                payload_digest="a" * 64,
                document_digest="b" * 64,
                document_schema_version=1,
                key_version="old",
                state="EXPIRED" if expired else "READY",
                expires_at=deadline,
                payload_key="" if expired else storage.write_payload(b"fixture ciphertext"),
            )
            submissions.objects.filter(pk=row.pk).update(created_at=now - age)
            return row

        overdue = legacy_record(timedelta(hours=60), deadline=now + timedelta(days=4))
        earlier = legacy_record(timedelta(hours=2), deadline=now + timedelta(hours=5))
        recent = legacy_record(timedelta(hours=12), deadline=now + timedelta(days=6))
        historical = legacy_record(timedelta(hours=80), deadline=now, expired=True)
        beyond_horizon = legacy_record(timedelta(hours=100), deadline=now, expired=True)
        grant = old.get_model("report_transfer", "ReportTransfer").objects.create(
            installation_id=installation.pk,
            recipient_id=person.pk,
            transfer_request_id=uuid4(),
            issued_at=now,
            token_expires_at=now + timedelta(hours=1),
        )
        grant.submissions.add(overdue, earlier, recent, historical, beyond_horizon)
        historical_events = [
            old.get_model("audit", "AuditEvent")
            .objects.create(
                action=action,
                department_id=department.pk,
                station_id=station.pk,
                target_uuid=historical.submission_id,
                target_type="report_submission",
                request_id=uuid4(),
                metadata={"result": "expired", "installation_id": str(installation.pk)},
            )
            .pk
            for action in (deletion.PURGED_ACTION, "report_transfer.pdf_generated")
        ]
        download_id = str(uuid4())
        receipt = storage.write_download_receipt(
            overdue.pk,
            now - timedelta(hours=58),
            download_audit={
                "download_id": download_id,
                "transfer_id": str(grant.pk),
                "file_type": "jpeg",
            },
        )
        earlier_receipt = storage.write_download_receipt(earlier.pk, now - timedelta(hours=1))

        executor = MigrationExecutor(db)
        assert (migration[0], migration[1]) in {
            (step.app_label, step.name)
            for step, backwards in executor.migration_plan(targets)
            if not backwards
        }
        executor.migrate(targets)
        assert effective_expiry(ReportSubmission.objects.get(pk=overdue.pk)) == now - timedelta(
            hours=12
        )
        assert effective_expiry(ReportSubmission.objects.get(pk=earlier.pk)) == earlier.expires_at
        assert effective_expiry(ReportSubmission.objects.get(pk=recent.pk)) == now + timedelta(
            hours=36
        )
        assert receipt.exists() and earlier_receipt.exists()

        assert deletion.cleanup(now=now) == {
            "expired": 3,
            "orphans": 0,
            "failed": 0,
            "transfers": 0,
            "removed_personnel": 0,
        }
        assert not storage.payload_path(overdue.payload_key).exists()
        assert storage.payload_path(earlier.payload_key).exists()
        assert not receipt.exists() and not earlier_receipt.exists()
        assert AuditEvent.objects.filter(metadata__download_id=download_id).count() == 1
        assert AuditEvent.objects.filter(pk__in=historical_events).count() == 2
        assert (
            AuditEvent.objects.filter(
                action=deletion.PURGED_ACTION, target_uuid=historical.submission_id
            ).count()
            == 1
        )
        assert set(
            ReportTransfer.objects.get(pk=grant.pk).submissions.values_list("pk", flat=True)
        ) == {
            earlier.pk,
            recent.pk,
        }
        compact = ReportSubmission.objects.get(pk=historical.pk)
        assert compact.state == "EXPIRED" and compact.recipient_id is None
        assert not compact.document_digest and not compact.key_version
        assert not ReportSubmission.objects.filter(pk=beyond_horizon.pk).exists()
