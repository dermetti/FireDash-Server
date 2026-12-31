# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import base64
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, transaction
from django.test import Client, override_settings
from django.utils import timezone
from drf_spectacular.checks import schema_check
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from apps.accounts.models import User
from apps.assignments.models import TabletVehicleAssignment
from apps.audit.services import record_event
from apps.authorization.models import (
    ApiVersionCompatibilityPolicy,
    DepartmentMembership,
    SystemRole,
)
from apps.organizations.models import Department, Station, Vehicle
from apps.publications.hpke import HPKE_CIPHERSUITE, serialize_p256_public_key
from apps.publications.manifests import (
    ManifestError,
    canonical_manifest_payload,
    manifest_publications,
    manifest_response_etag,
    manifest_state_hash,
    request_dataset_key_grant,
    request_manifest,
)
from apps.publications.models import (
    DatasetKeyGrant,
    DatasetPublication,
    DatasetScopeState,
    DocumentGenerationKey,
    DocumentGenerationManifest,
    SignedManifest,
)
from apps.publications.worker_grants import process_next_signed_manifest
from apps.tablets.api import DownloadView, InstallationBearerAuthentication
from apps.tablets.domain_transition import (
    ACKNOWLEDGED,
    acknowledgement_counts,
    acknowledgement_events,
)
from apps.tablets.models import AppInstallation, Tablet
from apps.tablets.services import (
    activate_tablet,
    deactivate_tablet,
    generate_credential,
    verify_credential,
)


def test_credential_lookup_is_bounded_and_filtered(api_context, django_assert_num_queries):
    _, installation, credential, _ = api_context
    # Authentication itself is independent of endpoint lifecycle authorization.
    request = APIRequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {credential}")
    with django_assert_num_queries(1) as queries:
        principal, token = InstallationBearerAuthentication().authenticate(request)
    assert principal.installation.pk == installation.pk and token == credential
    sql = queries.captured_queries[0]["sql"]
    assert '"credential_hash" =' in sql and "LIMIT 2" in sql
    with connection.cursor() as cursor:
        indexes = connection.introspection.get_constraints(cursor, AppInstallation._meta.db_table)
    assert any(
        index["index"] and index["columns"] == ["credential_hash"] for index in indexes.values()
    )


def test_ambiguous_credential_fails_closed(api_context):
    from rest_framework.exceptions import AuthenticationFailed

    _, installation, credential, _ = api_context
    installation.pk = uuid.uuid4()
    installation.installation_uuid = uuid.uuid4()
    installation.status = AppInstallation.Status.REPLACED
    installation.save(force_insert=True)
    request = APIRequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {credential}")
    with pytest.raises(AuthenticationFailed):
        InstallationBearerAuthentication().authenticate(request)


def test_historical_credentials_do_not_require_table_scan(api_context, django_assert_num_queries):
    from rest_framework.exceptions import AuthenticationFailed

    _, installation, credential, _ = api_context
    current_pk = installation.pk
    for index in range(10):
        installation.pk = uuid.uuid4()
        installation.installation_uuid = uuid.uuid4()
        installation.status = AppInstallation.Status.REPLACED
        installation.credential_hash = hashlib.sha256(f"historical-{index}".encode()).hexdigest()
        installation.save(force_insert=True)
    auth = InstallationBearerAuthentication()
    with django_assert_num_queries(1):
        principal, _ = auth.authenticate(
            APIRequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {credential}")
        )
    assert principal.installation.pk == current_pk
    with django_assert_num_queries(1) as queries, pytest.raises(AuthenticationFailed):
        auth.authenticate(
            APIRequestFactory().get("/", HTTP_AUTHORIZATION="Bearer disposable-invalid")
        )
    assert '"credential_hash" =' in queries.captured_queries[0]["sql"]
    assert "LIMIT 2" in queries.captured_queries[0]["sql"]


@pytest.mark.parametrize("url", ["/api/v1/adoption/preview", "/api/v1/adoption/complete"])
def test_public_adoption_parser_is_bounded(client, url):
    response = client.post(url, b" " * (65536 + 1), content_type="application/json")
    assert response.status_code == 413
    assert b"request_too_large" in response.content
    assert client.post(url, "{}", content_type="application/json").status_code == 400


@pytest.fixture
def api_context(db):
    now = timezone.now()
    user = User.objects.create_user("api@example.test", "API User", "safe-password")
    department = Department.objects.create(name="API", short_code="API", created_by=user)
    DepartmentMembership.objects.create(user=user, department=department, created_by=user)
    station = Station.objects.create(department=department, name="Station", short_code="STA")
    vehicle = Vehicle.objects.create(
        department=department, station=station, display_name="Engine 1"
    )
    tablet = Tablet.objects.create(
        department=department, display_name="Tablet", status=Tablet.Status.ACTIVE
    )
    credential = generate_credential()
    key = ec.generate_private_key(ec.SECP256R1())
    installation = AppInstallation.objects.create(
        tablet=tablet,
        installation_uuid=tablet.id,
        credential_hash=hmac.new(
            settings.SECRET_KEY.encode(), credential.encode(), hashlib.sha256
        ).hexdigest(),
        status=AppInstallation.Status.ACTIVE,
        app_version="1.0.0",
        adopted_app_version="1.0.0",
        app_version_seen_at=now,
        hpke_public_key=serialize_p256_public_key(key.public_key()),
        hpke_ciphersuite=HPKE_CIPHERSUITE,
        hpke_key_fingerprint="a" * 64,
        hpke_key_verified_at=now,
        adopted_at=now,
        authorization_valid_until=now + timedelta(days=3),
    )
    TabletVehicleAssignment.objects.create(
        tablet=tablet, vehicle=vehicle, valid_from=now, created_by=user
    )
    scope = DatasetScopeState.objects.create(
        department=department, dataset_type_code="department_hydrants", source_revision=1
    )
    pub_id = uuid.uuid4()
    publication = DatasetPublication.objects.create(
        id=pub_id,
        department=department,
        dataset_type_code="department_hydrants",
        scope_state=scope,
        version_number=1,
        schema_version=1,
        source_revision=1,
        status=DatasetPublication.Status.PUBLISHED,
        artifact_ready=True,
        artifact_status=DatasetPublication.ArtifactStatus.READY,
        artifact_path=f"{department.id}/{pub_id}/artifact.bin",
        artifact_size=12,
        artifact_sha256="b" * 64,
        artifact_nonce=b"n" * 12,
        artifact_wrapped_cek=b"k" * 40,
        artifact_encryption_algorithm="AES-256-GCM",
        artifact_wrapping_algorithm="AES-KW-RFC3394",
        artifact_kek_version="1",
        artifact_signature=b"s" * 64,
        artifact_signature_algorithm="Ed25519",
        artifact_signing_key_version="1",
    )
    DatasetKeyGrant.objects.create(
        publication=publication,
        app_installation=installation,
        status=DatasetKeyGrant.Status.READY,
        hpke_ciphersuite=HPKE_CIPHERSUITE,
        hpke_encapsulated_key=b"e",
        hpke_wrapped_content_key=b"w",
    )
    return Client(), installation, credential, publication


def _authorization(credential):
    return {"HTTP_AUTHORIZATION": f"Bearer {credential}"}


def _storage(free=800_000_000, total=1_000_000_000):
    return {"free_storage_bytes": free, "total_storage_bytes": total}


@pytest.fixture
def report_transfer_keyring(tmp_path, settings):
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    path = tmp_path / "report-keys.json"
    path.write_text(json.dumps({"keys": {"test-1": pem}}), encoding="utf-8")
    settings.REPORT_TRANSFER_KEYRING_PATH = path
    settings.REPORT_TRANSFER_ACTIVE_KEY = "test-1"
    public_pem = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode("ascii")
    )
    public_path = tmp_path / "report-transfer-public-key"
    public_path.write_text(
        json.dumps({"kid": "test-1", "public_key_pem": public_pem}), encoding="ascii"
    )
    settings.REPORT_TRANSFER_PUBLIC_KEY_PATH = public_path


