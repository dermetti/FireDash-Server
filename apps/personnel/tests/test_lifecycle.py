# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.assignments.models import PersonnelStationAssignment
from apps.authorization.models import DepartmentMembership
from apps.organizations.models import Department, Station
from apps.personnel.models import Person
from apps.personnel.services import (
    PersonnelError,
    anonymize_person,
    create_person,
    offboard_person,
    set_retention_policy,
)


@pytest.fixture
def department_admin(db):
    from apps.accounts.models import User

    user = User.objects.create_user("admin@example.test", "Department Admin", "safe-password")
    department = Department.objects.create(
        name="Test Department", short_code="TEST", created_by=user
    )
    DepartmentMembership.objects.create(user=user, department=department, created_by=user)
    station = Station.objects.create(department=department, name="Station One", short_code="ONE")
    return user, department, station


@pytest.mark.django_db
def test_offboarding_requires_policy_and_closes_current_home(department_admin):
    actor, department, station = department_admin
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="42",
        first_name="Alex",
        last_name="Member",
    )

    with pytest.raises(PersonnelError, match="retention policy"):
        offboard_person(actor=actor, person=person)

    set_retention_policy(actor=actor, department=department, retention_period=timedelta(days=30))
    departed = offboard_person(actor=actor, person=person)

    assignment = PersonnelStationAssignment.objects.get(person=person)
    assert departed.lifecycle_status == Person.LifecycleStatus.DEPARTED
    assert departed.active is False
    assert departed.retention_until is not None
    assert assignment.ended_at is not None
    assert assignment.valid_until is not None


@pytest.mark.django_db
def test_anonymization_removes_identifying_fields_after_retention(department_admin):
    actor, department, station = department_admin
    set_retention_policy(actor=actor, department=department, retention_period=timedelta(days=1))
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="43",
        first_name="Taylor",
        last_name="Member",
    )
    offboard_person(actor=actor, person=person)
    person.retention_until = timezone.now() - timedelta(seconds=1)
    person.save(update_fields=("retention_until",))

    anonymized = anonymize_person(actor=actor, person=person)

    assert anonymized.lifecycle_status == Person.LifecycleStatus.ANONYMIZED
    assert anonymized.display_name == "Former member"
    assert anonymized.first_name is None
    assert anonymized.last_name is None
    assert anonymized.personnel_number is None


@pytest.mark.django_db
def test_personnel_create_modal_and_detail_update_preview(
    client, department_admin, settings, tmp_path
):
    settings.INGESTION_STAGING_ROOT = tmp_path / "private-import-staging"
    actor, department, station = department_admin
    client.force_login(actor)

    response = client.post(
        reverse("personnel-create", args=(department.id,)),
        {
            "personnel_number": " 42 ",
            "first_name": " Alex ",
            "last_name": " Member ",
            "home_station": station.id,
            "incident_commander_eligible": "on",
            "incident_commander_email": "commander@example.test",
        },
    )

    assert response.status_code == 302
    person = Person.objects.get(department=department, personnel_number="42")
    assert (person.first_name, person.last_name, person.display_name, person.active) == (
        "Alex",
        "Member",
        "Alex Member",
        True,
    )
    assert person.incident_commander_eligible is True
    assert person.incident_commander_email == "commander@example.test"

    response = client.post(
        reverse("personnel-edit", args=(department.id, person.id)),
        {"personnel_number": "42", "first_name": "Taylor", "last_name": "Updated"},
    )

    assert response.status_code == 302
    person.refresh_from_db()
    assert (person.personnel_number, person.display_name, person.active) == (
        "42",
        "Taylor Updated",
        True,
    )
