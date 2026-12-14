# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Personnel CSV Home Station contract and staged review integration."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.db import close_old_connections
from django.urls import reverse

from apps.accounts.models import User
from apps.assignments.models import PersonnelStationAssignment
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership
from apps.ingestion.models import ImportBatch
from apps.ingestion.services import ImportError, apply_preview, create_preview, set_review_decision
from apps.organizations.models import Department, Station
from apps.personnel.models import Person
from apps.publications.builders import build_source_payload
from apps.publications.models import DatasetScopeState
from apps.publications.registry import get_dataset_definition

HEADER = "personnel_number,first_name,last_name,home_station,incident_commander_eligible\n"


def personnel_csv(*rows: str) -> bytes:
    return (HEADER + "\n".join(rows) + "\n").encode()


@pytest.fixture
def personnel_import_context(db, settings, tmp_path):
    settings.INGESTION_STAGING_ROOT = tmp_path / "personnel-import-staging"
    actor = User.objects.create_user(
        "personnel-import@example.test", "Import Admin", "safe-password"
    )
    department = Department.objects.create(name="Personnel", short_code="PER", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    other = Department.objects.create(name="Other", short_code="OTH", created_by=actor)
    return actor, department, other


def preview(actor, department, payload):
    return create_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.PERSONNEL,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.UPSERT,
        filename="personnel.csv",
        payload=payload,
    )


@pytest.mark.django_db(transaction=True)
def test_home_station_matches_short_code_and_full_name(personnel_import_context):
    actor, department, _ = personnel_import_context
    station = Station.objects.create(department=department, short_code="F25", name="Station 25")
    batch = preview(
        actor,
        department,
        personnel_csv("P-1,Ada,Lovelace, F25 ,true", "P-2,Grace,Hopper, station 25 ,false"),
    )
    assert batch.validation_summary["review_items"] == []
    assert batch.normalized_intent["rows"][0]["home_station_resolution"]["station_id"] == str(
        station.id
    )
    apply_preview(actor=actor, batch_id=batch.id)
    assert set(
        Person.objects.filter(department=department).values_list("personnel_number", flat=True)
    ) == {
        "P-1",
        "P-2",
    }
    assert (
        PersonnelStationAssignment.objects.filter(station=station, assignment_type="HOME").count()
        == 2
    )


@pytest.mark.django_db(transaction=True)
def test_missing_and_foreign_home_station_stay_staged_and_never_create_station(
    personnel_import_context,
):
    actor, department, other = personnel_import_context
    Station.objects.create(department=other, short_code="F99", name="Foreign")
    batch = preview(actor, department, personnel_csv("P-1,Ada,Lovelace,F99,false"))
    item = batch.validation_summary["review_items"][0]
    assert item["kind"] == "personnel_missing_home_station"
    assert not Station.objects.filter(department=department).exists()
    with pytest.raises(ImportError, match="Resolve each Home Station"):
        apply_preview(actor=actor, batch_id=batch.id)
    assert not Person.objects.filter(department=department).exists()


