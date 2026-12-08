# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the GNU AGPL apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import base64
import json
import logging
from io import StringIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.middleware.security import SecurityMiddleware
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.utils.log import AdminEmailHandler

from apps.report_transfer import services
from apps.report_transfer.tests.fixtures import request_context  # noqa: F401
from apps.report_transfer.tests.test_submissions import (
    content,
    encrypt,
    example_document,
    report_key,  # noqa: F401
)
from apps.report_transfer.tests.test_submissions import (
    context as report_context,  # noqa: F401
)
from apps.tablets import api
from apps.tablets.tests.conftest import _adopt

logger = logging.getLogger(__name__)
LOCAL_SECRET = "synthetic-traceback-local-only"
QUERY_SECRET = "synthetic-private-query-value"
HEADER_SECRET = "synthetic-private-header-value"


@pytest.fixture
def diagnostic_console(monkeypatch):
    output = StringIO()
    console = next(handler for handler in logging.getLogger().handlers if handler.name == "console")
    monkeypatch.setattr(console, "stream", output)
    return output


@pytest.fixture
def diagnostic_email(settings, mailoutbox, monkeypatch):
    settings.ADMINS = [("Test diagnostics", "diagnostics@example.test")]
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    handler = next(
        handler
        for handler in logging.getLogger("django").handlers
        if isinstance(handler, AdminEmailHandler)
    )
    monkeypatch.setattr(handler, "include_html", True)
    return mailoutbox


def fail_with_private_diagnostics(*values):
    _traceback_local = LOCAL_SECRET
    try:
        raise ValueError(f"Synthetic exception context {values[0]}")
    except ValueError as error:
        logger.exception(
            "Synthetic application diagnostic %r",
            values,
            extra={"private_context": values},
            stack_info=True,
        )
        raise RuntimeError(f"Synthetic outer exception {values[-1]}") from error


def assert_safe_failure(response, console, outbox, endpoint, method, *secrets):
    assert response.status_code == 500
    assert len(outbox) == 1
    message = outbox[0]
    [(html, mimetype)] = message.alternatives
    assert mimetype == "text/html"
    diagnostics = (console.getvalue(), message.subject, message.body, html)
    for output in diagnostics:
        for secret in (*secrets, LOCAL_SECRET, QUERY_SECRET, HEADER_SECRET):
            assert secret not in output
    for output in diagnostics:
        assert f"endpoint={endpoint}" in output
        assert f"method={method}" in output
        assert f"request_id={response['X-Request-ID']}" in output
        assert "status=500" in output
        assert "exception=RuntimeError" in output


@pytest.mark.parametrize("boundary", ["authenticate", "view"])
def test_tablet_failure_diagnostics(
    operational_tablet, boundary, monkeypatch, diagnostic_console, diagnostic_email
):
    installation, credential = _adopt(*operational_tablet)
    authorization = f"Bearer {credential}"
    path = reverse("api-tablet-status")
    client = Client(raise_request_exception=False)
    assert client.get(path, HTTP_AUTHORIZATION=authorization).json()["status"] == "active"

    def fail_lookup(*fields):
        assert fields == ("tablet__department",)
        fail_with_private_diagnostics(credential)

    def fail_view(view, request):
        assert view.installation.pk == installation.pk and request.auth == credential
        fail_with_private_diagnostics(request.auth)

    with monkeypatch.context() as patch:
        if boundary == "authenticate":
            patch.setattr(api.AppInstallation.objects, "select_related", fail_lookup)
        else:
            patch.setattr(api.StatusView, "get", fail_view)
        response = client.get(
            f"{path}?private={QUERY_SECRET}",
            HTTP_AUTHORIZATION=authorization,
            HTTP_REFERER=f"https://example.test/{HEADER_SECRET}",
        )
    assert response.wsgi_request.META["HTTP_AUTHORIZATION"] == authorization
    assert response.wsgi_request.GET["private"] == QUERY_SECRET
    assert_safe_failure(
        response, diagnostic_console, diagnostic_email, "api-tablet-status", "GET", credential
    )
    assert client.get(path, HTTP_AUTHORIZATION=authorization).status_code == 200


def test_adoption_failure_after_response_construction(
    monkeypatch, diagnostic_console, diagnostic_email
):
    challenge = b"synthetic-challenge-response"
    encoded_challenge = base64.b64encode(challenge).decode("ascii")
    issued_credential = "synthetic-new-installation-credential"
    installation = SimpleNamespace(id=uuid4(), authorization_valid_until=timezone.now())

    def complete_adoption(**kwargs):
        assert kwargs["challenge_response"] == challenge
        return installation, issued_credential

    def fail_finalization(view, request, response, *args, **kwargs):
        assert response.status_code == 201 and response.data["credential"] == issued_credential
        fail_with_private_diagnostics(request.data["challenge_response"], issued_credential)

    monkeypatch.setattr(api, "complete_adoption", complete_adoption)
    monkeypatch.setattr(api.AdoptionCompleteView, "finalize_response", fail_finalization)
    response = Client(raise_request_exception=False).post(
        reverse("api-adoption-complete"),
        {
            "adoption_request_id": str(uuid4()),
            "challenge_response": encoded_challenge,
            "confirmed": True,
        },
        content_type="application/json",
    )
    assert_safe_failure(
        response,
        diagnostic_console,
        diagnostic_email,
        "api-adoption-complete",
        "POST",
        challenge.decode(),
        encoded_challenge,
        issued_credential,
    )