@pytest.mark.parametrize("retry_obsolete", [False, True])
def test_manifest_with_separated_report_credentials(
    api_context, tmp_path, monkeypatch, settings, report_transfer_keyring, retry_obsolete
):
    client, installation, credential, _ = api_context
    signing_path = tmp_path / "manifest-signing-key"
    signing_path.write_bytes(b"s" * 32)
    private_path = settings.REPORT_TRANSFER_KEYRING_PATH
    unmounted = tmp_path / "unmounted"
    read_bytes = Path.read_bytes

    def worker_read_bytes(path):
        assert path not in (private_path, unmounted), "Worker attempted to read the private keyring"
        return read_bytes(path)

    headers = _authorization(credential)
    config = client.get("/api/v1/tablet/configuration", **headers).json()
    assert config["report_transfer"]["enabled"]
    response = client.get("/api/v1/tablet/manifest", **headers)
    assert response.status_code == 202
    queued = SignedManifest.objects.get(pk=response.json()["manifest_request_id"])
    assert queued.status == SignedManifest.Status.PENDING
    if retry_obsolete:
        # Reproduce the worker's disabled configuration before public provisioning.
        with override_settings(
            REPORT_TRANSFER_KEYRING_PATH=tmp_path / "unmounted",
            REPORT_TRANSFER_PUBLIC_KEY_PATH=tmp_path / "unmounted-public",
        ):
            obsolete = process_next_signed_manifest()
        assert obsolete is not None and obsolete.pk == queued.pk
        assert obsolete.status == SignedManifest.Status.OBSOLETE
        assert obsolete.error_message == "Manifest authorization or publication state changed."
        response = client.get("/api/v1/tablet/manifest", **headers)
        assert response.status_code == 202
        assert response.json()["manifest_request_id"] == str(queued.pk)
        queued.refresh_from_db()
        assert queued.status == SignedManifest.Status.PENDING

    with (
        monkeypatch.context() as worker,
        override_settings(
            REPORT_TRANSFER_KEYRING_PATH=unmounted,
            PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH=signing_path,
        ),
    ):
        worker.setattr(Path, "read_bytes", worker_read_bytes)
        scoped_installation, vehicle, publications = manifest_publications(
            installation=installation
        )
        worker_hash = manifest_state_hash(
            installation=scoped_installation,
            vehicle=vehicle,
            publications=publications,
            generation=queued.generation,
        )
        assert worker_hash == queued.state_hash
        built = process_next_signed_manifest()
    assert built is not None and built.pk == queued.pk
    assert built.status == SignedManifest.Status.READY
    response = client.get("/api/v1/tablet/manifest", **headers)
    assert response.status_code == 200
    payload = response.json()
    assert payload["configuration"] == config
    signature = base64.b64decode(payload.pop("signature"))
    Ed25519PrivateKey.from_private_bytes(b"s" * 32).public_key().verify(
        signature, canonical_manifest_payload(payload)
    )


@pytest.mark.parametrize("scope", ["assigned", "unassigned", "inactive"])
def test_report_transfer_limit_keeps_configuration_and_signed_manifest_current(
    api_context, tmp_path, settings, scope, report_transfer_keyring
):
    client, installation, credential, _ = api_context
    if scope == "unassigned":
        TabletVehicleAssignment.objects.filter(tablet=installation.tablet).update(
            ended_at=timezone.now()
        )
    elif scope == "inactive":
        Tablet.objects.filter(pk=installation.tablet_id).update(status=Tablet.Status.INACTIVE)
    signing_path = tmp_path / "signing"
    signing_path.write_bytes(b"s" * 32)
    settings.PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH = signing_path
    public_key = Ed25519PrivateKey.from_private_bytes(b"s" * 32).public_key()
    headers = _authorization(credential)
    previous = None
    previous_manifest = None

    for limit in (20 * 1024 * 1024, 7 * 1024 * 1024):
        settings.REPORT_TRANSFER_MAX_JPEG_BYTES = limit
        configuration = client.get("/api/v1/tablet/configuration", **headers)
        assert configuration.status_code == 200
        assert configuration.json()["report_transfer"]["max_jpeg_bytes"] == limit
        conditional: dict[str, str] = {"HTTP_IF_NONE_MATCH": previous["ETag"]} if previous else {}
        assert client.get("/api/v1/tablet/manifest", **headers, **conditional).status_code == 202
        built = process_next_signed_manifest()
        assert built is not None and built.status == SignedManifest.Status.READY
        response = client.get("/api/v1/tablet/manifest", **headers, **conditional)
        assert response.status_code == 200
        payload = response.json()
        assert payload["configuration"] == configuration.json()
        assert set(payload["configuration"]) == {
            "installation_id",
            "tablet_id",
            "department_id",
            "station_id",
            "vehicle_id",
            "report_transfer",
        }
        unsigned = {key: value for key, value in payload.items() if key != "signature"}
        public_key.verify(
            base64.b64decode(payload["signature"]), canonical_manifest_payload(unsigned)
        )
        assert response["ETag"] == manifest_response_etag(payload)
        assert (
            client.get(
                "/api/v1/tablet/manifest", HTTP_IF_NONE_MATCH=response["ETag"], **headers
            ).status_code
            == 304
        )
        if previous is not None:
            assert response["ETag"] != previous["ETag"]
            assert previous_manifest is not None
            assert built.pk != previous_manifest.pk
            assert built.state_hash != previous_manifest.state_hash
            assert payload["datasets"] == previous.json()["datasets"]
        previous, previous_manifest = response, built


def test_report_transfer_limit_change_obsoletes_queued_manifest(
    api_context, settings, report_transfer_keyring
):
    _, installation, _, _ = api_context
    pending = request_manifest(installation=installation)
    settings.REPORT_TRANSFER_MAX_JPEG_BYTES += 1
    obsolete = process_next_signed_manifest()
    assert obsolete is not None and obsolete.pk == pending.request_id
    assert obsolete.status == SignedManifest.Status.OBSOLETE
    replacement = request_manifest(installation=installation)
    assert replacement.unavailable and replacement.request_id != pending.request_id


def test_configuration_and_manifest_use_bearer_installation_scope(api_context, tmp_path):
    client, installation, credential, publication = api_context
    signing_path = tmp_path / "signing"
    signing_path.write_bytes(b"s" * 32)
    request_manifest(installation=installation)
    with override_settings(PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH=signing_path):
        process_next_signed_manifest()

    configuration = client.get("/api/v1/tablet/configuration", **_authorization(credential))
    assert configuration.status_code == 200
    assert configuration.json()["installation_id"] == str(installation.id)
    assert "report_delivery_max_attachment_bytes" not in configuration.json()

    manifest = client.get("/api/v1/tablet/manifest", **_authorization(credential))
    assert manifest.status_code == 200
    assert manifest.json()["datasets"][0]["publication_id"] == str(publication.id)
    assert manifest.json()["datasets"][0]["download_url"].endswith(f"/{publication.id}/download")
    assert manifest.json()["signature_algorithm"] == "Ed25519"
    assert manifest.json()["datasets"][0]["content_encryption_nonce"] == base64.b64encode(
        b"n" * 12
    ).decode("ascii")
    assert manifest["ETag"]


