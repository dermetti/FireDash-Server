# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import pytest
from django.test import Client
from django.urls import reverse


@pytest.mark.django_db
def test_setup_page_security_headers_allow_same_origin_form_posts() -> None:
    response = Client().get("/accounts/setup/a-valid-looking-token/", HTTP_HOST="localhost")

    assert response.status_code == 303
    assert "sandbox" not in response["Content-Security-Policy"].lower()
    assert "form-action 'self'" in response["Content-Security-Policy"]
    assert response["X-Frame-Options"] == "DENY"
    assert response["Referrer-Policy"] == "origin"


@pytest.mark.django_db
def test_setup_page_csrf_accepts_same_origin_and_rejects_null_origin() -> None:
    client = Client(enforce_csrf_checks=True)
    path = "/accounts/setup/a-valid-looking-token/"
    host = "127.0.0.1:8000"
    path = client.get(path, HTTP_HOST=host)["Location"]
    csrf_token = client.get(path, HTTP_HOST=host).cookies["csrftoken"].value

    same_origin = client.post(
        path,
        {"csrfmiddlewaretoken": csrf_token},
        HTTP_HOST=host,
        HTTP_ORIGIN="http://127.0.0.1:8000",
    )
    null_origin = client.post(
        path,
        {"csrfmiddlewaretoken": csrf_token},
        HTTP_HOST=host,
        HTTP_ORIGIN="null",
    )

    assert same_origin.status_code == 200
    assert null_origin.status_code == 403


@pytest.mark.django_db
def test_login_page_csrf_accepts_same_origin_and_rejects_null_origin() -> None:
    client = Client(enforce_csrf_checks=True)
    path = "/accounts/login/"
    host = "127.0.0.1:8000"
    login_page = client.get(path, HTTP_HOST=host)
    csrf_token = login_page.cookies["csrftoken"].value

    same_origin = client.post(
        path,
        {"csrfmiddlewaretoken": csrf_token},
        HTTP_HOST=host,
        HTTP_ORIGIN="http://127.0.0.1:8000",
    )
    null_origin = client.post(
        path,
        {"csrfmiddlewaretoken": csrf_token},
        HTTP_HOST=host,
        HTTP_ORIGIN="null",
    )

    assert login_page["Referrer-Policy"] == "origin"
    assert same_origin.status_code == 200
    assert null_origin.status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize("failure", ["missing", "invalid", "origin"])
def test_csrf_error_hides_login_submission_and_diagnostics(settings, failure: str) -> None:
    settings.DEBUG = True
    settings.CSRF_TRUSTED_ORIGINS = []
    browser = Client(enforce_csrf_checks=True)
    path = reverse("accounts-login")
    form = browser.get(path, secure=True)
    csrf_token = str(form.context["csrf_token"])
    email = "private-submission@example.test"
    password = "private-submitted-password"
    invalid_token = "private-invalid-csrf-token"
    untrusted_origin = "https://private-untrusted-origin.example.test"
    data = {"email": email, "password": password}
    if failure != "missing":
        data["csrfmiddlewaretoken"] = invalid_token if failure == "invalid" else csrf_token

    rejected = browser.post(
        path,
        data,
        secure=True,
        HTTP_ORIGIN=untrusted_origin if failure == "origin" else "https://testserver",
    )
    assert rejected.status_code == 403
    assert "403_csrf.html" in [template.name for template in rejected.templates]
    assert "no-store" in rejected["Cache-Control"]
    assert rejected["X-Content-Type-Options"] == "nosniff"
    assert rejected["X-Frame-Options"] == "DENY"
    assert rejected["Referrer-Policy"] == "same-origin"
    for private_value in (
        email,
        password,
        csrf_token,
        invalid_token,
        untrusted_origin,
        "csrfmiddlewaretoken",
        "CSRF token missing",
        "incorrect length",
        "Origin checking failed",
        "DEBUG",
        rejected["X-Request-ID"],
    ):
        assert private_value.encode() not in rejected.content
