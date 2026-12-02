# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Credential-safe diagnostics, including middleware and exception-report failures."""

from django.views.debug import ExceptionReporter, SafeExceptionReporterFilter

from apps.report_transfer.security import (
    credentials,
    monitoring_diagnostics,
    monitoring_request,
    redact,
    request_credentials,
)


class SetupSecurityMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        marker = request_credentials.set(credentials(request))
        monitoring_marker = monitoring_diagnostics.set(monitoring_request(request))
        if request_credentials.get() or monitoring_diagnostics.get():
            request.sensitive_post_parameters = "__ALL__"
        try:
            return self.get_response(request)
        finally:
            monitoring_diagnostics.reset(monitoring_marker)
            request_credentials.reset(marker)


class CredentialExceptionFilter(SafeExceptionReporterFilter):
    def get_traceback_frame_variables(self, request, tb_frame):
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
        return self._safe_report(super().get_traceback_text)

    def get_traceback_html(self):
        return self._safe_report(super().get_traceback_html)
