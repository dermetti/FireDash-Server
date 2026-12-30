# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import hashlib
import io
import shutil
import zipfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from django.conf import settings
from django.contrib.gis.geos import Point
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection
from django.test import Client
from django.urls import reverse

from apps.accounts.models import User
from apps.assignments.models import PersonnelStationAssignment
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership
from apps.ingestion.models import ImportBatch
from apps.ingestion.pdf_packages import manifest_member_name
from apps.ingestion.services import (
    ImportError,
    apply_preview,
    cancel_preview,
    create_preview,
    create_single_preview,
    set_review_decision,
)
from apps.organizations.models import Department, Station
from apps.personnel.models import Person
from apps.publications.feature_services import set_department_feature
from apps.publications.models import (
    DatasetKeyGrant,
    DatasetPublication,
    DatasetScopeState,
    PublicationJob,
    SignedManifest,
)
from apps.reference_data.models import FirePlan, Hydrant, KlgvPlan
from apps.reference_data.services import set_fire_plan_active, set_klgv_plan_active


@pytest.fixture
def context(db, settings, tmp_path):
    settings.INGESTION_STAGING_ROOT = tmp_path / "private-import-staging"
    actor = User.objects.create_user("import-admin@example.test", "Import Admin", "safe-password")
    department = Department.objects.create(name="Ingestion", short_code="ING", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    return actor, department


def hydrant_csv(*rows):
    current_header = (
        "external_identifier,longitude,latitude,street,house_number,location,"
        "hydrant_type,diameter_mm,status\n"
    )
    # Keep callers concise while ensuring every generated fixture uses the
    # current canonical street/house-number schema.
    canonical_rows = []
    for row in rows:
        values = row.split(",")
        if len(values) == 6:
            values[3:3] = ("", "", "")
        canonical_rows.append(",".join(values))
    return (current_header + "\n".join(canonical_rows)).encode()


def hydrant_geojson(*identifiers):
    import json

    features = [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [8.0, 50.0]},
            "properties": {
                "external_identifier": identifier,
                "street": "Main Street",
                "house_number": "1",
                "location": "Fahrbahn",
                "hydrant_type": "wet",
                "diameter_mm": None,
                "status": "ACTIVE",
            },
        }
        for identifier in identifiers
    ]
    return json.dumps({"type": "FeatureCollection", "features": features}).encode()


def pdf_package(manifest: str, filename: str, pdf: bytes, *, domain: str = "fire_plans") -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(manifest_member_name(domain), manifest)
        archive.writestr(filename, pdf)
    return output.getvalue()


@pytest.fixture
def sanitizer_stub(settings, tmp_path, monkeypatch):
    quarantine_root = tmp_path / "quarantine"
    output_root = tmp_path / "sanitized"
    accepted_root = tmp_path / "accepted"
    settings.REFERENCE_DATA_QUARANTINE_ROOT = quarantine_root
    settings.REFERENCE_DATA_SANITIZER_OUTPUT_ROOT = output_root
    settings.REFERENCE_DATA_ACCEPTED_ROOT = accepted_root

    def write(upload):
        path = quarantine_root / "job" / "input.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(upload.read())
        return path

    def output_path(*, job_id):
        path = output_root / job_id / "sanitized.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    calls: list[object] = []
    settings.INGESTION_TEST_SANITIZER_CALLS = calls

    def sanitize(*, quarantined_input, sanitized_output):
        calls.append(quarantined_input)
        shutil.copyfile(quarantined_input, sanitized_output)

    def validate(path, **kwargs):
        content = path.read_bytes()
        return len(content), 1, hashlib.sha256(content).hexdigest()

    def process(source, output, **kwargs):
        validate(source)
        sanitize(quarantined_input=source, sanitized_output=output)
        return (*validate(output), False)

    monkeypatch.setattr("apps.ingestion.services.write_quarantine", write)
    monkeypatch.setattr("apps.ingestion.services.output_path", output_path)
    monkeypatch.setattr("apps.ingestion.services.process_pdf", process)


@pytest.mark.django_db
def test_preview_is_side_effect_free_and_apply_dirties_one_scope(context):
    actor, department = context
    before_scopes = list(DatasetScopeState.objects.order_by("id").values())
    batch = create_preview(
        actor=actor,
        department=department,
        domain="hydrants",
        import_format="csv",
        import_mode="merge",
        filename="hydrants.csv",
        payload=hydrant_csv("H-1,8.1,50.2,wet,150,ACTIVE", "H-2,8.2,50.3,dry,,ACTIVE"),
    )
    assert batch.status == ImportBatch.Status.PREVIEW_READY
    assert not Hydrant.objects.exists()
    assert list(DatasetScopeState.objects.order_by("id").values()) == before_scopes
    assert not DatasetPublication.objects.exists()
    assert not DatasetKeyGrant.objects.exists()
    assert not SignedManifest.objects.exists()

    apply_preview(actor=actor, batch_id=batch.id)
    scope = DatasetScopeState.objects.get(
        department=department, dataset_type_code="department_hydrants"
    )
    assert Hydrant.objects.count() == 2
    assert scope.source_revision == 1
    assert ImportBatch.objects.get(pk=batch.id).affected_scopes == [
        {"dataset_type_code": "department_hydrants", "station_id": None}
    ]
    assert AuditEvent.objects.filter(action="ingestion.applied", target_uuid=batch.id).exists()


