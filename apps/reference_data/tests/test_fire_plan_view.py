# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import pytest
from django.urls import reverse

from apps.accounts.models import User
from apps.authorization.models import DepartmentMembership
from apps.organizations.models import Department


@pytest.mark.django_db
def test_fire_plan_add_form_exposes_only_the_canonical_identity_fields(client):
    actor = User.objects.create_user("fire-plan-view@example.test", "Fire Plan", "safe-password")
    department = Department.objects.create(name="Fire Plans", short_code="FPL", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    client.force_login(actor)

    response = client.get(reverse("reference-data-fire-plans", args=(department.id,)))

    assert response.status_code == 200
    form = response.context["form"]
    assert set(form.fields) == {
        "document",
        "external_identifier",
        "object_name",
        "address",
        "postal_code",
        "city",
        "longitude",
        "latitude",
        "fsd_location",
        "bmz_location",
        "rwa_info",
    }
