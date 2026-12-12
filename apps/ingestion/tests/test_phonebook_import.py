# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from pathlib import Path

import pytest
from django.contrib.staticfiles import finders
from django.urls import reverse
from pytest_django.asserts import assertContains, assertNotContains

from apps.accounts.models import User
from apps.authorization.models import DepartmentMembership
from apps.ingestion.models import ImportBatch
from apps.ingestion.services import (
    ImportError,
    apply_preview,
    create_preview,
    phonebook_review_context,
    set_phonebook_reconciliation,
)
from apps.ingestion.views import _review_region_context
from apps.organizations.models import Department, Station
from apps.reference_data.models import PhonebookEntry
from apps.reference_data.services import create_phonebook_entry, update_phonebook_entry


@pytest.fixture
def scope(db, settings):
    settings.INGESTION_STAGING_ROOT = Path.cwd() / ".private" / "phonebook-import-staging"
    actor = User.objects.create_user("import-phonebook@example.test", "Import", "password")
    department = Department.objects.create(name="One", short_code="ONE", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    station = Station.objects.create(
        department=department, name="FF Bramfeld 2921", short_code="F2921"
    )
    other = Department.objects.create(name="Other", short_code="OTH", created_by=actor)
    return actor, department, station, other


def payload(rows, headers=None):
    headers = headers or [
        "first_name",
        "last_name",
        "organization_unit",
        "function",
        "phone_number",
        "scope",
    ]
    return (
        ",".join(headers)
        + "\n"
        + "\n".join(",".join(row.get(header, "") for header in headers) for row in rows)
    ).encode()


def preview(actor, department, rows, headers=None):
    return create_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.PHONEBOOK,
        import_format="csv",
        import_mode="upsert",
        filename="phonebook.csv",
        payload=payload(rows, headers),
    )


@pytest.mark.django_db
@pytest.mark.parametrize("reference", [" f2921 ", "  ff   bramfeld 2921 "])
def test_phonebook_uses_active_station_without_confirming_retired_duplicate(scope, reference):
    from apps.organizations.services import retire_station

    actor, department, active, _ = scope
    retired = Station.objects.create(
        department=department, name=active.name, short_code=active.short_code
    )
    retire_station(actor=actor, station=retired)
    batch = preview(
        actor,
        department,
        [{"organization_unit": "Control", "phone_number": "040 428512300", "scope": reference}],
    )
    assert batch.status == ImportBatch.Status.PREVIEW_READY
    assert phonebook_review_context(batch)["current"] is None
    assert batch.validation_summary["review_items"] == []
    apply_preview(actor=actor, batch_id=batch.id)
    assert PhonebookEntry.objects.get(department=department).station == active


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("active_matches", "error"),
    [(0, "permanently retired Station"), (2, "ambiguous Phonebook scope")],
)
def test_phonebook_rejects_retired_only_or_ambiguous_active_scope(scope, active_matches, error):
    from apps.organizations.services import retire_station

    actor, department, original, other = scope
    retire_station(actor=actor, station=original)
    Station.objects.create(department=other, name=original.name, short_code=original.short_code)
    for index in range(active_matches):
        Station.objects.create(
            department=department, name=f"Active {index}", short_code=original.short_code
        )
    batch = preview(
        actor,
        department,
        [{"organization_unit": "Control", "phone_number": "040 428512300", "scope": "F2921"}],
    )
    assert batch.status == ImportBatch.Status.INVALID
    assert error in batch.validation_errors[0]["message"]


@pytest.mark.django_db
def test_phonebook_rejects_stale_station_instead_of_switching_to_another_match(scope):
    from django.utils import timezone

    actor, department, active, _ = scope
    batch = preview(
        actor,
        department,
        [{"organization_unit": "Control", "phone_number": "040 428512300", "scope": "F2921"}],
    )
    assert batch.status == ImportBatch.Status.PREVIEW_READY
    Station.objects.filter(pk=active.pk).update(active=False, retired_at=timezone.now())
    Station.objects.create(department=department, name=active.name, short_code=active.short_code)

    with pytest.raises(ImportError, match="Phonebook scope changed"):
        apply_preview(actor=actor, batch_id=batch.id)
    assert not PhonebookEntry.objects.filter(department=department).exists()


