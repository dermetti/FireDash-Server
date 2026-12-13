# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from time import time

import pytest
from django.urls import reverse

from apps.assignments.models import PersonnelStationAssignment
from apps.authorization.models import DepartmentMembership
from apps.organizations.models import Department, Station
from apps.personnel.models import Person
from apps.personnel.services import create_person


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


def confirmed_offboard(client, actor, url):
    client.force_login(actor)
    session = client.session
    session["recent_reauthentication_at"] = time()
    session.save()
    page = client.get(url)
    assert page.status_code == 200
    return client.post(url, {"confirmed": "on", "confirmation": page.context["token"]})


@pytest.mark.django_db
def test_offboarding_removes_unlinked_person_and_assignments(client, department_admin):
    actor, department, station = department_admin
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="42",
        first_name="Alex",
        last_name="Member",
    )
    url = reverse("personnel-offboard", args=(department.id, person.id))
    assert confirmed_offboard(client, actor, url).status_code == 302
    assert not Person.objects.filter(pk=person.pk).exists()
    assert not PersonnelStationAssignment.objects.filter(person_id=person.id).exists()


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
            "email": "commander@example.test",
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
    assert person.email == "commander@example.test"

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
