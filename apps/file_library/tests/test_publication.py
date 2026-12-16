# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# ruff: noqa: F811
import base64
import hashlib
import hmac
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from cryptography.hazmat.primitives import keywrap
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, close_old_connections, transaction
from django.urls import reverse
from django.utils import timezone

from apps.assignments.models import TabletVehicleAssignment
from apps.audit.models import AuditEvent
from apps.file_library import services
from apps.file_library.models import Content, PublicationContent
from apps.file_library.publication import (
    FileLibraryAdapter,
    initialize_missing_libraries,
    publish_now,
    scope_kwargs,
)
from apps.file_library.reconciliation import reconcile_orphans
from apps.file_library.tests.test_libraries import (  # noqa: F401
    library_for,
    pdf,
    pdf_pipeline,
    scope,
)
from apps.organizations.models import Station, Vehicle
from apps.publications.builders import PublicationBuildError
from apps.publications.document_v2 import process_next_generation_key_grant
from apps.publications.hpke import (
    DocumentGenerationHPKEContext,
    hpke_open,
    serialize_p256_public_key,
)
from apps.publications.manifests import canonical_manifest_payload, manifest_publications
from apps.publications.models import (
    DatasetPublication,
    DatasetScopeState,
    DocumentArtifact,
    DocumentGenerationKeyGrant,
    DocumentGenerationManifest,
    PublicationJob,
)
from apps.publications.retention import run_publication_retention
from apps.publications.services import (
    build_claimed_job,
    claim_next_job,
    process_next_job,
    request_rebuild,
)
from apps.tablets.models import AppInstallation, Tablet
from apps.tablets.services import generate_credential

# Real commits are requested explicitly by lifecycle and concurrency tests below.
pytestmark = pytest.mark.django_db


@pytest.fixture
def crypto(settings, tmp_path):
    (tmp_path / "kek").write_bytes(base64.b64encode(b"a" * 32))
    (tmp_path / "signing").write_bytes(b"b" * 32)
    key = Ed25519PrivateKey.from_private_bytes(b"b" * 32).public_key()
    (tmp_path / "ring.json").write_text(
        json.dumps({"keys": {"1": base64.b64encode(key.public_bytes_raw()).decode()}})
    )
    settings.PUBLICATION_ARTIFACT_ROOT = tmp_path / "artifacts"
    settings.PUBLICATION_ARTIFACT_TEMP_ROOT = tmp_path / "artifact-temp"
    settings.PUBLICATION_KEK_CREDENTIAL_PATH = tmp_path / "kek"
    settings.PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH = tmp_path / "signing"
    settings.PUBLICATION_SIGNING_PUBLIC_KEY_RING_CREDENTIAL_PATH = tmp_path / "ring.json"
    settings.PUBLICATION_SIGNING_KEY_VERSION = "1"
    settings.PUBLICATION_KEK_VERSION = "1"
    return key


def publish(actor, library):
    publish_now(actor=actor, library_id=library.id)
    job = process_next_job()
    assert job is not None
    assert job.status == "SUCCEEDED", (job.error_message, job.status)
    assert job.build_publication is not None
    return job.build_publication


@pytest.mark.parametrize("station_scope", [False, True])
def test_scheduled_file_publication_detail_offers_build_now(client, scope, station_scope):
    actor = scope[1] if station_scope else scope[0]
    library = (
        services.get_library(actor, station_id=scope[5].id) if station_scope else library_for(scope)
    )
    services.create_folder(actor=actor, library_id=library.id, name="Guides")
    job = PublicationJob.objects.get(**scope_kwargs(library), status="PENDING")
    assert job.build_publication is not None
    assert job.build_publication.status == "STAGED"
    client.force_login(actor)

    response = client.get(reverse("publications-scope-detail", args=(job.scope_state_id,)))

    assert response.status_code == 200
    assert response.context["row"]["actions"]["build_now"]


def test_empty_scheduled_and_manual_libraries(scope, crypto):
    initialize_missing_libraries()
    assert (
        DatasetScopeState.objects.filter(
            dataset_type_code__in=("department_files", "station_files")
        ).count()
        == 4
    )
    assert process_next_job() is None
    library = library_for(scope)
    generation = publish(scope[0], library)
    manifest = DocumentGenerationManifest.objects.get(publication=generation)
    assert manifest.payload["documents"] == manifest.payload["folders"] == []
    assert manifest.payload["source_revision"] == 0
    assert generation.artifact_path == "" and not DocumentArtifact.objects.exists()
    crypto.verify(bytes(manifest.signature), canonical_manifest_payload(manifest.payload))
    PublicationJob.objects.filter(status="PENDING").update(not_before=timezone.now())
    scheduled_job = process_next_job()
    assert scheduled_job is not None
    assert scheduled_job.status == "SUCCEEDED"