@pytest.mark.django_db
def test_noop_and_double_confirm_do_not_dirty_twice(context):
    actor, department = context
    payload = hydrant_csv("H-1,8.1,50.2,wet,150,ACTIVE")
    first = create_preview(
        actor=actor,
        department=department,
        domain="hydrants",
        import_format="csv",
        import_mode="merge",
        filename="h.csv",
        payload=payload,
    )
    apply_preview(actor=actor, batch_id=first.id)
    second = create_preview(
        actor=actor,
        department=department,
        domain="hydrants",
        import_format="csv",
        import_mode="merge",
        filename="h.csv",
        payload=payload,
    )
    apply_preview(actor=actor, batch_id=second.id)
    scope = DatasetScopeState.objects.get(
        department=department, dataset_type_code="department_hydrants"
    )
    assert scope.source_revision == 1
    with pytest.raises(ImportError, match="not confirmable"):
        apply_preview(actor=actor, batch_id=second.id)


@pytest.mark.django_db
def test_hash_mismatch_and_stale_preview_fail_closed(context):
    actor, department = context
    batch = create_preview(
        actor=actor,
        department=department,
        domain="hydrants",
        import_format="csv",
        import_mode="merge",
        filename="h.csv",
        payload=hydrant_csv("H-1,8.1,50.2,wet,150,ACTIVE"),
    )
    path = settings.INGESTION_STAGING_ROOT / batch.staging_key
    path.write_bytes(b"tampered")
    with pytest.raises(ImportError, match="changed"):
        apply_preview(actor=actor, batch_id=batch.id)
    assert not Hydrant.objects.exists()


@pytest.mark.django_db
def test_absent_hydrant_stays_active_on_geojson_merge(context):
    actor, department = context
    Hydrant.objects.create(
        department=department,
        external_identifier="OLD",
        geometry=Point(8, 50, srid=4326),
        status="ACTIVE",
    )
    batch = create_preview(
        actor=actor,
        department=department,
        domain="hydrants",
        import_format="geojson",
        import_mode="merge",
        filename="h.geojson",
        payload=hydrant_geojson("NEW"),
    )
    assert batch.deactivate_count == 0
    apply_preview(actor=actor, batch_id=batch.id)
    assert Hydrant.objects.get(department=department, external_identifier="OLD").status == "ACTIVE"


@pytest.mark.django_db
def test_explicit_inactive_status_deactivates_hydrant(context):
    actor, department = context
    Hydrant.objects.create(
        department=department,
        external_identifier="H-1",
        geometry=Point(8, 50, srid=4326),
        status="ACTIVE",
    )
    batch = create_preview(
        actor=actor,
        department=department,
        domain="hydrants",
        import_format="csv",
        import_mode="merge",
        filename="h.csv",
        payload=hydrant_csv("H-1,8.0,50.0,wet,150,INACTIVE"),
    )
    assert batch.update_count == 1
    apply_preview(actor=actor, batch_id=batch.id)
    assert (
        Hydrant.objects.get(department=department, external_identifier="H-1").status == "INACTIVE"
    )


@pytest.mark.django_db
def test_chunking_preserves_explicit_deactivate_and_absent_semantics(context, monkeypatch):
    actor, department = context
    monkeypatch.setattr("apps.ingestion.services._INGESTION_BULK_BATCH_SIZE", 2)
    for identifier in ("ABSENT", "DEACTIVATE", "UPDATE"):
        Hydrant.objects.create(
            department=department,
            external_identifier=identifier,
            geometry=Point(8, 50, srid=4326),
            status="ACTIVE",
        )
    rows = [
        "DEACTIVATE,8.1,50.1,wet,150,INACTIVE",
        "UPDATE,8.2,50.2,wet,125,ACTIVE",
    ]
    batch = create_preview(
        actor=actor,
        department=department,
        domain="hydrants",
        import_format="csv",
        import_mode="merge",
        filename="h.csv",
        payload=hydrant_csv(*rows),
    )
    assert batch.deactivate_count == 0
    apply_preview(actor=actor, batch_id=batch.id)
    assert (
        Hydrant.objects.get(department=department, external_identifier="ABSENT").status == "ACTIVE"
    )
    assert (
        Hydrant.objects.get(department=department, external_identifier="DEACTIVATE").status
        == "INACTIVE"
    )
    assert (
        Hydrant.objects.get(department=department, external_identifier="UPDATE").diameter_mm == 125
    )


@pytest.mark.django_db
def test_invalid_preview_has_no_staged_canonical_side_effects(context):
    actor, department = context
    before_scopes = list(DatasetScopeState.objects.order_by("id").values())
    batch = create_preview(
        actor=actor,
        department=department,
        domain="hydrants",
        import_format="csv",
        import_mode="merge",
        filename="bad.csv",
        payload=b"wrong\nvalue\n",
    )
    assert batch.status == ImportBatch.Status.INVALID
    assert not Hydrant.objects.exists()
    assert list(DatasetScopeState.objects.order_by("id").values()) == before_scopes


