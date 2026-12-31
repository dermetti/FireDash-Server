# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import json
import logging
from uuid import UUID

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.accounts import views as account_views
from apps.accounts.models import User
from apps.accounts.tests.test_setup_confidentiality import setup_credential as setup_credential
from apps.authorization.models import DepartmentMembership, SystemRole
from apps.organizations.models import Department, Station
from apps.portal import views as portal_views
from apps.tablets import views as tablet_views
from apps.tablets.tests.conftest import _adopt
from apps.tablets.tests.conftest import department_user as department_user
from apps.tablets.tests.conftest import operational_tablet as operational_tablet
from apps.tablets.tests.test_api_diagnostics import (
    HEADER_SECRET,
    LOCAL_SECRET,
    QUERY_SECRET,
    assert_safe_failure,
    fail_with_private_diagnostics,
)
from apps.tablets.tests.test_api_diagnostics import diagnostic_console as diagnostic_console
from apps.tablets.tests.test_api_diagnostics import diagnostic_email as diagnostic_email

__all__ = [
    "department_user",
    "diagnostic_console",
    "diagnostic_email",
    "operational_tablet",
    "setup_credential",
]

PASSWORD = "Synthetic-web-password-954!"
CODE = "981042731"
PENDING = "synthetic-pending-reauth-token"


def _post(client, url, data=None):
    return client.post(
        url, data or {}, query_params={"private": QUERY_SECRET}, HTTP_X_PRIVATE=HEADER_SECRET
    )


def _start_mfa(client, user):
    session = client.session
    session["pending_mfa_version"] = user.security_version
    session["pending_mfa_user_id"] = str(user.id)
    session["pending_mfa_started_at"] = timezone.now().timestamp()
    session.save()


def _recent_login(client, user):
    client.force_login(user)
    session = client.session
    session["recent_reauthentication_at"] = timezone.now().timestamp()
    session.save()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "endpoint",
    ["accounts-login", "accounts-setup", "accounts-mfa-verify", "accounts-reauthenticate"],
)
def test_account_post_failure_diagnostics(
    endpoint, setup_credential, monkeypatch, diagnostic_console, diagnostic_email
):
    client = Client(raise_request_exception=False)
    args: tuple[str, ...] = ()
    if endpoint == "accounts-login":
        data = {"email": "synthetic-account@example.test", "password": PASSWORD}
    elif endpoint == "accounts-setup":
        _, raw_token = setup_credential
        args = (raw_token,)
        data = {"password": PASSWORD, "password_confirm": PASSWORD}
    else:
        user = User.objects.create_user("mfa@example.test", "MFA", PASSWORD, mfa_enabled=True)
        if endpoint == "accounts-mfa-verify":
            _start_mfa(client, user)
            data = {"token": CODE}
        else:
            client.force_login(user)
            data = {"token": CODE, "pending": PENDING}

    secrets = (*args, *data.values())

    def fail(*args, **kwargs):
        fail_with_private_diagnostics(*secrets)

    monkeypatch.setattr(
        account_views, "consume_setup_token" if endpoint == "accounts-setup" else "render", fail
    )
    url = reverse(endpoint, args=args)
    if endpoint == "accounts-setup":
        start = client.get(url)
        url = start["Location"]
        secrets = (*secrets, next(iter(start.cookies.values())).value)
        endpoint = "accounts-setup-confirm"
    response = _post(client, url, data)
    assert_safe_failure(response, diagnostic_console, diagnostic_email, endpoint, "POST", *secrets)