@pytest.mark.django_db(transaction=True)
def test_frozen_metadata_reuse_replacement_and_retention(scope, pdf_pipeline, crypto, settings):
    library = library_for(scope)
    common = dict(actor=scope[0], library_id=library.id)
    folder = services.create_folder(**common, name="Guides")
    doc = services.upload_pdf(**common, upload=pdf(), parent_id=folder.id)
    original = doc.content
    first = publish(scope[0], library)
    manifest = DocumentGenerationManifest.objects.get(publication=first)
    assert manifest.payload["folders"] == [
        {"id": str(folder.id), "name": "Guides", "parent_id": None}
    ]
    assert manifest.payload["documents"][0]["file"]["id"] == str(doc.id)
    crypto.verify(bytes(manifest.signature), canonical_manifest_payload(manifest.payload))
    artifact = DocumentArtifact.objects.get()
    services.edit_entry(**common, entry_id=doc.id, name="Renamed.pdf")
    second = publish(scope[0], library)
    assert DocumentArtifact.objects.count() == 1
    assert second.document_artifact_references.get().document_artifact_id == artifact.id
    services.upload_pdf(**common, upload=pdf(pages=2), replace_id=doc.id)
    third = publish(scope[0], library)
    assert not services.collect_content(original.id)
    services.delete_entry(**common, entry_id=folder.id)
    fourth = publish(scope[0], library)
    assert DocumentGenerationManifest.objects.get(publication=fourth).payload["documents"] == []
    result = run_publication_retention()
    assert result["obsoleted"] == 1
    first.refresh_from_db()
    assert first.status == "OBSOLETE"
    assert not PublicationContent.objects.filter(publication=first).exists()
    assert not services.collect_content(original.id)  # second still protects it
    services.rename_library(**common, name="New name")
    publish(scope[0], library)
    run_publication_retention()
    assert services.collect_content(original.id)
    assert not services.content_path(original).exists()
    assert not (settings.PUBLICATION_ARTIFACT_ROOT / artifact.artifact_path).exists()
    library.refresh_from_db()
    assert library.usage_bytes == 0
    assert third.document_artifact_references.exists()

    from apps.privacy.management.commands.verify_firedash_recovery import verify_assets

    verify_assets()


@pytest.mark.parametrize(
    "field, error",
    [
        ("missing_file_name", "Signed file metadata is invalid"),
        ("file_name", "Signed file metadata is invalid"),
        ("library_name", "Signed file library metadata is invalid"),
        ("folder_name", "Signed file library folder is invalid"),
    ],
)
def test_recovery_checks_retained_deliverable_library(
    scope, pdf_pipeline, crypto, monkeypatch, field, error
):
    from apps.privacy.management.commands.verify_firedash_recovery import verify_assets

    library = library_for(scope)
    common = dict(actor=scope[0], library_id=library.id)
    folder = services.create_folder(**common, name="Guides")
    doc = services.upload_pdf(**common, upload=pdf(), parent_id=folder.id)
    retained = publish(scope[0], library)
    services.edit_entry(**common, entry_id=doc.id, name="Current.pdf")
    current = publish(scope[0], library)
    retained.refresh_from_db()
    assert retained.status == "SUPERSEDED" and current.status == "PUBLISHED"
    # Both generations must satisfy the signed wire contract. The retained
    # one still shares the scope's delivery entitlement after supersession.
    checked = []
    validate = FileLibraryAdapter.validate_frozen_library

    def check(self, publication, payload, *, operational):
        if operational:
            checked.append(publication.id)
        validate(self, publication, payload, operational=operational)

    monkeypatch.setattr(FileLibraryAdapter, "validate_frozen_library", check)
    verify_assets()
    assert set(checked) == {retained.id, current.id}

    publication_from_db = DatasetPublication.from_db
    manifest_from_db = DocumentGenerationManifest.from_db

    def set_empty_name(payload, document):
        if field == "library_name":
            payload["library"]["name"] = ""
        elif field == "folder_name":
            payload["folders"][0]["name"] = ""
        else:
            document["name"] = ""

    def incompatible_frozen_metadata(cls, db, field_names, values):
        row = publication_from_db(db, field_names, values)
        if row.pk == retained.id and field != "missing_file_name":
            snapshot = row.source_snapshot
            assert isinstance(snapshot, dict)
            set_empty_name(snapshot, snapshot["documents"][0])
        return row

    def incompatible_wire(cls, db, field_names, values):
        row = manifest_from_db(db, field_names, values)
        if row.publication_id == retained.id:
            document = row.payload["documents"][0]["file"]
            if field == "missing_file_name":
                del document["name"]
            else:
                set_empty_name(row.payload, document)
            row.signature = Ed25519PrivateKey.from_private_bytes(b"b" * 32).sign(
                canonical_manifest_payload(row.payload)
            )
        return row

    monkeypatch.setattr(DatasetPublication, "from_db", classmethod(incompatible_frozen_metadata))
    monkeypatch.setattr(DocumentGenerationManifest, "from_db", classmethod(incompatible_wire))
    with pytest.raises(PublicationBuildError, match=error):
        verify_assets()