@pytest.mark.django_db(transaction=True)
def test_cancelled_preview_never_mutates_canonical_data_or_publication_state(context):
    actor, department = context
    before_scopes = list(DatasetScopeState.objects.order_by("id").values())
    batch = create_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.HYDRANTS,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.MERGE,
        filename="h.csv",
        payload=hydrant_csv("H-CANCEL,8.1,50.2,wet,150,ACTIVE"),
    )
    cancel_preview(actor=actor, batch_id=batch.id)
    assert ImportBatch.objects.get(pk=batch.id).status == ImportBatch.Status.CANCELLED
    assert not Hydrant.objects.filter(department=department).exists()
    assert list(DatasetScopeState.objects.order_by("id").values()) == before_scopes
    with pytest.raises(ImportError, match="not confirmable"):
        apply_preview(actor=actor, batch_id=batch.id)


@pytest.mark.django_db
def test_manual_hydrant_uses_same_preview_apply_and_noop_rules(context):
    actor, department = context
    first = create_single_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.HYDRANTS,
        values={
            "external_identifier": "H-MANUAL",
            "longitude": 8.1,
            "latitude": 50.2,
            "street": "Main Street",
            "house_number": "1",
            "location": "Fahrbahn",
            "hydrant_type": "wet",
            "diameter_mm": 100,
            "status": "ACTIVE",
        },
    )
    assert first.import_format == ImportBatch.Format.CSV
    apply_preview(actor=actor, batch_id=first.id)
    second = create_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.HYDRANTS,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.MERGE,
        filename="same.csv",
        payload=(
            b"external_identifier,longitude,latitude,street,house_number,location,hydrant_type,diameter_mm,status\n"
            b"H-MANUAL,8.1,50.2,Main Street,1,Fahrbahn,wet,100,ACTIVE\n"
        ),
    )
    apply_preview(actor=actor, batch_id=second.id)
    assert (
        DatasetScopeState.objects.get(
            department=department, dataset_type_code="department_hydrants"
        ).source_revision
        == 1
    )


@pytest.mark.django_db
def test_single_and_batch_personnel_inputs_share_identity_and_noop_rules(context):
    actor, department = context
    station = Station.objects.create(department=department, name="Station", short_code="ST")
    single = create_single_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.PERSONNEL,
        station=station,
        values={
            "personnel_number": "P-1",
            "first_name": "Alex",
            "last_name": "Member",
            "email": "alex@example.test",
            "incident_commander_eligible": False,
        },
    )
    apply_preview(actor=actor, batch_id=single.id)
    batch = create_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.PERSONNEL,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.UPSERT,
        filename="personnel.csv",
        payload=(
            b"personnel_number,first_name,last_name,home_station,incident_commander_eligible,email\n"
            b"P-1,Alex,Member,ST,false,alex@example.test\n"
        ),
    )
    apply_preview(actor=actor, batch_id=batch.id)
    assert Person.objects.filter(department=department, personnel_number="P-1").count() == 1
    assert (
        DatasetScopeState.objects.get(
            department=department, station=station, dataset_type_code="station_personnel"
        ).source_revision
        == 1
    )


@pytest.mark.django_db(transaction=True)
def test_postgresql_concurrent_double_confirm_applies_exactly_once(context):
    if connection.vendor != "postgresql":
        pytest.skip("ImportBatch locking coverage requires PostgreSQL.")
    actor, department = context
    batch = create_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.HYDRANTS,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.MERGE,
        filename="h.csv",
        payload=hydrant_csv("H-1,8.1,50.2,wet,150,ACTIVE"),
    )
    start = Event()

    def confirm_once():
        close_old_connections()
        start.wait(timeout=5)
        try:
            apply_preview(actor=User.objects.get(pk=actor.pk), batch_id=batch.id)
            return "applied"
        except ImportError:
            return "rejected"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(confirm_once) for _ in range(2)]
        start.set()
        outcomes = [future.result(timeout=10) for future in futures]

    assert sorted(outcomes) == ["applied", "rejected"]
    assert Hydrant.objects.filter(department=department, external_identifier="H-1").count() == 1
    assert (
        DatasetScopeState.objects.get(
            department=department, dataset_type_code="department_hydrants"
        ).source_revision
        == 1
    )


@pytest.mark.django_db(transaction=True)
def test_postgresql_stale_preview_from_another_connection_requires_repreview(context):
    if connection.vendor != "postgresql":
        pytest.skip("ImportBatch stale-preview coverage requires PostgreSQL.")
    actor, department = context
    Hydrant.objects.create(
        department=department,
        external_identifier="H-1",
        geometry=Point(8.1, 50.2, srid=4326),
        hydrant_type="dry",
        diameter_mm=100,
        status=Hydrant.Status.ACTIVE,
    )
    batch = create_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.HYDRANTS,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.MERGE,
        filename="h.csv",
        payload=hydrant_csv("H-1,8.1,50.2,wet,150,ACTIVE"),
    )
    assert batch.update_count == 1

    def concurrent_change():
        close_old_connections()
        try:
            hydrant = Hydrant.objects.get(
                department=Department.objects.get(pk=department.pk),
                external_identifier="H-1",
            )
            hydrant.diameter_mm = 999
            hydrant.save(update_fields=("diameter_mm", "updated_at"))
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(concurrent_change).result(timeout=10)
    with pytest.raises(ImportError, match="re-preview"):
        apply_preview(actor=actor, batch_id=batch.id)
    assert ImportBatch.objects.get(pk=batch.id).status == ImportBatch.Status.PREVIEW_READY