@pytest.mark.django_db
def test_mfa_enrollment_failure_hides_totp_secret_and_encoded_qr(
    monkeypatch, diagnostic_console, diagnostic_email
):
    client = Client(raise_request_exception=False)
    user = User.objects.create_user("enroll@example.test", "Enroll", PASSWORD)
    _start_mfa(client, user)
    seen = []

    def render(request, template, context):
        assert template == "accounts/mfa_enroll.html"
        device = TOTPDevice.objects.get(user=user, confirmed=False)
        seen.extend([device.key, device.config_url, context["qr_code"], request.POST["token"]])
        fail_with_private_diagnostics(*seen)

    monkeypatch.setattr(account_views, "render", render)
    response = _post(client, reverse("accounts-mfa-enroll"), {"token": CODE})
    assert len(seen) == 4
    assert_safe_failure(
        response, diagnostic_console, diagnostic_email, "accounts-mfa-enroll", "POST", *seen
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "endpoint",
    [
        "portal-system-department",
        "portal-station-manage",
        "portal-administrator-provision",
        "portal-station-administrator-provision",
    ],
)
def test_administrator_provisioning_failure_hides_generated_setup_link(
    endpoint, monkeypatch, diagnostic_console, diagnostic_email
):
    client = Client(raise_request_exception=False)
    user = User.objects.create_user("issuer@example.test", "Issuer", PASSWORD)
    department = Department.objects.create(name="One", short_code="ONE", created_by=user)
    station = Station.objects.create(department=department, name="One", short_code="ONE")
    args: tuple[UUID, ...] = (department.id,)
    if endpoint == "portal-system-department":
        SystemRole.objects.create(user=user)
    else:
        DepartmentMembership.objects.create(user=user, department=department, created_by=user)
        if endpoint == "portal-station-manage":
            args = (station.id,)
        elif endpoint == "portal-station-administrator-provision":
            args = (department.id, station.id)
    _recent_login(client, user)
    seen = []

    def render(request, template, context):
        assert template == "portal/setup_link.html"
        setup_url = context["setup_url"]
        seen.extend([setup_url.strip("/").rsplit("/", 1)[-1], setup_url])
        fail_with_private_diagnostics(*seen)

    monkeypatch.setattr(portal_views, "render", render)
    response = _post(
        client,
        reverse(endpoint, args=args),
        {"action": "provision", "email": "new@example.test", "display_name": "New"},
    )
    assert len(seen) == 2
    assert_safe_failure(response, diagnostic_console, diagnostic_email, endpoint, "POST", *seen)


@pytest.mark.parametrize("endpoint", ["tablet-adopt", "tablet-replace"])
@pytest.mark.parametrize("boundary", ["qr", "render", "middleware"])
def test_tablet_invitation_failure_hides_generated_credentials(
    endpoint, boundary, operational_tablet, monkeypatch, diagnostic_console, diagnostic_email
):
    user, tablet = operational_tablet
    if endpoint == "tablet-replace":
        _adopt(user, tablet)
    client = Client(raise_request_exception=False)
    _recent_login(client, user)
    seen = []
    render_template = tablet_views.render

    def make_qr(payload):
        seen.extend([json.loads(payload)["token"], payload])
        fail_with_private_diagnostics(*seen)

    def render(request, template, context):
        assert template == "tablets/invitation.html"
        seen.extend([context["token"], context["qr_code"]])
        if boundary == "render":
            fail_with_private_diagnostics(*seen)
        return render_template(request, template, context)

    def process_response(self, request, response):
        assert response.status_code == 200 and all(
            value.encode() in response.content for value in seen
        )
        fail_with_private_diagnostics(*seen)

    if boundary == "qr":
        monkeypatch.setattr(tablet_views.qrcode, "make", make_qr)
    else:
        monkeypatch.setattr(tablet_views, "render", render)
    if boundary == "middleware":
        monkeypatch.setattr(
            "django.middleware.common.CommonMiddleware.process_response", process_response
        )
    response = _post(client, reverse(endpoint, args=(tablet.department_id, tablet.id)))
    assert len(seen) == 2
    assert_safe_failure(response, diagnostic_console, diagnostic_email, endpoint, "POST", *seen)


