# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from uuid import uuid4

import pytest
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from apps.organizations.models import Department
from apps.outbound_mail.recipients import ReportRecipientError, resolve_report_recipient
from apps.personnel.models import Person
from tools.migration_catalog import disposable_database


@pytest.mark.django_db(transaction=True)
def test_drop_verification_preserves_contact_identity_assignments_and_audit():
    migration = ("personnel", "0003_remove_person_email_verification")
    baseline = ("personnel", "0001_squashed_0002_beta")
    with disposable_database() as db:
        executor = MigrationExecutor(db)
        # Pin the cutover independently of later migrations that depend on it.
        targets = [
            key
            for key in executor.loader.graph.leaf_nodes()
            if key[0] not in {"personnel", "privacy", "reference_data"}
        ] + [
            migration,
            ("privacy", "0003_consent_engine"),
            ("reference_data", "0001_squashed_0015_beta"),
        ]
        previous = [key for key in targets if key != migration] + [baseline]
        executor.migrate(previous)
        old = executor.loader.project_state(previous).apps
        actor = old.get_model("accounts", "User").objects.create(
            email="admin@example.test", display_name="Admin"
        )
        department = old.get_model("organizations", "Department").objects.create(
            name="Migration Department", short_code="MIG", created_by_id=actor.pk
        )
        station = old.get_model("organizations", "Station").objects.create(
            department_id=department.pk, name="Station", short_code="ONE"
        )
        people = old.get_model("personnel", "Person")
        assignments = old.get_model("assignments", "PersonnelStationAssignment")
        audit = old.get_model("audit", "AuditEvent")
        now = timezone.now()
        verified = people.objects.create(
            department_id=department.pk,
            personnel_number="1",
            first_name="Ada",
            last_name="One",
            display_name="Ada One",
            incident_commander_eligible=True,
            incident_commander_email="verified@example.test",
            email_verified_at=now,
            email_verified_by_id=actor.pk,
        )
        former_unverified = people.objects.create(
            department_id=department.pk,
            personnel_number="2",
            first_name="Grace",
            last_name="Two",
            display_name="Grace Two",
            incident_commander_eligible=True,
            incident_commander_email="unverified@example.test",
        )
        departed = people.objects.create(
            department_id=department.pk,
            personnel_number="3",
            first_name="Alex",
            last_name="Three",
            display_name="Alex Three",
            active=False,
            lifecycle_status="DEPARTED",
            departed_at=now,
            incident_commander_email="departed@example.test",
        )
        for person in (verified, former_unverified):
            assignments.objects.create(
                person_id=person.pk,
                station_id=station.pk,
                assignment_type="HOME",
                valid_from=now,
                created_by_id=actor.pk,
            )
        audit.objects.create(
            actor_user_id=actor.pk,
            department_id=department.pk,
            target_type="person",
            target_uuid=verified.pk,
            action="personnel.commander_email_verified",
            request_id=uuid4(),
        )
        fields = [
            field.attname
            for field in people._meta.concrete_fields
            if field.name not in {"email_verified_at", "email_verified_by"}
        ]
        before = list(people.objects.order_by("pk").values(*fields))
        before_assignments = list(assignments.objects.order_by("pk").values())
        before_audit = list(audit.objects.order_by("pk").values())

        executor = MigrationExecutor(db)
        assert [
            (step.app_label, step.name, backwards)
            for step, backwards in executor.migration_plan(targets)
        ] == [(*migration, False)]
        executor.migrate(targets)
        with db.cursor() as cursor:
            columns = {
                column.name
                for column in db.introspection.get_table_description(cursor, "personnel_person")
            }
        assert {"email_verified_at", "email_verified_by_id"}.isdisjoint(columns)
        upgraded_people = executor.loader.project_state(targets).apps.get_model(
            "personnel", "Person"
        )
        assert list(upgraded_people.objects.order_by("pk").values(*fields)) == before
        assert list(assignments.objects.order_by("pk").values()) == before_assignments
        assert list(audit.objects.order_by("pk").values()) == before_audit
        executor = MigrationExecutor(db)
        executor.migrate(executor.loader.graph.leaf_nodes())
        removed_columns = {"anonymized_at", "anonymized_by_id", "departed_at", "retention_until"}
        assert list(
            Person.objects.order_by("pk").values(
                *[
                    "email" if name == "incident_commander_email" else name
                    for name in fields
                    if name not in removed_columns
                ]
            )
        ) == [
            {
                ("email" if key == "incident_commander_email" else key): value
                for key, value in row.items()
                if key not in removed_columns
            }
            for row in before
            if row["id"] != departed.id
        ]
        current_department = Department.objects.get(pk=department.pk)
        for person in (verified, former_unverified):
            admitted = resolve_report_recipient(
                department=current_department, recipient_personnel_id=person.pk
            )
            assert admitted.email == person.incident_commander_email
        with pytest.raises(ReportRecipientError, match="recipient_not_authorized"):
            resolve_report_recipient(
                department=current_department, recipient_personnel_id=departed.pk
            )