@pytest.mark.django_db
def test_single_and_batch_fire_plan_inputs_share_identity_noop_and_dirty_once(
    client, context, sanitizer_stub
):
    actor, department = context
    source_pdf = b"test-pdf-content"
    client.force_login(actor)
    response = client.post(
        reverse("reference-data-fire-plans", args=(department.id,)),
        {
            "document": SimpleUploadedFile("plan.pdf", source_pdf, "application/pdf"),
            "external_identifier": "FP-1",
            "object_name": "School",
            "address": "Main 1",
            "postal_code": "12345",
            "city": "Town",
            "longitude": "0.0",
            "latitude": "0.0",
        },
    )
    assert response.status_code == 302
    single = ImportBatch.objects.get(department=department, domain=ImportBatch.Domain.FIRE_PLANS)
    assert response.url == reverse("ingestion-preview", args=(department.id, single.id))
    [row] = single.normalized_intent["rows"]
    assert (row["longitude"], row["latitude"]) == (0.0, 0.0)
    assert not FirePlan.objects.filter(department=department).exists()
    apply_preview(actor=actor, batch_id=single.id)
    original = FirePlan.objects.get(department=department, external_identifier="FP-1")
    assert original.source_pdf_sha256 == hashlib.sha256(source_pdf).hexdigest()
    assert original.location == Point(0.0, 0.0, srid=4326)

    manifest = (
        "external_identifier,filename,object_name,address,postal_code,city,longitude,latitude,fsd_location,bmz_location,rwa_info,action\n"
        "FP-1,renamed.pdf,School,Main 1,12345,Town,0.0,0.0,,,,upsert\n"
    )
    batch = create_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.FIRE_PLANS,
        import_format=ImportBatch.Format.ZIP,
        import_mode=ImportBatch.Mode.UPSERT,
        filename="fire-plans.zip",
        payload=pdf_package(manifest, "renamed.pdf", source_pdf),
    )
    assert batch.unchanged_count == 1
    apply_preview(actor=actor, batch_id=batch.id)
    assert FirePlan.objects.get(pk=original.pk).document_key == original.document_key
    assert (
        DatasetScopeState.objects.get(
            department=department, dataset_type_code="department_fire_plans"
        ).source_revision
        == 1
    )


@pytest.mark.django_db
def test_address_identity_single_and_zip_inputs_converge_without_sanitizer_churn(
    context, sanitizer_stub, settings
):
    actor, department = context
    values: dict[str, object] = {
        "external_identifier": "",
        "object_name": "Bauhaus Wandsbek",
        "address": "Wandsbeker Zollstrasse 95",
        "postal_code": "22041",
        "city": "Hamburg",
        "longitude": "10.123",
        "latitude": "53.456",
    }
    first = create_single_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.FIRE_PLANS,
        values=values,
        pdf_bytes=b"address-plan",
    )
    apply_preview(actor=actor, batch_id=first.id)
    plan = FirePlan.objects.get(department=department, external_identifier="")
    manifest = (
        "external_identifier,filename,object_name,address,postal_code,city,longitude,latitude,fsd_location,bmz_location,rwa_info,action\n"
        ",renamed.pdf,Bauhaus Wandsbek,Wandsbeker Zollstrasse 95,"
        "22041,Hamburg,10.123,53.456,,,,upsert\n"
    )
    repeat = create_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.FIRE_PLANS,
        import_format=ImportBatch.Format.ZIP,
        import_mode=ImportBatch.Mode.UPSERT,
        filename="address-plan.zip",
        payload=pdf_package(manifest, "renamed.pdf", b"address-plan"),
    )
    assert (repeat.add_count, repeat.update_count, repeat.unchanged_count) == (0, 0, 1)
    assert len(settings.INGESTION_TEST_SANITIZER_CALLS) == 1
    apply_preview(actor=actor, batch_id=repeat.id)
    assert FirePlan.objects.get(pk=plan.pk).address == "Wandsbeker Zollstrasse 95"


