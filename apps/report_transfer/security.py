# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Portal response hardening and defense-in-depth application log redaction."""

import logging
import re
import traceback
from contextvars import ContextVar
from copy import copy
from urllib.parse import unquote
from uuid import UUID

from django.conf import settings
from django.core.checks import Error, register
from django.http import HttpRequest, HttpResponse, QueryDict
from django.urls import ResolverMatch
from django.utils.translation import override

from apps.health.tokens import APPLICATION_PATH

MEMBER_SCRIPT = "sha384-ZhqDvbMi8/X+HL8i7aCYebHXgRRPShaPu/q79YlMyhkNawHdYdgmdAiASCiEVaZ8"

TOKEN_PATH = re.compile(r"/reports/access/[^/\s?\"'<>]+")
PRIVACY_PATH = re.compile(r"""/privacy(?=[/\s?"'<>]|$)[^\s"'<>]*""", re.IGNORECASE)
PRIVACY_ADMIN_PATH = re.compile(
    r"/departments/[^/\s]+/(?:settings/privacy|privacy|(?:people|phonebook)/[^/\s]+/offboard)(?:/[^\s\"'<>]*)?",
    re.IGNORECASE,
)
PRIVACY_TOKEN = re.compile(r"/privacy/[^/]+/access/([^/\s?\"'<>]+)", re.IGNORECASE)
SETUP_PATH = re.compile(r"/accounts/setup[^\s\"'<>]*", re.IGNORECASE)
MONITORING_PATH = re.compile(r"/health/application[^\s\"'<>]*")
HANDOFF_VALUE = re.compile(r"[A-Za-z0-9_-]{1,256}:fdc:[A-Za-z0-9]+:fdc:[A-Za-z0-9_-]+")
MONITORING_TOKEN = re.compile(r"fdm_[A-Za-z0-9_-]+")
MONITORING_DIGEST = re.compile(r"\b[0-9a-f]{64}\b")
request_credentials: ContextVar[tuple[str, ...]] = ContextVar("request_credentials", default=())
monitoring_diagnostics: ContextVar[bool] = ContextVar("monitoring_diagnostics", default=False)
sensitive_diagnostic_request: ContextVar[HttpRequest | None] = ContextVar(
    "sensitive_diagnostic_request", default=None
)
SENSITIVE_PATHS = ("/api/v1/tablet", "/api/v1/adoption", "/reports", "/accounts/setup", "/privacy")
# Match before URL resolution so failures in middleware and request-line logs are
# covered too. Fallback endpoint labels contain no captured path components.
SENSITIVE_WEB_PATHS = tuple(
    (re.compile(pattern), endpoint)
    for pattern, endpoint in (
        (r"/accounts/login/?", "accounts-login"),
        (r"/accounts/mfa/enroll/?", "accounts-mfa-enroll"),
        (r"/accounts/mfa/verify/?", "accounts-mfa-verify"),
        (r"/accounts/reauthenticate/?", "accounts-reauthenticate"),
        (r"/system/departments/[^/]+/?", "portal-system-department"),
        (r"/stations/[^/]+/?", "portal-station-manage"),
        (r"/departments/[^/]+/administrators/provision/?", "portal-administrator-provision"),
        (r"/departments/[^/]+/administrators/[^/]+/?", "portal-administrator-detail"),
        (
            r"/departments/[^/]+/stations/[^/]+/administrators/provision/?",
            "portal-station-administrator-provision",
        ),
        (r"/departments/[^/]+/tablets/[^/]+/adopt/?", "tablet-adopt"),
        (r"/departments/[^/]+/tablets/[^/]+/replace/?", "tablet-replace"),
    )
)
HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"})
VALIDATION_CODES = frozenset({"parse_error", "validation_error"})
LOG_RECORD_FIELDS = frozenset(vars(logging.makeLogRecord({}))) | {"status_code"}
SANITIZED_RECORD = object()


def _decoded_diagnostic(value: str) -> str:
    # Bound work for attacker-controlled nested encodings; never emit the
    # original undecoded value when that bound is reached.
    for _ in range(8):
        decoded = unquote(value)
        if decoded == value:
            return value
        value = decoded
    return "[redacted encoded diagnostic]"


def monitoring_request(request):
    return request.path_info.startswith(APPLICATION_PATH) or getattr(
        request, "sensitive_monitoring_action", False
    )


