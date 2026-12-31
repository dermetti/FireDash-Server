# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Credential-safe diagnostics, including middleware and exception-report failures."""

from django.utils.html import format_html
from django.views.debug import ExceptionReporter, SafeExceptionReporterFilter

from apps.report_transfer.security import (
    credentials,
    diagnostic_request,
    monitoring_diagnostics,
    monitoring_request,
    redact,
    request_credentials,
    sensitive_diagnostic_request,
    sensitive_path,
    sensitive_request_summary,
)


class SetupSecurityMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        endpoint = sensitive_path(request.path_info)
        sensitive = request if endpoint else None
        monitoring = monitoring_request(request)
        marker = request_credentials.set(credentials(request) if sensitive is None else ())
        monitoring_marker = monitoring_diagnostics.set(monitoring)
        sensitive_marker = sensitive_diagnostic_request.set(sensitive)
        try:
            if sensitive is not None or request_credentials.get() or monitoring:
                request.sensitive_post_parameters = "__ALL__"
            response = self.get_response(request)
            if endpoint in {
                "/accounts/setup",
                "accounts-mfa-enroll",
                "tablet-adopt",
                "tablet-replace",
                "portal-administrator-provision",
                "portal-station-administrator-provision",
            } or (
                request.method == "POST"
                and (
                    endpoint in {"portal-system-department", "portal-station-manage"}
                    or request.path_info == "/system/settings/"
                )
            ):
                response["Cache-Control"] = "private, no-store"
                response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
                response["Referrer-Policy"] = (
                    "no-referrer" if monitoring_request(request) else "origin"
                )
                response["X-Content-Type-Options"] = "nosniff"
                response["X-Frame-Options"] = "DENY"
                if endpoint in {"/accounts/setup", "accounts-mfa-enroll"}:
                    from apps.accounts.views import AUTH_PAGE_CSP

                    response.setdefault("Content-Security-Policy", AUTH_PAGE_CSP)
            return response
        finally:
            sensitive_diagnostic_request.reset(sensitive_marker)
            monitoring_diagnostics.reset(monitoring_marker)
            request_credentials.reset(marker)


class CredentialExceptionFilter(SafeExceptionReporterFilter):
    def get_traceback_frame_variables(self, request, tb_frame):
        if diagnostic_request(request) is not None:
            return []
        # Legal templates can contain private documents and acceptance identity.
        # Redact lower rendering frames too, including GET evidence pages where the
        # sensitive-POST decorator alone cannot protect template/context locals.
        match = request.resolver_match if request is not None else None
        legal_page = match is not None and (
            match.func.__module__ == "apps.portal.legal_views"
            or (
                match.url_name == "portal-system-own-department-association"
                and match.kwargs.get("action") == "confirm"
            )
        )
        if (
            legal_page
            or request_credentials.get()
            or (request is not None and monitoring_request(request))
            or (request is not None and credentials(request))
        ):
            return [(name, "[redacted]") for name in tb_frame.f_locals]
        return super().get_traceback_frame_variables(request, tb_frame)


class CredentialExceptionReporter(ExceptionReporter):
    def _sensitive_report(self):
        request = diagnostic_request(self.request)
        if request is None:
            return None
        summary = sensitive_request_summary(
            request, exception=self.exc_type.__name__ if self.exc_type else None
        )
        return f"Sensitive request failed. Diagnostic details have been suppressed.\n{summary}"

    def _safe_report(self, render):
        if (
            self.request is not None and monitoring_request(self.request)
        ) or monitoring_diagnostics.get():
            return "Monitoring request failed. Diagnostic details have been suppressed."
        marker = request_credentials.set(
            credentials(self.request) if self.request else request_credentials.get()
        )
        try:
            return redact(render())
        finally:
            request_credentials.reset(marker)

    def get_traceback_text(self):
        summary = self._sensitive_report()
        if summary is not None:
            return summary
        return self._safe_report(super().get_traceback_text)

    def get_traceback_html(self):
        summary = self._sensitive_report()
        if summary is not None:
            return format_html("<pre>{}</pre>", summary)
        return self._safe_report(super().get_traceback_html)