@pytest.mark.django_db
def test_fire_plan_external_identifier_address_change_is_update_but_address_identity_change_is_add(
    context, sanitizer_stub
):
    actor, department = context
    external: dict[str, object] = {
        "external_identifier": "PLAN-123",
        "object_name": "Plan",
        "address": "Old 1",
        "postal_code": "",
        "city": "",
        "longitude": "",
        "latitude": "",
    }
    apply_preview(
        actor=actor,
        batch_id=create_single_preview(
            actor=actor,
            department=department,
            domain=ImportBatch.Domain.FIRE_PLANS,
            values=external,
            pdf_bytes=b"same-pdf",
        ).id,
    )
    assert (
        create_single_preview(
            actor=actor,
            department=department,
            domain=ImportBatch.Domain.FIRE_PLANS,
            values=external | {"address": "New 1"},
            pdf_bytes=b"same-pdf",
        ).update_count
        == 1
    )
    address_identity = external | {"external_identifier": "", "address": "Address 1"}
    apply_preview(
        actor=actor,
        batch_id=create_single_preview(
            actor=actor,
            department=department,
            domain=ImportBatch.Domain.FIRE_PLANS,
            values=address_identity,
            pdf_bytes=b"same-pdf",
        ).id,
    )
    changed_address = create_single_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.FIRE_PLANS,
        values=address_identity | {"address": "Address 2"},
        pdf_bytes=b"same-pdf",
    )
    assert (changed_address.add_count, changed_address.update_count) == (1, 0)


@pytest.mark.django_db
def test_disabled_klgv_feature_still_prepares_normal_publication_scope(context, sanitizer_stub):
    actor, department = context
    source_pdf = b"test-klgv-pdf"
    single = create_single_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.KLGV_PLANS,
        values={
            "external_identifier": "KLGV-1",
            "object_name": "Plan",
            "address": "Garden 1",
            "postal_code": "22041",
            "city": "Hamburg",
        },
        pdf_bytes=source_pdf,
    )
    apply_preview(actor=actor, batch_id=single.id)
    plan = KlgvPlan.objects.get(department=department, external_identifier="KLGV-1")
    assert plan.source_pdf_sha256 == hashlib.sha256(source_pdf).hexdigest()
    assert (
        DatasetScopeState.objects.get(
            department=department, dataset_type_code="department_klgv_plans"
        ).source_revision
        == 1
    )


@pytest.mark.django_db
def test_disabled_klgv_apply_preview_completes_without_server_error(context, sanitizer_stub):
    actor, department = context
    batch = create_single_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.KLGV_PLANS,
        values={
            "external_identifier": "KLGV-disabled",
            "object_name": "Prepared plan",
            "address": "Garden 1",
            "postal_code": "22041",
            "city": "Hamburg",
        },
        pdf_bytes=b"test-klgv-disabled-pdf",
    )

    client = Client()
    client.force_login(actor)
    response = client.post(reverse("ingestion-preview", args=(department.id, batch.id)))

    assert response.status_code == 302
    batch.refresh_from_db()
    assert batch.status == batch.Status.APPLIED
    assert (
        KlgvPlan.objects.filter(department=department, external_identifier="KLGV-disabled").count()
        == 1
    )
    assert (
        DatasetScopeState.objects.get(
            department=department, dataset_type_code="department_klgv_plans"
        ).source_revision
        == 1
    )


@pytest.mark.django_db
def test_personnel_repeat_is_semantic_noop_for_manual_and_csv(context):
    actor, department = context
    station = Station.objects.create(department=department, name="Home", short_code="HOM")
    values = {
        "personnel_number": "P-1",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": "ada@example.test",
        "incident_commander_eligible": True,
    }
    first = create_single_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.PERSONNEL,
        values=values,
        station=station,
    )
    apply_preview(actor=actor, batch_id=first.id)
    person = Person.objects.get(department=department, personnel_number="P-1")
    updated_at = person.updated_at
    scope = DatasetScopeState.objects.get(department=department, station=station)
    revision = scope.source_revision
    job_count = PublicationJob.objects.filter(department=department).count()
    for import_format, payload in (
        (
            ImportBatch.Format.CSV,
            b"personnel_number,first_name,last_name,home_station,incident_commander_eligible,email\n"
            b"P-1,Ada,Lovelace,HOM,true,ada@example.test\n",
        ),
    ):
        repeat = create_preview(
            actor=actor,
            department=department,
            domain=ImportBatch.Domain.PERSONNEL,
            import_format=import_format,
            import_mode=ImportBatch.Mode.UPSERT,
            filename="people",
            payload=payload,
            station=station,
        )
        assert (repeat.add_count, repeat.update_count, repeat.unchanged_count) == (0, 0, 1)
        apply_preview(actor=actor, batch_id=repeat.id)
    person.refresh_from_db()
    scope.refresh_from_db()
    assert person.updated_at == updated_at
    assert scope.source_revision == revision
    assert PublicationJob.objects.filter(department=department).count() == job_count


