# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import logging
import sys
from datetime import timedelta

import pytest
from django.http import HttpResponse
from django.test import Client, RequestFactory
from django.urls import resolve, reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.security import CredentialExceptionReporter, SetupSecurityMiddleware
from apps.accounts.services import create_setup_token
from apps.report_transfer.security import TokenLogFilter


@pytest.fixture
def setup_credential(db):
    actor = User.objects.create_user("issuer@example.test", "Issuer", "password")
    return create_setup_token(actor=actor, email="new@example.test", display_name="New")


def assert_safe(records, token):
    assert records
    assert all(token not in r.getMessage() and token not in (r.exc_text or "") for r in records)


@pytest.mark.parametrize("secure", [False, True])
def test_setup_get_and_csrf_valid_post_preserve_consumption(setup_credential, caplog, secure):
    record, token = setup_credential
    client = Client(enforce_csrf_checks=True)
    url = reverse("accounts-setup", args=(token,))
    start = client.get(url, secure=secure)
    assert start.status_code == 303 and not start.content
    assert start["Cache-Control"] == "private, no-store"
    assert start["X-Robots-Tag"] == "noindex, nofollow, noarchive"
    url = start["Location"]
    assert token not in url
    form = client.get(url, secure=secure)
    assert form.status_code == 200 and token.encode() not in form.content
    assert f'action="{url}"' in form.content.decode()
    assert form["Referrer-Policy"] == "origin"
    assert "form-action 'self'" in form["Content-Security-Policy"]
    record.refresh_from_db()
    assert record.used_at is None
    data = {
        "password": "short",
        "password_confirm": "short",
        "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
    }
    error = client.post(url, data, secure=secure, HTTP_REFERER="https://testserver" + url)
    assert error.context["form"].errors and not set(start.cookies).intersection(error.cookies)
    password = "Disposable-password-937!"
    response = client.post(
        url,
        {
            "password": password,
            "password_confirm": password,
            "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
        },
        secure=secure,
        HTTP_REFERER="https://testserver" + url,
    )
    assert response.status_code == 302
    assert response.cookies[next(iter(start.cookies))]["max-age"] == 0
    record.refresh_from_db()
    record.user.refresh_from_db()
    assert record.used_at is not None
    assert record.user.is_active and record.user.check_password(password)
    assert not record.user.mfa_enabled
    assert "_auth_user_id" not in client.session
    response = client.post(
        reverse("accounts-login"),
        {
            "email": record.user.email,
            "password": password,
            "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
        },
        secure=secure,
        HTTP_REFERER="https://testserver" + url,
    )
    assert response.status_code == 302 and response["Location"] == reverse("accounts-mfa-enroll")
    assert client.get(response["Location"]).status_code == 200
    assert all(token not in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("expired", [False, True])
def test_invalid_and_expired_setup_rejected(setup_credential, expired, caplog):
    record, token = setup_credential
    if expired:
        record.expires_at = timezone.now() - timedelta(seconds=1)
        record.save()
    else:
        token += "invalid"
    password = "Disposable-password-937!"
    client = Client()
    url = client.get(reverse("accounts-setup", args=(token,)))["Location"]
    response = client.post(
        url,
        {
            "password": password,
            "password_confirm": password,
        },
    )
    assert response.status_code == 200
    assert b"invalid or expired" in response.content
    record.refresh_from_db()
    record.user.refresh_from_db()
    assert record.used_at is None and not record.user.is_active
    assert all(token not in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("boundary", ["render", "service", "middleware"])
def test_exception_diagnostics_redact_bare_token(setup_credential, monkeypatch, caplog, boundary):
    record, token = setup_credential

    def fail(*args, **kwargs):
        raise RuntimeError("Disposable failure " + token)

    if boundary == "middleware":
        monkeypatch.setattr("django.middleware.security.SecurityMiddleware.process_request", fail)
    else:
        monkeypatch.setattr(
            "apps.accounts.views." + ("render" if boundary == "render" else "consume_setup_token"),
            fail,
        )
    client = Client(raise_request_exception=False)
    url = reverse("accounts-setup", args=(token,))
    if boundary != "middleware":
        url = client.get(url)["Location"]
    response = (
        client.get(url)
        if boundary == "render"
        else client.post(
            url,
            {
                "password": "Disposable-password-937!",
                "password_confirm": "Disposable-password-937!",
            },
        )
    )
    assert response.status_code == 500
    assert_safe(caplog.records, token)
    record.refresh_from_db()
    assert record.used_at is None


@pytest.mark.parametrize("suffix", ["/extra", "//extra", "?credential=duplicate", "%2Fextra"])
def test_malformed_setup_paths_are_redacted(setup_credential, suffix, caplog, settings):
    settings.DEBUG = True
    _, token = setup_credential
    response = Client(enforce_csrf_checks=True).post("/accounts/setup/" + token + suffix)
    assert response.status_code in (403, 404)
    assert token.encode() not in response.content and "Location" not in response
    logging.getLogger("django.request").warning(
        "Rejected %s", response.wsgi_request.get_full_path()
    )
    assert_safe(caplog.records, token)


def test_structured_logs_and_exception_reports(setup_credential):
    _, token = setup_credential
    request = RequestFactory().get(
        "/accounts/setup/" + token + "/?credential=" + token,
        HTTP_REFERER="https://example.test/accounts/setup/" + token,
    )
    request.resolver_match = resolve(request.path)
    log_filter = TokenLogFilter()

    def diagnose(request):
        try:
            local_credential = token
            raise RuntimeError("Disposable " + local_credential)
        except RuntimeError:
            info = sys.exc_info()
            record = logging.LogRecord(
                "django.request",
                logging.ERROR,
                __file__,
                1,
                "Path %(path)s",
                ({"path": request.get_full_path()},),
                info,
            )
            record.request = request
            record.details = {"uri": [request.get_full_path(), token]}
            assert log_filter.filter(record)
            assert token not in logging.Formatter().format(record)
            assert "details" not in record.__dict__
            assert token not in record.__dict__["request"].get_full_path()
            assert token not in str(record.__dict__["request"].META)
            assert token not in str(record.__dict__["request"].resolver_match)
            reporter = CredentialExceptionReporter(request, *info)
            assert token not in reporter.get_traceback_text()
            assert token not in reporter.get_traceback_html()
            assert token not in CredentialExceptionReporter(None, *info).get_traceback_text()
        return HttpResponse()

    SetupSecurityMiddleware(diagnose)(request)
    # Diagnostic protection must not change routing or the submitted credential.
    assert request.path == "/accounts/setup/" + token + "/"
    assert request.resolver_match.kwargs["token"] == token


def test_shared_filter_preserves_report_transfer_and_ordinary_logging():
    filter_ = TokenLogFilter()
    for path in ("/accounts/setup/disposable?key=disposable", "/reports/access/disposable"):
        record = logging.LogRecord("test", logging.ERROR, __file__, 1, "Rejected %s", (path,), None)
        filter_.filter(record)
        assert "disposable" not in record.getMessage()
    ordinary = logging.LogRecord(
        "test", logging.ERROR, __file__, 1, "Ordinary failure %s", ("database unavailable",), None
    )
    filter_.filter(ordinary)
    assert ordinary.getMessage() == "Ordinary failure database unavailable"
    server_record = logging.LogRecord(
        "django.server",
        logging.INFO,
        __file__,
        1,
        "GET /accounts/setup/disposable/ HTTP/1.1",
        (),
        None,
    )
    server_record.request = object()  # runserver supplies its socket, not an HttpRequest
    filter_.filter(server_record)
    assert "disposable" not in server_record.getMessage()


def test_diagnostic_email_subject_and_body_are_sanitized(setup_credential, monkeypatch):
    from django.utils.log import AdminEmailHandler

    _, token = setup_credential
    request = RequestFactory().get("/accounts/setup/" + token + "/?key=" + token)
    from django.contrib.auth.models import AnonymousUser

    request.user = AnonymousUser()
    messages = []

    class CapturingHandler(AdminEmailHandler):
        def send_mail(self, subject, message, **kwargs):
            messages.append((subject, message, kwargs))

    handler = CapturingHandler(include_html=True)
    handler.addFilter(TokenLogFilter())
    try:
        raise RuntimeError("Disposable diagnostic " + token)
    except RuntimeError:
        record = logging.LogRecord(
            "django.security.DisallowedHost",
            logging.ERROR,
            __file__,
            1,
            "Rejected %s",
            (request,),
            sys.exc_info(),
        )
        record.request = request
        handler.handle(record)
    assert messages
    assert token not in str(messages)


def test_unrelated_exception_diagnostics_are_preserved():
    try:
        raise RuntimeError("Ordinary database unavailable")
    except RuntimeError:
        record = logging.LogRecord(
            "ordinary", logging.ERROR, __file__, 1, "Ordinary failure", (), sys.exc_info()
        )
        original = record.exc_info
        TokenLogFilter().filter(record)
        assert record.exc_info is original
        assert "Ordinary database unavailable" in logging.Formatter().format(record)


@pytest.mark.parametrize(
    "path",
    [
        "/ordinary/?next=/accounts/setup/disposable",
        "/accounts%2Fsetup%2Fdisposable",
        "%252Faccounts%252Fsetup%252Fdisposable",
        "/ACCOUNTS/SETUP/disposable/extra",
    ],
)
def test_rejected_and_encoded_uri_diagnostics(path):
    record = logging.LogRecord(
        "django.request", logging.ERROR, __file__, 1, "Rejected %s", (path,), None
    )
    TokenLogFilter().filter(record)
    assert "disposable" not in record.getMessage()


def test_confirmation_bindings_and_deadlines(monkeypatch):
    from uuid import uuid4

    from apps.accounts.handoff import PRIVACY, REPORT, SETUP

    factory = RequestFactory()
    now = timezone.now()
    department = uuid4()
    request = factory.get("/", secure=True)
    start = PRIVACY.start(request, 42, now + timedelta(hours=1), department)
    flow = resolve(start["Location"]).kwargs["flow"]
    name, cookie = next(iter(start.cookies.items()))
    assert cookie["secure"] and cookie["httponly"] and not cookie["domain"]
    assert cookie["samesite"] == "Lax" and cookie["path"] == PRIVACY.path
    assert cookie["max-age"] == 600
    record = logging.LogRecord(
        "gunicorn.error", logging.ERROR, __file__, 1, "Cookie %s", (cookie.value,), None
    )
    TokenLogFilter().filter(record)
    assert record.getMessage() == "Cookie [redacted confirmation]"

    def read(value, *, purpose=PRIVACY, tab=flow, scope=department, host="testserver"):
        header = f"{purpose.prefix}{tab.hex}={value}"
        browser = factory.get("/", secure=True, HTTP_HOST=host, HTTP_COOKIE=header)
        return purpose.read(browser, tab, scope)

    assert read(cookie.value).reference == "42"
    assert PRIVACY.read(request, flow, department) is None
    assert read(cookie.value + "x") is None
    assert read(cookie.value.split(":")[0]) is None
    assert read(cookie.value, scope=uuid4()) is None
    assert read(cookie.value, tab=uuid4()) is None
    assert read(cookie.value, host="localhost") is None
    assert read(cookie.value, purpose=REPORT) is None
    assert read(cookie.value, purpose=SETUP) is None
    assert read(cookie.value + "; " + name + "=" + cookie.value) is None
    early = PRIVACY.start(request, 43, now + timedelta(seconds=40), department)
    early_flow = resolve(early["Location"]).kwargs["flow"]
    short = next(iter(early.cookies.values()))
    assert 0 < short["max-age"] <= 40
    monkeypatch.setattr(timezone, "now", lambda: now + timedelta(seconds=41))
    assert read(short.value, tab=early_flow) is None
    assert read(cookie.value) is not None
    monkeypatch.setattr(timezone, "now", lambda: now + timedelta(seconds=601))
    assert read(cookie.value) is None


def test_setup_tabs_throttle_and_single_use(setup_credential, settings):
    from apps.accounts.handoff import MAX_OPEN, SETUP
    from apps.accounts.models import AuthenticationThrottle
    from apps.accounts.services import record_auth_failure

    first, token = setup_credential
    second, other = create_setup_token(
        actor=first.created_by, email="other@example.test", display_name="Other"
    )
    client = Client()
    url = reverse("accounts-setup", args=[token])
    start = client.get(url)
    first_tab = start["Location"]
    slashless = Client().get(url.rstrip("/"))
    assert slashless.status_code == 303 and token not in slashless["Location"]
    second_tab = client.get(reverse("accounts-setup", args=[other]))["Location"]
    password = "Disposable-password-937!"
    data = {"password": password, "password_confirm": password}
    assert Client().post(first_tab, data).status_code == 200
    assert client.post(url, data).status_code == 200
    assert client.post(second_tab, data).status_code == 302
    assert client.post(second_tab, data).status_code == 200
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.used_at is None and second.used_at is not None
    settings.AUTH_THROTTLE_MAX_FAILURES = 1
    record_auth_failure(
        scope=AuthenticationThrottle.Scope.SETUP, account=str(first.pk), source_ip=None
    )
    for _ in range(MAX_OPEN):
        fresh = client.get(url)["Location"]
        assert b"temporarily unavailable" in client.post(fresh, data).content
    assert b"reopen" in client.get(first_tab).content
    assert (
        sum(bool(c.value) for key, c in client.cookies.items() if key.startswith(SETUP.prefix))
        == MAX_OPEN
    )
    first.refresh_from_db()
    assert first.used_at is None
    record_auth_failure(scope=AuthenticationThrottle.Scope.SETUP, account=token, source_ip=None)
    assert not client.get(url).cookies
