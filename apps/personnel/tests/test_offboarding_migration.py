# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import DatabaseError
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from tools.migration_catalog import disposable_database

pytestmark = pytest.mark.django_db(transaction=True)


def _baseline(db):
    executor = MigrationExecutor(db)
    leaves = executor.loader.graph.leaf_nodes()
    targets = [key for key in leaves if key[0] not in {"privacy", "personnel"}] + [
        ("privacy", "0010_no_operational_need"),
        ("personnel", "0005_person_official_email"),
    ]
    executor.migrate(targets)
    return executor.loader.project_state(targets).apps, leaves


def _tenant(state):
    actor = state.get_model("accounts", "User").objects.create(email="migration@example.test")
    department = state.get_model("organizations", "Department").objects.create(
        name="Migration",
        short_code="MIG",
        created_by_id=actor.pk,
    )
    return actor, department


def test_departed_upgrade_releases_operational_data_preserving_required_references():
    with disposable_database() as db:
        state, leaves = _baseline(db)
        actor, department = _tenant(state)
        get = state.get_model
        station = get("organizations", "Station").objects.create(
            name="Migration Station",
            short_code="STA",
            department_id=department.pk,
        )
        subject = get("privacy", "PrivacySubject").objects.create(
            department_id=department.pk,
            email="former@example.test",
        )
        now = timezone.now()
        get("personnel", "PersonnelRetentionPolicy").objects.create(
            department_id=department.pk,
            retention_period=timedelta(days=42),
            updated_by_id=actor.pk,
        )
        people = get("personnel", "Person")
        departed = [
            people.objects.create(
                department_id=department.pk,
                privacy_subject_id=subject.pk,
                active=False,
                lifecycle_status="DEPARTED",
                departed_at=now,
                retention_until=now + timedelta(days=42),
                first_name="Former",
                last_name="Member",
                display_name="Former Member",
                personnel_number=str(number),
                email="former@example.test",
            )
            for number in range(2)
        ]
        for person in departed:
            get("assignments", "PersonnelStationAssignment").objects.create(
                person_id=person.pk,
                station_id=station.pk,
                assignment_type="HOME",
                valid_from=now + timedelta(hours=1),
                created_by_id=actor.pk,
            )
        tablet = get("tablets", "Tablet").objects.create(
            department_id=department.pk,
            display_name="Migration Tablet",
        )
        install = get("tablets", "AppInstallation").objects.create(
            tablet_id=tablet.pk,
            installation_uuid=uuid4(),
            credential_hash="a" * 64,
            app_version="1.0.0",
            adopted_app_version="1.0.0",
            app_version_seen_at=now,
            hpke_public_key=b"synthetic-key",
            hpke_ciphersuite="synthetic",
            hpke_key_fingerprint="b" * 64,
            hpke_key_verified_at=now,
            adopted_at=now,
            authorization_valid_until=now,
        )
        transfer = get("report_transfer", "ReportTransfer").objects.create(
            installation_id=install.pk,
            recipient_id=departed[1].pk,
            transfer_request_id=uuid4(),
            request_digest="c" * 64,
            recipient_email_digest="d" * 64,
            token_digest="e" * 64,
            issued_at=now,
            token_expires_at=now + timedelta(minutes=5),
        )
        active = people.objects.create(department_id=department.pk, first_name="Active")
        executor = MigrationExecutor(db)
        executor.migrate(leaves)
        state = executor.loader.project_state(leaves).apps
        people = state.get_model("personnel", "Person")
        assert not people.objects.filter(pk=departed[0].pk).exists()
        technical = people.objects.get(pk=departed[1].pk)
        assert technical.lifecycle_status == "REMOVED" and not technical.active
        assert not any(
            (
                technical.first_name,
                technical.last_name,
                technical.display_name,
                technical.email,
                technical.personnel_number,
                technical.privacy_subject_id,
            )
        )
        assert not state.get_model("assignments", "PersonnelStationAssignment").objects.exists()
        assert (
            state.get_model("report_transfer", "ReportTransfer")
            .objects.get(pk=transfer.pk)
            .recipient_id
            == technical.pk
        )
        assert people.objects.get(pk=active.pk).first_name == "Active"
        assert (
            state.get_model("privacy", "PrivacySubject").objects.get(pk=subject.pk).closed_at
            is None
        )
        assert "personnel_personnelretentionpolicy" not in db.introspection.table_names()


def test_upgrade_refuses_to_change_legacy_declaration_evidence():
    with disposable_database() as db:
        state, leaves = _baseline(db)
        actor, department = _tenant(state)
        subject = state.get_model("privacy", "PrivacySubject").objects.create(
            department_id=department.pk,
            email="legacy@example.test",
        )
        now = timezone.now()
        portal = state.get_model("privacy", "PrivacyPortalVersion").objects.create(
            department_id=department.pk,
            published_by_id=actor.pk,
            published_at=now,
            version_number=1,
            content_snapshot={},
            content_digest="a" * 64,
        )
        declarations = state.get_model("privacy", "PrivacyDeclaration").objects
        invented_v1 = {
            "format": "firedash-privacy-declaration-v1",
            "identity": {"first_name": "Legacy"},
        }
        evidence = declarations.create(
            department_id=department.pk,
            subject_id=subject.pk,
            sequence=1,
            kind="SUBMISSION",
            portal_version_id=portal.pk,
            authentication_method="MAGIC_LINK",
            recorded_at=now,
            evidence_snapshot=invented_v1,
            evidence_digest="b" * 64,
            idempotency_key=uuid4(),
            request_digest="c" * 64,
        )
        with pytest.raises(DatabaseError, match="require an approved evidence migration"):
            MigrationExecutor(db).migrate(leaves)
        evidence.refresh_from_db()
        assert evidence.evidence_snapshot == invented_v1 and evidence.evidence_digest == "b" * 64