@pytest.mark.django_db
@pytest.mark.parametrize("domain", [ImportBatch.Domain.FIRE_PLANS, ImportBatch.Domain.KLGV_PLANS])
def test_identical_pdf_reimport_skips_sanitizer_and_noop_dirtying(
    context, sanitizer_stub, settings, domain
):
    actor, department = context
    if domain == ImportBatch.Domain.KLGV_PLANS:
        set_department_feature(
            actor=actor, department=department, feature_code="klgv_plans", enabled=True
        )
        values: dict[str, object] = {
            "external_identifier": "D-1",
            "object_name": "Plan",
            "address": "Garden 1",
            "postal_code": "22041",
            "city": "Hamburg",
        }
        code = "department_klgv_plans"
    else:
        values = {
            "external_identifier": "D-1",
            "object_name": "Plan",
            "address": "Road",
            "postal_code": "",
            "city": "",
            "longitude": "",
            "latitude": "",
        }
        code = "department_fire_plans"
    first = create_single_preview(
        actor=actor, department=department, domain=domain, values=values, pdf_bytes=b"pdf-one"
    )
    assert len(settings.INGESTION_TEST_SANITIZER_CALLS) == 1
    apply_preview(actor=actor, batch_id=first.id)
    scope = DatasetScopeState.objects.get(department=department, dataset_type_code=code)
    revision = scope.source_revision
    repeat = create_single_preview(
        actor=actor, department=department, domain=domain, values=values, pdf_bytes=b"pdf-one"
    )
    assert (repeat.add_count, repeat.update_count, repeat.unchanged_count) == (0, 0, 1)
    assert len(settings.INGESTION_TEST_SANITIZER_CALLS) == 1
    apply_preview(actor=actor, batch_id=repeat.id)
    scope.refresh_from_db()
    assert scope.source_revision == revision


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change",
    [
        {"first_name": "ADA"},
        {"last_name": "LOVELACE"},
        {"incident_commander_eligible": False},
    ],
)
def test_personnel_managed_field_changes_are_updates_and_stale_previews_fail(context, change):
    actor, department = context
    station = Station.objects.create(department=department, name="P", short_code="PER")
    values = {
        "personnel_number": "P-2",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": "ada@example.test",
        "incident_commander_eligible": True,
    }
    apply_preview(
        actor=actor,
        batch_id=create_single_preview(
            actor=actor,
            department=department,
            domain=ImportBatch.Domain.PERSONNEL,
            values=values,
            station=station,
        ).id,
    )
    candidate = create_single_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.PERSONNEL,
        values=values | change,
        station=station,
    )
    assert (candidate.add_count, candidate.update_count, candidate.unchanged_count) == (0, 1, 0)
    applied = apply_preview(actor=actor, batch_id=candidate.id)
    assert (applied.add_count, applied.update_count, applied.unchanged_count) == (0, 1, 0)
    stale = create_single_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.PERSONNEL,
        values=values | change,
        station=station,
    )
    person = Person.objects.get(department=department, personnel_number="P-2")
    person.first_name = "Changed"
    person.save(update_fields=("first_name", "updated_at"))
    with pytest.raises(ImportError, match="re-preview"):
        apply_preview(actor=actor, batch_id=stale.id)
    assert PersonnelStationAssignment.objects.filter(person=person, ended_at__isnull=True).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("domain", [ImportBatch.Domain.FIRE_PLANS, ImportBatch.Domain.KLGV_PLANS])