@pytest.mark.parametrize("accept", ["text/plain", "text/html"])
def test_adoption_parser_failure_in_debug(settings, monkeypatch, diagnostic_console, accept):
    settings.DEBUG = True
    token = "synthetic-adoption-invitation-token"
    key_material = "synthetic-adoption-key-material"
    request_body = json.dumps({"token": token, "hpke_public_key": key_material})

    def fail_json_parse(parser, stream, *args):
        raw = stream.read().decode()
        assert raw == request_body
        fail_with_private_diagnostics(token, key_material)

    monkeypatch.setattr(api.parsers.JSONParser, "parse", fail_json_parse)
    response = Client(raise_request_exception=False).post(
        f"{reverse('api-adoption-preview')}?private={QUERY_SECRET}",
        request_body,
        content_type="application/json",
        HTTP_ACCEPT=f"application/json, {accept}" if accept == "text/plain" else accept,
        HTTP_REFERER=f"https://example.test/{HEADER_SECRET}",
    )
    assert response.status_code == 500
    assert response["Content-Type"].startswith(accept)
    for output in (response.content.decode(), diagnostic_console.getvalue()):
        assert "endpoint=api-adoption-preview" in output
        assert f"request_id={response['X-Request-ID']}" in output
        assert "exception=RuntimeError" in output
        assert all(
            secret not in output
            for secret in (token, key_material, LOCAL_SECRET, QUERY_SECRET, HEADER_SECRET)
        )


def test_report_transfer_failure_after_decryption(
    report_context,  # noqa: F811
    report_key,  # noqa: F811
    monkeypatch,
    diagnostic_console,
    diagnostic_email,
):
    _, _, client, header = report_context
    plaintext = "synthetic-decrypted-report-narrative"
    document = example_document(header["report_id"])
    document["title"] = plaintext
    payload = {
        "report": {**content(json.dumps(document).encode()), "attachment_ids": []},
        "attachments": [],
    }
    envelope = encrypt(report_key, header, payload)
    decrypt = services.decrypt_and_validate

    def fail_after_decrypt(submitted, submitted_header):
        assert submitted == envelope
        decrypted, _, _ = decrypt(submitted, submitted_header)
        assert decrypted["title"] == plaintext
        fail_with_private_diagnostics(submitted["ciphertext"], decrypted["title"])

    monkeypatch.setattr(services, "decrypt_and_validate", fail_after_decrypt)
    client.raise_request_exception = False
    response = client.post(
        reverse("api-report-submissions"), envelope, content_type="application/json"
    )
    assert_safe_failure(
        response,
        diagnostic_console,
        diagnostic_email,
        "api-report-submissions",
        "POST",
        plaintext,
        client.defaults["HTTP_AUTHORIZATION"],
        *envelope.values(),
    )


def test_middleware_failure_context_is_reset(monkeypatch, diagnostic_console):
    original = SecurityMiddleware.process_request

    def process_request(middleware, request):
        if request.path_info.startswith("/api/v1/tablet/"):
            fail_with_private_diagnostics(
                request.META["HTTP_AUTHORIZATION"], request.GET["private"]
            )
        logger.warning("Ordinary request diagnostics for %s", request.path_info)
        return original(middleware, request)

    monkeypatch.setattr(SecurityMiddleware, "process_request", process_request)
    client = Client(raise_request_exception=False)
    path_secret = "synthetic-unresolved-path-suffix"
    credential = "synthetic-middleware-authorization"
    response = client.get(
        f"/api/v1/tablet/{path_secret}?private={QUERY_SECRET}",
        HTTP_AUTHORIZATION=credential,
    )
    assert response.status_code == 500
    assert client.get(reverse("health-live")).status_code == 200
    output = diagnostic_console.getvalue()
    assert "endpoint=/api/v1/tablet" in output
    assert "Ordinary request diagnostics for /health/live" in output
    assert all(secret not in output for secret in (credential, path_secret, QUERY_SECRET))


@pytest.mark.django_db
@pytest.mark.parametrize("scheme", ["Bearer", "Malformed"])
def test_rejected_credentials_keep_problem_response(scheme, diagnostic_console):
    credential = "synthetic-rejected-tablet-credential"
    path = reverse("api-tablet-status")
    response = Client().get(
        f"{path}?private={QUERY_SECRET}", HTTP_AUTHORIZATION=f"{scheme} {credential}"
    )
    assert response.status_code == 403
    assert response["Content-Type"] == "application/problem+json"
    assert response.json()["code"] == "invalid_credential"

    # Django's development server logs the raw request line outside the middleware.
    logging.getLogger("django.server").warning(
        '"%s" %s %s',
        f"GET /{path}?private={QUERY_SECRET} HTTP/1.1",
        "403",
        "0",
        extra={"request": object(), "status_code": 403},
    )
    output = diagnostic_console.getvalue()
    assert "status=403" in output and "endpoint=api-tablet-status" in output
    assert "endpoint=/api/v1/tablet status=403" in output
    assert credential not in output and QUERY_SECRET not in output


def test_malformed_adoption_body_keeps_parse_code(diagnostic_console):
    token = "synthetic-token-in-malformed-json"
    response = Client().post(
        reverse("api-adoption-preview"), f'{{"token":"{token}",', content_type="application/json"
    )
    assert response.status_code == 400
    assert response.json()["code"] == "parse_error"
    output = diagnostic_console.getvalue()
    assert "endpoint=api-adoption-preview" in output
    assert "status=400 code=parse_error" in output
    assert token not in output