def test_inactive_tablet_syncs_signed_empty_manifest_and_reactivates_same_installation(
    api_context, tmp_path
):
    """A decommissioned asset keeps control identity but has no dataset scope."""
    client, installation, credential, publication = api_context
    actor = installation.tablet.department.created_by
    signing_path = tmp_path / "signing"
    signing_path.write_bytes(b"s" * 32)

    # Establish the normal assigned manifest before deactivation.
    request_manifest(installation=installation)
    with override_settings(PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH=signing_path):
        assert process_next_signed_manifest() is not None
    normal = client.get("/api/v1/tablet/manifest", **_authorization(credential))
    assert normal.status_code == 200
    assert [entry["publication_id"] for entry in normal.json()["datasets"]] == [str(publication.id)]

    grant = DatasetKeyGrant.objects.get(publication=publication, app_installation=installation)
    original_grant_id = grant.id
    original_expiry = installation.authorization_valid_until
    tablet_id = installation.tablet_id
    installation_id = installation.id

    deactivate_tablet(actor=actor, tablet=installation.tablet, reason="Workshop")
    TabletVehicleAssignment.objects.filter(tablet=installation.tablet).delete()
    installation.refresh_from_db()
    grant.refresh_from_db()
    assert installation.id == installation_id
    assert installation.tablet_id == tablet_id
    assert installation.status == AppInstallation.Status.ACTIVE
    assert grant.status == DatasetKeyGrant.Status.REVOKED

    # Inactive check-in is a contact/control operation, not an operational renewal.
    check_in = client.post(
        "/api/v1/tablet/check-in",
        {},
        content_type="application/json",
        **_authorization(credential),
    )
    assert check_in.status_code == 200
    installation.refresh_from_db()
    assert installation.authorization_valid_until == original_expiry
    assert installation.last_successful_check_in_at is not None
    configuration = client.get("/api/v1/tablet/configuration", **_authorization(credential))
    assert configuration.status_code == 200
    assert configuration.json()["station_id"] is None
    assert configuration.json()["vehicle_id"] is None

    pending = client.get("/api/v1/tablet/manifest", **_authorization(credential))
    assert pending.status_code == 202
    # No new grant can be requested while the scope is inactive.
    grant.refresh_from_db()
    assert grant.id == original_grant_id
    assert grant.status == DatasetKeyGrant.Status.REVOKED
    with pytest.raises(ManifestError):
        request_dataset_key_grant(publication=publication, installation=installation)

    with override_settings(PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH=signing_path):
        assert process_next_signed_manifest() is not None
    empty = client.get("/api/v1/tablet/manifest", **_authorization(credential))
    assert empty.status_code == 200
    assert empty.json()["datasets"] == []
    public_key = Ed25519PrivateKey.from_private_bytes(b"s" * 32).public_key()
    unsigned = {key: value for key, value in empty.json().items() if key != "signature"}
    public_key.verify(
        base64.b64decode(empty.json()["signature"]), canonical_manifest_payload(unsigned)
    )
    assert (
        client.get(
            "/api/v1/tablet/manifest",
            HTTP_IF_NONE_MATCH=empty["ETag"],
            **_authorization(credential),
        ).status_code
        == 304
    )
    assert (
        client.get(
            f"/api/v1/tablet/datasets/{publication.id}/download", **_authorization(credential)
        ).status_code
        == 403
    )

    # A newly assigned operational scope can be activated without adoption.
    restored_station = Station.objects.create(
        department=installation.tablet.department, name="Restored station", short_code="RST"
    )
    restored_vehicle = Vehicle.objects.create(
        department=installation.tablet.department,
        station=restored_station,
        display_name="HLF 2",
    )
    TabletVehicleAssignment.objects.create(
        tablet=installation.tablet,
        vehicle=restored_vehicle,
        valid_from=timezone.now(),
        created_by=actor,
    )
    activated = activate_tablet(actor=actor, tablet=installation.tablet)
    assert activated.id == tablet_id
    restored_pending = client.get("/api/v1/tablet/manifest", **_authorization(credential))
    assert restored_pending.status_code == 202
    grant.refresh_from_db()
    assert grant.id == original_grant_id
    assert grant.status == DatasetKeyGrant.Status.PENDING
    grant.status = DatasetKeyGrant.Status.READY
    grant.hpke_ciphersuite = HPKE_CIPHERSUITE
    grant.hpke_encapsulated_key = b"e"
    grant.hpke_wrapped_content_key = b"w"
    grant.save(
        update_fields=(
            "status",
            "hpke_ciphersuite",
            "hpke_encapsulated_key",
            "hpke_wrapped_content_key",
        )
    )
    with override_settings(PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH=signing_path):
        assert process_next_signed_manifest() is not None
    restored = client.get("/api/v1/tablet/manifest", **_authorization(credential))
    assert restored.status_code == 200
    assert [entry["publication_id"] for entry in restored.json()["datasets"]] == [
        str(publication.id)
    ]
    assert restored.json()["configuration"]["vehicle_id"] == str(restored_vehicle.id)
    assert AppInstallation.objects.get(pk=installation_id).tablet_id == tablet_id


@pytest.mark.django_db(transaction=True)
def test_current_document_generation_is_discovered_without_a_v1_grant(api_context, tmp_path):
    client, installation, credential, _ = api_context
    department = installation.tablet.department
    scope = DatasetScopeState.objects.create(
        department=department, dataset_type_code="department_fire_plans", source_revision=1
    )
    current = DatasetPublication.objects.create(
        department=department,
        dataset_type_code="department_fire_plans",
        scope_state=scope,
        version_number=7,
        schema_version=2,
        source_revision=1,
        source_snapshot={"fire_plans": []},
        status="BUILDING",
    )
    DocumentGenerationKey.objects.create(
        publication=current,
        wrapped_key=b"k" * 40,
        wrapping_algorithm="AES-KW-RFC3394",
        kek_version="1",
    )
    DocumentGenerationManifest.objects.create(
        publication=current,
        payload={
            "format": "document-generation-v2",
            "dataset_type": "department_fire_plans",
            "publication_id": str(current.id),
            "version": 7,
            "schema_version": 2,
            "documents": [],
        },
        signature=b"s" * 64,
        signature_algorithm="Ed25519",
        signing_key_version="1",
    )
    current.status = "PUBLISHED"
    current.artifact_ready = True
    current.artifact_status = "READY"
    current.save(update_fields=("status", "artifact_ready", "artifact_status"))
    scope.current_published_publication = current
    scope.save(update_fields=("current_published_publication",))
    dormant = DatasetPublication.objects.create(
        department=department,
        dataset_type_code="department_fire_plans",
        scope_state=scope,
        version_number=8,
        schema_version=2,
        source_revision=2,
        status="BUILDING",
    )
    signing_path = tmp_path / "signing"
    signing_path.write_bytes(b"s" * 32)
    request_manifest(installation=installation)
    with override_settings(PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH=signing_path):
        assert process_next_signed_manifest() is not None

    response = client.get("/api/v1/tablet/manifest", **_authorization(credential))

    assert response.status_code == 200
    entries = response.json()["datasets"]
    document_entry = next(entry for entry in entries if entry["publication_id"] == str(current.id))
    assert document_entry == {
        "publication_id": str(current.id),
        "type": "department_fire_plans",
        "scope": {"type": "DEPARTMENT", "department_id": str(department.id)},
        "version": 7,
        "schema_version": 2,
        "required": True,
        "minimum_app_version": None,
        "artifact_format": "document-manifest-v2",
        "manifest_url": f"/api/v1/tablet/document-generations/{current.id}/manifest",
    }
    assert all(entry["publication_id"] != str(dormant.id) for entry in entries)
    assert not DatasetKeyGrant.objects.filter(publication=current).exists()


def test_manifest_pending_is_an_rfc9457_problem(api_context):
    client, _, credential, _ = api_context

    response = client.get("/api/v1/tablet/manifest", **_authorization(credential))

    assert response.status_code == 202
    assert response["Content-Type"].startswith("application/problem+json")
    assert response["Retry-After"] == "5"
    assert response.json()["type"].endswith("/manifest-pending")
    assert response.json()["manifest_request_id"]