def test_pdf_document_convergence_update_stale_zip_and_lifecycle_matrix(
    context, sanitizer_stub, settings, domain
):
    actor, department = context
    model: type[FirePlan] | type[KlgvPlan]
    if domain == ImportBatch.Domain.KLGV_PLANS:
        set_department_feature(
            actor=actor, department=department, feature_code="klgv_plans", enabled=True
        )
        values: dict[str, object] = {
            "external_identifier": "M-1",
            "object_name": "Plan",
            "address": "Garden 1",
            "postal_code": "22041",
            "city": "Hamburg",
        }
        changed_values = values | {"object_name": "Renamed", "address": "Garden 2"}
        model, code = KlgvPlan, "department_klgv_plans"
        manifest = (
            "external_identifier,filename,object_name,address,postal_code,city,"
            "longitude,latitude,action\nM-1,same.pdf,Plan,Garden 1,22041,Hamburg,,,upsert\n"
        )
    else:
        values = {
            "external_identifier": "M-1",
            "object_name": "Plan",
            "address": "Road",
            "postal_code": "1",
            "city": "Town",
            "longitude": "",
            "latitude": "",
        }
        changed_values = values | {
            "object_name": "Renamed",
            "address": "New road",
            "postal_code": "2",
            "city": "Elsewhere",
        }
        model, code = FirePlan, "department_fire_plans"
        manifest = (
            "external_identifier,filename,object_name,address,postal_code,city,longitude,latitude,fsd_location,bmz_location,rwa_info,action\n"
            "M-1,same.pdf,Plan,Road,1,Town,,,upsert\n"
        )
    first = create_single_preview(
        actor=actor, department=department, domain=domain, values=values, pdf_bytes=b"one"
    )
    assert first.add_count == 1
    apply_preview(actor=actor, batch_id=first.id)
    document = model.objects.get(department=department, external_identifier="M-1")
    scope = DatasetScopeState.objects.get(department=department, dataset_type_code=code)
    revision, updated_at, jobs = (
        scope.source_revision,
        document.updated_at,
        PublicationJob.objects.filter(department=department).count(),
    )
    zip_repeat = create_preview(
        actor=actor,
        department=department,
        domain=domain,
        import_format="zip",
        import_mode="upsert",
        filename="same.zip",
        payload=pdf_package(manifest, "same.pdf", b"one", domain=domain),
    )
    assert (zip_repeat.update_count, zip_repeat.unchanged_count) == (0, 1)
    apply_preview(actor=actor, batch_id=zip_repeat.id)
    document.refresh_from_db()
    scope.refresh_from_db()
    assert (
        document.updated_at,
        scope.source_revision,
        PublicationJob.objects.filter(department=department).count(),
    ) == (updated_at, revision, jobs)
    metadata = create_single_preview(
        actor=actor, department=department, domain=domain, values=changed_values, pdf_bytes=b"one"
    )
    assert metadata.update_count == 1
    assert metadata.validation_summary["updates"]
    review_key = str(metadata.validation_summary["review_items"][0]["key"])
    set_review_decision(actor=actor, batch_id=metadata.id, key=review_key, decision="approved")
    assert apply_preview(actor=actor, batch_id=metadata.id).update_count == 1
    replacement = create_single_preview(
        actor=actor, department=department, domain=domain, values=changed_values, pdf_bytes=b"two"
    )
    assert replacement.update_count == 1
    assert len(settings.INGESTION_TEST_SANITIZER_CALLS) == 2
    review_key = str(replacement.validation_summary["review_items"][0]["key"])
    set_review_decision(actor=actor, batch_id=replacement.id, key=review_key, decision="approved")
    apply_preview(actor=actor, batch_id=replacement.id)
    stale = create_single_preview(
        actor=actor, department=department, domain=domain, values=changed_values, pdf_bytes=b"two"
    )
    document.refresh_from_db()
    document.active = False
    document.save(update_fields=("active", "updated_at"))
    with pytest.raises(ImportError, match="re-preview"):
        apply_preview(actor=actor, batch_id=stale.id)
    document.refresh_from_db()
    scope.refresh_from_db()
    before_revision, before_jobs, before_updated = (
        scope.source_revision,
        PublicationJob.objects.filter(department=department).count(),
        document.updated_at,
    )
    if domain == ImportBatch.Domain.KLGV_PLANS:
        assert isinstance(document, KlgvPlan)
        set_klgv_plan_active(actor=actor, klgv_plan=document, active=False)
    else:
        set_fire_plan_active(actor=actor, fire_plan=document, active=False)
    document.refresh_from_db()
    scope.refresh_from_db()
    assert (
        document.updated_at,
        scope.source_revision,
        PublicationJob.objects.filter(department=department).count(),
    ) == (before_updated, before_revision, before_jobs)
    if domain == ImportBatch.Domain.KLGV_PLANS:
        assert isinstance(document, KlgvPlan)
        set_klgv_plan_active(actor=actor, klgv_plan=document, active=True)
        set_klgv_plan_active(actor=actor, klgv_plan=document, active=True)
    else:
        set_fire_plan_active(actor=actor, fire_plan=document, active=True)
        set_fire_plan_active(actor=actor, fire_plan=document, active=True)


@pytest.mark.django_db
@pytest.mark.parametrize("domain", [ImportBatch.Domain.FIRE_PLANS, ImportBatch.Domain.KLGV_PLANS])
def test_pdf_zip_omission_and_lifecycle_noops_have_no_side_effects(
    context, sanitizer_stub, settings, domain
):
    actor, department = context
    model: type[FirePlan] | type[KlgvPlan]
    if domain == ImportBatch.Domain.KLGV_PLANS:
        set_department_feature(
            actor=actor, department=department, feature_code="klgv_plans", enabled=True
        )

        def values(identifier):
            return {
                "external_identifier": identifier,
                "object_name": identifier,
                "address": "Garden 1",
                "postal_code": "22041",
                "city": "Hamburg",
            }

        model, code = KlgvPlan, "department_klgv_plans"
        manifest = (
            "external_identifier,filename,object_name,address,postal_code,city,"
            "longitude,latitude,action\nA,a.pdf,A,Garden 1,22041,Hamburg,,,upsert\n"
        )
    else:

        def values(identifier):
            return {
                "external_identifier": identifier,
                "object_name": identifier,
                "address": "Road",
                "postal_code": "",
                "city": "",
                "longitude": "",
                "latitude": "",
            }

        model, code = FirePlan, "department_fire_plans"
        manifest = (
            "external_identifier,filename,object_name,address,postal_code,city,longitude,latitude,fsd_location,bmz_location,rwa_info,action\n"
            "A,a.pdf,A,Road,,,,,upsert\n"
        )
    for identifier in ("A", "B"):
        apply_preview(
            actor=actor,
            batch_id=create_single_preview(
                actor=actor,
                department=department,
                domain=domain,
                values=values(identifier),
                pdf_bytes=identifier.encode(),
            ).id,
        )
    omitted = model.objects.get(department=department, external_identifier="B")
    scope = DatasetScopeState.objects.get(department=department, dataset_type_code=code)
    omitted_updated, revision, jobs, calls = (
        omitted.updated_at,
        scope.source_revision,
        PublicationJob.objects.filter(department=department).count(),
        len(settings.INGESTION_TEST_SANITIZER_CALLS),
    )
    only_a = create_preview(
        actor=actor,
        department=department,
        domain=domain,
        import_format="zip",
        import_mode="upsert",
        filename="only-a.zip",
        payload=pdf_package(manifest, "a.pdf", b"A", domain=domain),
    )
    assert (only_a.deactivate_count, only_a.unchanged_count) == (0, 1)
    apply_preview(actor=actor, batch_id=only_a.id)
    omitted.refresh_from_db()
    scope.refresh_from_db()
    assert (
        omitted.active,
        omitted.updated_at,
        scope.source_revision,
        PublicationJob.objects.filter(department=department).count(),
        len(settings.INGESTION_TEST_SANITIZER_CALLS),
    ) == (True, omitted_updated, revision, jobs, calls)
    if domain == ImportBatch.Domain.KLGV_PLANS:
        assert isinstance(omitted, KlgvPlan)
        set_klgv_plan_active(actor=actor, klgv_plan=omitted, active=False)
    else:
        assert isinstance(omitted, FirePlan)
        set_fire_plan_active(actor=actor, fire_plan=omitted, active=False)
    omitted.refresh_from_db()
    scope.refresh_from_db()
    after_deactivate = (
        omitted.updated_at,
        scope.source_revision,
        PublicationJob.objects.filter(department=department).count(),
    )
    if domain == ImportBatch.Domain.KLGV_PLANS:
        assert isinstance(omitted, KlgvPlan)
        set_klgv_plan_active(actor=actor, klgv_plan=omitted, active=False)
        set_klgv_plan_active(actor=actor, klgv_plan=omitted, active=True)
    else:
        set_fire_plan_active(actor=actor, fire_plan=omitted, active=False)
        set_fire_plan_active(actor=actor, fire_plan=omitted, active=True)
    omitted.refresh_from_db()
    scope.refresh_from_db()
    assert (
        omitted.updated_at,
        scope.source_revision,
        PublicationJob.objects.filter(department=department).count(),
    ) != after_deactivate
    after_activate = (
        omitted.updated_at,
        scope.source_revision,
        PublicationJob.objects.filter(department=department).count(),
    )
    if domain == ImportBatch.Domain.KLGV_PLANS:
        assert isinstance(omitted, KlgvPlan)
        set_klgv_plan_active(actor=actor, klgv_plan=omitted, active=True)
    else:
        set_fire_plan_active(actor=actor, fire_plan=omitted, active=True)
    omitted.refresh_from_db()
    scope.refresh_from_db()
    assert (
        omitted.updated_at,
        scope.source_revision,
        PublicationJob.objects.filter(department=department).count(),
    ) == after_activate


