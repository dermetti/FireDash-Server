# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Check the external verifier against actual synthetic server file publications."""

# Imported pytest fixtures are intentionally injected by name below.
# ruff: noqa: F811

import io
from datetime import timedelta

import pytest

from apps.audit.models import AuditEvent
from apps.file_library import services
from apps.file_library.tests.test_publication import (  # noqa: F401
    crypto,
    installation_for,
    library_for,
    pdf,
    pdf_pipeline,
    publish,
    scope,
)
from apps.publications.document_v2 import process_next_generation_key_grant
from apps.publications.models import DocumentArtifact
from apps.publications.worker_grants import process_next_signed_manifest
from tools.fake_ipad.client import FakeIPadClient
from tools.fake_ipad.crypto import CryptoState
from tools.fake_ipad.output import Output
from tools.fake_ipad.state import DeviceState, secure_write
from tools.fake_ipad.transport import ApiClient, HttpResponse, with_accept_default


@pytest.mark.django_db
@pytest.mark.parametrize("with_documents", [False, True])
def test_external_client_accepts_real_signed_file_generations(
    scope, pdf_pipeline, crypto, settings, client, tmp_path, monkeypatch, with_documents
):
    installation, private, credential, _ = installation_for(scope, settings)
    if not with_documents:
        # Lease expiry is signed into the manifest. Start with a longer lease
        # so the build-only refresh can reuse the verified snapshot.
        installation.authorization_valid_until += timedelta(
            days=installation.tablet.department.tablet_lease_days
        )
        installation.save(update_fields=["authorization_valid_until"])
    libraries = [library_for(scope), services.get_library(scope[1], station_id=scope[5].id)]
    for actor, library in zip(scope[:2], libraries, strict=True):
        services.create_folder(actor=actor, library_id=library.id, name="Unterlagen ü")
        if with_documents:
            services.upload_pdf(actor=actor, library_id=library.id, upload=pdf())
        publish(actor, library)
    state = DeviceState(tmp_path / "external-client")
    secure_write(state.private_key_path, CryptoState(private).private_pem())
    state.store_installation(
        installation_id=str(installation.id),
        tablet_id=str(installation.tablet_id),
        credential=credential,
        authorization_valid_until=installation.authorization_valid_until.isoformat(),
    )

    class DjangoTransport:
        server_url = "https://tablet.example"
        expect = ApiClient.expect

        def call(
            self,
            method,
            path,
            *,
            bearer=None,
            headers=None,
            json_body=None,
            default_json_accept=True,
        ):
            headers = with_accept_default(headers, default_json_accept=default_json_accept)
            assert bearer == credential
            assert json_body is None
            if path.endswith(("/check-in", "/refresh")):
                assert method == "POST"
                assert headers["X-FireDash-App-Version"] == state.app_version
                assert headers["X-FireDash-App-Build"] == str(state.app_build)
            if path.endswith(("/manifest", "/download")):
                assert "Accept" not in headers
            else:
                assert headers["Accept"] == "application/json"
            django_headers = {
                f"HTTP_{key.upper().replace('-', '_')}": value
                for key, value in (headers or {}).items()
            }
            response = client.generic(
                method,
                path,
                HTTP_AUTHORIZATION=f"Bearer {bearer}",
                **django_headers,
            )
            if path.endswith(("/check-in", "/refresh")):
                assert response.status_code == 200
                assert not response.wsgi_request.headers.get("Content-Type")
                assert not response.wsgi_request.body
            body = response.content
            if response.status_code == 202:
                if path == "/api/v1/tablet/manifest":
                    process_next_signed_manifest()
                else:
                    process_next_generation_key_grant()
            if response.status_code == 200 and "/artifacts/" in path:
                # The test transport performs nginx's X-Accel-Redirect only after
                # the real API has authorized this installation and artifact.
                artifact = DocumentArtifact.objects.get(pk=path.split("/")[-2])
                body = (settings.PUBLICATION_ARTIFACT_ROOT / artifact.artifact_path).read_bytes()
            return HttpResponse(
                response.status_code, {k.lower(): v for k, v in response.items()}, body, path
            )

    monkeypatch.setattr("tools.fake_ipad.client.time.sleep", lambda seconds: None)
    transport = DjangoTransport()
    output = Output(stream=io.StringIO())
    changes = installation.version_changes.order_by("detected_at").values_list(
        "previous_version", "previous_build", "new_version", "new_build"
    )
    assert installation.adopted_app_version == installation.app_version == "1.0.0"
    assert installation.app_build is None
    assert not changes.exists()
    initial_seen = installation.app_version_seen_at
    audit_count = AuditEvent.objects.count()
    state.set_app_identity(app_version="1.0.10", app_build=68)
    external = FakeIPadClient(state, transport, out=output)
    # verify() already performs a regular check-in before the signed file sync.
    result = external.verify()
    assert set(result["datasets"]) == {"department_files", "station_files"}
    assert all(
        summary["documents"] == int(with_documents) for summary in result["datasets"].values()
    )

    installation.refresh_from_db()
    assert installation.adopted_app_version == "1.0.0"
    assert (installation.app_version, installation.app_build) == ("1.0.10", 68)
    seen = installation.app_version_seen_at
    assert initial_seen < seen == installation.last_successful_check_in_at
    update = ("1.0.0", None, "1.0.10", 68)
    assert list(changes.all()) == [update]
    assert AuditEvent.objects.count() == audit_count

    # Exercise the remaining contacts once, reusing the verified empty snapshot.
    if not with_documents:
        external.check_in()
        installation.refresh_from_db()
        assert seen < installation.app_version_seen_at == installation.last_successful_check_in_at
        assert (installation.app_version, installation.app_build) == ("1.0.10", 68)
        assert list(changes.all()) == [update]

        state.set_app_identity(app_version="1.0.10", app_build=69)
        external = FakeIPadClient(state, transport, out=output)
        refreshed = external.refresh()
        assert refreshed["sync"]["changed"] is False
        installation.refresh_from_db()
        assert installation.adopted_app_version == "1.0.0"
        assert (installation.app_version, installation.app_build) == ("1.0.10", 69)
        assert installation.app_version_seen_at == installation.last_successful_check_in_at
        expected = [update, ("1.0.10", 68, "1.0.10", 69)]
        assert list(changes.all()) == expected

        external.check_in()
        installation.refresh_from_db()
        assert installation.status == "ACTIVE"
        assert (installation.app_version, installation.app_build) == ("1.0.10", 69)
        assert list(changes.all()) == expected
        assert AuditEvent.objects.count() == audit_count + 1
        assert (
            AuditEvent.objects.filter(
                action="tablet.self_refreshed", target_uuid=installation.pk
            ).count()
            == 1
        )