@pytest.mark.django_db(transaction=True)
def test_missing_home_station_skip_uses_shared_review_region_and_excludes_row(
    client, personnel_import_context
):
    actor, department, _ = personnel_import_context
    batch = preview(actor, department, personnel_csv("P-1,Ada,Lovelace,Missing,false"))
    item = batch.validation_summary["review_items"][0]
    client.force_login(actor)
    response = client.post(
        reverse("ingestion-review-skip", args=(department.id, batch.id, item["key"])),
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    batch.refresh_from_db()
    assert batch.validation_summary["review_decisions"][item["key"]]["decision"] == "skipped"
    apply_preview(actor=actor, batch_id=batch.id)
    assert not Person.objects.filter(department=department).exists()


@pytest.mark.django_db(transaction=True)
def test_ambiguous_home_station_requires_same_department_review_choice(
    client, personnel_import_context
):
    actor, department, other = personnel_import_context
    first = Station.objects.create(department=department, short_code="F1", name="Mitte")
    second = Station.objects.create(department=department, short_code="F2", name="Mitte")
    retired = Station.objects.create(
        department=department,
        short_code="F1",
        name="Mitte",
        active=False,
        retired_at=first.created_at,
    )
    foreign = Station.objects.create(department=other, short_code="F3", name="Mitte")
    batch = preview(actor, department, personnel_csv("P-1,Ada,Lovelace,Mitte,false"))
    item = batch.validation_summary["review_items"][0]
    assert item["kind"] == "personnel_ambiguous_home_station"
    assert set(item["candidate_ids"]) == {str(first.pk), str(second.pk)}
    assert str(retired.pk) not in item["candidate_ids"]

    client.force_login(actor)
    response = client.post(
        reverse(
            "ingestion-review-personnel-home-station", args=(department.id, batch.id, item["key"])
        ),
        {"station_id": str(foreign.id)},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    batch.refresh_from_db()
    assert item["key"] not in batch.validation_summary["review_decisions"]

    response = client.post(
        reverse(
            "ingestion-review-personnel-home-station", args=(department.id, batch.id, item["key"])
        ),
        {"station_id": str(first.id)},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    batch.refresh_from_db()
    assert batch.validation_summary["review_decisions"][item["key"]]["decision"] == "approved"
    assert not Person.objects.filter(department=department).exists()
    apply_preview(actor=actor, batch_id=batch.id)
    assert (
        PersonnelStationAssignment.objects.get(person__personnel_number="P-1").station_id
        == first.id
    )


@pytest.mark.django_db
def test_retired_only_home_station_is_rejected_but_unique_active_name_resolves(
    personnel_import_context,
):
    from apps.organizations.services import retire_station

    actor, department, _ = personnel_import_context
    retired = Station.objects.create(department=department, short_code="F1", name="Mitte")
    retire_station(actor=actor, station=retired)
    data = personnel_csv("P-1,Ada,Lovelace, mitte ,false")
    invalid = preview(actor, department, data)
    assert invalid.status == ImportBatch.Status.INVALID
    assert "permanently retired Station" in invalid.validation_errors[0]["message"]
    active = Station.objects.create(department=department, short_code="F2", name="Mitte")

    batch = preview(actor, department, data)
    assert batch.status == ImportBatch.Status.PREVIEW_READY
    assert batch.validation_summary["review_items"] == []
    apply_preview(actor=actor, batch_id=batch.id)
    assert PersonnelStationAssignment.objects.get(person__personnel_number="P-1").station == active


@pytest.mark.django_db(transaction=True)
def test_existing_person_blank_home_station_retains_assignment_and_noop_does_not_dirty(
    personnel_import_context,
):
    actor, department, _ = personnel_import_context
    station = Station.objects.create(department=department, short_code="F25", name="Station 25")
    person = Person.objects.create(
        department=department,
        personnel_number="P-1",
        first_name="Ada",
        last_name="Lovelace",
        display_name="Ada Lovelace",
    )
    PersonnelStationAssignment.objects.create(
        person=person,
        station=station,
        assignment_type="HOME",
        valid_from=person.created_at,
        created_by=actor,
    )
    batch = preview(actor, department, personnel_csv("P-1,Ada,Lovelace,,false"))
    set_review_decision(
        actor=actor,
        batch_id=batch.id,
        key="personnel-identity:0",
        decision="approved",
        personnel_identity=str(person.pk),
    )
    applied = apply_preview(actor=actor, batch_id=batch.id)
    assert applied.unchanged_count == 1
    assert not DatasetScopeState.objects.filter(department=department).exists()
    assert (
        PersonnelStationAssignment.objects.get(person=person, ended_at__isnull=True).station_id
        == station.id
    )


@pytest.mark.django_db(transaction=True)
def test_new_and_changed_personnel_dirty_only_affected_home_scopes(personnel_import_context):
    actor, department, _ = personnel_import_context
    old_station = Station.objects.create(department=department, short_code="F1", name="Old")
    new_station = Station.objects.create(department=department, short_code="F2", name="New")
    person = Person.objects.create(
        department=department,
        personnel_number="P-1",
        first_name="Ada",
        last_name="Lovelace",
        display_name="Ada Lovelace",
        email="ada@example.test",
    )
    PersonnelStationAssignment.objects.create(
        person=person,
        station=old_station,
        assignment_type="HOME",
        valid_from=person.created_at,
        created_by=actor,
    )
    batch = preview(
        actor,
        department,
        personnel_csv_with_email(
            "P-1,Ada,Lovelace,F2,true,ada@example.test", "P-2,Grace,Hopper,F2,false,"
        ),
    )
    apply_preview(actor=actor, batch_id=batch.id)
    assert DatasetScopeState.objects.filter(
        department=department, dataset_type_code="station_personnel", station=old_station
    ).exists()
    assert DatasetScopeState.objects.filter(
        department=department, dataset_type_code="station_personnel", station=new_station
    ).exists()
    person.refresh_from_db()
    assert person.display_name == "Ada Lovelace"
    assert person.incident_commander_eligible is True


def personnel_csv_with_email(*rows: str) -> bytes:
    return (HEADER.rstrip("\n") + ",email\n" + "\n".join(rows) + "\n").encode()


def test_import_contact_email_preview_apply_and_noops(personnel_import_context):
    actor, department, _ = personnel_import_context
    station = Station.objects.create(department=department, short_code="F25", name="Station 25")
    batch = preview(
        actor, department, personnel_csv_with_email("P-1,Ada,Lovelace,F25,false, Ada@Example.TEST ")
    )
    assert batch.add_count == 1
    assert not Person.objects.filter(department=department).exists()
    apply_preview(actor=actor, batch_id=batch.id)
    person = Person.objects.get(department=department, personnel_number="P-1")
    assert person.email == "ada@example.test"
    assert not person.incident_commander_eligible
    home = person.station_assignments.get()

    batch = preview(
        actor, department, personnel_csv_with_email("P-1,Ada,Lovelace,,true,updated@other.test")
    )
    assert batch.validation_summary["review_items"][0]["kind"] == "personnel_identity"
    set_review_decision(
        actor=actor,
        batch_id=batch.id,
        key="personnel-identity:0",
        decision="approved",
        personnel_identity=str(person.pk),
    )
    person.refresh_from_db()
    assert person.email == "ada@example.test"
    assert not person.incident_commander_eligible
    apply_preview(actor=actor, batch_id=batch.id)
    person.refresh_from_db()
    assert person.email == "ada@example.test"
    assert person.incident_commander_eligible
    assert person.station_assignments.get() == home
    scope = DatasetScopeState.objects.get(department=department, station=station)
    revision = scope.source_revision
    updated_at = person.updated_at
    events = AuditEvent.objects.filter(target_type="person", target_uuid=person.id)
    audit_count = events.count()
    for payload in (
        personnel_csv_with_email("P-1,Ada,Lovelace,,true, ADA@EXAMPLE.test "),
        personnel_csv_with_email("P-1,Ada,Lovelace,,true,"),
        personnel_csv("P-1,Ada,Lovelace,,true"),
    ):
        batch = preview(actor, department, payload)
        if batch.validation_summary["review_items"]:
            set_review_decision(
                actor=actor,
                batch_id=batch.id,
                key="personnel-identity:0",
                decision="approved",
                personnel_identity=str(person.pk),
            )
        assert apply_preview(actor=actor, batch_id=batch.id).unchanged_count == 1
    person.refresh_from_db()
    scope.refresh_from_db()
    assert person.email == "ada@example.test"
    assert person.updated_at == updated_at
    assert scope.source_revision == revision and events.count() == audit_count

    invalid = preview(
        actor, department, personnel_csv_with_email("P-1,Ada,Lovelace,,false,invalid-address")
    )
    assert invalid.status == ImportBatch.Status.INVALID
    assert "email is invalid" in invalid.validation_errors[0]["message"]
    with pytest.raises(ImportError, match="not confirmable"):
        apply_preview(actor=actor, batch_id=invalid.id)
    person.refresh_from_db()
    assert person.incident_commander_eligible and person.email == "ada@example.test"


def test_import_filling_missing_email_changes_published_recipient_eligibility(
    personnel_import_context,
):
    actor, department, _ = personnel_import_context
    station = Station.objects.create(department=department, short_code="F25", name="Station 25")
    initial = preview(actor, department, personnel_csv("P-1,Ada,Lovelace,F25,true"))
    apply_preview(actor=actor, batch_id=initial.pk)
    person = Person.objects.get(department=department)
    assert person.incident_commander_eligible and person.email is None
    scope = DatasetScopeState.objects.get(department=department, station=station)
    revision = scope.source_revision

    update = preview(
        actor, department, personnel_csv_with_email("P-1,Ada,Lovelace,,true,ada@example.test")
    )
    set_review_decision(
        actor=actor,
        batch_id=update.id,
        key="personnel-identity:0",
        decision="approved",
        personnel_identity=str(person.pk),
    )
    apply_preview(actor=actor, batch_id=update.pk)
    person.refresh_from_db()
    scope.refresh_from_db()
    assert person.email == "ada@example.test" and person.incident_commander_eligible
    assert scope.source_revision == revision + 1
    source = build_source_payload(
        definition=get_dataset_definition("station_personnel"),
        department=department,
        station=station,
    )
    assert source["people"][0]["incident_commander_eligible"] is True


def test_failed_personnel_apply_rolls_back_updates_and_scope_changes(
    personnel_import_context, monkeypatch
):
    actor, department, _ = personnel_import_context
    first = Station.objects.create(department=department, short_code="F1", name="First")
    Station.objects.create(department=department, short_code="F2", name="Second")
    initial = preview(
        actor,
        department,
        personnel_csv_with_email("P-1,Ada,Lovelace,F1,false,ada@example.test"),
    )
    apply_preview(actor=actor, batch_id=initial.id)
    person = Person.objects.get(department=department)
    batch = preview(
        actor,
        department,
        personnel_csv_with_email(
            "P-1,Ada,Lovelace,,true,ada@example.test",
            "P-2,Grace,Hopper,F2,false,grace@example.test",
        ),
    )

    def fail_create(**kwargs):
        raise ImportError("Second row failed.")

    monkeypatch.setattr("apps.ingestion.services.create_person", fail_create)
    with pytest.raises(ImportError, match="Second row failed"):
        apply_preview(actor=actor, batch_id=batch.id)
    person.refresh_from_db()
    assert person.email == "ada@example.test"
    assert not person.incident_commander_eligible
    assert DatasetScopeState.objects.get(station=first).source_revision == 1
    assert not AuditEvent.objects.filter(target_uuid=person.id, action="personnel.updated").exists()
    assert Person.objects.filter(department=department).count() == 1


def test_optional_columns_and_obsolete_column(personnel_import_context):
    actor, department, _ = personnel_import_context
    Station.objects.create(department=department, short_code="F25", name="Station")
    payload = (
        b"first_name,last_name,home_station,incident_commander_eligible\n"
        b"Ada,Lovelace,F25,false\nGrace,Hopper,F25,false\n"
    )
    preview_batch = preview(actor, department, payload)
    set_review_decision(
        actor=actor, batch_id=preview_batch.id, key="personnel:1", decision="skipped"
    )
    apply_preview(actor=actor, batch_id=preview_batch.id)
    person = Person.objects.get(department=department)
    assert person.personnel_number is None and person.email is None
    invalid = preview(
        actor,
        department,
        payload.replace(b"eligible\n", b"eligible,incident_commander_email\n"),
    )
    assert invalid.status == ImportBatch.Status.INVALID


def test_conflicting_names_numbers_and_batch_duplicates_require_review(
    client, personnel_import_context
):
    actor, department, _ = personnel_import_context
    Station.objects.create(department=department, short_code="F25", name="Station")
    first = preview(
        actor, department, personnel_csv_with_email("P-1,Ada,Lovelace,F25,false,ada@example.test")
    )
    apply_preview(actor=actor, batch_id=first.id)
    person = Person.objects.get(department=department)
    conflict = preview(
        actor,
        department,
        personnel_csv_with_email(
            "P-1,Grace,Hopper,F25,false,",
            ",Not,Ada,F25,true,ada@example.test",
            ",Ada,Lovelace,F25,false,",
            ",Ada,Lovelace,F25,false,",
        ),
    )
    reviews = [
        row
        for row in conflict.validation_summary["review_items"]
        if row["kind"] == "personnel_identity"
    ]
    assert reviews[0]["number_conflict"] and not reviews[0]["candidates"]
    assert reviews[1]["candidates"][0]["id"] == str(person.pk)
    assert all(row["batch_conflict"] for row in reviews[2:])
    client.force_login(actor)
    rendered = client.get(reverse("ingestion-preview", args=(department.id, conflict.id)))
    assert b"Identity review required" in rendered.content and b"Personnel rows" in rendered.content
    for row in (reviews[0], *reviews[2:]):
        set_review_decision(actor=actor, batch_id=conflict.id, key=row["key"], decision="skipped")
    set_review_decision(
        actor=actor,
        batch_id=conflict.id,
        key=reviews[1]["key"],
        decision="approved",
        personnel_identity=str(person.pk),
    )
    apply_preview(actor=actor, batch_id=conflict.id)
    person.refresh_from_db()
    assert person.display_name == "Ada Lovelace" and person.incident_commander_eligible
    assert Person.objects.filter(department=department).count() == 1


@pytest.mark.django_db(transaction=True)
def test_independent_concurrent_previews_cannot_create_duplicate_person(personnel_import_context):
    actor, department, _ = personnel_import_context
    Station.objects.create(department=department, short_code="F25", name="Station")
    data = personnel_csv_with_email(",Ada,Lovelace,F25,false,ada@example.test")
    batches = [preview(actor, department, data) for _ in range(2)]
    start = Barrier(2)

    def apply(batch_id):
        close_old_connections()
        try:
            start.wait(timeout=10)
            apply_preview(actor=actor, batch_id=batch_id)
            return "applied"
        except ImportError as error:
            assert "re-preview" in str(error)
            return "stale"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(apply, [batch.id for batch in batches])) == ["applied", "stale"]
    assert Person.objects.filter(department=department).count() == 1


def test_pre_rename_preview_cannot_be_applied(personnel_import_context):
    actor, department, _ = personnel_import_context
    Station.objects.create(department=department, short_code="F25", name="Station")
    batch = preview(actor, department, personnel_csv(",Ada,Lovelace,F25,false"))
    batch.normalized_intent.pop("personnel_contract")
    batch.save(update_fields=("normalized_intent",))
    with pytest.raises(ImportError, match="re-preview"):
        apply_preview(actor=actor, batch_id=batch.id)
    assert not Person.objects.filter(department=department).exists()


def test_distinct_same_name_requires_explicit_review_and_stale_links_require_preview(
    personnel_import_context,
):
    from apps.privacy.models import PrivacySubject

    actor, department, other = personnel_import_context
    Station.objects.create(department=department, short_code="F25", name="Station")
    first = preview(
        actor, department, personnel_csv_with_email(",Ada,Lovelace,F25,false,ada@example.test")
    )
    apply_preview(actor=actor, batch_id=first.pk)
    person = Person.objects.get(department=department)
    foreign = Person.objects.create(department=other, first_name="Ada", last_name="Lovelace")
    payload = personnel_csv_with_email(",Ada,Lovelace,F25,false,second@example.test")
    candidate = preview(actor, department, payload)
    key = candidate.validation_summary["review_items"][0]["key"]
    with pytest.raises(ImportError, match="Select an eligible existing person"):
        set_review_decision(
            actor=actor,
            batch_id=candidate.pk,
            key=key,
            decision="approved",
            personnel_identity=str(foreign.pk),
        )
    set_review_decision(
        actor=actor,
        batch_id=candidate.pk,
        key=key,
        decision="approved",
        personnel_identity="new",
    )
    subject = PrivacySubject.objects.create(department=department, email=person.email)
    Person.objects.filter(pk=person.pk).update(privacy_subject=subject)
    with pytest.raises(ImportError, match="re-preview"):
        apply_preview(actor=actor, batch_id=candidate.pk)
    candidate = preview(actor, department, payload)
    set_review_decision(
        actor=actor,
        batch_id=candidate.pk,
        key=key,
        decision="approved",
        personnel_identity="new",
    )
    apply_preview(actor=actor, batch_id=candidate.pk)
    assert set(Person.objects.filter(department=department).values_list("email", flat=True)) == {
        "ada@example.test",
        "second@example.test",
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("operation", ("apply", "cancel", "failed"))
def test_personal_import_scrubs_on_terminal_transition(
    personnel_import_context, settings, operation
):
    from apps.ingestion.services import cancel_preview

    actor, department, _ = personnel_import_context
    Station.objects.create(department=department, short_code="F25", name="Station 25")
    batch = preview(actor, department, personnel_csv("P-5,Ada,Lovelace,F25,false"))
    source = settings.INGESTION_STAGING_ROOT / batch.staging_key
    if operation == "apply":
        apply_preview(actor=actor, batch_id=batch.id)
        assert Person.objects.filter(department=department, first_name="Ada").exists()
        assert batch.Status.APPLIED == ImportBatch.objects.get(pk=batch.pk).status
    elif operation == "cancel":
        cancel_preview(actor=actor, batch_id=batch.id)
        assert batch.Status.CANCELLED == ImportBatch.objects.get(pk=batch.pk).status
    else:
        source.write_bytes(b"changed")
        with pytest.raises(ImportError, match="unavailable or changed"):
            apply_preview(actor=actor, batch_id=batch.id)
        assert batch.Status.FAILED == ImportBatch.objects.get(pk=batch.pk).status

    batch.refresh_from_db()
    assert not batch.original_filename and not batch.upload_sha256
    assert not batch.baseline and not batch.normalized_intent and not batch.validation_errors
    assert not source.exists()
    assert not AuditEvent.objects.filter(
        target_uuid=batch.id, metadata__has_key="source_sha256"
    ).exists()