@pytest.mark.django_db
def test_large_hydrant_import_chunks_are_atomic_and_dirty_once(context, monkeypatch):
    actor, department = context
    monkeypatch.setattr("apps.ingestion.services._INGESTION_BULK_BATCH_SIZE", 3)
    rows = [f"H-{i},{8.0 + i / 1000},50.0,wet,100,ACTIVE" for i in range(10)]
    batch = create_preview(
        actor=actor,
        department=department,
        domain="hydrants",
        import_format="csv",
        import_mode="merge",
        filename="h.csv",
        payload=hydrant_csv(*rows),
    )
    assert (batch.add_count, batch.update_count, batch.unchanged_count) == (10, 0, 0)
    apply_preview(actor=actor, batch_id=batch.id)
    assert Hydrant.objects.filter(department=department).count() == 10
    scope = DatasetScopeState.objects.get(
        department=department, dataset_type_code="department_hydrants"
    )
    assert scope.source_revision == 1


@pytest.mark.django_db
def test_preview_bounds_update_details_and_reports_truncation(context, settings):
    actor, department = context
    settings.MAX_IMPORT_VALIDATION_ERRORS = 2
    for i in range(5):
        Hydrant.objects.create(
            department=department,
            external_identifier=f"H-{i}",
            geometry=Point(8.0, 50.0, srid=4326),
            status="ACTIVE",
        )
    rows = [f"H-{i},{8.0 + i / 1000},50.0,wet,{100 + i},ACTIVE" for i in range(5)]
    batch = create_preview(
        actor=actor,
        department=department,
        domain="hydrants",
        import_format="csv",
        import_mode="merge",
        filename="h.csv",
        payload=hydrant_csv(*rows),
    )
    assert batch.update_count == 5
    assert len(batch.validation_summary["updates"]) == 2
    assert batch.validation_summary["updates_truncated"] is True


@pytest.mark.django_db
def test_multiple_fire_plan_batches_coalesce_into_one_publication_job(context, sanitizer_stub):
    actor, department = context
    for identifier in ("FP-A", "FP-B", "FP-C"):
        apply_preview(
            actor=actor,
            batch_id=create_single_preview(
                actor=actor,
                department=department,
                domain=ImportBatch.Domain.FIRE_PLANS,
                values={
                    "external_identifier": identifier,
                    "object_name": identifier,
                    "address": "Road",
                    "postal_code": "",
                    "city": "",
                    "longitude": "",
                    "latitude": "",
                },
                pdf_bytes=identifier.encode(),
            ).id,
        )
    pending = PublicationJob.objects.filter(
        department=department,
        dataset_type_code="department_fire_plans",
        status__in=(PublicationJob.Status.PENDING, PublicationJob.Status.RUNNING),
    )
    assert pending.count() == 1
    assert pending.get().source_revision == 3
    assert FirePlan.objects.filter(department=department).count() == 3
