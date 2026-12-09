# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Phase 2C Personnel create modal and lifecycle explanation regressions."""

import pytest
from django.urls import reverse

from apps.accounts.models import User
from apps.authorization.models import DepartmentMembership
from apps.organizations.models import Department, Station
from apps.personnel.models import Person


@pytest.fixture
def personnel_ui_context(db):
    actor = User.objects.create_user(
        "personnel-ui@example.test", "Personnel Admin", "safe-password"
    )
    department = Department.objects.create(name="Personnel", short_code="PER", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    station = Station.objects.create(department=department, name="Station", short_code="F25")
    other = Department.objects.create(name="Other", short_code="OTH", created_by=actor)
    foreign_station = Station.objects.create(department=other, name="Foreign", short_code="F99")
    return actor, department, station, foreign_station


@pytest.mark.parametrize(
    "eligible,email",
    [(True, "commander@example.test"), (False, "commander@example.test"), (False, "")],
)
def test_create_person_modal_has_bootstrap_fields_and_bound_validation(
    client, personnel_ui_context, eligible, email
):
    actor, department, station, foreign_station = personnel_ui_context
    client.force_login(actor)
    url = reverse("personnel-create", args=(department.id,))
    response = client.get(url, HTTP_HX_REQUEST="true")
    assert response.status_code == 200
    assert b'type="email"' in response.content
    assert b'placeholder="name@example.com"' in response.content
    assert b"Optional. Used for report delivery when commander eligible." in response.content

    response = client.post(
        url,
        {
            "personnel_number": "P-1",
            "first_name": "Ada",
            "last_name": "Lovelace",
            "home_station": str(foreign_station.id),
            "incident_commander_email": "not-an-email",
        },
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    assert {"home_station", "incident_commander_email"} <= response.context["form"].errors.keys()
    assert response.context["form"]["personnel_number"].value() == "P-1"
    assert not Person.objects.filter(department=department).exists()

    response = client.post(
        url,
        {
            "personnel_number": "P-1",
            "first_name": "Ada",
            "last_name": "Lovelace",
            "home_station": str(station.id),
            "incident_commander_eligible": "on" if eligible else "",
            "incident_commander_email": email,
        },
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 204
    person = Person.objects.get(department=department, personnel_number="P-1")
    assert person.incident_commander_eligible is eligible
    assert person.incident_commander_email == (email or None)