def test_download_uses_canonical_artifact_path_and_etag(api_context, tmp_path):
    client, installation, credential, publication = api_context
    signing_path = tmp_path / "signing"
    signing_path.write_bytes(b"s" * 32)
    request_manifest(installation=installation)
    with override_settings(PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH=signing_path):
        process_next_signed_manifest()
    response = client.get(
        f"/api/v1/tablet/datasets/{publication.id}/download", **_authorization(credential)
    )

    assert response.status_code == 200
    assert response["X-Accel-Redirect"] == (
        f"/internal-protected-datasets/{publication.artifact_path}"
    )
    assert response["Accept-Ranges"] == "bytes"
    assert response["ETag"] == '"' + publication.artifact_sha256 + '"'

    not_modified = client.get(
        f"/api/v1/tablet/datasets/{publication.id}/download",
        HTTP_IF_NONE_MATCH=response["ETag"],
        **_authorization(credential),
    )
    assert not_modified.status_code == 304
    invalid_uuid = client.get(
        "/api/v1/tablet/datasets/not-a-uuid/download", **_authorization(credential)
    )
    assert invalid_uuid.status_code == 404


def test_download_accepts_octet_stream_content_negotiation(api_context, tmp_path):
    client, installation, credential, publication = api_context
    signing_path = tmp_path / "signing"
    signing_path.write_bytes(b"s" * 32)
    request_manifest(installation=installation)
    with override_settings(PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH=signing_path):
        process_next_signed_manifest()

    response = client.get(
        f"/api/v1/tablet/datasets/{publication.id}/download",
        HTTP_ACCEPT="application/octet-stream",
        **_authorization(credential),
    )

    assert response.status_code == 200
    assert response["Content-Type"] == "application/octet-stream"
    assert response["X-Accel-Redirect"] == (
        f"/internal-protected-datasets/{publication.artifact_path}"
    )
    path = f"/api/v1/tablet/datasets/{publication.id}/download"
    for accept in ("*/*", "application/json", "application/octet-stream"):
        headers = {"Authorization": f"Bearer {credential}", "Accept": accept}
        binary = client.get(path, headers=headers)
        assert binary.status_code == 200 and binary["Content-Type"] == "application/octet-stream"
        assert binary["X-Accel-Redirect"] == response["X-Accel-Redirect"]
        assert binary["ETag"] == response["ETag"]
        cached = client.get(path, HTTP_IF_NONE_MATCH=binary["ETag"], headers=headers)
        assert cached.status_code == 304 and not cached.content
    for accept, status in (("text/html", 406), ("application/octet-stream", 403)):
        denied = client.get(path, HTTP_ACCEPT=accept, HTTP_AUTHORIZATION="Bearer invalid")
        assert denied.status_code == status
        assert denied["Content-Type"] == "application/problem+json"
        assert "X-Accel-Redirect" not in denied
    assert response["Accept-Ranges"] == "bytes"
    assert response["ETag"] == '"' + publication.artifact_sha256 + '"'

    not_modified = client.get(
        f"/api/v1/tablet/datasets/{publication.id}/download",
        HTTP_ACCEPT="application/octet-stream",
        HTTP_IF_NONE_MATCH=response["ETag"],
        **_authorization(credential),
    )
    assert not_modified.status_code == 304


def test_download_errors_stay_problem_json_with_octet_stream_accept(api_context, tmp_path):
    client, installation, credential, publication = api_context
    signing_path = tmp_path / "signing"
    signing_path.write_bytes(b"s" * 32)
    request_manifest(installation=installation)
    with override_settings(PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH=signing_path):
        process_next_signed_manifest()

    unauthorized = client.get(
        f"/api/v1/tablet/datasets/{publication.id}/download",
        HTTP_ACCEPT="application/octet-stream",
        **_authorization("not-a-credential"),
    )
    assert unauthorized.status_code == 403
    assert unauthorized["Content-Type"].startswith("application/problem+json")

    unknown = client.get(
        f"/api/v1/tablet/datasets/{uuid.uuid4()}/download",
        HTTP_ACCEPT="application/octet-stream",
        **_authorization(credential),
    )
    assert unknown.status_code == 404
    assert unknown["Content-Type"].startswith("application/problem+json")


def test_invalid_bearer_uses_rfc9457_problem_detail(api_context):
    client, _, _, _ = api_context
    response = client.get("/api/v1/tablet/status", **_authorization("not-a-credential"))

    assert response.status_code == 403
    assert response["Content-Type"].startswith("application/problem+json")
    assert response.json()["status"] == 403
    assert response.json()["request_id"]


def test_check_in_does_not_renew_an_active_installation_with_more_than_48_hours_remaining(
    api_context,
):
    client, installation, credential, _ = api_context
    previous_expiry = installation.authorization_valid_until
    response = client.post(
        "/api/v1/tablet/check-in",
        {},
        content_type="application/json",
        **_authorization(credential),
    )

    installation.refresh_from_db()
    assert response.status_code == 200
    assert installation.authorization_valid_until == previous_expiry
    assert installation.last_successful_check_in_at is not None
    assert verify_credential(installation=installation, credential=credential)


def test_check_in_ignores_legacy_storage_telemetry(api_context):
    client, installation, credential, _ = api_context
    response = client.post(
        "/api/v1/tablet/check-in",
        _storage(free=199, total=1000),
        content_type="application/json",
        **_authorization(credential),
    )

    installation.refresh_from_db()
    assert response.status_code == 200
    assert installation.free_storage_bytes is None
    assert installation.total_storage_bytes is None
    assert installation.storage_observed_at is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"free_storage_bytes": 1},
        {"total_storage_bytes": 1},
        _storage(free=True, total=100),
        _storage(free=1.0, total=100),
        _storage(free="1", total=100),
        _storage(free=None, total=100),
        _storage(free=1, total=False),
        _storage(free=-1, total=100),
        _storage(free=1, total=0),
        _storage(free=101, total=100),
        _storage(free=2**63, total=2**63),
    ],
)
def test_legacy_storage_fields_are_ignored_and_check_in_renews(api_context, payload):
    client, installation, credential, _ = api_context
    previous_expiry = timezone.now() + timedelta(hours=1)
    previous_check_in = timezone.now() - timedelta(days=1)
    AppInstallation.objects.filter(pk=installation.pk).update(
        authorization_valid_until=previous_expiry,
        last_successful_check_in_at=previous_check_in,
        free_storage_bytes=50,
        total_storage_bytes=100,
        storage_observed_at=previous_check_in,
    )

    response = client.post(
        "/api/v1/tablet/check-in",
        payload,
        content_type="application/json",
        **_authorization(credential),
    )

    installation.refresh_from_db()
    assert response.status_code == 200
    assert installation.free_storage_bytes == 50
    assert installation.total_storage_bytes == 100
    assert installation.storage_observed_at == previous_check_in
    assert installation.authorization_valid_until > previous_expiry
    assert installation.last_successful_check_in_at > previous_check_in


@pytest.mark.parametrize(
    "values",
    [
        {"free_storage_bytes": 1, "storage_observed_at": timezone.now()},
        {"total_storage_bytes": 10},
        {
            "free_storage_bytes": 11,
            "total_storage_bytes": 10,
            "storage_observed_at": timezone.now(),
        },
    ],
)
def test_database_rejects_partial_or_invalid_storage_telemetry(api_context, values):
    _client, installation, _credential, _ = api_context
    with pytest.raises(IntegrityError), transaction.atomic():
        AppInstallation.objects.filter(pk=installation.pk).update(**values)


