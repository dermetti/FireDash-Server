# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from lxml.html import fromstring  # type: ignore[import-untyped]

from apps.accounts.models import User
from apps.authorization.models import DepartmentMembership
from apps.organizations.models import Department


@pytest.mark.django_db
def test_fire_plan_add_form_exposes_only_the_canonical_identity_fields(client):
    actor = User.objects.create_user("fire-plan-view@example.test", "Fire Plan", "safe-password")
    department = Department.objects.create(name="Fire Plans", short_code="FPL", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    client.force_login(actor)

    url = reverse("reference-data-fire-plans", args=(department.id,))
    response = client.get(url)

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

    invalid = client.post(
        url,
        {
            "document": SimpleUploadedFile("plan.pdf", b"%PDF-1.4"),
            "external_identifier": "FP-123",
            "address": "Example Street 1",
            "latitude": "0.0",
        },
    )
    assert invalid.context["form"].non_field_errors()
    for page in (response, invalid):
        [link] = fromstring(page.content).xpath(
            '//*[@id="add-fire-plan"]//form//a[contains(@href, "epsg.io")]'
        )
        assert link.get("href") == (
            "https://epsg.io/map#srs=4326&x=10.000992&y=53.551323&z=11&layer=streets"
        )
        assert link.get("target") == "_blank"
        assert {"noopener", "noreferrer"} <= set(link.get("rel").split())