def privacy_path(path: str) -> bool:
    path = "/" + _decoded_diagnostic(path).lstrip("/")
    return path == "/privacy" or path.startswith("/privacy/")


def sensitive_path(path: str) -> str:
    if privacy_path(path):
        return "/privacy"
    if PRIVACY_ADMIN_PATH.fullmatch(_decoded_diagnostic(path)):
        return "department-privacy"
    for prefix in SENSITIVE_PATHS:
        if path == prefix or path.startswith(prefix + "/"):
            return prefix
    return next(
        (endpoint for pattern, endpoint in SENSITIVE_WEB_PATHS if pattern.fullmatch(path)), ""
    )


def diagnostic_request(request: HttpRequest | None = None) -> HttpRequest | None:
    if isinstance(request, _DiagnosticRequest) or (
        request is not None and sensitive_path(request.path_info)
    ):
        return request
    return sensitive_diagnostic_request.get()


class _DiagnosticRequest(HttpRequest):
    """Request metadata safe to hand to Django's administrator email handler."""

    def __init__(self, path: str, summary: str) -> None:
        super().__init__()
        self.path = self.path_info = path
        self.summary = summary


def sensitive_request_summary(
    request: HttpRequest, *, status: int | None = None, exception: str | None = None
) -> str:
    if isinstance(request, _DiagnosticRequest):
        return request.summary
    fields = [f"method={request.method if request.method in HTTP_METHODS else 'unknown'}"]
    match = request.resolver_match
    endpoint = (
        match.url_name
        if match is not None and match.url_name
        else sensitive_path(request.path_info)
    )
    fields.append(f"endpoint={endpoint}")
    request_id = getattr(request, "request_id", None)
    if isinstance(request_id, UUID):
        fields.append(f"request_id={request_id}")
    if status is not None:
        fields.append(f"status={status}")
    if exception:
        fields.append(f"exception={exception}")
    return " ".join(fields)


def _server_diagnostic_request(record: logging.LogRecord) -> HttpRequest | None:
    # Django's development server emits its request line after middleware returns.
    if record.name != "django.server" or not isinstance(record.args, tuple) or not record.args:
        return None
    request_line = record.args[0]
    parts = request_line.split(None, 2) if isinstance(request_line, str) else []
    if len(parts) < 2:
        return None
    target_path = _decoded_diagnostic(parts[1].partition("?")[0]).partition("?")[0]
    path = "/" + target_path.lstrip("/")
    if not sensitive_path(path):
        return None
    request = HttpRequest()
    request.method = parts[0]
    request.path = request.path_info = path
    return request


def _filter_sensitive_record(record: logging.LogRecord, request: HttpRequest) -> None:
    status = getattr(record, "status_code", None)
    status = status if type(status) is int and 100 <= status <= 599 else None
    exception = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else None
    code = getattr(record, "diagnostic_code", None)
    summary = sensitive_request_summary(request, status=status, exception=exception)
    if isinstance(code, str) and code in VALIDATION_CODES:
        summary += f" code={code}"
    for key in vars(record).keys() - LOG_RECORD_FIELDS:
        delattr(record, key)
    record.msg = f"Sensitive request diagnostic: {summary}"
    record.args = ()
    record.exc_info = record.exc_text = record.stack_info = None
    record.request = _DiagnosticRequest(sensitive_path(request.path_info), summary)
    record.status_code = status
    record._sensitive_diagnostic = SANITIZED_RECORD


def credentials(request):
    values = [request.path, request.get_full_path()]
    values.extend(str(request.META.get(k, "")) for k in ("RAW_URI", "REQUEST_URI", "HTTP_REFERER"))
    found: list[str] = []
    for value in values:
        found.extend(match[1] for match in PRIVACY_TOKEN.finditer(_decoded_diagnostic(value)))
        for match in SETUP_PATH.finditer(_decoded_diagnostic(value)):
            tail = match.group().removeprefix("/accounts/setup").strip("/")
            found.extend(part for part in re.split(r"[/?&=]", tail) if part)
    if monitoring_request(request):
        authorization = request.META.get("HTTP_AUTHORIZATION", "")
        query = request.META.get("QUERY_STRING", "")
        for value in (authorization, query):
            if value:
                decoded_value = _decoded_diagnostic(value)
                found.extend((value, decoded_value))
        if authorization:
            parts = authorization.split(None, 1)
            found.append(_decoded_diagnostic(parts[-1] if parts else authorization))
    return tuple(found)


