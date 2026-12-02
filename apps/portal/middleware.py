# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Safety acknowledgment and initial legal choice at web administration entry."""

from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.cache import add_never_cache_headers

from apps.authorization.scopes import StationAdminContextError
from apps.authorization.services import record_ambiguous_station_scope
from apps.organizations.models import Department
from apps.portal import operational_safety

ADMIN_MODULES = frozenset(
    f"apps.{name}"
    for name in (
        "portal.views",
        "file_library.views",
        "file_library.explorer_views",
        "reference_data.views",
        "ingestion.views",
        "personnel.views",
        "publications.views",
        "tablets.views",
    )
)


class InitialLegalChoiceMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        # Web administration only. Authentication, tablet APIs and emergency
        # report sessions use separate views and remain outside onboarding.
        module = view_func.__module__
        legal_view = module == "apps.portal.legal_views"
        if (
            (module not in ADMIN_MODULES and not legal_view)
            or not request.user.is_authenticated
            or not request.user.is_active
        ):
            return None
        if legal_view and view_func.__name__ in (
            "safety_acknowledgment",
            "initial_choice",
            "safety_notice",
            "license_document",
            "evidence",
            "accepted_infrastructure",
            "review_download",
        ):
            return None
        try:
            scope = operational_safety.request_safety_scope(request)
        except StationAdminContextError as error:
            department_id = view_kwargs.get("department_id")
            department = (
                Department.objects.filter(pk=department_id).first() if department_id else None
            )
            record_ambiguous_station_scope(request, department)
            raise PermissionDenied(str(error)) from error
        if scope is None or scope.department is None or request.path.startswith("/system/"):
            return None
        if scope.station is not None:
            status = operational_safety.acknowledgment_status(request, scope)
            if not status.get("safety_acknowledgment"):
                return self._navigate(request, reverse("portal-safety-acknowledgment"))
            return None
        department = scope.department
        # Only one active department administrator membership is allowed per user.
        # Let the target view enforce authorization for explicitly unrelated scopes.
        if view_kwargs.get("department_id") not in (None, department.pk):
            return None
        state = operational_safety.department_onboarding(request, department)
        if legal_view and view_func.__name__ == "review":
            if not state.safety_required and not state.licensing_required:
                return None
        if state.pending:
            return self._navigate(request, reverse("portal-legal-initial", args=(department.pk,)))
        return None

    @staticmethod
    def _navigate(request, destination):
        # Never execute/replay the intercepted mutation. HTMX must navigate the
        # whole page instead of swapping the choice page into an arbitrary panel.
        if request.headers.get("HX-Request") == "true":
            response = HttpResponse(status=200)
            response["HX-Redirect"] = destination
        else:
            response = redirect(destination)
        add_never_cache_headers(response)
        return response