@pytest.mark.parametrize("size", [1, 0, -1])
def test_file_library_wire_requires_positive_file_size(size):
    adapter = FileLibraryAdapter()
    metadata = {
        "id": "11111111-1111-1111-1111-111111111111",
        "name": "Guide.pdf",
        "folder_id": None,
        "size_bytes": size,
        "sha256": "a" * 64,
    }
    if size == 1:
        adapter.validate_delivery_metadata(metadata)
    else:
        with pytest.raises(PublicationBuildError, match="Signed file metadata is invalid"):
            adapter.validate_delivery_metadata(metadata)


def test_recovery_rejects_cross_tenant_library_pin(scope, pdf_pipeline, crypto, monkeypatch):
    from apps.privacy.management.commands.verify_firedash_recovery import verify_assets

    library = library_for(scope)
    foreign = services.get_library(scope[2], department_id=scope[4].id)
    services.upload_pdf(actor=scope[0], library_id=library.id, upload=pdf())
    publish(scope[0], library)
    verify_assets()

    from_db = Content.from_db

    def foreign_pin(cls, db, field_names, values):
        row = from_db(db, field_names, values)
        row.library_id = foreign.id
        return row

    monkeypatch.setattr(Content, "from_db", classmethod(foreign_pin))
    with pytest.raises(PublicationBuildError, match="Frozen library content is invalid"):
        verify_assets()


def test_department_admin_deletion_preserves_published_station_content(scope, pdf_pipeline, crypto):
    admin, station_admin, _other, _department, _outside, station, _second = scope
    library = services.get_library(station_admin, station_id=station.id)
    document = services.upload_pdf(actor=station_admin, library_id=library.id, upload=pdf())
    content = document.content
    generation = publish(station_admin, library)

    services.delete_entry(actor=admin, library_id=library.id, entry_id=document.id)

    generation.refresh_from_db()
    assert generation.status == "PUBLISHED"
    assert not services.collect_content(content.id)