@pytest.mark.django_db
def test_csv_scope_resolution_header_order_and_create(scope):
    actor, department, station, _ = scope
    batch = preview(
        actor,
        department,
        [
            {
                "first_name": "Ada",
                "last_name": "Lovelace",
                "organization_unit": "Ops",
                "function": "Chief",
                "phone_number": "040 428512300",
                "scope": "  ff   bramfeld 2921 ",
            }
        ],
        list(
            reversed(
                [
                    "first_name",
                    "last_name",
                    "organization_unit",
                    "function",
                    "phone_number",
                    "scope",
                ]
            )
        ),
    )
    assert batch.status == ImportBatch.Status.PREVIEW_READY
    assert batch.normalized_intent["rows"][0]["phone_number"] == "040 42851 2300"
    assert batch.normalized_intent["rows"][0]["station_id"] == str(station.id)
    apply_preview(actor=actor, batch_id=batch.id)
    entry = PhonebookEntry.objects.get(department=department)
    assert entry.station_id == station.id and entry.phone_number == "040 42851 2300"


@pytest.mark.django_db
def test_review_update_create_skip_claim_and_stale_protection(scope):
    actor, department, station, other = scope
    existing = create_phonebook_entry(
        actor=actor,
        department=department,
        station=station,
        first_name="Ada",
        last_name="Lovelace",
        organization_unit="Ops",
        function="Chief",
        phone_number="040 42851 2300",
    )
    rows = [
        {
            "first_name": "Ada",
            "last_name": "Lovelace",
            "organization_unit": "Ops",
            "function": "Deputy",
            "phone_number": "040 428512300",
            "scope": "F2921",
        },
        {
            "first_name": "Ada",
            "last_name": "Lovelace",
            "organization_unit": "Ops",
            "function": "Chief",
            "phone_number": "040 428512300",
            "scope": "F2921",
        },
    ]
    batch = preview(actor, department, rows)
    assert phonebook_review_context(batch)["current"]["candidate"]["id"] == str(existing.id)
    set_phonebook_reconciliation(actor=actor, batch_id=batch.id, row_index=0, action="update")
    with pytest.raises(ImportError):
        set_phonebook_reconciliation(actor=actor, batch_id=batch.id, row_index=1, action="update")
    set_phonebook_reconciliation(actor=actor, batch_id=batch.id, row_index=1, action="create")
    apply_preview(actor=actor, batch_id=batch.id)
    existing.refresh_from_db()
    assert (
        existing.function == "Deputy"
        and PhonebookEntry.objects.filter(department=department).count() == 2
    )
    stale = preview(actor, department, rows[:1])
    set_phonebook_reconciliation(actor=actor, batch_id=stale.id, row_index=0, action="update")
    update_phonebook_entry(actor=actor, entry=existing, function="Changed")
    with pytest.raises(ImportError):
        apply_preview(actor=actor, batch_id=stale.id)
    assert PhonebookEntry.objects.filter(department=other).count() == 0


@pytest.mark.django_db
def test_phonebook_headers_and_scope_errors_are_rejected(client, scope):
    actor, department, _, _ = scope
    missing = preview(
        actor,
        department,
        [
            {
                "first_name": "Ada",
                "last_name": "L",
                "organization_unit": "",
                "function": "",
                "phone_number": "1",
                "scope": "department",
            }
        ],
        ["first_name", "last_name", "organization_unit", "function", "phone_number"],
    )
    assert missing.status == ImportBatch.Status.INVALID
    bad_scope = preview(
        actor,
        department,
        [
            {
                "first_name": "Ada",
                "last_name": "L",
                "organization_unit": "",
                "function": "",
                "phone_number": "1",
                "scope": "unknown",
            }
        ],
    )
    assert bad_scope.status == ImportBatch.Status.INVALID
    client.force_login(actor)
    response = client.get(reverse("ingestion-preview", args=(department.id, bad_scope.id)))
    assertContains(
        response,
        "<li>Row 2: Unknown Phonebook scope. Use &#x27;department&#x27; or enter the "
        "Short Code or full name of an active Station in this Department.</li>",
        html=True,
    )
    assertNotContains(response, "invalid_import")