def redact(value):
    if isinstance(value, HttpRequest | BaseException):
        return redact(str(value))
    if isinstance(value, str):
        decoded = _decoded_diagnostic(value)
        if ":fdc:" in decoded:
            value = HANDOFF_VALUE.sub("[redacted confirmation]", decoded)
            decoded = value
        if (
            SETUP_PATH.search(decoded)
            or TOKEN_PATH.search(decoded)
            or PRIVACY_PATH.search(decoded)
            or PRIVACY_ADMIN_PATH.search(decoded)
            or MONITORING_TOKEN.search(decoded)
            or MONITORING_PATH.search(decoded)
            or monitoring_diagnostics.get()
            or decoded == "[redacted encoded diagnostic]"
        ):
            value = decoded
        value = SETUP_PATH.sub("/accounts/setup/[redacted]", value)
        value = PRIVACY_ADMIN_PATH.sub("/departments/[redacted]/privacy", value)
        value = PRIVACY_PATH.sub("/privacy/[redacted]", value)
        value = TOKEN_PATH.sub("/reports/access/[redacted]", value)
        value = MONITORING_PATH.sub(APPLICATION_PATH, value)
        value = MONITORING_TOKEN.sub("[redacted monitoring token]", value)
        if monitoring_diagnostics.get():
            value = MONITORING_DIGEST.sub("[redacted]", value)
        for credential in request_credentials.get():
            if credential:
                value = value.replace(credential, "[redacted]")
        return value
    if isinstance(value, tuple):
        return tuple(redact(v) for v in value)
    if isinstance(value, dict):
        return {redact(k): redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


class TokenLogFilter(logging.Filter):
    def filter(self, record):
        if getattr(record, "_sensitive_diagnostic", None) is SANITIZED_RECORD:
            return True
        request = getattr(record, "request", None)
        # django.server attaches a socket here, not an HttpRequest.
        if not isinstance(request, HttpRequest):
            request = None
        sensitive_request = diagnostic_request(request) or _server_diagnostic_request(record)
        if sensitive_request is not None:
            _filter_sensitive_record(record, sensitive_request)
            return True
        marker = request_credentials.set(credentials(request)) if request else None
        monitoring = (
            monitoring_request(request) if request is not None else monitoring_diagnostics.get()
        )
        monitoring_marker = monitoring_diagnostics.set(monitoring)
        try:
            record.msg = str(record.msg)
            for key, value in vars(record).copy().items():
                if key not in ("request", "exc_info"):
                    setattr(record, key, redact(value))
            # Also cover custom objects passed through %s/%r arguments.
            rendered = record.getMessage()
            sanitized_message = redact(rendered)
            if rendered != sanitized_message:
                record.msg, record.args = sanitized_message, ()
            if record.exc_info:
                if monitoring:
                    record.exc_text = (
                        "Monitoring request failed. Diagnostic details have been suppressed."
                    )
                    record.exc_info = None
                else:
                    diagnostic = "".join(traceback.format_exception(*record.exc_info))
                    sanitized = redact(diagnostic)
                    if sanitized != diagnostic or request_credentials.get():
                        record.exc_text = sanitized
                        record.exc_info = None
            if request is not None and (request_credentials.get() or monitoring):
                # Keep an HttpRequest for Django's diagnostic handlers, without
                # changing the live request still used for routing/validation.
                record.request = copy(request)
                record.request.path = redact(request.path)
                record.request.path_info = redact(request.path_info)
                record.request.META = redact(request.META)
                if hasattr(request, "environ"):
                    record.request.environ = record.request.META
                record.request.GET = QueryDict(mutable=True)
                if monitoring:
                    for key in ("QUERY_STRING", "HTTP_AUTHORIZATION", "RAW_URI", "REQUEST_URI"):
                        record.request.META.pop(key, None)
                else:
                    for key, values in request.GET.lists():
                        record.request.GET.setlist(redact(key), redact(values))
                # Do not parse a rejected request body while reporting its error.
                record.request.POST = QueryDict()
                if request.resolver_match is not None:
                    match = request.resolver_match
                    # ResolverMatch deliberately disallows copying/pickling.
                    record.request.resolver_match = ResolverMatch(
                        match.func,
                        redact(match.args),
                        redact(match.kwargs),
                        url_name=match.url_name,
                        app_names=[*match.app_names],
                        namespaces=[*match.namespaces],
                        route=match.route,
                        captured_kwargs=redact(getattr(match, "captured_kwargs", None)),
                        extra_kwargs=redact(getattr(match, "extra_kwargs", None)),
                    )
        finally:
            monitoring_diagnostics.reset(monitoring_marker)
            if marker is not None:
                request_credentials.reset(marker)
        return True


class PortalSecurityMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def _privacy_response(self, request):
        from apps.privacy.public_views import page, set_browser_form_origin

        with override("de"):
            if not request.is_secure():
                return page(request, "https", status=403)
            set_browser_form_origin(request)
            response = self.get_response(request)
            if response.status_code == 405:
                allow = response.get("Allow", "")
                response = page(request, "method", status=405)
                response["Allow"] = allow
            return response

    def __call__(self, request):
        privacy = privacy_path(request.path_info)
        portal = privacy or request.path.startswith("/reports/")
        if portal:
            request.sensitive_post_parameters = "__ALL__"
        if privacy:
            response = self._privacy_response(request)
        elif sensitive_path(request.path_info) == "department-privacy":
            with override("de"):
                response = self.get_response(request)
        else:
            response = self.get_response(request)
        if portal:
            response["Cache-Control"] = "private, no-store"
            response["Referrer-Policy"] = "no-referrer" if privacy else "strict-origin"
            response["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'self'; img-src 'self'; "
                "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
            )
            if privacy and getattr(response, "member_declaration_form", False):
                response["Content-Security-Policy"] += f"; script-src '{MEMBER_SCRIPT}'"
            response["X-Frame-Options"] = "DENY"
            response["X-Content-Type-Options"] = "nosniff"
            response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
            for name in (settings.SESSION_COOKIE_NAME, settings.CSRF_COOKIE_NAME):
                if name in response.cookies:
                    response.cookies[name]["secure"] = True
                    response.cookies[name]["samesite"] = "Lax"
                    if name == settings.SESSION_COOKIE_NAME:
                        response.cookies[name]["httponly"] = True
            # Django request/error loggers may render get_full_path after the
            # response; resolution is complete, so scrub their request object.
            if privacy or request.path.startswith("/reports/access/"):
                request.path = redact(request.path)
                request.path_info = redact(request.path_info)
                request.META["QUERY_STRING"] = ""
                for name in ("RAW_URI", "REQUEST_URI", "HTTP_REFERER"):
                    if name in request.META:
                        request.META[name] = "[redacted]"
        return response

    def process_exception(self, request, exception):
        if privacy_path(request.path_info):
            logging.getLogger(__name__).error("Privacy portal request unavailable.")
            from apps.privacy.public_views import page

            try:
                return page(request, "error", status=503)
            except Exception:
                return HttpResponse("Datenschutzportal vorübergehend nicht verfügbar.", status=503)
        if request.path.startswith("/reports/"):
            # Unexpected storage/database/template faults must not produce error
            # reports with bearer URLs, decrypted payload locals or credentials.
            logging.getLogger(__name__).error("Report portal request unavailable.")
            return HttpResponse("Berichtsportal vorübergehend nicht verfügbar.", status=503)
        return None


@register()
def portal_settings(app_configs, **kwargs):
    errors = []
    if settings.SESSION_ENGINE != "django.contrib.sessions.backends.db":
        errors.append(
            Error(
                "Report portal requires database-backed Django sessions.", id="report_transfer.E003"
            )
        )
    for name, ceiling in (("MAILS_PER_MINUTE", 10), ("MAILS_PER_HOUR", 60)):
        value = getattr(settings, "REPORT_TRANSFER_" + name)
        if type(value) is not int or not 1 <= value <= ceiling:
            errors.append(
                Error("Report transfer mail rate limit is invalid.", id="report_transfer.E004")
            )
    if not settings.SESSION_COOKIE_HTTPONLY or settings.SESSION_COOKIE_SAMESITE != "Lax":
        errors.append(
            Error(
                "Report portal requires secure session and CSRF cookies.", id="report_transfer.E005"
            )
        )
    return errors