@pytest.mark.django_db
def test_credential_diagnostics_before_resolution_and_after_middleware(
    monkeypatch, diagnostic_console, diagnostic_email
):
    def fail(self, request):
        fail_with_private_diagnostics(request.POST["password"], request.GET["private"])

    monkeypatch.setattr("django.middleware.security.SecurityMiddleware.process_request", fail)
    client = Client(raise_request_exception=False)
    endpoint = "accounts-login"
    response = _post(client, reverse(endpoint), {"password": PASSWORD})
    assert response.wsgi_request.resolver_match is None
    assert response.status_code == 500
    assert len(diagnostic_email) == 1
    message = diagnostic_email[0]

    # The dev server logs the request line after the request context has reset.
    logging.getLogger("django.server").info(
        '"%s" %s %s',
        f"POST {reverse(endpoint)}?private={QUERY_SECRET} HTTP/1.1",
        "500",
        "0",
        extra={"status_code": 500, "request": object()},
    )
    for output in (
        diagnostic_console.getvalue(),
        message.subject,
        message.body,
        message.alternatives[0].content,
    ):
        assert f"endpoint={endpoint}" in output
        assert "exception=RuntimeError" in output
        assert all(
            secret not in output for secret in (PASSWORD, QUERY_SECRET, HEADER_SECRET, LOCAL_SECRET)
        )
    assert f"endpoint={endpoint} status=500" in diagnostic_console.getvalue()


@pytest.mark.parametrize("accept", ["text/plain", "text/html"])
@pytest.mark.django_db
def test_debug_login_exception_report_is_allowlisted(
    accept, settings, monkeypatch, diagnostic_console
):
    settings.DEBUG = True

    def authenticate(request, **credentials):
        fail_with_private_diagnostics(credentials["password"])

    monkeypatch.setattr(account_views, "authenticate", authenticate)
    response = Client(raise_request_exception=False).post(
        reverse("accounts-login"),
        {"email": "debug@example.test", "password": PASSWORD},
        HTTP_ACCEPT=accept,
    )
    assert response.status_code == 500
    for output in (response.content.decode(), diagnostic_console.getvalue()):
        assert "endpoint=accounts-login" in output
        assert "exception=RuntimeError" in output
        assert PASSWORD not in output
        assert LOCAL_SECRET not in output


def test_privacy_bearer_and_session_do_not_reach_diagnostics(
    monkeypatch, diagnostic_console, diagnostic_email
):
    from uuid import uuid4

    from apps.privacy.access import COOKIE

    token = "synthetic-privacy-bearer-834"
    session_value = "synthetic-privacy-session-391"
    path = reverse("privacy-activate", args=(uuid4(), token))

    def fail(_middleware, request):
        fail_with_private_diagnostics(request.path_info, request.COOKIES[COOKIE])

    monkeypatch.setattr("django.middleware.security.SecurityMiddleware.process_request", fail)
    browser = Client(raise_request_exception=False)
    browser.cookies[COOKIE] = session_value
    response = browser.get(path, {"private": QUERY_SECRET}, secure=True)
    assert response.status_code == 500
    assert response["Referrer-Policy"] == "no-referrer"
    assert "no-store" in response["Cache-Control"]
    assert len(diagnostic_email) == 1
    message = diagnostic_email[0]
    for output in (
        diagnostic_console.getvalue(),
        message.subject,
        message.body,
        message.alternatives[0].content,
    ):
        assert "endpoint=/privacy" in output
        assert "exception=RuntimeError" in output
        assert all(
            value not in output for value in (token, session_value, QUERY_SECRET, LOCAL_SECRET)
        )


@pytest.mark.django_db
def test_email_change_failure_hides_account_addresses_and_credentials(
    monkeypatch, diagnostic_console, diagnostic_email
):
    client = Client(raise_request_exception=False)
    actor = User.objects.create_user("old-address@example.test", "Administrator", PASSWORD)
    department = Department.objects.create(name="One", short_code="ONE", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    _recent_login(client, actor)
    endpoint = "portal-administrator-detail"
    email = "new-address@example.test"

    def fail(**kwargs):
        fail_with_private_diagnostics(
            kwargs["user"].email, kwargs["new_email"], kwargs["password"], kwargs["token"]
        )

    monkeypatch.setattr(portal_views, "change_administrator_email", fail)
    response = _post(
        client,
        reverse(endpoint, args=[department.pk, actor.pk]),
        {
            "action": "email",
            "new_email": email,
            "confirm_email": email,
            "password": PASSWORD,
            "token": CODE,
        },
    )
    assert_safe_failure(
        response,
        diagnostic_console,
        diagnostic_email,
        endpoint,
        "POST",
        actor.email,
        email,
        PASSWORD,
        CODE,
    )