@pytest.mark.django_db
def test_phonebook_preview_has_no_coordinate_requirement_and_template_placement(client, scope):
    actor, department, station, _ = scope
    create_phonebook_entry(
        actor=actor,
        department=department,
        station=station,
        organization_unit="Control",
        function="Duty",
        phone_number="040 428512300",
    )
    batch = preview(
        actor,
        department,
        [
            {
                "first_name": "",
                "last_name": "",
                "organization_unit": "Control",
                "function": "Duty",
                "phone_number": "040 428512300",
                "scope": "F2921",
            }
        ],
    )
    client.force_login(actor)
    response = client.get(reverse("ingestion-preview", args=[department.id, batch.id]))
    assert response.status_code == 200
    context = _review_region_context(
        batch,
        review={
            "current": None,
            "coordinate_items": [{"index": 1, "longitude": None, "latitude": None}],
        },
    )
    assert context["coordinate_item"]["index"] == 1
    template = finders.find("ingestion/templates/phonebook-v1.csv")
    assert template is not None
    assert Path(template).read_text(encoding="utf-8") == (
        "first_name,last_name,organization_unit,function,phone_number,scope,personal_email\n"
    )


@pytest.mark.django_db
def test_phonebook_review_scope_reasons_and_progress_are_resolved_and_stable(scope):
    actor, department, station, _ = scope
    existing = create_phonebook_entry(
        actor=actor,
        department=department,
        station=station,
        first_name="Sven",
        last_name="Kasch",
        organization_unit="Bereichsführung",
        function="Duty",
        phone_number="0175 265 7194",
    )
    batch = preview(
        actor,
        department,
        [
            {
                "first_name": "Sven",
                "last_name": "Kasch",
                "organization_unit": "Bereichsführung",
                "function": "Duty",
                "phone_number": "0175 265 7194",
                "scope": "F2921",
            },
            {
                "first_name": "Sven",
                "last_name": "Kasch",
                "organization_unit": "Bereichsführung",
                "function": "Duty",
                "phone_number": "0175 265 7194",
                "scope": "department",
            },
        ],
    )
    review = phonebook_review_context(batch)
    assert review["progress"] == {"current": 1, "total": 2}
    assert "Scope" in review["current"]["candidate"]["reasons"]
    if review["current"]["has_next"]:
        set_phonebook_reconciliation(actor=actor, batch_id=batch.id, row_index=0, action="next")
    batch.refresh_from_db()
    assert phonebook_review_context(batch)["progress"] == {"current": 1, "total": 2}
    set_phonebook_reconciliation(actor=actor, batch_id=batch.id, row_index=0, action="skip")
    batch.refresh_from_db()
    next_review = phonebook_review_context(batch)
    assert next_review["progress"] == {"current": 2, "total": 2}
    assert "Scope" not in next_review["current"]["candidate"]["reasons"]
    assert next_review["current"]["candidate"]["id"] == str(existing.id)


def test_phonebook_optional_address_normalizes_preserves_blanks_and_flags_conflicts(scope):
    actor, department, _, _ = scope
    fields = [
        "first_name",
        "last_name",
        "organization_unit",
        "function",
        "phone_number",
        "scope",
        "personal_email",
    ]
    row = {
        "first_name": "Ada",
        "last_name": "Nord",
        "phone_number": "123",
        "scope": "department",
        "personal_email": " ADA@EXAMPLE.TEST ",
    }
    create = preview(actor, department, [row], fields)
    apply_preview(actor=actor, batch_id=create.pk)
    entry = PhonebookEntry.objects.get(department=department)
    assert entry.personal_email == "ada@example.test"
    conflict = preview(actor, department, [row | {"personal_email": "other@example.test"}], fields)
    candidate = phonebook_review_context(conflict)["current"]["candidate"]
    assert candidate["personal_email"] == entry.personal_email
    assert "Official email address" in candidate["conflicts"]
    for headers in (None, fields):
        batch = preview(actor, department, [row | {"personal_email": ""}], headers)
        set_phonebook_reconciliation(actor=actor, batch_id=batch.pk, row_index=0, action="update")
        apply_preview(actor=actor, batch_id=batch.pk)
        entry.refresh_from_db()
        assert entry.personal_email == "ada@example.test"