@pytest.mark.django_db(transaction=True)
def test_revision_race_and_failure_preserve_previous(scope, pdf_pipeline, crypto, monkeypatch):
    library = library_for(scope)
    common = dict(actor=scope[0], library_id=library.id)
    doc = services.upload_pdf(**common, upload=pdf())
    first = publish(scope[0], library)
    services.rename_library(**common, name="Second")
    publish_now(**common)
    job = claim_next_job()
    assert job is not None
    old = doc.content
    services.upload_pdf(**common, upload=pdf(pages=2), replace_id=doc.id)
    assert not services.collect_content(old.id)
    completed = build_claimed_job(job_id=job.id)
    assert completed.status == "OBSOLETE"
    assert (
        DatasetScopeState.objects.get(**scope_kwargs(library)).current_published_publication_id
        == first.id
    )
    from apps.publications import document_v2
    from apps.publications.builders import PublicationBuildError

    def fail(**kwargs):
        raise PublicationBuildError("test failure")

    monkeypatch.setattr(document_v2, "build_document_v2_generation", fail)
    failed_job = process_next_job()
    assert failed_job is not None
    assert failed_job.status == "FAILED"
    assert (
        DatasetScopeState.objects.get(**scope_kwargs(library)).current_published_publication_id
        == first.id
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("publisher", ["department", "station"])
def test_publication_permissions_and_ui(scope, client, crypto, publisher):
    library = library_for(scope)
    station_library = services.get_library(scope[1], station_id=scope[5].id)
    for actor, target in ((scope[2], station_library), (scope[1], library), (scope[2], library)):
        with pytest.raises(PermissionDenied):
            publish_now(actor=actor, library_id=target.id)
    from apps.publications.services import PublicationError

    # Library initialization already queued this scope. An explicit rebuild
    # must not rewrite that pending attempt, even for an authorized publisher.
    with pytest.raises(PublicationError, match="Rebuild unavailable"):
        request_rebuild(
            actor=scope[0], department=scope[3], station=scope[5], dataset_type_code="station_files"
        )
    with pytest.raises(PermissionDenied):
        request_rebuild(
            actor=scope[1],
            department=scope[3],
            station=scope[5],
            dataset_type_code="station_personnel",
        )
    actor = scope[0] if publisher == "department" else scope[1]
    client.force_login(actor)
    url = f"/files/{station_library.id}/"
    assert client.post(url, {"action": "publish"}).status_code == 302
    generation_job = process_next_job()
    assert generation_job is not None and generation_job.build_publication is not None
    generation = generation_job.build_publication
    assert generation.station_id == scope[5].id
    assert generation_job.requested_by_id == actor.id
    event = AuditEvent.objects.get(
        action="file_library.publish_requested", target_uuid=station_library.id
    )
    assert (event.actor_user_id, event.department_id, event.station_id) == (
        actor.id,
        scope[3].id,
        scope[5].id,
    )
    client.force_login(scope[0])
    assert (
        client.get(
            reverse("publications-scope-detail", args=[generation.scope_state_id])
        ).status_code
        == 200
    )


@pytest.mark.django_db(transaction=True)
def test_orphan_reconciliation_protects_committed_and_recent_files(scope, pdf_pipeline):
    library = library_for(scope)
    doc = services.upload_pdf(actor=scope[0], library_id=library.id, upload=pdf())
    path = services.content_path(doc.content)
    old = (timezone.now() - timedelta(days=10)).timestamp()
    os.utime(path, (old, old))
    orphan = path.parent / f"{uuid.uuid4()}.pdf"
    orphan.write_bytes(b"orphan")
    os.utime(orphan, (old, old))
    recent = path.parent / f"{uuid.uuid4()}.pdf"
    recent.write_bytes(b"recent")
    rolled_back = path.parent.parent / str(uuid.uuid4()) / f"{uuid.uuid4()}.pdf"
    rolled_back.parent.mkdir()
    rolled_back.write_bytes(b"rolled back library")
    os.utime(rolled_back, (old, old))
    assert reconcile_orphans(dry_run=True) == 2 and orphan.exists()
    assert reconcile_orphans() == 2
    assert reconcile_orphans() == 0 and path.exists() and recent.exists()


def installation_for(scope, settings):
    tablet = Tablet.objects.create(
        department=scope[3], display_name="Library tablet", status="ACTIVE"
    )
    vehicle = Vehicle.objects.create(department=scope[3], station=scope[5], display_name="Engine")
    TabletVehicleAssignment.objects.create(
        tablet=tablet, vehicle=vehicle, valid_from=timezone.now(), created_by=scope[0]
    )
    private = ec.generate_private_key(ec.SECP256R1())
    credential = generate_credential()
    install = AppInstallation.objects.create(
        tablet=tablet,
        installation_uuid=tablet.id,
        credential_hash=hmac.new(
            settings.SECRET_KEY.encode(), credential.encode(), hashlib.sha256
        ).hexdigest(),
        status="ACTIVE",
        app_version="1.0.0",
        adopted_app_version="1.0.0",
        app_version_seen_at=timezone.now(),
        hpke_public_key=serialize_p256_public_key(private.public_key()),
        hpke_ciphersuite="DHKEM(P-256,HKDF-SHA256)/HKDF-SHA256/AES-128-GCM",
        hpke_key_fingerprint="a" * 64,
        hpke_key_verified_at=timezone.now(),
        adopted_at=timezone.now(),
        authorization_valid_until=timezone.now() + timedelta(days=1),
    )
    return install, private, credential, vehicle


def assert_document_not_found(client, path, unknown_path, **headers):
    problems = []
    for candidate in (path, unknown_path):
        response = client.get(candidate, **headers)
        assert response.status_code == 404
        assert response["Content-Type"] == "application/problem+json"
        assert response["Cache-Control"] == "no-store, private"
        assert "X-Accel-Redirect" not in response
        assert "ETag" not in response
        problem = response.json()
        assert problem["code"] == "not_found"
        problem.pop("request_id")
        problems.append(problem)
    assert problems[0] == problems[1]


@pytest.mark.django_db(transaction=True)
def test_station_manifest_crypto_and_reassignment(scope, pdf_pipeline, crypto, settings, client):
    install, private, credential, vehicle = installation_for(scope, settings)
    department_library = library_for(scope)
    department_generation = publish(scope[0], department_library)
    library = services.get_library(scope[1], station_id=scope[5].id)
    services.upload_pdf(actor=scope[1], library_id=library.id, upload=pdf())
    generation = publish(scope[1], library)
    _, _, discovered = manifest_publications(installation=install)
    assert {p.pk for p in discovered} == {generation.pk, department_generation.pk}
    url = f"/api/v1/tablet/document-generations/{generation.id}/manifest"
    auth = {"HTTP_AUTHORIZATION": f"Bearer {credential}"}
    from apps.publications.manifests import request_manifest
    from apps.publications.worker_grants import process_next_signed_manifest

    request_manifest(installation=install)
    process_next_signed_manifest()
    complete = client.get("/api/v1/tablet/manifest", **auth)
    assert complete.status_code == 200
    descriptors = {entry["type"]: entry for entry in complete.json()["datasets"]}
    assert set(descriptors) == {"department_files", "station_files"}
    assert all(
        entry["required"] and entry["artifact_format"] == "document-manifest-v2"
        for entry in descriptors.values()
    )
    assert descriptors["station_files"]["scope"]["station_id"] == str(scope[5].id)
    assert client.get(url, **auth).status_code == 202
    assert process_next_generation_key_grant().status == "READY"
    response = client.get(url, **auth)
    assert response.status_code == 200
    payload = response.json()
    grant = payload["generation_key_grant"]
    context = DocumentGenerationHPKEContext.from_wire(grant["info"])
    assert context.station_id == scope[5].id
    key = hpke_open(
        encapsulated_key=base64.b64decode(grant["encapsulated_key"]),
        ciphertext=base64.b64decode(grant["wrapped_generation_key"]),
        recipient_private_key=private,
        context=context,
    )
    document = payload["documents"][0]
    cek = keywrap.aes_key_unwrap(key, base64.b64decode(document["generation_wrapped_cek"]))
    artifact = DocumentArtifact.objects.get(pk=document["artifact_id"])
    ciphertext = (settings.PUBLICATION_ARTIFACT_ROOT / artifact.artifact_path).read_bytes()
    assert hashlib.sha256(ciphertext).hexdigest() == document["ciphertext_sha256"]
    plaintext = AESGCM(cek).decrypt(base64.b64decode(document["nonce"]), ciphertext, None)
    assert hashlib.sha256(plaintext).hexdigest() == document["sanitized_pdf_sha256"]
    assert client.get(document["download_path"], **auth).status_code == 200
    services.rename_library(actor=scope[1], library_id=library.id, name="Updated")
    publish(scope[1], library)
    assert client.get(url, **auth).status_code == 200  # retained history
    vehicle.station = scope[6]
    vehicle.save(update_fields=("station",))
    unknown_generation = str(uuid.uuid4())
    assert_document_not_found(
        client, url, url.replace(str(generation.id), unknown_generation), **auth
    )
    download = document["download_path"]
    assert_document_not_found(
        client,
        download,
        download.replace(str(generation.id), unknown_generation),
        HTTP_IF_NONE_MATCH=f'"{artifact.ciphertext_sha256}"',
        **auth,
    )
    assert list(
        DocumentGenerationKeyGrant.objects.filter(app_installation=install).values_list(
            "publication_id", "status"
        )
    ) == [(generation.id, DocumentGenerationKeyGrant.Status.READY)]
    install.authorization_valid_until = timezone.now() - timedelta(seconds=1)
    install.save(update_fields=("authorization_valid_until",))
    assert client.get(url, **auth).status_code in {401, 403}


@pytest.mark.parametrize("department_scope", [True, False])
@pytest.mark.django_db(transaction=True)
def test_both_file_scopes_deliver_signed_individual_pdfs_and_authoritative_empty(
    scope, pdf_pipeline, crypto, settings, client, department_scope
):
    from apps.publications.manifests import request_manifest
    from apps.publications.worker_grants import process_next_signed_manifest

    installation, private, credential, _vehicle = installation_for(scope, settings)
    actor = scope[0] if department_scope else scope[1]
    library = (
        library_for(scope)
        if department_scope
        else services.get_library(actor, station_id=scope[5].id)
    )
    services.rename_library(actor=actor, library_id=library.id, name="Operational manuals")
    folder = services.create_folder(actor=actor, library_id=library.id, name="Guides")
    document = services.upload_pdf(
        actor=actor, library_id=library.id, upload=pdf(), parent_id=folder.id
    )
    generation = publish(actor, library)
    frozen = DocumentGenerationManifest.objects.get(publication=generation)
    assert frozen.payload["library"]["name"] == "Operational manuals"
    assert frozen.payload["library"]["id"] == str(library.id)
    assert frozen.payload["folders"] == [
        {"id": str(folder.id), "name": "Guides", "parent_id": None}
    ]
    assert generation.artifact_path == ""
    crypto.verify(bytes(frozen.signature), canonical_manifest_payload(frozen.payload))
    request_manifest(installation=installation)
    process_next_signed_manifest()
    auth = {"HTTP_AUTHORIZATION": f"Bearer {credential}"}
    complete = client.get("/api/v1/tablet/manifest", **auth).json()
    descriptor = next(
        entry for entry in complete["datasets"] if entry["publication_id"] == str(generation.id)
    )
    assert descriptor["schema_version"] == 2 and descriptor["required"] is True
    assert descriptor["scope"]["type"] == ("DEPARTMENT" if department_scope else "STATION")
    url = descriptor["manifest_url"]
    pending = client.get(url, **auth)
    assert pending.status_code == 202
    assert pending["Retry-After"] == "5"
    assert process_next_generation_key_grant().status == "READY"
    response = client.get(url, HTTP_IF_NONE_MATCH='"ignored"', **auth)
    assert response.status_code == 200 and "ETag" not in response
    delivered = response.json()
    grant = delivered["generation_key_grant"]
    generation_key = hpke_open(
        encapsulated_key=base64.b64decode(grant["encapsulated_key"]),
        ciphertext=base64.b64decode(grant["wrapped_generation_key"]),
        recipient_private_key=private,
        context=DocumentGenerationHPKEContext.from_wire(grant["info"]),
    )
    envelope = delivered["documents"][0]
    assert envelope["file"]["id"] == str(document.id)
    assert envelope["file"]["folder_id"] == str(folder.id)
    cek = keywrap.aes_key_unwrap(
        generation_key, base64.b64decode(envelope["generation_wrapped_cek"])
    )
    artifact = DocumentArtifact.objects.get(pk=envelope["artifact_id"])
    ciphertext = (settings.PUBLICATION_ARTIFACT_ROOT / artifact.artifact_path).read_bytes()
    assert len(ciphertext) == envelope["ciphertext_size"]
    assert hashlib.sha256(ciphertext).hexdigest() == envelope["ciphertext_sha256"]
    plaintext = AESGCM(cek).decrypt(base64.b64decode(envelope["nonce"]), ciphertext, None)
    assert len(plaintext) == envelope["file"]["size_bytes"]
    assert hashlib.sha256(plaintext).hexdigest() == envelope["file"]["sha256"]
    download = client.get(envelope["download_path"], **auth)
    assert download.status_code == 200
    assert download["Content-Type"] == "application/octet-stream"
    assert download["ETag"] == f'"{envelope["ciphertext_sha256"]}"'
    cached = client.get(envelope["download_path"], HTTP_IF_NONE_MATCH=download["ETag"], **auth)
    assert cached.status_code == 304
    assert cached["ETag"] == download["ETag"]
    services.delete_entry(actor=actor, library_id=library.id, entry_id=folder.id)
    empty = publish(actor, library)
    payload = DocumentGenerationManifest.objects.get(publication=empty).payload
    assert payload["documents"] == payload["folders"] == []
    assert client.get(url, **auth).status_code == 200
    assert client.get(envelope["download_path"], **auth).status_code == 200
    empty_url = url.replace(str(generation.id), str(empty.id))
    assert client.get(empty_url, **auth).status_code == 202
    assert process_next_generation_key_grant().status == "READY"
    mismatched_path = envelope["download_path"].replace(str(generation.id), str(empty.id))
    assert_document_not_found(
        client,
        mismatched_path,
        mismatched_path.replace(str(artifact.id), str(uuid.uuid4())),
        HTTP_IF_NONE_MATCH=download["ETag"],
        **auth,
    )
    assert DocumentGenerationKeyGrant.objects.filter(app_installation=installation).count() == 2

    outside_station = Station.objects.create(department=scope[4], name="Outside", short_code="OUT")
    outside_scope = list(scope)
    outside_scope[0], outside_scope[3], outside_scope[5] = scope[2], scope[4], outside_station
    outside, _key, outside_credential, _vehicle = installation_for(outside_scope, settings)
    outsider = {"HTTP_AUTHORIZATION": f"Bearer {outside_credential}"}
    unknown_generation = str(uuid.uuid4())
    assert_document_not_found(
        client, url, url.replace(str(generation.id), unknown_generation), **outsider
    )
    assert_document_not_found(
        client,
        envelope["download_path"],
        envelope["download_path"].replace(str(generation.id), unknown_generation),
        HTTP_IF_NONE_MATCH=download["ETag"],
        **outsider,
    )
    assert not DocumentGenerationKeyGrant.objects.filter(app_installation=outside).exists()


def test_database_generation_guards(scope, pdf_pipeline, crypto):
    library = library_for(scope)
    doc = services.upload_pdf(actor=scope[0], library_id=library.id, upload=pdf())
    generation = publish(scope[0], library)
    artifact = generation.document_artifact_references.get().document_artifact
    for mutate in (
        lambda: PublicationContent.objects.filter(publication=generation).delete(),
        lambda: generation.document_artifact_references.all().delete(),
        lambda: DocumentArtifact.objects.filter(pk=artifact.pk).update(ciphertext_sha256="0" * 64),
        lambda: DocumentGenerationManifest.objects.filter(publication=generation).update(
            payload={}
        ),
        lambda: type(generation).objects.filter(pk=generation.pk).update(source_snapshot={}),
    ):
        with pytest.raises(DatabaseError), transaction.atomic():
            mutate()
    assert Content.objects.filter(pk=doc.content_id).exists()


@pytest.mark.parametrize("operation", ["replace", "delete"])
@pytest.mark.django_db(transaction=True)
def test_active_build_alone_protects_removed_content(scope, pdf_pipeline, crypto, operation):
    library = library_for(scope)
    common = dict(actor=scope[0], library_id=library.id)
    doc = services.upload_pdf(**common, upload=pdf())
    original = doc.content
    publish_now(**common)
    job = claim_next_job()
    assert job is not None
    if operation == "replace":
        services.upload_pdf(**common, upload=pdf(pages=2), replace_id=doc.id)
    else:
        services.delete_entry(**common, entry_id=doc.id)
    assert not services.collect_content(original.id)
    assert build_claimed_job(job_id=job.id).status == "OBSOLETE"
    assert services.collect_content(original.id)
    rebuilt_job = process_next_job()
    assert rebuilt_job is not None
    assert rebuilt_job.status == "SUCCEEDED"


@pytest.mark.django_db(transaction=True)
def test_identical_pdf_bytes_do_not_reuse_cross_document_or_scope(scope, pdf_pipeline, crypto):
    library = library_for(scope)
    data = pdf().read()
    docs = [
        services.upload_pdf(
            actor=scope[0], library_id=library.id, upload=SimpleUploadedFile(name, data)
        )
        for name in ("one.pdf", "two.pdf")
    ]
    generation = publish(scope[0], library)
    station_library = services.get_library(scope[1], station_id=scope[5].id)
    station_doc = services.upload_pdf(
        actor=scope[1], library_id=station_library.id, upload=SimpleUploadedFile("one.pdf", data)
    )
    station_generation = publish(scope[1], station_library)
    artifacts = list(DocumentArtifact.objects.all())
    assert len(artifacts) == 3
    assert len({artifact.sanitized_pdf_sha256 for artifact in artifacts}) == 1
    assert len({artifact.ciphertext_sha256 for artifact in artifacts}) == 3
    assert {ref.canonical_document_id for ref in generation.document_artifact_references.all()} == {
        doc.id for doc in docs
    }
    assert (
        station_generation.document_artifact_references.get().canonical_document_id
        == station_doc.id
    )


@pytest.mark.django_db(transaction=True)
def test_reconciliation_serializes_with_uncommitted_promotion(scope, pdf_pipeline, monkeypatch):
    library = library_for(scope)
    promoted, cleanup_started, release = Event(), Event(), Event()
    original = services.storage.promote_to_accepted

    def promote(output, key):
        result = original(output, key)
        path = services.settings.REFERENCE_DATA_ACCEPTED_ROOT / key
        old = (timezone.now() - timedelta(days=10)).timestamp()
        os.utime(path, (old, old))
        promoted.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(services.storage, "promote_to_accepted", promote)

    def upload():
        close_old_connections()
        try:
            return services.upload_pdf(actor=scope[0], library_id=library.id, upload=pdf()).content
        finally:
            close_old_connections()

    def cleanup():
        close_old_connections()
        cleanup_started.set()
        try:
            return reconcile_orphans()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        uploading = pool.submit(upload)
        assert promoted.wait(10)
        collecting = pool.submit(cleanup)
        assert cleanup_started.wait(10)
        release.set()
        content = uploading.result(timeout=15)
        assert collecting.result(timeout=15) == 0
    assert services.content_path(content).exists()


@pytest.mark.django_db(transaction=True)
def test_claim_serializes_with_source_mutation(scope, pdf_pipeline, crypto, monkeypatch):
    library = library_for(scope)
    services.upload_pdf(actor=scope[0], library_id=library.id, upload=pdf())
    publish_now(actor=scope[0], library_id=library.id)
    from apps.file_library import publication

    original = publication.source_payload
    snapshot_read, edit_started, release = Event(), Event(), Event()

    def read(**kwargs):
        snapshot = original(**kwargs)
        if not snapshot_read.is_set():
            snapshot_read.set()
            assert release.wait(10)
        return snapshot

    monkeypatch.setattr(publication, "source_payload", read)

    def claim():
        close_old_connections()
        try:
            return claim_next_job()
        finally:
            close_old_connections()

    def edit():
        close_old_connections()
        edit_started.set()
        try:
            services.rename_library(
                actor=scope[0], library_id=library.id, name="Changed concurrently"
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claiming = pool.submit(claim)
        assert snapshot_read.wait(10)
        editing = pool.submit(edit)
        assert edit_started.wait(10)
        release.set()
        job = claiming.result(timeout=15)
        editing.result(timeout=15)
    assert job.build_publication.source_snapshot["library"]["name"] == "Documents"
    assert build_claimed_job(job_id=job.id).status == "OBSOLETE"


def test_station_withdrawal_denies_old_document_generations_after_reactivation(
    scope, crypto, pdf_pipeline, settings, client
):
    from apps.assignments.services import assign_tablet_vehicle
    from apps.authorization.models import StationAdminAssignment
    from apps.authorization.services import revoke_station_admin
    from apps.organizations.services import (
        activate_station,
        create_vehicle,
        deactivate_station,
        retire_station,
        retire_vehicle,
    )
    from apps.publications.document_v2 import request_generation_key_grant
    from apps.publications.manifests import ManifestError
    from apps.publications.restore import scopes_with_eligible_predecessor
    from apps.publications.services import (
        PublicationError,
        delete_publication,
        rollback_publication,
    )

    admin, station_admin, _, department, _, station, _ = scope
    library = services.get_library(station_admin, station_id=station.pk)
    document = services.upload_pdf(actor=station_admin, library_id=library.pk, upload=pdf())
    generation = publish(station_admin, library)
    installation, _, credential, vehicle = installation_for(scope, settings)
    initial_expiry = installation.authorization_valid_until
    grant = request_generation_key_grant(publication=generation, installation=installation)
    process_next_generation_key_grant()
    grant.refresh_from_db()
    assert grant.status == DocumentGenerationKeyGrant.Status.READY
    artifact = generation.document_artifact_references.get().document_artifact_id
    url = reverse("api-document-artifact-download", args=[generation.pk, artifact])
    auth = {"HTTP_AUTHORIZATION": f"Bearer {credential}"}
    assert client.get(url, **auth).status_code == 200

    # Resolve the assignment and administrator through the ordinary workflows.
    retire_vehicle(actor=admin, vehicle=vehicle)
    revoke_station_admin(
        actor=admin, assignment=StationAdminAssignment.objects.get(station=station)
    )
    deactivate_station(actor=admin, station=station)
    generation.refresh_from_db()
    grant.refresh_from_db()
    assert generation.status == "SUPERSEDED"
    assert grant.status == DocumentGenerationKeyGrant.Status.REVOKED
    assert generation.scope_state.current_published_publication_id is None
    blocked = client.get(url, **auth)
    assert blocked.status_code in (403, 404) and "X-Accel-Redirect" not in blocked

    activate_station(actor=admin, station=station)
    replacement = create_vehicle(
        actor=admin, department=department, station=station, display_name="Replacement"
    )
    assign_tablet_vehicle(actor=admin, tablet=installation.tablet, vehicle=replacement)
    request_rebuild(
        actor=admin, department=department, station=station, dataset_type_code="station_files"
    )
    fresh = process_next_job()
    assert fresh is not None and fresh.status == PublicationJob.Status.SUCCEEDED
    assert fresh.build_publication_id != generation.pk
    assert fresh.build_publication is not None
    with pytest.raises(ManifestError):
        request_generation_key_grant(publication=generation, installation=installation)
    assert scopes_with_eligible_predecessor([fresh.scope_state_id]) == set()
    with pytest.raises(PublicationError, match="withdrawn"):
        rollback_publication(actor=admin, publication=generation)
    with pytest.raises(PublicationError, match="no safe predecessor"):
        delete_publication(actor=admin, publication=fresh.build_publication)
    fresh.scope_state.refresh_from_db()
    assert fresh.scope_state.current_published_publication_id == fresh.build_publication_id

    request_rebuild(
        actor=admin, department=department, station=station, dataset_type_code="station_files"
    )
    latest = process_next_job()
    assert latest is not None and latest.status == PublicationJob.Status.SUCCEEDED
    assert latest.build_publication is not None
    assert scopes_with_eligible_predecessor([fresh.scope_state_id]) == {fresh.scope_state_id}
    delete_publication(actor=admin, publication=latest.build_publication)
    fresh.scope_state.refresh_from_db()
    assert fresh.scope_state.current_published_publication_id == fresh.build_publication_id
    generation.refresh_from_db()
    assert generation.status == "SUPERSEDED"

    retire_vehicle(actor=admin, vehicle=replacement)
    retire_station(actor=admin, station=station)
    assert library.entries.filter(pk=document.pk).exists()
    assert generation.document_artifact_references.filter(document_artifact_id=artifact).exists()
    installation.refresh_from_db()
    assert installation.authorization_valid_until == initial_expiry
    assert installation.status == AppInstallation.Status.ACTIVE
    with pytest.raises(ManifestError):
        request_generation_key_grant(publication=fresh.build_publication, installation=installation)