def test_replacement_installation_does_not_inherit_storage_measurement(api_context):
    _client, old, _credential, _ = api_context
    old.free_storage_bytes = 10
    old.total_storage_bytes = 100
    old.storage_observed_at = timezone.now()
    old.status = AppInstallation.Status.REPLACED
    old.save(
        update_fields=(
            "free_storage_bytes",
            "total_storage_bytes",
            "storage_observed_at",
            "status",
        )
    )
    replacement = AppInstallation.objects.create(
        tablet=old.tablet,
        installation_uuid=uuid.uuid4(),
        credential_hash="c" * 64,
        status=AppInstallation.Status.ACTIVE,
        app_version="1.0.0",
        adopted_app_version="1.0.0",
        app_version_seen_at=timezone.now(),
        hpke_public_key=b"key",
        hpke_ciphersuite="test",
        hpke_key_fingerprint="d" * 64,
        hpke_key_verified_at=timezone.now(),
        adopted_at=timezone.now(),
        authorization_valid_until=timezone.now() + timedelta(days=7),
    )
    assert replacement.free_storage_bytes is None
    assert replacement.total_storage_bytes is None
    assert replacement.storage_observed_at is None


def test_check_in_reports_upgrade_before_lease_renewal_but_accepts_new_version_telemetry(
    api_context,
):
    client, installation, credential, _ = api_context
    actor = installation.tablet.department.created_by
    assert actor is not None
    ApiVersionCompatibilityPolicy.objects.create(
        api_major=1, minimum_app_version="1.0.1", updated_by=actor
    )
    previous_expiry = installation.authorization_valid_until

    blocked = client.post(
        "/api/v1/tablet/check-in",
        {},
        content_type="application/json",
        **_authorization(credential),
    )
    installation.refresh_from_db()
    assert blocked.status_code == 426
    assert blocked.json()["code"] == "client_update_required"
    assert blocked.json()["minimum_app_version"] == "1.0.1"
    assert installation.authorization_valid_until == previous_expiry

    upgraded = client.post(
        "/api/v1/tablet/check-in",
        {},
        content_type="application/json",
        HTTP_X_FIREDASH_APP_VERSION="1.0.1",
        HTTP_X_FIREDASH_APP_BUILD="57",
        **_authorization(credential),
    )
    installation.refresh_from_db()
    assert upgraded.status_code == 200
    assert installation.app_version == "1.0.1"
    assert installation.app_build == 57
    assert installation.version_changes.count() == 1
    for endpoint, build in (("check-in", 55), ("refresh", 56)):
        blocked = client.generic(
            "POST",
            f"/api/v1/tablet/{endpoint}",
            b"",
            HTTP_X_FIREDASH_APP_VERSION="1.0.0",
            HTTP_X_FIREDASH_APP_BUILD=str(build),
            **_authorization(credential),
        )
        assert blocked.status_code == 426
        installation.refresh_from_db()
        change = installation.version_changes.get(new_build=build)
        assert change.detected_at == installation.app_version_seen_at
        assert change.new_version == installation.app_version == "1.0.0"
        assert installation.app_build == build
    assert installation.version_changes.count() == 3


def test_version_only_header_preserves_matching_build_and_clears_changed_build(api_context):
    client, installation, credential, _ = api_context
    installation.app_build = 7
    installation.save(update_fields=("app_build",))
    seen = installation.app_version_seen_at
    for headers in (
        {},
        {"HTTP_X_FIREDASH_APP_BUILD": "42"},
        {"HTTP_X_FIREDASH_APP_VERSION": "bad"},
        {"HTTP_X_FIREDASH_APP_VERSION": "2.0.0", "HTTP_X_FIREDASH_APP_BUILD": "0"},
    ):
        previous_contact = installation.last_successful_check_in_at
        response = client.generic(
            "POST", "/api/v1/tablet/check-in", b"", **headers, **_authorization(credential)
        )
        assert response.status_code == 200
        installation.refresh_from_db()
        assert installation.last_successful_check_in_at != previous_contact
        assert installation.app_version_seen_at == seen
    assert not installation.version_changes.exists()
    same = client.post(
        "/api/v1/tablet/check-in",
        {},
        content_type="application/json",
        HTTP_X_FIREDASH_APP_VERSION="1.0.0",
        **_authorization(credential),
    )
    installation.refresh_from_db()
    assert same.status_code == 200
    assert installation.app_build == 7
    changed = client.post(
        "/api/v1/tablet/check-in",
        {},
        content_type="application/json",
        HTTP_X_FIREDASH_APP_VERSION="1.0.1",
        **_authorization(credential),
    )
    installation.refresh_from_db()
    assert changed.status_code == 200
    assert installation.app_build is None


def test_api_compatibility_policy_requires_system_administrator(db):
    actor = User.objects.create_user("system-policy@example.test", "System", "safe-password")
    from apps.authorization.services import set_api_version_compatibility_policy

    with pytest.raises(PermissionDenied):
        set_api_version_compatibility_policy(actor=actor, api_major=1, minimum_app_version="1.0.0")
    SystemRole.objects.create(user=actor)
    policy = set_api_version_compatibility_policy(
        actor=actor, api_major=1, minimum_app_version="1.0.0"
    )
    assert policy.minimum_app_version == "1.0.0"


def test_refresh_tops_up_an_active_installation_without_delivery_work(api_context):
    client, installation, credential, _ = api_context
    old_expiry = installation.authorization_valid_until
    request_manifest(installation=installation)
    manifest_count = SignedManifest.objects.filter(app_installation=installation).count()
    grant_count = DatasetKeyGrant.objects.filter(app_installation=installation).count()

    unauthenticated = client.post("/api/v1/tablet/refresh")
    assert unauthenticated.status_code == 403

    response = client.post("/api/v1/tablet/refresh", **_authorization(credential))
    installation.refresh_from_db()

    assert response.status_code == 200
    assert response.json()["status"] == "active"
    assert response.json()["server_time"]
    assert response.json()["authorization_valid_until"]
    assert installation.last_successful_check_in_at is not None
    assert (
        timedelta(days=6)
        < installation.authorization_valid_until - timezone.now()
        <= timedelta(days=7)
    )
    assert installation.authorization_valid_until > old_expiry
    assert SignedManifest.objects.filter(app_installation=installation).count() == manifest_count
    assert DatasetKeyGrant.objects.filter(app_installation=installation).count() == grant_count
    from apps.audit.models import AuditEvent

    event = AuditEvent.objects.get(action="tablet.self_refreshed", target_uuid=installation.id)
    assert event.metadata["old_expiry"]
    assert event.metadata["new_expiry"]

    refreshed_expiry = installation.authorization_valid_until
    second_response = client.post("/api/v1/tablet/refresh", **_authorization(credential))
    installation.refresh_from_db()
    assert second_response.status_code == 200
    assert (
        refreshed_expiry
        <= installation.authorization_valid_until
        < refreshed_expiry + timedelta(minutes=1)
    )

    # The changed expiry is observed only by the existing manifest request path.
    request_manifest(installation=installation)
    assert (
        SignedManifest.objects.filter(app_installation=installation).count() == manifest_count + 1
    )


def test_refresh_honors_policy_without_shortening_a_longer_lease(api_context):
    client, installation, credential, _ = api_context
    department = installation.tablet.department
    department.tablet_lease_days = 3
    department.save(update_fields=("tablet_lease_days",))

    response = client.post("/api/v1/tablet/refresh", **_authorization(credential))
    installation.refresh_from_db()
    assert response.status_code == 200
    assert (
        timedelta(days=2)
        < installation.authorization_valid_until - timezone.now()
        <= timedelta(days=3)
    )

    longer_expiry = timezone.now() + timedelta(days=10)
    installation.authorization_valid_until = longer_expiry
    installation.save(update_fields=("authorization_valid_until",))
    response = client.post("/api/v1/tablet/refresh", **_authorization(credential))
    installation.refresh_from_db()
    assert response.status_code == 200
    assert installation.authorization_valid_until == longer_expiry


