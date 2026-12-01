# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Safety acknowledgment and initial legal choice at web administration entry."""

from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.cache import add_never_cache_headers

from apps.authorization.scopes import StationAdminContextError, active_department_ids
from apps.authorization.services import record_ambiguous_station_scope
from apps.organizations.models import Department, DepartmentLegalDecision, Station, Vehicle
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
            "safety_notice",
            "license_document",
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
        if scope is not None:
            status = operational_safety.acknowledgment_status(request, scope)
            if not status.get("safety_acknowledgment"):
                return self._navigate(request, reverse("portal-safety-acknowledgment"))
        if legal_view or request.path.startswith("/system/"):
            return None
        pending = DepartmentLegalDecision.objects.filter(
            department_id__in=active_department_ids(request.user),
            onboarding_required=True,
            onboarding_completed_at__isnull=True,
        )
        department_id = view_kwargs.get("department_id")
        if department_id is None and "station_id" in view_kwargs:
            department_id = (
                Station.objects.filter(pk=view_kwargs["station_id"])
                .values_list("department_id", flat=True)
                .first()
            )
        if department_id is None and "vehicle_id" in view_kwargs:
            department_id = (
                Vehicle.objects.filter(pk=view_kwargs["vehicle_id"])
                .values_list("department_id", flat=True)
                .first()
            )
        if department_id is not None:
            pending = pending.filter(department_id=department_id)
        decision = pending.order_by("department_id").first()
        if decision is None:
            return None
        destination = reverse("portal-legal-initial", args=(decision.department_id,))
        return self._navigate(request, destination)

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
