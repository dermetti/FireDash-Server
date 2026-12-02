# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


import logging
import sys
from unittest.mock import patch
from urllib.parse import quote

import pytest
from django.db import OperationalError, connections
from django.test import Client, RequestFactory
from django.urls import reverse

from apps.accounts.models import User
from apps.accounts.security import CredentialExceptionReporter
from apps.audit.models import AuditEvent
from apps.health import services, tokens
from apps.report_transfer.security import TokenLogFilter

URL = "/health/application"


@pytest.fixture
def state_dir(tmp_path, settings):
    directory = tmp_path / "monitoring"
    directory.mkdir(mode=0o700)
    settings.MONITORING_STATE_DIR = directory
    return directory


@pytest.fixture
def bearer(state_dir):
    with tokens.management_lock() as (directory, _):
        token, _ = tokens.replace_token(directory, revoke=False)
    return f"Bearer {token}"


def test_rejection_precedence_headers_and_no_db(client, state_dir):
    with patch.object(services, "evaluate_health") as evaluate:
        assert client.get(URL, {"token": "synthetic"}).json() == {"error": "not_found"}
        response = Client(enforce_csrf_checks=True).post(URL, {"token": "synthetic"})
        assert response.status_code == 405
        assert response["Allow"] == "GET"
        assert response["Cache-Control"] == "no-store"
        assert response.json() == {"error": "method_not_allowed"}
    evaluate.assert_not_called()


@pytest.mark.parametrize(
    "header",
    [
        "",
        "Basic random",
        "Bearer fdm_short",
        "Bearer " + "x" * 20000,
        "Bearer fdm_" + "A" * 43,
        "Bearer other-tablet-credential",
    ],
)
def test_invalid_headers_do_not_evaluate(client, bearer, header):
    with patch.object(services, "evaluate_health") as evaluate:
        response = client.get(URL, HTTP_AUTHORIZATION=header)
    evaluate.assert_not_called()
    assert response.status_code == 401
    assert response["WWW-Authenticate"] == "Bearer"
    assert response["Cache-Control"] == "no-store"
    assert response.json() == {"error": "unauthorized"}


def test_query_credentials_and_unsafe_state(client, bearer, state_dir):
    with patch.object(services, "evaluate_health") as evaluate:
        response = client.get(URL, {"token": bearer}, HTTP_AUTHORIZATION=bearer)
        assert response.status_code == 401
        assert bearer not in response.content.decode()
        (state_dir / "token.json").chmod(0o644)
        response = client.get(URL, HTTP_AUTHORIZATION=bearer)
        assert response.status_code == 404
        assert response.json() == {"error": "not_found"}
    evaluate.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "status, code", [("ok", 200), ("degraded", 200), ("critical", 503), ("unknown", 503)]
)
def test_authenticated_schema_and_http_mapping(client, bearer, status, code):
    result = services.evaluate_health(liveness="ok")
    assert result["status"] == "ok"
    result["status"] = status
    audit_count = AuditEvent.objects.count()
    with patch.object(services, "evaluate_health", return_value=result) as evaluate:
        response = client.get(URL, HTTP_AUTHORIZATION=bearer)
    evaluate.assert_called_once_with(liveness="ok")
    assert response.status_code == code
    assert response["Content-Type"] == "application/json"
    assert response["Cache-Control"] == "no-store"
    assert response.json() == result
    assert result["checked_at"].endswith("Z") and result["checks"]["liveness"] == "ok"
    assert set(result["checks"]) == {
        "liveness",
        "database",
        "publication_build",
        "publication_delivery",
        "report_transfer",
        "outbound_mail",
    }
    assert len(result["metrics"]) == 6 and AuditEvent.objects.count() == audit_count


@pytest.mark.django_db(transaction=True)
def test_real_session_cookie_never_resolves_user_during_database_failure(client, bearer):
    user = User.objects.create_user("monitoring-admin@example.test", "Operator", "synthetic")
    client.force_login(user)
    db = connections["default"]
    backend = type(db)
    with (
        patch.object(
            db, "cursor", side_effect=AssertionError("browser session accessed PostgreSQL")
        ),
        patch.object(
            backend, "get_new_connection", side_effect=OperationalError("private diagnostic")
        ),
    ):
        assert client.get(URL).status_code == 401
        response = client.get(URL, HTTP_AUTHORIZATION=bearer)
    assert response.status_code == 503
    result = response.json()
    assert result["checks"]["liveness"] == "ok"
    assert result["checks"]["database"] == "critical"
    assert set(result["metrics"].values()) == {None}
    assert result["issues"] == ["database_unavailable"]
    with tokens.management_lock() as (directory, _):
        tokens.replace_token(directory, revoke=True)
    with patch.object(
        db, "cursor", side_effect=AssertionError("browser session accessed PostgreSQL")
    ):
        assert client.get(URL, HTTP_AUTHORIZATION=bearer).status_code == 404


@pytest.mark.django_db
def test_monitoring_credential_grants_no_tablet_or_administrator_access(client, bearer):
    headers = {"HTTP_AUTHORIZATION": bearer}
    assert client.get(reverse("api-tablet-status"), **headers).status_code in (401, 403)
    settings_response = client.get(reverse("portal-system-settings"), **headers)
    assert settings_response.status_code == 302
    assert settings_response["Location"].startswith(reverse("accounts-login"))


def test_runtime_guard_and_unexpected_failure(client, bearer):
    with (
        tokens.evaluation_guard(),
        patch.object(services, "evaluate_health") as evaluate,
    ):
        response = client.get(URL, HTTP_AUTHORIZATION=bearer)
    assert response.status_code == 429
    assert response.json() == {"error": "too_many_requests"}
    evaluate.assert_not_called()
    with patch.object(services, "evaluate_health", side_effect=ValueError(bearer)):
        response = client.get(URL, HTTP_AUTHORIZATION=bearer)
    assert response.status_code == 503
    assert response.json() == {"error": "unavailable"}


def test_diagnostics_redact_encoded_tokens_malformed_credentials_and_digest(bearer, caplog):
    malformed = "synthetic-malformed-authorization"
    credential = bearer[7:]
    digest = tokens.read_state().digest
    encoded = "%66" + quote(credential[1:])
    request = RequestFactory().get(
        f"{URL}?credential={encoded}", HTTP_AUTHORIZATION=f"Bad {malformed}"
    )
    try:
        raise ValueError(f"{credential} {malformed} {digest}")
    except ValueError:
        info = sys.exc_info()
        reporter = CredentialExceptionReporter(request, *info)
        rendered = [reporter.get_traceback_text(), reporter.get_traceback_html()]
        record = logging.LogRecord(
            "gunicorn.error",
            logging.ERROR,
            __file__,
            1,
            f"{URL}?credential={encoded} {malformed} {digest}",
            (),
            info,
        )
        record.request = request
        TokenLogFilter().filter(record)
        rendered.append(logging.Formatter().format(record))
    for diagnostic in rendered:
        assert all(value not in diagnostic for value in (credential, encoded, malformed, digest))
    assert not caplog.records
    assert reverse("health-application") == URL