def test_refresh_rejects_expired_or_non_operational_installations(api_context):
    client, installation, credential, _ = api_context
    installation.authorization_valid_until = timezone.now() - timedelta(seconds=1)
    installation.save(update_fields=("authorization_valid_until",))

    expired = client.post("/api/v1/tablet/refresh", **_authorization(credential))
    installation.refresh_from_db()
    assert expired.status_code == 403
    assert installation.status == AppInstallation.Status.ACTIVE

    installation.authorization_valid_until = timezone.now() + timedelta(days=1)
    installation.status = AppInstallation.Status.ACTIVE
    installation.tablet.active = False
    installation.tablet.save(update_fields=("active",))
    installation.save(update_fields=("authorization_valid_until", "status"))
    inactive = client.post("/api/v1/tablet/refresh", **_authorization(credential))
    assert inactive.status_code == 403

    installation.tablet.active = False
    installation.tablet.status = Tablet.Status.LOST
    installation.tablet.save(update_fields=("active", "status"))
    lost = client.post("/api/v1/tablet/refresh", **_authorization(credential))
    assert lost.status_code == 403


def test_deactivated_tablet_keeps_identity_but_loses_operational_endpoint_access(api_context):
    client, installation, credential, publication = api_context
    department = installation.tablet.department
    user = department.created_by

    deactivated = deactivate_tablet(actor=user, tablet=installation.tablet, reason="Workshop")
    installation.refresh_from_db()

    assert deactivated.status == Tablet.Status.INACTIVE
    assert installation.status == AppInstallation.Status.ACTIVE
    assert client.get("/api/v1/tablet/status", **_authorization(credential)).status_code == 200
    status_payload = client.get("/api/v1/tablet/status", **_authorization(credential)).json()
    assert status_payload["purge_provisioned_data"] is False

    assert (
        client.post(
            "/api/v1/tablet/check-in",
            {},
            content_type="application/json",
            **_authorization(credential),
        ).status_code
        == 200
    )
    assert client.post("/api/v1/tablet/refresh", **_authorization(credential)).status_code == 403
    assert (
        client.get("/api/v1/tablet/configuration", **_authorization(credential)).status_code == 200
    )
    assert client.get("/api/v1/tablet/manifest", **_authorization(credential)).status_code == 202
    assert (
        client.get(
            f"/api/v1/tablet/datasets/{publication.id}/download", **_authorization(credential)
        ).status_code
        == 403
    )


