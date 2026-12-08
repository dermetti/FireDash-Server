# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import pytest
from django.urls import reverse
from pytest_django.asserts import assertContains, assertNotContains

from apps.accounts.models import User
from apps.authorization.models import DepartmentMembership
from apps.ingestion.models import ImportBatch
from apps.organizations.models import Department, Station


@pytest.fixture
def import_page_context(db):
    actor = User.objects.create_user("imports@example.test", "Import Admin", "safe-password")
    department = Department.objects.create(name="Import", short_code="IMP", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    active = Station.objects.create(department=department, name="Active", short_code="ACT")
    Station.objects.create(department=department, name="Inactive", short_code="INA", active=False)
    other = Department.objects.create(name="Other", short_code="OTH", created_by=actor)
    other_station = Station.objects.create(department=other, name="Other", short_code="OTH")
    return actor, department, active, other, other_station


@pytest.mark.django_db
@pytest.mark.parametrize(
    "query",
    [
        {"domain": "hydrants", "import_format": "geojson", "import_mode": "merge"},
        {"domain": "personnel", "import_format": "csv", "import_mode": "upsert"},
        {"domain": "fire_plans", "import_format": "zip", "import_mode": "upsert"},
        {"domain": "klgv_plans", "import_format": "zip", "import_mode": "upsert"},
    ],
)
def test_department_admin_can_open_each_supported_import_entry_page(
    client, import_page_context, query
):
    actor, department, active, _, other_station = import_page_context
    client.force_login(actor)
    response = client.get(reverse("ingestion-imports", args=(department.id,)), query)
    assert response.status_code == 200
    station_field = response.context["form"].fields["station"]
    assert other_station.id not in station_field.queryset.values_list("id", flat=True)


@pytest.mark.django_db
def test_import_page_denies_another_department_administrator(client, import_page_context):
    _, department, _, other, _ = import_page_context
    outsider = User.objects.create_user("outsider@example.test", "Outsider", "safe-password")
    DepartmentMembership.objects.create(user=outsider, department=other, created_by=outsider)
    client.force_login(outsider)
    assert client.get(reverse("ingestion-imports", args=(department.id,))).status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize("domain", ["hydrants", "phonebook"])
@pytest.mark.parametrize(
    "status",
    [
        ImportBatch.Status.PREVIEW_READY,
        ImportBatch.Status.INVALID,
        ImportBatch.Status.APPLIED,
        ImportBatch.Status.CANCELLED,
        ImportBatch.Status.FAILED,
        ImportBatch.Status.EXPIRED,
    ],
)
def test_review_status_and_navigation(client, import_page_context, domain, status):
    actor, department, *_ = import_page_context
    batch = ImportBatch.objects.create(
        department=department,
        actor=actor,
        domain=domain,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.MERGE if domain == "hydrants" else ImportBatch.Mode.UPSERT,
        original_filename="review.csv",
        staging_key="test/review",
        status=status,
        validation_errors=(
            [{"code": "invalid_import", "message": "Check the CSV headers."}]
            if status == ImportBatch.Status.INVALID
            else []
        ),
    )
    client.force_login(actor)
    response = client.get(reverse("ingestion-preview", args=(department.id, batch.id)))
    assertContains(response, f"review.csv &middot; {status.label}")
    assertNotContains(response, "staged changes only")
    if status == ImportBatch.Status.PREVIEW_READY:
        assertContains(response, "Cancel review")
        assertContains(response, reverse("ingestion-cancel", args=(department.id, batch.id)))
    else:
        assertNotContains(response, "Cancel review")
        assertContains(
            response,
            f'<a href="{reverse(f"ingestion-import-{domain}", args=(department.id,))}">'
            f"Back to {ImportBatch.Domain(domain).label} imports</a>",
            html=True,
        )
    if status == ImportBatch.Status.INVALID:
        assertContains(response, "<li>Check the CSV headers.</li>", html=True)
        assertNotContains(response, "invalid_import")


@pytest.mark.django_db
def test_hydrant_import_page_offers_only_csv_and_geojson_and_scopes_recent_batches(
    client, import_page_context
):
    actor, department, _, other, _ = import_page_context
    ImportBatch.objects.create(
        department=department,
        actor=actor,
        domain=ImportBatch.Domain.HYDRANTS,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.MERGE,
        original_filename="hydrants.csv",
        upload_sha256="a" * 64,
        staging_key="test/hydrants",
    )
    ImportBatch.objects.create(
        department=department,
        actor=actor,
        domain=ImportBatch.Domain.PERSONNEL,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.UPSERT,
        original_filename="personnel.csv",
        upload_sha256="b" * 64,
        staging_key="test/personnel",
    )
    ImportBatch.objects.create(
        department=other,
        actor=actor,
        domain=ImportBatch.Domain.HYDRANTS,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.MERGE,
        original_filename="other.csv",
        upload_sha256="c" * 64,
        staging_key="test/other",
    )
    client.force_login(actor)
    response = client.get(reverse("ingestion-import-hydrants", args=(department.id,)))
    assert [b.original_filename for b in response.context["batches"]] == ["hydrants.csv"]
    assert {value for value, label in response.context["form"].fields["import_format"].choices} == {
        "csv",
        "geojson",
    }