@pytest.mark.parametrize(
    ("installation_status", "expected_status"),
    [
        (AppInstallation.Status.ACTIVE, 200),
        (AppInstallation.Status.STALE, 403),
        (AppInstallation.Status.REVOKED, 403),
        (AppInstallation.Status.REPLACED, 403),
    ],
)
def test_signing_key_requires_current_authorized_installation(
    api_context, tmp_path, installation_status, expected_status
):
    client, installation, credential, _ = api_context
    signing_public = (
        Ed25519PrivateKey.from_private_bytes(b"s" * 32)
        .public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    ring_path = tmp_path / "signing-public-ring.json"
    ring_path.write_text(
        json.dumps({"keys": {"1": base64.b64encode(signing_public).decode("ascii")}}),
        encoding="ascii",
    )
    installation.status = installation_status
    installation.save(update_fields=("status",))

    with override_settings(PUBLICATION_SIGNING_PUBLIC_KEY_RING_CREDENTIAL_PATH=ring_path):
        response = client.get("/api/v1/tablet/signing-keys/1", **_authorization(credential))

    assert response.status_code == expected_status


@pytest.mark.parametrize(
    ("installation_status", "path", "expected_status"),
    [
        (AppInstallation.Status.ACTIVE, "/api/v1/tablet/status", 200),
        (AppInstallation.Status.STALE, "/api/v1/tablet/status", 200),
        (AppInstallation.Status.REVOKED, "/api/v1/tablet/status", 200),
        (AppInstallation.Status.REPLACED, "/api/v1/tablet/status", 200),
        (AppInstallation.Status.ACTIVE, "/api/v1/tablet/check-in", 200),
        (AppInstallation.Status.STALE, "/api/v1/tablet/check-in", 200),
        (AppInstallation.Status.REVOKED, "/api/v1/tablet/check-in", 403),
        (AppInstallation.Status.REPLACED, "/api/v1/tablet/check-in", 403),
        (AppInstallation.Status.ACTIVE, "/api/v1/tablet/refresh", 200),
        (AppInstallation.Status.STALE, "/api/v1/tablet/refresh", 403),
        (AppInstallation.Status.REVOKED, "/api/v1/tablet/refresh", 403),
        (AppInstallation.Status.REPLACED, "/api/v1/tablet/refresh", 403),
        (AppInstallation.Status.ACTIVE, "/api/v1/tablet/configuration", 200),
        (AppInstallation.Status.STALE, "/api/v1/tablet/configuration", 403),
        (AppInstallation.Status.REVOKED, "/api/v1/tablet/configuration", 403),
        (AppInstallation.Status.REPLACED, "/api/v1/tablet/configuration", 403),
        (AppInstallation.Status.ACTIVE, "/api/v1/tablet/manifest", 202),
        (AppInstallation.Status.STALE, "/api/v1/tablet/manifest", 403),
        (AppInstallation.Status.REVOKED, "/api/v1/tablet/manifest", 403),
        (AppInstallation.Status.REPLACED, "/api/v1/tablet/manifest", 403),
    ],
)
def test_installation_state_access_matrix(api_context, installation_status, path, expected_status):
    client, installation, credential, _ = api_context
    installation.status = installation_status
    installation.save(update_fields=("status",))

    if path.endswith("check-in"):
        response = client.post(
            path, {}, content_type="application/json", **_authorization(credential)
        )
    elif path.endswith("refresh"):
        response = client.post(path, **_authorization(credential))
    else:
        response = client.get(path, **_authorization(credential))

    assert response.status_code == expected_status
    if path.endswith("status") and expected_status == 200:
        assert response.json()["status"] == installation_status.lower()
        assert response.json()["purge_provisioned_data"] == (
            installation_status in (AppInstallation.Status.REVOKED, AppInstallation.Status.REPLACED)
        )


@pytest.mark.parametrize(
    "installation_status",
    [AppInstallation.Status.REVOKED, AppInstallation.Status.REPLACED],
)
def test_terminal_installations_only_retain_narrow_status_access(api_context, installation_status):
    client, installation, credential, publication = api_context
    installation.status = installation_status
    installation.save(update_fields=("status",))

    status_response = client.get("/api/v1/tablet/status", **_authorization(credential))
    assert status_response.status_code == 200
    assert status_response.json()["status"] == installation_status.lower()
    assert status_response.json()["purge_provisioned_data"] is True

    assert (
        client.post(
            "/api/v1/tablet/check-in",
            {},
            content_type="application/json",
            **_authorization(credential),
        ).status_code
        == 403
    )
    assert client.post("/api/v1/tablet/refresh", **_authorization(credential)).status_code == 403
    assert (
        client.get("/api/v1/tablet/configuration", **_authorization(credential)).status_code == 403
    )
    assert client.get("/api/v1/tablet/manifest", **_authorization(credential)).status_code == 403
    assert (
        client.get("/api/v1/tablet/signing-keys/1", **_authorization(credential)).status_code == 403
    )
    assert (
        client.get(
            f"/api/v1/tablet/datasets/{publication.id}/download", **_authorization(credential)
        ).status_code
        == 403
    )


def test_openapi_schema_is_available():
    response = Client().get("/api/v1/schema/")

    assert response.status_code == 200
    assert "openapi: 3.1.0" in response.content.decode()


def test_report_transfer_revoke_openapi_is_bodyless_and_documents_response():
    response = Client().get("/api/v1/schema/")
    assert response.status_code == 200
    schema = yaml.safe_load(response.content)
    path = schema["paths"]["/api/v1/tablet/report-transfers/{transfer_id}/revoke"]
    assert set(path) == {"post"}
    operation = path["post"]
    assert "requestBody" not in operation
    assert operation["security"] == [{"InstallationBearer": []}]
    assert operation["parameters"] == [
        {
            "in": "path",
            "name": "transfer_id",
            "schema": {"type": "string", "format": "uuid"},
            "required": True,
        }
    ]
    result = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert set(result["required"]) == {"transfer_id", "status"}
    assert result["properties"]["transfer_id"] == {"type": "string", "format": "uuid"}
    status = result["properties"]["status"]
    if "$ref" in status:
        status = schema["components"]["schemas"][status["$ref"].rsplit("/", 1)[-1]]
    assert status["type"] == "string"
    assert status["enum"] == ["REVOKED"]
    assert not any(
        warning.id == "drf_spectacular.W002" and "TransferRevokeView" in warning.msg
        for warning in schema_check(None)
    )


def test_document_generation_openapi_matches_json_binary_and_pending_contracts():
    schema = yaml.safe_load(Client().get("/api/v1/schema/").content)
    paths = schema["paths"]
    manifest_path = "/api/v1/tablet/document-generations/{publication_id}/manifest"
    download_path = (
        "/api/v1/tablet/document-generations/{publication_id}/artifacts/{artifact_id}/download"
    )
    manifest = paths[manifest_path]["get"]
    download = paths[download_path]["get"]
    for path, operation in ((manifest_path, manifest), (download_path, download)):
        assert set(paths[path]) == {"get"}
        assert operation["security"] == [{"InstallationBearer": []}]
        assert "requestBody" not in operation
        for code in ("403", "404", "426"):
            assert set(operation["responses"][code]["content"]) == {"application/problem+json"}
    assert set(manifest["responses"]) == {"200", "202", "403", "404", "426"}
    assert set(manifest["responses"]["200"]["content"]) == {"application/json"}
    assert "content" not in manifest["responses"]["202"]
    assert set(manifest["responses"]["202"]["headers"]) == {"Retry-After"}
    assert "headers" not in manifest["responses"]["200"]
    assert {item["name"] for item in manifest["parameters"]} == {"publication_id"}
    description = manifest["responses"]["200"]["description"]
    for member in (
        "document-generation-v2",
        "source_revision",
        "folders",
        "file={id,name,folder_id",
        "generation_wrapped_cek",
        "generation_key_grant",
        "wrapped_generation_key",
        "firedash-document-generation-hpke-v2",
    ):
        assert member in description
    assert set(download["responses"]) == {"200", "304", "403", "404", "426"}
    assert download["responses"]["200"]["content"] == {
        "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
    }
    assert "content" not in download["responses"]["304"]
    for code in ("200", "304"):
        assert set(download["responses"][code]["headers"]) == {"ETag"}
    assert {item["name"] for item in download["parameters"]} == {
        "publication_id",
        "artifact_id",
        "If-None-Match",
    }
    refresh = paths["/api/v1/tablet/refresh"]["post"]
    assert "requestBody" not in refresh
    assert refresh["security"] == [{"InstallationBearer": []}]
    signing_key = paths["/api/v1/tablet/signing-keys/{version}"]["get"]
    assert signing_key["security"] == [{"InstallationBearer": []}]
    assert "exact requested Ed25519" in signing_key["description"]


def test_retired_report_delivery_is_unregistered_and_absent_from_schema(api_context):
    from django.urls import NoReverseMatch, Resolver404, resolve, reverse

    client, _, credential, _ = api_context
    path = "/api/v1/tablet/report-delivery"
    with pytest.raises(Resolver404):
        resolve(path)
    with pytest.raises(NoReverseMatch):
        reverse("api-tablet-report-delivery")
    header_sets: tuple[dict[str, str], ...] = ({}, _authorization(credential))
    for headers in header_sets:
        assert client.post(path, **headers).status_code == 404
    schema = yaml.safe_load(client.get("/api/v1/schema/").content)
    assert path not in schema["paths"]
    assert not any("ReportDelivery" in name for name in schema["components"]["schemas"])
    assert (
        "report_delivery_max_attachment_bytes"
        not in schema["components"]["schemas"]["ConfigurationResponse"]["properties"]
    )
    for route in (
        "/api/v1/tablet/report-submissions",
        "/api/v1/tablet/report-submissions/{submission_id}/status",
        "/api/v1/tablet/report-transfers",
        "/api/v1/tablet/report-transfers/{transfer_id}/revoke",
    ):
        assert route in schema["paths"]


def test_download_openapi_contract_has_no_drf_format_query_parameter():
    response = Client().get("/api/v1/schema/")

    schema = yaml.safe_load(response.content)
    parameters = schema["paths"]["/api/v1/tablet/datasets/{publication_id}/download"]["get"].get(
        "parameters", []
    )
    assert not any(
        parameter["name"] == "format" and parameter["in"] == "query" for parameter in parameters
    )
    response_content = schema["paths"]["/api/v1/tablet/datasets/{publication_id}/download"]["get"][
        "responses"
    ]["200"]["content"]
    assert response_content == {
        "application/octet-stream": {"schema": {"format": "binary", "type": "string"}}
    }


def test_openapi_tablet_error_and_conditional_response_contracts():
    response = Client().get("/api/v1/schema/")

    schema = yaml.safe_load(response.content)
    manifest = schema["paths"]["/api/v1/tablet/manifest"]["get"]
    download = schema["paths"]["/api/v1/tablet/datasets/{publication_id}/download"]["get"]
    signing_key = schema["paths"]["/api/v1/tablet/signing-keys/{version}"]["get"]

    assert manifest["responses"]["202"]["content"] == {
        "application/problem+json": {
            "schema": {"$ref": "#/components/schemas/ManifestPendingResponse"}
        }
    }
    assert manifest["responses"]["403"]["content"] == {
        "application/problem+json": {"schema": {"$ref": "#/components/schemas/ProblemResponse"}}
    }
    assert signing_key["responses"]["404"]["content"] == {
        "application/problem+json": {"schema": {"$ref": "#/components/schemas/ProblemResponse"}}
    }
    assert {parameter["name"] for parameter in manifest["parameters"]} == {"If-None-Match"}
    assert set(manifest["responses"]["200"]["headers"]) == {"ETag"}
    assert set(manifest["responses"]["202"]["headers"]) == {"Retry-After"}
    assert set(manifest["responses"]["304"]["headers"]) == {"ETag"}
    assert {parameter["name"] for parameter in download["parameters"]} == {
        "publication_id",
        "If-None-Match",
    }
    assert set(download["responses"]["200"]["headers"]) == {"ETag"}
    assert set(download["responses"]["304"]["headers"]) == {"ETag"}


def test_download_content_negotiation_accepts_octet_stream():
    view = DownloadView()
    renderers = view.get_renderers()
    http_request = APIRequestFactory().get(
        "/api/v1/tablet/datasets/x/download", HTTP_ACCEPT="application/octet-stream"
    )
    request = Request(
        http_request,
        parsers=[],
        authenticators=[],
        negotiator=DefaultContentNegotiation(),
    )

    accepted_renderer, media_type = DefaultContentNegotiation().select_renderer(
        request, renderers, None
    )

    assert media_type == "application/octet-stream"
    assert accepted_renderer.media_type == "application/octet-stream"


def test_check_in_openapi_accepts_optional_migration_acknowledgement():
    schema = yaml.safe_load(Client().get("/api/v1/schema/").content)
    operation = schema["paths"]["/api/v1/tablet/check-in"]["post"]
    assert operation["security"] == [{"InstallationBearer": []}]
    assert not operation["requestBody"].get("required", False)
    body = operation["requestBody"]["content"]["application/json"]["schema"]
    request = schema["components"]["schemas"][body["$ref"].split("/")[-1]]
    assert request["properties"]["domain_transition_ack"]["format"] == "uuid"
    assert "required" not in request
    response = schema["components"]["schemas"]["CheckInResponse"]
    assert "domain_transition" in response["properties"]
    assert "domain_transition" not in response["required"]
    assert "400" in operation["responses"]


@pytest.fixture
def transition(tmp_path, settings, monkeypatch):
    settings.ALLOWED_HOSTS = ["demo.example.test", "department.example.test"]
    settings.FIREDASH_PUBLIC_ORIGIN = "https://department.example.test"
    path = tmp_path / "announcement.json"
    monkeypatch.setattr("apps.tablets.domain_transition.ANNOUNCEMENT", path)
    record = {
        "migration_id": str(uuid.uuid4()),
        "previous_origin": "https://demo.example.test",
        "new_origin": settings.FIREDASH_PUBLIC_ORIGIN,
    }
    path.write_text(json.dumps(record))
    return record, path


def test_announcement_requires_authorized_https_and_publication(api_context, transition):
    client, _, credential, _ = api_context
    record, path = transition
    for endpoint, host in (
        ("check-in", "demo.example.test"),
        ("refresh", "department.example.test"),
    ):
        response = client.generic(
            "POST",
            f"/api/v1/tablet/{endpoint}",
            secure=True,
            HTTP_HOST=host,
            **_authorization(credential),
        )
        assert response.status_code == 200
        assert response["Cache-Control"] == "no-store"
        body = response.json()
        announcement = body["domain_transition"]
        assert {k: announcement[k] for k in record} == record
        valid = datetime.fromisoformat(announcement["valid_until"])
        assert valid - datetime.fromisoformat(body["server_time"]) == timedelta(minutes=10)
    endpoint = "/api/v1/tablet/check-in"
    unauthorized = client.generic("POST", endpoint, secure=True, HTTP_HOST="demo.example.test")
    assert unauthorized.status_code == 403
    assert "domain_transition" not in unauthorized.json()
    path.unlink()
    ordinary = client.generic(
        "POST", endpoint, secure=True, HTTP_HOST="demo.example.test", **_authorization(credential)
    )
    assert set(ordinary.json()) == {"status", "server_time", "authorization_valid_until"}


def test_migration_acknowledgement_is_scoped_and_idempotent(api_context, transition):
    client, installation, credential, _ = api_context
    record, _ = transition
    migration_id = uuid.UUID(record["migration_id"])
    url = "/api/v1/tablet/check-in"

    def check_in(payload, *, host="department.example.test", auth=credential, secure=True):
        return client.post(
            url,
            payload,
            content_type="application/json",
            secure=secure,
            HTTP_HOST=host,
            **_authorization(auth),
        )

    ack = {"domain_transition_ack": str(migration_id)}
    assert check_in({}).status_code == 200
    assert check_in(ack, auth="invalid").status_code == 403
    assert check_in(ack, host="demo.example.test").status_code == 400
    assert check_in(ack, secure=False).status_code == 400
    assert check_in({"domain_transition_ack": str(uuid.uuid4())}).status_code == 400
    other_department = Department.objects.create(
        name="Other migration department",
        short_code="OMD",
        created_by=installation.tablet.department.created_by,
    )
    record_event(
        action=ACKNOWLEDGED,
        department=other_department,
        target_type="app_installation",
        target_uuid=installation.pk,
        metadata={"migration_id": str(migration_id)},
    )
    assert acknowledgement_counts(migration_id) == (1, 0)
    assert check_in(ack).status_code == 200
    assert check_in(ack).status_code == 200
    assert acknowledgement_counts(migration_id) == (0, 1)
    assert (
        acknowledgement_events(migration_id)
        .filter(department=installation.tablet.department)
        .count()
        == 1
    )
    assert acknowledgement_counts(uuid.uuid4()) == (1, 0)
    AppInstallation.objects.filter(pk=installation.pk).update(status=AppInstallation.Status.REVOKED)
    assert check_in(ack).status_code == 403
    assert acknowledgement_counts(migration_id) == (0, 0)


def test_registration_qr_uses_new_canonical_origin(transition, monkeypatch):
    from apps.tablets import views

    record, _ = transition
    make = views.qrcode.make
    payloads = []

    def capture(payload):
        payloads.append(json.loads(payload))
        return make(payload)

    monkeypatch.setattr(views.qrcode, "make", capture)
    assert views._qr_data_uri("disposable-test-token")
    assert payloads[0]["origin"] == record["new_origin"]


def test_bodyless_check_in_renews_without_storage(api_context):
    client, installation, credential, _ = api_context
    previous = timezone.now() + timedelta(hours=1)
    AppInstallation.objects.filter(pk=installation.pk).update(authorization_valid_until=previous)
    response = client.generic("POST", "/api/v1/tablet/check-in", b"", **_authorization(credential))
    assert response.status_code == 200
    installation.refresh_from_db()
    assert installation.authorization_valid_until > previous
    assert installation.free_storage_bytes is None
    assert installation.total_storage_bytes is None
    assert installation.storage_observed_at is None


def test_production_configuration_negotiation(api_context, monkeypatch):
    from django.utils.module_loading import import_string
    from rest_framework.views import APIView

    from config.settings.base import REST_FRAMEWORK

    client, installation, credential, _ = api_context
    # Use the production renderer policy with the disposable test database.
    monkeypatch.setattr(
        APIView,
        "renderer_classes",
        [import_string(name) for name in REST_FRAMEWORK["DEFAULT_RENDERER_CLASSES"]],
    )
    path = "/api/v1/tablet/configuration"
    auth = _authorization(credential)
    for accept in (
        None,
        "*/*",
        "application/json",
        "text/html,*/*;q=0.8",
        "text/html,application/json",
    ):
        headers = {} if accept is None else {"HTTP_ACCEPT": accept}
        response = client.get(path, **auth, **headers)
        assert response.status_code == 200 and response["Content-Type"] == "application/json"
        assert response.json()["installation_id"] == str(installation.pk)
        assert "Accept" not in response.get("Vary", "").split(", ")
        assert "no-store" in response["Cache-Control"]
    assert client.get(path + "?format=json", **auth).status_code == 200
    assert client.get(path + ".api", **auth).status_code == 404
    for query, accept, status in (
        ("", "text/html", 406),
        ("", "application/problem+json", 406),
        ("", "image/png", 406),
        ("?format=api", "*/*", 404),
        ("?format=html", "*/*", 404),
        ("", "application/json", 403),
    ):
        response = client.get(path + query, HTTP_ACCEPT=accept)
        assert response.status_code == status
        assert response["Content-Type"] == "application/problem+json"
        assert response.json()["status"] == status
        assert {"code", "detail", "request_id"} <= response.json().keys()
        assert "no-store" in response["Cache-Control"]
        assert "WWW-Authenticate" not in response
    for authorization in (auth, _authorization("invalid")):
        rejected = client.get(path, HTTP_ACCEPT="text/html", **authorization)
        assert rejected.status_code == 406 and rejected.json()["code"] == "not_acceptable"
    head = client.head(path, **auth)
    assert head.status_code == 200 and not head.content
    options = client.options(path, **auth)
    assert options.status_code == 200 and options.json()["renders"] == ["application/json"]
    assert set(options["Allow"].split(", ")) == {"GET", "HEAD", "OPTIONS"}
