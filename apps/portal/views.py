# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# ruff: noqa: E501
from dataclasses import dataclass
from functools import cache
from typing import Any, cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Prefetch, Q
from django.forms import BaseForm
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods

from apps.accounts.models import AccountSetupToken, User
from apps.accounts.reauth import require_recent_reauthentication
from apps.accounts.services import DuplicateEmailError
from apps.application_secrets.crypto import ApplicationSecretError
from apps.assignments.services import AssignmentError
from apps.audit.models import AuditEvent
from apps.authorization.models import (
    ApiVersionCompatibilityPolicy,
    DepartmentMembership,
    StationAdminAssignment,
)
from apps.authorization.scopes import (
    StationAdminContextError,
    active_department_ids,
    active_station_ids,
    is_system_admin,
    sole_effective_department_admin_membership_id,
    visible_departments,
)
from apps.authorization.services import (
    change_administrator_email,
    change_department_status,
    change_own_department,
    change_station_scope,
    create_department,
    is_system_managed_mail_allowed,
    own_department_scope_reference,
    permanently_remove_administrator,
    provision_department_admin,
    provision_station_admin,
    reinstate_department_admin,
    reinstate_station_admin,
    set_api_version_compatibility_policy,
    set_department_locale_time_policy,
    set_department_tablet_asset_number_policy,
    set_department_tablet_lease,
    set_system_impressum,
    set_system_locale_time_policy,
    set_vehicle_rescue_guides_web_url,
    suspend_department_admin,
    suspend_station_admin,
)
from apps.organizations.impressum import IMPRESSUM_EXAMPLE
from apps.organizations.legal import (
    _infrastructure_department_status,
    current_infrastructure_status,
    department_legal_status,
    own_department_association,
    request_infrastructure_status,
)
from apps.organizations.models import Department, Station, SystemImpressum, Vehicle
from apps.organizations.presentation import system_presentation_policy
from apps.organizations.services import (
    activate_station,
    assess_station_lifecycle,
    create_station,
    create_vehicle,
    deactivate_station,
    retire_station,
    retire_vehicle,
    update_station,
    update_vehicle,
)
from apps.portal.forms import (
    AdministratorCredentialsForm,
    AdministratorEmailForm,
    AdministratorForm,
    ApiVersionCompatibilityPolicyForm,
    BrevoMailConfigurationForm,
    DepartmentForm,
    DepartmentOutboundEmailSettingsForm,
    DepartmentStatusForm,
    DepartmentTabletAssetNumberPolicyForm,
    DepartmentTabletLeaseForm,
    FileLibraryQuotaForm,
    ImpressumForm,
    LocaleTimePolicyForm,
    OutboundMailHttpsProxyForm,
    OwnDepartmentForm,
    ReplaceBrevoApiKeyForm,
    ReplaceSmtpCredentialsForm,
    SmtpMailConfigurationForm,
    StationForm,
    StationListFilterForm,
    StationRetirementForm,
    SystemMailDeliveryModeForm,
    VehicleForm,
    VehicleRescueGuidesWebUrlForm,
    quota_display_value,
)
from apps.portal.operational_safety import request_safety_scope
from apps.portal.overview import attention_for_request, attention_total, operational_summary
from apps.privacy.forms import (
    PrivacyConsentExpectationsForm,
    PrivacyRetentionForm,
)
from apps.privacy.models import CONSENT_EXPECTATION_FIELDS, PrivacySubject
from apps.privacy.overview import overview_for_request
from apps.privacy.portal_versions import get_latest_privacy_portal_version
from apps.privacy.services import (
    RetentionConfirmationRequired,
    get_privacy_policy,
    portal_is_enabled,
    update_privacy_policy,
)
from apps.tablets import versions as tablet_versions
from deploy.lib.eula import EULAError
from deploy.lib.eula_status import read_acceptance_identity

STATUS_OPTIONS = {
    "current": "Current",
    "all": "All",
    "active": "Active",
    "pending_setup": "Pending Setup",
    "suspended": "Suspended",
    "deactivated": "Deactivated",
}


@dataclass(frozen=True)
class AdministratorListRow:
    administrator: User
    membership: DepartmentMembership | None
    station_assignment: StationAdminAssignment | None
    lifecycle: str
    protected: bool

    @property
    def scope(self):
        return "Department" if self.membership else "Station"

    @property
    def lifecycle_display(self):
        return STATUS_OPTIONS[self.lifecycle.lower()]

    @property
    def lifecycle_css(self):
        return {
            "ACTIVE": "success",
            "SUSPENDED": "warning",
            "PENDING_SETUP": "info",
            "DEACTIVATED": "secondary",
        }[self.lifecycle]


def _administrator_row(user, protected):
    membership = next(iter(user.current_department_memberships), None)
    assignment = None if membership else next(iter(user.current_station_assignments), None)
    state = (
        "DEACTIVATED"
        if user.offboarded_at
        else "SUSPENDED"
        if user.suspended_at
        else "ACTIVE"
        if user.is_active
        else "PENDING_SETUP"
    )
    return AdministratorListRow(
        user, membership, assignment, state, bool(membership and membership.pk == protected)
    )


def _administrators(department, *, scope="", station="", outstanding=None, status="current"):
    # A historical relationship alone never makes today's identity visible.
    relevant = (
        Q(status="ACTIVE", user__suspended_at=None, user__offboarded_at=None)
        | Q(status="SUSPENDED", user__suspended_at__isnull=False, user__offboarded_at=None)
        | Q(status="REVOKED", revoked_at=F("user__offboarded_at"))
    )
    memberships = DepartmentMembership.objects.filter(relevant, department=department)
    assignments = StationAdminAssignment.objects.filter(relevant, station__department=department)
    if outstanding:
        assignments = assignments.filter(station=outstanding).exclude(status="REVOKED")
    if station:
        assignments = assignments.filter(
            Q(station__short_code__icontains=station) | Q(station__name__icontains=station)
        )
    active = Q(is_active=True, suspended_at=None, offboarded_at=None)
    pending = Q(is_active=False, suspended_at=None, offboarded_at=None) & Q(
        Exists(AccountSetupToken.objects.filter(user_id=OuterRef("pk"), used_at=None))
    )
    suspended = Q(is_active=False, suspended_at__isnull=False, offboarded_at=None)
    deactivated = Q(is_active=False, offboarded_at__isnull=False)
    current = active | pending | suspended
    states = {
        "current": current,
        "all": current | deactivated,
        "active": active,
        "pending_setup": pending,
        "suspended": suspended,
        "deactivated": deactivated,
    }
    users = (
        User.objects.alias(
            has_department=Exists(memberships.filter(user_id=OuterRef("pk"))),
            has_station=Exists(assignments.filter(user_id=OuterRef("pk"))),
        )
        .filter(states.get(status, current), is_staff=False, is_superuser=False)
        .exclude(system_roles__isnull=False)
    )
    if scope == "station" or outstanding:
        users = users.filter(has_department=False, has_station=True)
    elif scope == "department":
        users = users.filter(has_department=True)
    else:
        users = users.filter(Q(has_department=True) | Q(has_station=True))
    return users.prefetch_related(
        Prefetch(
            "department_memberships",
            queryset=memberships.order_by("pk"),
            to_attr="current_department_memberships",
        ),
        Prefetch(
            "station_admin_assignments",
            queryset=assignments.select_related("station").order_by("pk"),
            to_attr="current_station_assignments",
        ),
    ).order_by("email", "pk")


def _mark_active(sections: list[dict[str, object]], path: str) -> None:
    """Mark the nav section/item whose URL matches the current request path."""
    for section in sections:
        if section.get("url") == path:
            section["active"] = True
        children = section.get("children")
        if isinstance(children, list):
            for item in children:
                if isinstance(item, dict) and not item.get("children") and item.get("url") == path:
                    item["active"] = True


def _legal_status_context(
    request, department, *, association=None, infrastructure=None, decision=None
):
    """Share minimal presentation data within a request, never service authority."""
    cached = getattr(request, "_firedash_department_legal_status", {})
    if department.pk not in cached:
        if infrastructure is None:
            association = own_department_association()
            infrastructure = request_infrastructure_status(request)
        from dataclasses import replace

        from apps.organizations.legal import DepartmentAcceptanceState
        from apps.portal.operational_safety import current_agreement_key

        status = department_legal_status(department, association, infrastructure, decision=decision)
        if current_agreement_key(request) == "unavailable" and not status.is_accepted:
            status = replace(status, supplementary_state=DepartmentAcceptanceState.UNAVAILABLE)
        cached[department.pk] = status
        request._firedash_department_legal_status = cached
    return cached[department.pk]


def _nav_context(request):
    # Presentation only: one persisted scope resolution per HTTP request. Legal
    # mutations and evidence access always run their own service authorization.
    cached = getattr(request, "_firedash_navigation", None)
    if cached is None:
        cached = _build_nav_context(request)
        request._firedash_navigation = cached
    return cached.copy()


PRIVACY_SECTIONS = (
    (
        "Personen & Einwilligungen",
        "privacy-overview",
        {
            "privacy-detail",
            "privacy-evidence",
            "privacy-operational-need",
            "privacy-transfer",
            "privacy-transfer-subject",
        },
    ),
    (
        "Einladungen",
        "privacy-invitations",
        {
            "privacy-admit-manual",
            "privacy-admit-csv",
            "privacy-csv-template",
            "privacy-admit-select",
            "privacy-send-invitations",
        },
    ),
    (
        "Datenabgleich",
        "privacy-matching",
        {
            "privacy-access-action",
            "privacy-subject-offboard",
            "privacy-matching-detail",
            "privacy-identity-review",
            "privacy-identity-action",
            "privacy-reconcile",
        },
    ),
)


def _attention_context(request, *, department=None, station=None):
    # Django resolves zero-argument callables only on template lookup. Keep the
    # list in the canonical request cache and memoize its numeric sum here.
    def items():
        return attention_for_request(request, department=department, station=station)

    @cache
    def total():
        return attention_total(items())

    return {"nav_attention": items, "nav_attention_total": total}


def _build_nav_context(request):
    """Build the centralized, role-aware navigation context for the shell.

    The context is intentionally prefixed with ``nav_`` so it never collides
    with per-view template context. There is no ``?nav=`` mode selector: a
    Department Administrator is always department-wide, and a Station
    Administrator is always bound to a single station.
    """
    path = request.path
    station_ambiguous = False
    try:
        scope = request_safety_scope(request)
    except StationAdminContextError:
        scope = None
        station_ambiguous = True
    if scope is not None and scope.department is None:
        sections: list[dict[str, object]] = [
            {"label": "Overview", "url": reverse("dashboard")},
            {"label": "Departments", "url": reverse("portal-system-departments")},
            {
                "label": "System Administration",
                "children": [
                    {"label": "System Data Hub", "url": reverse("portal-system-data-hub")},
                    {"label": "System Publications", "url": reverse("system-publications-list")},
                    {"label": "System Settings", "url": reverse("portal-system-settings")},
                    {"label": "Audit / System Events", "url": reverse("portal-system-audit")},
                    {"label": "Legal", "url": reverse("portal-system-legal")},
                ],
            },
        ]
        _mark_active(sections, path)
        return {
            "is_system_admin": True,
            "nav_role": "system",
            "nav_sections": sections,
            "nav_scope_label": "FireDash Server / System",
            **_attention_context(request),
        }

    if scope is not None and scope.department is not None and scope.station is None:
        department = scope.department
        route = request.resolver_match.url_name if request.resolver_match else None
        # Unlinked manual candidates use the operational privacy detail route.
        if route == "privacy-detail" and request.GET.get("manual") == "1":
            route = "privacy-matching-detail"
        privacy_links = [
            {
                "label": label,
                "url": reverse(name, args=(department.id,)),
                "active": route == name or route in related,
            }
            for label, name, related in PRIVACY_SECTIONS
        ]
        privacy_active = any(link["active"] for link in privacy_links)
        sections = [
            {"label": "Overview", "url": reverse("dashboard")},
            {
                "label": "Distributed Data",
                "children": [
                    {"label": "Data Hub", "url": reverse("portal-data-hub", args=(department.id,))},
                    {
                        "label": "Publications",
                        "url": reverse("publications-list", args=(department.id,)),
                    },
                ],
            },
            {
                "label": "Infrastructure",
                "children": [
                    {"label": "Stations", "url": reverse("portal-stations", args=(department.id,))},
                    {"label": "Tablets", "url": reverse("tablet-list", args=(department.id,))},
                ],
            },
            {
                "label": "Administration",
                "children": [
                    {
                        "label": "Administrator Accounts",
                        "url": reverse("portal-department-manage", args=(department.id,)),
                    },
                    {
                        "label": "System Settings",
                        "url": reverse("portal-department-settings", args=(department.id,)),
                        "active": route
                        in {
                            "portal-department-privacy",
                            "privacy-compliance",
                            "privacy-portal-builder",
                            "privacy-portal-preview",
                            "privacy-portal-publish",
                            "privacy-portal-version",
                            "portal-department-outbound-email",
                        },
                    },
                    {
                        "label": "Datenschutzverwaltung",
                        "url": reverse("privacy-overview", args=(department.id,)),
                        "children": privacy_links if privacy_active else [],
                    },
                    {
                        "label": "Audit Logs",
                        "url": reverse("portal-department-audit", args=(department.id,)),
                    },
                    {
                        "label": "Legal",
                        "url": reverse("portal-department-legal", args=(department.id,)),
                    },
                ],
            },
        ]
        if not request.user.is_superuser:
            cast(list[dict[str, str]], sections[-1]["children"]).insert(
                -2,  # Before Audit Logs and Legal.
                {"label": "Feedback / Tickets", "url": reverse("feedback", args=[department.pk])},
            )
        _mark_active(sections, path)
        return {
            "is_system_admin": False,
            "nav_role": "department",
            "nav_privacy": privacy_links if privacy_active else [],
            "nav_sections": sections,
            "nav_department": department,
            "nav_scope_label": department.name,
            **_attention_context(request, department=department),
        }

    # Station Administrator (station-only). Resolve the single authorized
    # station; an inconsistent multi-station assignment fails safely.
    station = scope.station if scope is not None else None
    if station is not None or station_ambiguous:
        sections = [{"label": "Overview", "url": reverse("dashboard")}]
        if station is not None:
            sections.append(
                {
                    "label": "Station",
                    "children": [
                        {"label": "File Management", "url": reverse("file-library-index")},
                        {
                            "label": "Tablets",
                            "url": reverse("tablet-list", args=(station.department_id,)),
                        },
                        {
                            "label": "Personnel",
                            "url": reverse("personnel-list", args=(station.department_id,)),
                        },
                    ],
                }
            )
        _mark_active(sections, path)
        return {
            "is_system_admin": False,
            "nav_role": "station",
            "nav_sections": sections,
            "nav_station": station,
            "nav_station_ambiguous": station_ambiguous,
            "nav_scope_label": (
                f"{station.department.name} · {station.name} · Station administration"
                if station is not None
                else "Station administrator (inconsistent configuration)"
            ),
            **(_attention_context(request, station=station) if station else {}),
        }

    return {
        "is_system_admin": False,
        "nav_role": None,
        "nav_sections": [],
        "nav_scope_label": "",
    }


def _department_or_403(request: HttpRequest, department_id) -> Department:
    department = get_object_or_404(visible_departments(request.user), pk=department_id)
    if department.id not in active_department_ids(request.user):
        raise PermissionDenied("Department administrator scope is required.")
    return department


def _station_or_404(request: HttpRequest, station_id) -> Station:
    stations = Station.objects.filter(
        Q(pk__in=active_station_ids(request.user))
        | Q(department_id__in=active_department_ids(request.user))
    )
    return get_object_or_404(stations, pk=station_id)


@login_required
@require_http_methods(["GET"])
def scoped_selector(request: HttpRequest, department_id, kind: str) -> HttpResponse:
    """Return scoped UUID options for progressively enhanced relationship selects."""
    department = _department_or_403(request, department_id)
    query = request.GET.get("station_q", request.GET.get("q", "")).strip()[:255]
    selected = ""
    if kind == "stations":
        stations = department.stations.filter(active=True)
        if query:
            stations = stations.filter(Q(name__icontains=query) | Q(short_code__icontains=query))
        options = [
            (
                str(item.id),
                f"{item.name} ({item.short_code})" + (f", {item.city}" if item.city else ""),
            )
            for item in stations.order_by("name", "id")[:25]
        ]
        try:
            selected_station = (
                department.stations.filter(
                    active=True, pk=request.GET.get("station_id", "")
                ).first()
                if request.GET.get("station_id")
                else None
            )
        except (ValueError, ValidationError):
            selected_station = None
        if selected_station:
            selected = str(selected_station.id)
            if selected not in {value for value, _label in options}:
                options.append(
                    (selected, f"{selected_station.name} ({selected_station.short_code})")
                )
    elif kind == "personnel":
        from apps.personnel.models import Person

        personnel = Person.objects.filter(department=department, active=True)
        if query:
            personnel = personnel.filter(
                Q(display_name__icontains=query) | Q(personnel_number__icontains=query)
            )
        options = [
            (str(item.id), item.display_name) for item in personnel.order_by("display_name")[:25]
        ]
    elif kind == "vehicles":
        vehicles = Vehicle.objects.filter(department=department, active=True)
        if query:
            vehicles = vehicles.filter(
                Q(display_name__icontains=query) | Q(call_sign__icontains=query)
            )
        options = [
            (str(item.id), item.display_name) for item in vehicles.order_by("display_name")[:25]
        ]
    elif kind == "departments" and is_system_admin(request.user):
        departments = Department.objects.all()
        if query:
            departments = departments.filter(
                Q(name__icontains=query) | Q(short_code__icontains=query)
            )
        options = [
            (str(item.id), f"{item.name} ({item.short_code})")
            for item in departments.order_by("name")[:25]
        ]
    else:
        raise PermissionDenied("A supported scoped selector is required.")
    return render(
        request, "components/_selector_options.html", {"options": options, "selected": selected}
    )


@login_required
@never_cache
def dashboard(request: HttpRequest) -> HttpResponse:
    context = _nav_context(request)
    context["attention"] = context.get("nav_attention", list)()
    if context.get("nav_role") == "department":
        department = context["nav_department"]
        if portal_is_enabled(department):
            privacy = overview_for_request(request, department).attention
            context["privacy_attention"] = privacy
            context["privacy_warning"] = any(item.level == "warning" for item in privacy)
        context["operational_summary"] = operational_summary(department=department)
    elif context.get("nav_role") == "station" and context.get("nav_station") is not None:
        context["operational_summary"] = operational_summary(station=context["nav_station"])
    elif context.get("nav_role") == "system":
        context["operational_summary"] = operational_summary()
    else:
        context["operational_summary"] = []
    return render(request, "portal/dashboard.html", context)


@login_required
@require_http_methods(["GET", "POST"])
def system_departments(request: HttpRequest) -> HttpResponse:
    if not is_system_admin(request.user):
        raise PermissionDenied("System administrator role is required.")
    form = DepartmentForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        require_recent_reauthentication(request, return_url=reverse("portal-system-departments"))
        is_own = form.cleaned_data["is_own_department"]
        try:
            create_department(actor=request.user, **form.cleaned_data)
        except ValidationError as error:
            form.add_error("is_own_department", error)
        else:
            if not is_own:
                association = own_department_association()
                if (
                    association is not None and association.department_id is not None
                ) or current_infrastructure_status().operating_model is not None:
                    messages.info(
                        request,
                        "Other departments make independent legal decisions. When providing "
                        "infrastructure to another organization, review the applicable "
                        "responsibilities under § 16a of the supplementary EULA.",
                    )
            return redirect("portal-system-departments")
    query = request.GET.get("q", "").strip()
    status = request.GET.get("status", "")
    departments = Department.objects.all().prefetch_related(
        Prefetch(
            "memberships",
            queryset=DepartmentMembership.objects.filter(
                status=DepartmentMembership.Status.ACTIVE
            ).select_related("user"),
        )
    )
    if query:
        departments = departments.filter(Q(name__icontains=query) | Q(short_code__icontains=query))
    if status in Department.Status.values:
        departments = departments.filter(status=status)
    departments = departments.order_by("name", "short_code", "id")
    paginator = Paginator(departments, 100)
    page = paginator.get_page(request.GET.get("page", 1))
    page_query = request.GET.copy()
    page_query.pop("page", None)
    context = {
        "departments": page.object_list,
        "form": form,
        "page": page,
        "total_count": paginator.count,
        "query": query,
        "selected_status": status,
        "page_query": page_query.urlencode(),
        "department_statuses": Department.Status.choices,
    }
    if request.method == "GET" and request.headers.get("HX-Request") == "true":
        return render(request, "portal/_system_department_results.html", context)
    association = own_department_association()
    context["own_department"] = association.department if association else None
    model = request_infrastructure_status(request).operating_model
    context["operating_model_label"] = {
        "self_hosted": "Self-hosted",
        "hosted": "Hosted infrastructure",
    }.get(model or "", "Not recorded")
    return render(request, "portal/system_departments.html", context)


@login_required
@require_http_methods(["GET"])
def system_api_compatibility(request: HttpRequest) -> HttpResponse:
    if not is_system_admin(request.user):
        raise PermissionDenied("System administrator role is required.")
    return redirect("portal-system-settings")


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def system_settings(request: HttpRequest) -> HttpResponse:
    if not is_system_admin(request.user):
        raise PermissionDenied("System administrator role is required.")
    from apps.health import administration as monitoring

    action = request.POST.get("action") if request.method == "POST" else None
    if action in monitoring.ACTIONS:
        return monitoring.change_token(request, action)
    supported = tablet_versions.SUPPORTED_API_MAJORS
    selected_major = None
    if request.method == "POST":
        if action == "app-compatibility":
            selected_major = {str(major): major for major in supported}.get(
                request.POST.get("api_major", "")
            )
            if selected_major is None or "minimum_app_version" not in request.POST:
                raise PermissionDenied("A supported API generation and version field are required.")
        elif action not in {"locale-time", "impressum"}:
            raise PermissionDenied("A supported system settings action is required.")

    policy = system_presentation_policy(request)
    locale_time_form = LocaleTimePolicyForm(
        request.POST if action == "locale-time" else None,
        initial={"locale": policy.locale, "timezone": policy.timezone},
    )
    return_url = reverse("portal-system-settings")
    if action == "locale-time" and locale_time_form.is_valid():
        require_recent_reauthentication(request, return_url=return_url)
        set_system_locale_time_policy(
            actor=request.user,
            locale=locale_time_form.cleaned_data["locale"],
            timezone_name=locale_time_form.cleaned_data["timezone"],
        )
        messages.success(request, "Locale and time display policy was updated.")
        return redirect(return_url)

    policies = {
        row.api_major: row
        for row in ApiVersionCompatibilityPolicy.objects.filter(
            api_major__in=supported
        ).select_related("updated_by")
    }
    compatibility_rows = []
    for major in supported:
        version_policy = policies.get(major)
        minimum = version_policy.minimum_app_version if version_policy else None
        form = ApiVersionCompatibilityPolicyForm(
            request.POST if major == selected_major else None,
            initial={"minimum_app_version": minimum},
            auto_id=f"id_api_{major}_%s",
        )
        if major == selected_major and form.is_valid():
            require_recent_reauthentication(request, return_url=return_url)
            set_api_version_compatibility_policy(
                actor=request.user,
                api_major=major,
                minimum_app_version=form.cleaned_data["minimum_app_version"],
            )
            messages.success(request, f"FireDash app compatibility for API v{major} was updated.")
            return redirect(return_url)
        compatibility_rows.append(
            {"api_major": major, "policy": version_policy, "minimum": minimum, "form": form}
        )
    from apps.outbound_mail.services import get_system_mail_configuration

    impressum = SystemImpressum.objects.filter(pk=1).first() or SystemImpressum()
    impressum_form = ImpressumForm(
        request.POST if action == "impressum" else None,
        initial={
            "mode": impressum.mode,
            "external_url": impressum.external_url,
            "content": impressum.content or IMPRESSUM_EXAMPLE,
            "contact_email": impressum.contact_email,
        },
        auto_id="id_impressum_%s",
    )
    if action == "impressum" and impressum_form.is_valid():
        require_recent_reauthentication(request, return_url=return_url)
        set_system_impressum(actor=request.user, configuration=impressum_form.configuration)
        messages.success(request, "Impressum settings were saved.")
        return redirect(f"{return_url}#impressum")

    return render(
        request,
        "portal/system_settings.html",
        {
            "mail_summary": _system_mail_summary(get_system_mail_configuration()),
            "monitoring": monitoring.settings_context(request),
            "compatibility_rows": compatibility_rows,
            "locale_time_form": locale_time_form,
            "impressum_mode_display": impressum.get_mode_display(),
            "impressum_form": impressum_form,
        },
    )


def _system_dangerous_goods_state():
    """Read the canonical SYSTEM source and its currently distributed publication."""
    from apps.publications.models import DatasetScopeState
    from apps.publications.state import scope_operational_states_for_scopes

    scope = DatasetScopeState.objects.filter(
        scope_type="SYSTEM",
        department__isnull=True,
        station__isnull=True,
        dataset_type_code="dangerous_goods",
    ).first()
    values = {"count": 0, "publication_version": None, "publication_state": None}
    if scope is not None:
        values["count"] = scope.source_revision
        state = scope_operational_states_for_scopes([scope])[0]
        if state["distributed_version"] is not None:
            values["publication_version"] = state["distributed_version"]
            values["publication_state"] = state["current_update_label"] or state["state_label"]
    return values


@login_required
@require_http_methods(["GET"])
def system_data_hub(request: HttpRequest) -> HttpResponse:
    """Gateway for global configuration and globally owned data modules."""
    if not is_system_admin(request.user):
        raise PermissionDenied("System administrator role is required.")
    from apps.authorization.services import vehicle_rescue_guides_capability

    capability = vehicle_rescue_guides_capability()
    modules = (
        {
            "id": "dangerous_goods",
            "url": reverse("ingestion-dangerous-goods"),
            **_system_dangerous_goods_state(),
        },
        {
            "id": "system_vehicle_rescue_guides",
            "url": reverse("portal-system-vehicle-rescue-guides"),
            **capability,
        },
    )
    return render(request, "portal/system_data_hub.html", {"modules": modules})


@login_required
@require_http_methods(["GET", "POST"])
def system_vehicle_rescue_guides(request: HttpRequest) -> HttpResponse:
    """Edit the one global Euro RESCUE web URL through its service boundary."""
    if not is_system_admin(request.user):
        raise PermissionDenied("System administrator role is required.")
    from apps.authorization.services import vehicle_rescue_guides_capability

    capability = vehicle_rescue_guides_capability()
    form = VehicleRescueGuidesWebUrlForm(
        request.POST or None, initial={"web_url": capability["web_url"]}
    )
    if request.method == "POST" and form.is_valid():
        require_recent_reauthentication(
            request, return_url=reverse("portal-system-vehicle-rescue-guides")
        )
        set_vehicle_rescue_guides_web_url(actor=request.user, web_url=form.cleaned_data["web_url"])
        messages.success(request, "Vehicle Rescue Guides web application URL was updated.")
        return redirect("portal-system-vehicle-rescue-guides")
    return render(
        request,
        "portal/system_vehicle_rescue_guides.html",
        {"capability": capability, "form": form},
    )


def _mail_forms(state, *, data=None, action: str = ""):
    """Return only safe outbound-mail configuration form state for the UI."""
    bound = data if action else None
    return {
        "mode_form": SystemMailDeliveryModeForm(
            bound if action == "mode" else None,
            initial={"delivery_mode": state.delivery_mode, "api_provider": state.api_provider},
        ),
        "brevo_form": BrevoMailConfigurationForm(
            bound if action == "brevo_configuration" else None,
            initial={
                "sender_name": state.brevo_sender_name,
                "sender_email": state.brevo_sender_email,
            },
        ),
        "brevo_key_form": ReplaceBrevoApiKeyForm(bound if action == "brevo_key" else None),
        "https_proxy_form": OutboundMailHttpsProxyForm(
            bound if action == "https_proxy" else None,
            initial={"proxy_url": state.outbound_mail_https_proxy or ""},
        ),
        "smtp_form": SmtpMailConfigurationForm(
            bound if action == "smtp_configuration" else None,
            initial={
                "host": state.smtp_host,
                "port": state.smtp_port,
                "tls_mode": state.smtp_tls_mode,
                "sender_name": state.smtp_sender_name,
                "sender_email": state.smtp_sender_email,
            },
        ),
        "smtp_credentials_form": ReplaceSmtpCredentialsForm(
            bound if action == "smtp_credentials" else None
        ),
    }


def _add_mail_form_errors(form: BaseForm, error: ValidationError) -> None:
    """Map mail model field names to their form fields."""
    if not hasattr(error, "error_dict"):
        form.add_error(None, error)
        return
    for model_field, errors in error.error_dict.items():
        field = model_field.removeprefix("smtp_").removeprefix("brevo_")
        form.add_error(field if field in form.fields else None, ValidationError(errors))


def _system_mail_summary(state) -> dict[str, Any]:
    from apps.outbound_mail.resolution import (
        OutboundMailUnavailableReason,
        resolve_system_mail_provider,
    )

    if state.delivery_mode == "DISABLED":
        return {"mode": "Disabled"}
    if state.delivery_mode == "API":
        mode, provider = "Email API", state.api_provider
        sender_name, sender_email = state.brevo_sender_name, state.brevo_sender_email
    else:
        mode = provider = "SMTP"
        sender_name, sender_email = state.smtp_sender_name, state.smtp_sender_email
    reason = resolve_system_mail_provider().unavailable_reason
    verified_at = state.last_verified_at if state.verification_provider == provider else None
    return {
        "mode": mode,
        "provider": "System SMTP" if provider == "SMTP" else provider.title(),
        "sender_name": sender_name,
        "sender_email": sender_email,
        "complete": reason != OutboundMailUnavailableReason.SYSTEM_CONFIGURATION_INCOMPLETE,
        "unavailable": reason == OutboundMailUnavailableReason.PROVIDER_CONFIGURATION,
        "verified_at": verified_at,
        "verification_outcome": state.last_verification_outcome if verified_at else "",
        "verification_code": state.last_verification_code if verified_at else "",
    }


@login_required
@never_cache
@sensitive_post_parameters("api_key", "username", "password", "proxy_url")
@sensitive_variables()
@require_http_methods(["GET", "POST"])
def system_outbound_email(request: HttpRequest) -> HttpResponse:
    """System-admin UI over the audited, write-only outbound-mail services."""
    if not is_system_admin(request.user):
        raise PermissionDenied("System administrator role is required.")

    from apps.application_secrets.crypto import ApplicationSecretError
    from apps.outbound_mail.services import (
        clear_brevo_api_key,
        clear_smtp_credentials,
        configure_brevo,
        configure_outbound_mail_https_proxy,
        configure_smtp,
        get_system_mail_configuration,
        replace_brevo_api_key,
        replace_smtp_credentials,
        set_delivery_mode,
        verify_system_mail_configuration,
    )

    state = get_system_mail_configuration()
    action = request.POST.get("action", "") if request.method == "POST" else ""
    forms = _mail_forms(state, data=request.POST, action=action)
    form = {
        "mode": forms["mode_form"],
        "brevo_configuration": forms["brevo_form"],
        "brevo_key": forms["brevo_key_form"],
        "smtp_configuration": forms["smtp_form"],
        "smtp_credentials": forms["smtp_credentials_form"],
        "https_proxy": forms["https_proxy_form"],
    }.get(action)

    if request.method == "POST":
        if action not in {
            "mode",
            "brevo_configuration",
            "brevo_key",
            "brevo_clear",
            "smtp_configuration",
            "smtp_credentials",
            "smtp_clear",
            "https_proxy",
            "verify",
        }:
            raise PermissionDenied("A supported outbound-email action is required.")
        if form is not None and not form.is_valid():
            pass
        else:
            try:
                require_recent_reauthentication(
                    request, return_url=reverse("portal-system-outbound-email")
                )
                if action == "mode":
                    set_delivery_mode(actor=request.user, **cast(BaseForm, form).cleaned_data)
                    messages.success(request, "Outbound email delivery mode was updated.")
                elif action == "brevo_configuration":
                    configure_brevo(actor=request.user, **cast(BaseForm, form).cleaned_data)
                    messages.success(request, "Email API sender configuration was updated.")
                elif action == "brevo_key":
                    replace_brevo_api_key(actor=request.user, **cast(BaseForm, form).cleaned_data)
                    messages.success(request, "Email API credential was replaced.")
                elif action == "brevo_clear":
                    clear_brevo_api_key(actor=request.user)
                    messages.success(request, "Email API credential was cleared.")
                elif action == "smtp_configuration":
                    configure_smtp(actor=request.user, **cast(BaseForm, form).cleaned_data)
                    messages.success(request, "SMTP configuration was updated.")
                elif action == "smtp_credentials":
                    replace_smtp_credentials(
                        actor=request.user, **cast(BaseForm, form).cleaned_data
                    )
                    messages.success(request, "SMTP credentials were replaced.")
                elif action == "smtp_clear":
                    clear_smtp_credentials(actor=request.user)
                    messages.success(request, "SMTP credentials were cleared.")
                elif action == "https_proxy":
                    configure_outbound_mail_https_proxy(
                        actor=request.user, **cast(BaseForm, form).cleaned_data
                    )
                    messages.success(request, "Outbound email HTTPS egress routing was updated.")
                else:
                    result = verify_system_mail_configuration(actor=request.user)
                    message = "Outbound email provider verification succeeded."
                    if result.outcome != "SUCCESS":
                        message = "Outbound email provider verification did not succeed."
                    messages.info(request, message)
                return redirect("portal-system-outbound-email")
            except ApplicationSecretError:
                if form is not None:
                    form.add_error(
                        None, "Credential storage is unavailable. Check deployment configuration."
                    )
                else:
                    messages.error(request, "Outbound email operation is unavailable.")
            except ValidationError as error:
                if form is not None:
                    _add_mail_form_errors(form, error)
                else:
                    messages.error(
                        request, "Outbound email configuration is incomplete or invalid."
                    )

    if action == "https_proxy" and form is not None and "@" in request.POST.get("proxy_url", ""):
        # Keep field errors while omitting any submitted URL containing credentials.
        form.data = request.POST.copy()
        form.data["proxy_url"] = ""

    from apps.outbound_mail.providers import API_PROVIDER_REGISTRY

    settings_method = request.GET.get("settings_method", "")
    if not settings_method and action in {"smtp_configuration", "smtp_credentials"}:
        settings_method = "SMTP"
    if not settings_method and action in {"brevo_configuration", "brevo_key"}:
        settings_method = "API"
    if settings_method not in {"API", "SMTP"}:
        settings_method = state.delivery_mode if state.delivery_mode in {"API", "SMTP"} else "API"
    provider_choices = [
        (provider, provider.replace("_", " ").title()) for provider in API_PROVIDER_REGISTRY
    ]
    settings_provider = request.GET.get("settings_provider", "")
    if settings_provider not in API_PROVIDER_REGISTRY:
        settings_provider = (
            state.api_provider if state.api_provider in API_PROVIDER_REGISTRY else ""
        )
    if not settings_provider and provider_choices:
        settings_provider = provider_choices[0][0]
    context = {
        "mail": state,
        "settings_method": settings_method,
        "settings_provider": settings_provider,
        "api_provider_choices": provider_choices,
        **forms,
    }
    if request.method == "GET" and request.headers.get("HX-Request") == "true":
        return render(request, "portal/_system_outbound_email_settings.html", context)
    context["mail_summary"] = _system_mail_summary(state)
    context["settings_url"] = reverse("portal-system-settings")
    return render(request, "portal/system_outbound_email.html", context)


@login_required
@require_http_methods(["GET"])
def system_audit(request: HttpRequest) -> HttpResponse:
    if not is_system_admin(request.user):
        raise PermissionDenied("System administrator role is required.")
    query = request.GET.get("q", "").strip()
    department_id = request.GET.get("department", "")
    action = request.GET.get("action", "")
    events = AuditEvent.objects.select_related("actor_user", "department", "station")
    if department_id and department_id != "__all__":
        department = get_object_or_404(Department, pk=department_id)
        events = events.filter(department=department)
    if action:
        events = events.filter(action=action)
    if query:
        events = events.filter(
            Q(action__icontains=query)
            | Q(target_type__icontains=query)
            | Q(actor_user__display_name__icontains=query)
            | Q(actor_user__email__icontains=query)
            | Q(department__name__icontains=query)
        )
    events = events.order_by("-timestamp", "-id")
    paginator = Paginator(events, 100)
    page = paginator.get_page(request.GET.get("page", 1))
    page_query = request.GET.copy()
    page_query.pop("page", None)
    actions = (
        AuditEvent.objects.order_by("action").values_list("action", flat=True).distinct()[:100]
    )
    context = {
        "events": page.object_list,
        "page": page,
        "total_count": paginator.count,
        "departments": Department.objects.order_by("name", "id"),
        "actions": actions,
        "query": query,
        "selected_department": department_id or "__all__",
        "selected_action": action,
        "page_query": page_query.urlencode(),
    }
    if request.headers.get("HX-Request") == "true":
        return render(request, "portal/_system_audit_results.html", context)
    return render(request, "portal/system_audit.html", context)


@login_required
@require_http_methods(["GET"])
def system_audit_detail(request: HttpRequest, event_id) -> HttpResponse:
    if not is_system_admin(request.user):
        raise PermissionDenied("System administrator role is required.")
    event = get_object_or_404(
        AuditEvent.objects.select_related("actor_user", "department", "station"), pk=event_id
    )
    return render(
        request,
        "portal/audit_event_detail.html",
        {"event": event, "back_url": reverse("portal-system-audit"), "system_scope": True},
    )


@login_required
@require_http_methods(["GET", "POST"])
def system_department_detail(request: HttpRequest, department_id) -> HttpResponse:
    if not is_system_admin(request.user):
        raise PermissionDenied("System administrator role is required.")
    department = get_object_or_404(Department, pk=department_id)
    if request.method == "POST" and request.POST.get("action") not in {
        "status",
        "provision",
        "managed-mail-eligibility",
    }:
        raise PermissionDenied("A supported department administration action is required.")
    status_form = DepartmentStatusForm(request.POST or None, initial={"status": department.status})
    admin_form = AdministratorForm()
    if (
        request.method == "POST"
        and request.POST.get("action") == "status"
        and status_form.is_valid()
    ):
        require_recent_reauthentication(
            request,
            return_url=reverse("portal-system-department", args=(department.id,)),
        )
        change_department_status(
            actor=request.user, department=department, status=status_form.cleaned_data["status"]
        )
        return redirect("portal-system-department", department_id=department.id)
    if request.method == "POST" and request.POST.get("action") == "provision":
        require_recent_reauthentication(
            request,
            return_url=reverse("portal-system-department", args=(department.id,)),
        )
        admin_form = AdministratorForm(request.POST)
        if admin_form.is_valid():
            try:
                token = provision_department_admin(
                    actor=request.user, department=department, **admin_form.cleaned_data
                )
            except DuplicateEmailError as error:
                admin_form.add_error("email", str(error))
    if request.method == "POST" and request.POST.get("action") == "managed-mail-eligibility":
        allowed = request.POST.get("allowed")
        if allowed not in {"grant", "revoke"}:
            raise PermissionDenied("A supported managed-mail eligibility action is required.")
        require_recent_reauthentication(
            request,
            return_url=reverse("portal-system-department", args=(department.id,)),
        )
        from apps.authorization.services import set_system_managed_mail_eligibility

        set_system_managed_mail_eligibility(
            actor=request.user, department=department, allowed=allowed == "grant"
        )
        messages.success(
            request,
            "Department may select the FireDash managed mail service."
            if allowed == "grant"
            else "Department access to the FireDash managed mail service was revoked.",
        )
        return redirect("portal-system-department", department_id=department.id)
    if (
        request.method == "POST"
        and request.POST.get("action") == "provision"
        and admin_form.is_valid()
    ):
        return render(
            request,
            "portal/setup_link.html",
            {"setup_url": request.build_absolute_uri(reverse("accounts-setup", args=(token,)))},
        )
    can_bootstrap_admin = (
        department.status == Department.Status.ACTIVE
        and not DepartmentMembership.objects.filter(
            department=department,
            status=DepartmentMembership.Status.ACTIVE,
            user__is_active=True,
        ).exists()
    )
    association = own_department_association()
    infrastructure = current_infrastructure_status()
    legal_status = _legal_status_context(
        request, department, association=association, infrastructure=infrastructure
    )
    infrastructure_scope = _infrastructure_department_status(
        department, association, infrastructure
    )
    return render(
        request,
        "portal/system_department_detail.html",
        {
            "department": department,
            "status_form": status_form,
            "admin_form": admin_form,
            "can_bootstrap_admin": can_bootstrap_admin,
            "legal_status": legal_status,
            "can_confirm_infrastructure_scope": infrastructure_scope.can_confirm_scope,
            "can_designate_own_department": association is None
            or association.department_id is None,
            "system_managed_mail_allowed": is_system_managed_mail_allowed(department=department),
        },
    )


_OWN_DEPARTMENT_ACTIONS = {
    "designate": (
        "Designate as own department",
        "The designation associates this department with the infrastructure provider. "
        "It does not create supplementary EULA acceptance.",
        "This department belongs to the organization that provides this infrastructure.",
    ),
    "confirm": (
        "Confirm infrastructure acceptance scope",
        "Verify that this department belongs to the legal organization represented "
        "in the following acceptance.",
        "I confirm that this department belongs to the legal organization identified above "
        "and is covered by this infrastructure acceptance.",
    ),
    "remove": (
        "Remove own-department association",
        "This removes the designation and any confirmed coverage for this department. "
        "Historical acceptance evidence is preserved.",
        "I confirm that this department should lose its own-department designation.",
    ),
}


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_variables()
def system_department_association(request: HttpRequest, department_id, action: str) -> HttpResponse:
    if not is_system_admin(request.user):
        raise PermissionDenied("System administrator role is required.")
    if action not in _OWN_DEPARTMENT_ACTIONS:
        raise Http404
    department = get_object_or_404(Department, pk=department_id)
    title, description, confirmation_label = _OWN_DEPARTMENT_ACTIONS[action]
    detail_url = reverse("portal-system-department", args=(department.pk,))
    form = OwnDepartmentForm(
        request.POST if request.method == "POST" else None,
        confirmation_label=confirmation_label,
    )
    confirmation_notice = None
    if request.method == "POST" and form.is_valid():
        require_recent_reauthentication(request, return_url=detail_url)
        try:
            change_own_department(
                actor=request.user,
                department=department,
                action=action,
                acceptance_id=form.cleaned_data["acceptance_id"],
                scope_reference=form.cleaned_data["scope_reference"],
            )
        except ValidationError as error:
            if getattr(error, "code", None) in {
                "infrastructure_acceptance_changed",
                "infrastructure_association_changed",
                "infrastructure_identity_unavailable",
            }:
                confirmation_notice = error.message
            else:
                form.add_error(None, error)
        else:
            messages.success(request, "Own-department association updated.")
            return _modal_redirect(request, detail_url)
    acceptance = None
    identity = None
    accepted_at = None
    if action == "confirm":
        status = current_infrastructure_status()
        association = own_department_association()
        if (
            status.acceptance is None
            or not _infrastructure_department_status(
                department, association, status
            ).can_confirm_scope
        ):
            messages.warning(
                request,
                "There is no infrastructure acceptance scope to confirm for this department.",
            )
            return _modal_redirect(request, detail_url)
        acceptance = status.acceptance
        accepted_at = parse_datetime(acceptance.accepted_at)
        if request.method == "GET" or confirmation_notice:
            form = OwnDepartmentForm(
                confirmation_label=confirmation_label,
                initial={
                    "acceptance_id": status.applicable_acceptance_id,
                    "scope_reference": own_department_scope_reference(department),
                },
            )
        try:
            identity = read_acceptance_identity(acceptance)
        except (OSError, EULAError, KeyError):
            pass
    context = {
        "form": form,
        "action_title": title,
        "description": description,
        "department": department,
        "detail_url": detail_url,
        "acceptance": acceptance,
        "acceptance_identity": identity,
        "accepted_at": accepted_at,
        "can_submit": action != "confirm" or identity is not None,
        "submit_label": "Confirm acceptance scope" if action == "confirm" else "Confirm",
        "confirmation_notice": confirmation_notice,
    }
    template = (
        "portal/_own_department_modal.html"
        if request.headers.get("HX-Request") == "true"
        else "portal/own_department_action.html"
    )
    return render(request, template, context)


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def department_manage(request: HttpRequest, department_id) -> HttpResponse:
    department = _department_or_403(request, department_id)
    if is_system_admin(request.user) or request.method == "POST":
        raise PermissionDenied
    outstanding = None
    if request.GET.get("outstanding_station"):
        try:
            outstanding = get_object_or_404(
                Station,
                department=department,
                pk=request.GET["outstanding_station"],
                retired_at=None,
            )
        except ValidationError as error:
            raise Http404 from error
    query = request.GET.get("q", "").strip()
    scope = request.GET.get("scope", "")
    station = request.GET.get("station", "").strip() if scope == "station" else ""
    status = request.GET.get("status", "current")
    administrators = _administrators(
        department, scope=scope, station=station, status=status, outstanding=outstanding
    )
    if query:
        administrators = administrators.filter(
            Q(display_name__icontains=query) | Q(email__icontains=query), offboarded_at=None
        )
    paginator = Paginator(administrators, 100)
    page = paginator.get_page(request.GET.get("page"))
    page_query = request.GET.copy()
    page_query.pop("page", None)
    if not station:
        page_query.pop("station", None)
    protected = sole_effective_department_admin_membership_id(department)
    context = {
        "department": department,
        "administrators": [_administrator_row(user, protected) for user in page.object_list],
        "page": page,
        "total_count": paginator.count,
        "stations": department.stations.filter(active=True, retired_at=None).order_by("name"),
        "query": query,
        "scope_filter": scope,
        "station_filter": station,
        "status_filter": status,
        "status_options": STATUS_OPTIONS,
        "outstanding": outstanding,
        "current_user_id": request.user.pk,
        "page_query": page_query.urlencode(),
    }
    if request.headers.get("HX-Request") == "true":
        return render(request, "portal/_department_administrator_results.html", context)
    return render(request, "portal/department_manage.html", context)


@login_required
@require_http_methods(["GET", "POST"])
def administrator_provision_modal(
    request: HttpRequest, department_id, station_id=None
) -> HttpResponse:
    department = _department_or_403(request, department_id)
    station = None
    if station_id is not None:
        station = get_object_or_404(Station, pk=station_id, department=department, active=True)
    form = AdministratorForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        require_recent_reauthentication(
            request,
            return_url=reverse("portal-department-manage", args=(department.id,)),
        )
        try:
            token = (
                provision_station_admin(
                    actor=request.user, station=station, **cast(BaseForm, form).cleaned_data
                )
                if station is not None
                else provision_department_admin(
                    actor=request.user, department=department, **cast(BaseForm, form).cleaned_data
                )
            )
        except DuplicateEmailError as error:
            form.add_error("email", str(error))
        else:
            context = {
                "setup_url": request.build_absolute_uri(reverse("accounts-setup", args=(token,))),
                "department": department,
                "station": station,
            }
            return render(
                request,
                (
                    "portal/_administrator_setup_link_modal.html"
                    if request.headers.get("HX-Request") == "true"
                    else "portal/setup_link.html"
                ),
                context,
            )
    return render(
        request,
        (
            "portal/_administrator_provision_modal.html"
            if request.headers.get("HX-Request") == "true"
            else "portal/administrator_provision.html"
        ),
        {"form": form, "department": department, "station": station},
    )


@login_required
@never_cache
@sensitive_post_parameters()
@require_http_methods(["GET", "POST"])
def administrator_detail(request: HttpRequest, department_id, user_id) -> HttpResponse:
    department = _department_or_403(request, department_id)
    if is_system_admin(request.user):
        raise PermissionDenied
    user = get_object_or_404(_administrators(department, status="all"), pk=user_id)
    row = _administrator_row(user, sole_effective_department_admin_membership_id(department))
    assignment = row.station_assignment
    destinations = (
        Station.objects.filter(department=department, active=True, retired_at=None)
        .exclude(pk=assignment.station_id)
        .order_by("name", "pk")
        if assignment and not user.offboarded_at
        else Station.objects.none()
    )
    if request.method == "POST":
        action = request.POST.get("action")
        if user.offboarded_at or action not in (
            "email",
            "offboard",
            "scope",
            "suspend",
            "reinstate",
        ):
            raise PermissionDenied
        try:
            if action in ("email", "offboard"):
                form = (
                    AdministratorEmailForm if action == "email" else AdministratorCredentialsForm
                )(request.POST)
                if not form.is_valid():
                    raise ValueError("Check the required fields and submit again.")
                params = dict(
                    actor=request.user,
                    user=user,
                    department=department,
                    source_ip=getattr(request, "client_ip", None),
                    **form.cleaned_data,
                )
                if action == "email":
                    changed = change_administrator_email(**params)
                    if changed and user == request.user:
                        from apps.privacy.invitation_drafts import logout_with_drafts

                        logout_with_drafts(request)
                        return redirect("accounts-login")
                else:
                    permanently_remove_administrator(**params)
                    return redirect("portal-department-manage", department_id=department.pk)
            else:
                require_recent_reauthentication(request, return_url=request.path)
                if action == "scope":
                    if not assignment:
                        raise PermissionDenied
                    station = get_object_or_404(destinations, pk=request.POST.get("station_id"))
                    change_station_scope(actor=request.user, assignment=assignment, station=station)
                elif assignment:
                    operation = (
                        suspend_station_admin if action == "suspend" else reinstate_station_admin
                    )
                    operation(actor=request.user, assignment=assignment)
                elif row.membership:
                    department_operation = (
                        suspend_department_admin
                        if action == "suspend"
                        else reinstate_department_admin
                    )
                    department_operation(actor=request.user, membership=row.membership)
                else:
                    raise PermissionDenied
            return _modal_redirect(request, request.path)
        except ValidationError:
            messages.error(request, "Check the supplied value.")
        except ValueError as error:
            messages.error(request, str(error))
    return render(
        request,
        "portal/administrator_detail.html",
        {
            "department": department,
            "administrator": user,
            "row": row,
            "destinations": destinations,
            "email_form": AdministratorEmailForm(),
            "offboard_form": AdministratorCredentialsForm(auto_id="offboard_%s"),
        },
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def department_settings(request: HttpRequest, department_id) -> HttpResponse:
    """Edit only existing, authoritative per-department settings."""
    department = _department_or_403(request, department_id)
    from apps.file_library.models import DepartmentQuotaPolicy, Library
    from apps.file_library.services import set_department_quotas

    action = request.POST.get("action", "") if request.method == "POST" else ""
    if request.method == "POST" and action not in {
        "tablet-lease",
        "asset-numbering",
        "locale-time",
        "file-library-quota",
    }:
        raise PermissionDenied("A supported department settings action is required.")

    department_library, _ = Library.objects.get_or_create(department=department)
    lease_initial = {"tablet_lease_days": department.tablet_lease_days}
    asset_number_initial = {
        "auto_enabled": department.tablet_asset_number_auto_enabled,
        "prefix": department.tablet_asset_number_prefix,
        "width": department.tablet_asset_number_width,
    }
    lease_form = DepartmentTabletLeaseForm(
        request.POST if action == "tablet-lease" else None, initial=lease_initial
    )

    asset_number_form = DepartmentTabletAssetNumberPolicyForm(
        request.POST if action == "asset-numbering" else None,
        initial=asset_number_initial,
    )
    locale_time_form = LocaleTimePolicyForm(
        request.POST if action == "locale-time" else None,
        initial={"locale": department.locale, "timezone": department.timezone},
    )
    quota_policy, _ = DepartmentQuotaPolicy.objects.get_or_create(department=department)
    department_amount, department_unit = quota_display_value(quota_policy.department_files_bytes)
    station_amount, station_unit = quota_display_value(quota_policy.station_files_bytes)
    quota_form = FileLibraryQuotaForm(
        request.POST if action == "file-library-quota" else None,
        initial={
            "department_amount": department_amount,
            "department_unit": department_unit,
            "station_amount": station_amount,
            "station_unit": station_unit,
        },
    )
    if action == "file-library-quota" and quota_form.is_valid():
        require_recent_reauthentication(
            request,
            return_url=reverse("portal-department-settings", args=(department.id,)),
        )
        set_department_quotas(
            actor=request.user,
            department=department,
            department_files_bytes=quota_form.cleaned_data["department_files_bytes"],
            station_files_bytes=quota_form.cleaned_data["station_files_bytes"],
        )
        messages.success(request, "File storage quotas were updated.")
        return redirect("portal-department-settings", department_id=department.id)
    if action == "asset-numbering" and asset_number_form.is_valid():
        require_recent_reauthentication(
            request,
            return_url=reverse("portal-department-settings", args=(department.id,)),
        )
        set_department_tablet_asset_number_policy(
            actor=request.user,
            department=department,
            auto_enabled=asset_number_form.cleaned_data["auto_enabled"],
            prefix=asset_number_form.cleaned_data["prefix"],
            width=asset_number_form.cleaned_data["width"],
        )
        messages.success(request, "Tablet asset-numbering policy was updated.")
        return redirect("portal-department-settings", department_id=department.id)
    if action == "tablet-lease" and lease_form.is_valid():
        require_recent_reauthentication(
            request,
            return_url=reverse("portal-department-settings", args=(department.id,)),
        )
        set_department_tablet_lease(
            actor=request.user,
            department=department,
            tablet_lease_days=lease_form.cleaned_data["tablet_lease_days"],
        )
        messages.success(request, "Tablet authorization policy was updated.")
        return redirect("portal-department-settings", department_id=department.id)
    if action == "locale-time" and locale_time_form.is_valid():
        require_recent_reauthentication(
            request,
            return_url=reverse("portal-department-settings", args=(department.id,)),
        )
        set_department_locale_time_policy(
            actor=request.user,
            department=department,
            locale=locale_time_form.cleaned_data["locale"],
            timezone_name=locale_time_form.cleaned_data["timezone"],
        )
        messages.success(request, "Locale and time display policy was updated.")
        return redirect("portal-department-settings", department_id=department.id)
    return render(
        request,
        "portal/department_settings.html",
        {
            "department": department,
            "legal_status": _legal_status_context(request, department),
            "lease_form": lease_form,
            "asset_number_form": asset_number_form,
            "locale_time_form": locale_time_form,
            "quota_form": quota_form,
            "department_library": department_library,
            "privacy_policy": get_privacy_policy(actor=request.user, department=department),
            "privacy_publication": get_latest_privacy_portal_version(
                actor=cast(User, request.user), department=department
            ),
            **_department_mail_context(department),
        },
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def department_privacy(request: HttpRequest, department_id) -> HttpResponse:
    department = _department_or_403(request, department_id)
    from apps.privacy.activation import readiness, set_portal_activation

    return_url = reverse("portal-department-privacy", args=(department.id,))
    portal_confirmation = None
    action = ""
    if request.method == "POST":
        if "portal_enabled" in request.POST or len(request.POST.getlist("action")) != 1:
            return HttpResponseBadRequest("Ungültige Portalaktion.")
        action = request.POST.get("action", "")
        if action in {"portal-activate", "portal-deactivate"}:
            if (
                set(request.POST) - {"csrfmiddlewaretoken", "action", "portal_confirmation"}
                or len(request.POST.getlist("portal_confirmation")) > 1
            ):
                return HttpResponseBadRequest("Ungültige Portalaktion.")
            require_recent_reauthentication(request, return_url=return_url)
            try:
                portal_confirmation = set_portal_activation(
                    actor=cast(User, request.user),
                    department=department,
                    enabled=action == "portal-activate",
                    confirmation=request.POST.get("portal_confirmation"),
                )
            except ValidationError as error:
                messages.error(request, error.messages[0])
                return redirect(return_url)
            if portal_confirmation is None:
                messages.success(
                    request,
                    "Datenschutzportal aktiviert."
                    if action == "portal-activate"
                    else "Datenschutzportal deaktiviert.",
                )
                return redirect(return_url)
        elif action not in {"consent-expectations", "retention"}:
            raise PermissionDenied(
                "Wählen Sie eine gültige Aktion in den Datenschutzeinstellungen."
            )

    policy = get_privacy_policy(actor=request.user, department=department)
    preview = None
    consent_form = PrivacyConsentExpectationsForm(
        request.POST if action == "consent-expectations" else None,
        initial={field: getattr(policy, field) for field in CONSENT_EXPECTATION_FIELDS.values()},
    )
    retention_form = PrivacyRetentionForm(
        request.POST if action == "retention" else None,
        initial={"closed_evidence_retention_years": policy.closed_evidence_retention_years},
    )
    forms = {
        "retention": retention_form,
        "consent-expectations": consent_form,
    }
    form = forms.get(action)
    if form is not None and form.is_valid():
        require_recent_reauthentication(request, return_url=return_url)
        try:
            update_privacy_policy(
                actor=request.user,
                department=department,
                retention_token=request.POST.get("retention_token")
                if action == "retention"
                else None,
                **form.cleaned_data,
            )
        except RetentionConfirmationRequired as confirmation:
            preview = confirmation
        except ValidationError as error:
            if hasattr(error, "error_dict"):
                for field, errors in error.error_dict.items():
                    form.add_error(field if field in form.fields else None, ValidationError(errors))
            else:
                form.add_error(None, error)
        else:
            messages.success(request, "Datenschutzeinstellungen gespeichert.")
            return redirect(return_url)

    version = get_latest_privacy_portal_version(
        actor=cast(User, request.user), department=department
    )
    status = readiness(department, policy, version)
    return render(
        request,
        "portal/department_privacy.html",
        {
            "department": department,
            "domain_conflict": status.domain_conflict,
            "portal_address": status.address,
            "portal_active": policy.portal_enabled,
            "portal_status": status,
            "portal_confirmation": portal_confirmation,
            "preview": preview,
            "consent_form": consent_form,
            "retention_form": retention_form,
            "privacy_has_identities": PrivacySubject.objects.filter(
                department=department, closed_at__isnull=True
            ).exists(),
            "privacy_url": return_url,
            "privacy_publication": version,
            "settings_url": reverse("portal-department-settings", args=(department.id,)),
        },
    )


def _department_mail_context(department: Department) -> dict[str, Any]:
    from apps.outbound_mail.resolution import (
        OutboundMailUnavailableReason,
        resolve_department_mail_provider,
        resolve_system_mail_provider,
    )
    from apps.outbound_mail.services import (
        get_department_mail_configuration,
        get_department_recipient_policy,
    )

    mail = get_department_mail_configuration(department=department)
    recipient_policy = get_department_recipient_policy(department=department)
    managed_allowed = is_system_managed_mail_allowed(department=department)
    managed_available = managed_allowed and resolve_system_mail_provider().is_usable
    smtp_active = mail.delivery_mode == "CUSTOM_SMTP"
    reason = (
        resolve_department_mail_provider(department=department).unavailable_reason
        if smtp_active
        else ""
    )
    return {
        "mail": mail,
        "recipient_policy": recipient_policy,
        "system_managed_allowed": managed_allowed,
        "system_managed_available": managed_available,
        "smtp_complete": reason
        != OutboundMailUnavailableReason.DEPARTMENT_SMTP_CONFIGURATION_INCOMPLETE,
        "smtp_unavailable": reason == OutboundMailUnavailableReason.PROVIDER_CONFIGURATION,
    }


@login_required
@never_cache
@sensitive_post_parameters("username", "password")
@sensitive_variables()
@require_http_methods(["GET", "POST"])
def department_outbound_email(request: HttpRequest, department_id) -> HttpResponse:
    """Configure outbound email within an explicitly authorized department."""
    department = _department_or_403(request, department_id)
    from apps.outbound_mail.services import (
        clear_department_smtp_credentials,
        configure_department_smtp,
        replace_department_smtp_credentials,
        set_department_delivery_mode,
        set_department_recipient_policy,
        verify_department_smtp_configuration,
    )

    action = request.POST.get("action", "") if request.method == "POST" else ""
    if request.method == "POST" and action not in {"email-settings", "smtp-clear", "smtp-verify"}:
        raise PermissionDenied("A supported outbound-email action is required.")
    context = _department_mail_context(department)
    mail = context["mail"]
    recipient_policy = context["recipient_policy"]
    form = DepartmentOutboundEmailSettingsForm(
        request.POST if action == "email-settings" else None,
        initial={
            "delivery_mode": mail.delivery_mode,
            "host": mail.smtp_host,
            "port": mail.smtp_port,
            "tls_mode": mail.smtp_tls_mode,
            "sender_name": mail.smtp_sender_name,
            "sender_email": mail.smtp_sender_email,
            "approved_domains": "\n".join(recipient_policy.approved_domains),
            "smtp_password_configured": mail.smtp_password_configured,
        },
    )
    return_url = reverse("portal-department-outbound-email", args=(department.id,))
    if request.method == "POST" and (action != "email-settings" or form.is_valid()):
        require_recent_reauthentication(request, return_url=return_url)
        verify = action == "smtp-verify"
        try:
            if action == "email-settings":
                values = form.cleaned_data
                verify = values["delivery_mode"] == "CUSTOM_SMTP"
                with transaction.atomic():
                    if verify:
                        configure_department_smtp(
                            actor=request.user,
                            department=department,
                            host=values["host"],
                            port=values["port"],
                            tls_mode=values["tls_mode"],
                            sender_name=values["sender_name"],
                            sender_email=values["sender_email"],
                        )
                        if values["password"]:
                            replace_department_smtp_credentials(
                                actor=request.user,
                                department=department,
                                username=values["username"],
                                password=values["password"],
                            )
                    set_department_delivery_mode(
                        actor=request.user,
                        department=department,
                        delivery_mode=values["delivery_mode"],
                    )
                    set_department_recipient_policy(
                        actor=request.user,
                        department=department,
                        restriction_enabled=bool(values["approved_domains"]),
                        approved_domains=values["approved_domains"],
                        reset_damaged_restriction=request.POST.get("reset_damaged_restriction")
                        == "1",
                    )
                messages.success(request, "Outbound email settings were updated.")
            elif action == "smtp-clear":
                clear_department_smtp_credentials(actor=request.user, department=department)
                messages.success(request, "SMTP credentials were cleared.")
        except ApplicationSecretError:
            form.add_error(
                None, "Credential storage is unavailable. Check deployment configuration."
            )
        except ValidationError as error:
            _add_mail_form_errors(form, error)
        else:
            if verify:
                try:
                    result = verify_department_smtp_configuration(
                        actor=request.user, department=department
                    )
                except ValidationError:
                    messages.error(request, "SMTP configuration is incomplete or invalid.")
                else:
                    messages.info(
                        request,
                        "SMTP verification succeeded."
                        if result.outcome == "SUCCESS"
                        else "SMTP verification did not succeed.",
                    )
            return redirect(return_url)

    return render(
        request,
        "portal/department_outbound_email.html",
        {
            "department": department,
            "email_form": form,
            "settings_url": reverse("portal-department-settings", args=(department.id,)),
            **context,
        },
    )


@login_required
@require_http_methods(["GET"])
def data_hub(request: HttpRequest, department_id) -> HttpResponse:
    """Gateway to bounded canonical-data modules; it deliberately owns no CRUD."""
    department = _department_or_403(request, department_id)
    # Keep this gateway read-only: the cheap authoritative counts help an
    # administrator choose a module without duplicating CRUD controls here.
    from apps.authorization.services import vehicle_rescue_guides_capability
    from apps.file_library.models import Entry, Library
    from apps.personnel.models import Person
    from apps.publications.state import dataset_publication_summaries
    from apps.reference_data.models import FirePlan, Hydrant, KlgvPlan, PhonebookEntry

    publication_states = dataset_publication_summaries(
        department,
        dataset_type_codes={
            "department_files",
            "department_hydrants",
            "station_personnel",
            "department_fire_plans",
            "department_klgv_plans",
        },
    )

    def module(*, dataset_type_code: str, module_id: str | None = None, **values):
        values["id"] = module_id or dataset_type_code
        state = publication_states.get(dataset_type_code)
        # Gateway cards show only the currently distributed version. Candidate
        # work is secondary context and never becomes the displayed version
        # until the publication lifecycle activates it.
        if state is None or state["distributed_version"] is None:
            values["publication_version"] = None
            values["publication_state"] = None
        else:
            values["publication_version"] = state["distributed_version"]
            values["publication_state"] = state["current_update_label"] or state["state_label"]
        return values

    library = Library.objects.filter(department=department).first()
    modules = (
        module(
            dataset_type_code="department_files",
            module_id="file_management",
            count=Entry.objects.filter(library=library, is_folder=False).count() if library else 0,
            usage_bytes=library.usage_bytes if library else 0,
            url=reverse("file-library-index"),
        ),
        module(
            dataset_type_code="department_phonebook",
            count=PhonebookEntry.objects.filter(department=department).count(),
            url=reverse("reference-data-phonebook", args=(department.id,)),
        ),
        module(
            dataset_type_code="department_hydrants",
            count=Hydrant.objects.filter(
                department=department, status=Hydrant.Status.ACTIVE
            ).count(),
            url=reverse("reference-data-hydrants", args=(department.id,)),
        ),
        module(
            dataset_type_code="station_personnel",
            count=Person.objects.filter(
                department=department, lifecycle_status=Person.LifecycleStatus.ACTIVE
            ).count(),
            url=reverse("personnel-list", args=(department.id,)),
        ),
        module(
            dataset_type_code="department_fire_plans",
            count=FirePlan.objects.filter(department=department, active=True).count(),
            url=reverse("reference-data-fire-plans", args=(department.id,)),
        ),
        module(
            dataset_type_code="department_klgv_plans",
            count=KlgvPlan.objects.filter(department=department, active=True).count(),
            url=reverse("reference-data-klgv-plans", args=(department.id,)),
        ),
    )
    goods_state = _system_dangerous_goods_state()
    return render(
        request,
        "portal/data_hub.html",
        {
            "department": department,
            "modules": modules,
            "inherited_system_configurations": (
                {
                    "id": "system_vehicle_rescue_guides",
                    **vehicle_rescue_guides_capability(),
                },
                {
                    "id": "dangerous_goods",
                    "publication_version": goods_state["publication_version"],
                    "publication_state": goods_state["publication_state"],
                },
            ),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def stations(request: HttpRequest, department_id) -> HttpResponse:
    department = _department_or_403(request, department_id)
    form = StationForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        create_station(actor=request.user, department=department, **form.cleaned_data)
        messages.success(request, "Station created successfully.")
        return redirect("portal-stations", department_id=department.id)
    filter_form = StationListFilterForm(request.GET or None)
    queryset = department.stations.all()
    if filter_form.is_valid():
        filters = filter_form.cleaned_data
        if filters.get("q"):
            query = filters["q"]
            queryset = queryset.filter(
                Q(name__icontains=query) | Q(short_code__icontains=query) | Q(city__icontains=query)
            )
        selected_status = filters.get("active")
        if selected_status == "active":
            queryset = queryset.filter(active=True)
        elif selected_status == "inactive":
            queryset = queryset.filter(active=False, retired_at__isnull=True)
        elif selected_status == "retired":
            queryset = queryset.filter(retired_at__isnull=False)
        elif selected_status != "all":
            queryset = queryset.filter(active=True)
    else:
        queryset = queryset.filter(active=True)
    queryset = queryset.order_by("-active", "name", "short_code", "id")
    paginator = Paginator(queryset, 100)
    page = paginator.get_page(request.GET.get("page", 1))
    page_query = request.GET.copy()
    page_query.pop("page", None)
    context = {
        "department": department,
        "stations": page.object_list,
        "page": page,
        "total_count": paginator.count,
        "form": form,
        "filter_form": filter_form,
        "page_query": page_query.urlencode(),
    }
    if request.method == "GET" and request.headers.get("HX-Request") == "true":
        return render(request, "portal/_station_results.html", context)
    return render(
        request,
        "portal/stations.html",
        context,
    )


def _modal(
    request: HttpRequest,
    template: str,
    context: dict[str, object] | None = None,
    **extra_context: object,
) -> HttpResponse:
    """Render a modal fragment with either a context mapping or keyword values."""
    return render(request, template, (context or {}) | extra_context)


def _modal_redirect(request: HttpRequest, url: str) -> HttpResponse:
    if request.headers.get("HX-Request") == "true":
        response = HttpResponse(status=204)
        response["HX-Redirect"] = url
        return response
    return redirect(url)


@login_required
@require_http_methods(["GET", "POST"])
def station_edit_modal(request: HttpRequest, station_id) -> HttpResponse:
    station = _station_or_404(request, station_id)
    if station.department_id not in active_department_ids(request.user):
        raise PermissionDenied("Department administrator role is required.")
    if station.retired_at is not None:
        raise PermissionDenied("Retired stations cannot be edited.")
    form = StationForm(
        request.POST if request.method == "POST" else None,
        initial={
            "name": station.name,
            "short_code": station.short_code,
            "street": station.street,
            "house_number": station.house_number,
            "postal_code": station.postal_code,
            "city": station.city,
        },
    )
    if request.method == "POST" and form.is_valid():
        try:
            update_station(actor=request.user, station=station, **form.cleaned_data)
        except AssignmentError as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, "Station data saved.")
            return _modal_redirect(request, reverse("portal-station-manage", args=[station.id]))
    return _modal(
        request,
        "portal/_station_form_modal.html"
        if request.headers.get("HX-Request") == "true"
        else "portal/station_edit.html",
        {
            "form": form,
            "station": station,
            "action_url": reverse("portal-station-edit", args=[station.id]),
            "modal_container_id": "portal-action-modal-container",
            "is_modal": request.headers.get("HX-Request") == "true",
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def vehicle_create_modal(request: HttpRequest, station_id) -> HttpResponse:
    station = _station_or_404(request, station_id)
    if station.department_id not in active_department_ids(request.user):
        raise PermissionDenied("Department administrator role is required.")
    if not station.active:
        raise PermissionDenied("Only active stations can receive new vehicles.")
    form = VehicleForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        data["active"] = True
        try:
            create_vehicle(
                actor=request.user, department=station.department, station=station, **data
            )
        except AssignmentError as error:
            form.add_error(None, str(error))
        else:
            return _modal_redirect(request, reverse("portal-station-manage", args=[station.id]))
    return _modal(
        request,
        "portal/_vehicle_form_modal.html",
        {
            "form": form,
            "station": station,
            "vehicle": None,
            "modal_container_id": "portal-action-modal-container",
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def vehicle_edit_modal(request: HttpRequest, vehicle_id) -> HttpResponse:
    vehicle = get_object_or_404(Vehicle, pk=vehicle_id)
    if vehicle.department_id not in active_department_ids(request.user):
        raise PermissionDenied("Department administrator role is required.")
    if vehicle.station.retired_at is not None:
        raise PermissionDenied("Vehicles at retired stations are historical records.")
    form = VehicleForm(
        request.POST or None,
        initial={
            "display_name": vehicle.display_name,
            "call_sign": vehicle.call_sign,
            "asset_identifier": vehicle.asset_identifier,
            "active": vehicle.active,
        },
    )
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        data["active"] = vehicle.active
        update_vehicle(actor=request.user, vehicle=vehicle, **data)
        return _modal_redirect(request, reverse("portal-vehicle-manage", args=[vehicle.id]))
    return _modal(
        request,
        "portal/_vehicle_form_modal.html",
        {
            "form": form,
            "station": vehicle.station,
            "vehicle": vehicle,
            "modal_container_id": "portal-action-modal-container",
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def station_lifecycle(request: HttpRequest, station_id, action: str) -> HttpResponse:
    actions = {
        "activate": ("Activate Station", activate_station, "Station activated."),
        "deactivate": (
            "Deactivate Station",
            deactivate_station,
            "Station deactivated. Historical records remain available.",
        ),
        "retire": (
            "Retire Station",
            retire_station,
            "Station permanently retired. Historical records have been preserved.",
        ),
    }
    if action not in actions:
        raise Http404
    station = _station_or_404(request, station_id)
    assessment = assess_station_lifecycle(actor=request.user, station=station, action=action)
    title, service, success = actions[action]
    detail_url = reverse("portal-station-manage", args=[station.id])
    form = (
        StationRetirementForm(request.POST if request.method == "POST" else None)
        if action == "retire"
        else None
    )
    error = ""
    if request.method == "POST":
        require_recent_reauthentication(request, return_url=request.path)
        if form is None or form.is_valid():
            try:
                service(actor=request.user, station=station)
            except AssignmentError as exc:
                error = str(exc)
                station.refresh_from_db()
                assessment = assess_station_lifecycle(
                    actor=request.user, station=station, action=action
                )
            else:
                messages.success(request, success)
                return _modal_redirect(request, detail_url)

    department_id = station.department_id
    destinations = {
        "vehicles": (
            f"{detail_url}?vehicle_status=active#station-vehicles-heading",
            "View station vehicles",
        ),
        "personnel": (reverse("personnel-list", args=[department_id]), "Open Personnel"),
        "tablets": (reverse("tablet-list", args=[department_id]), "Open Tablets"),
        "administrators": (
            f"{reverse('portal-department-manage', args=[department_id])}?outstanding_station={station.pk}",
            "Review Station Administrator assignments",
        ),
    }
    blockers = []
    destination: tuple[str, str] | None
    for blocker in assessment.blockers:
        if blocker.destination == "imports" and blocker.target_id:
            destination = (
                reverse("ingestion-preview", args=[department_id, blocker.target_id]),
                "Review or cancel the import",
            )
        elif blocker.destination == "publications" and blocker.target_id:
            destination = (
                reverse("publications-scope-detail", args=[blocker.target_id]),
                "Review the publication build",
            )
        else:
            destination = destinations.get(blocker.destination)
        blockers.append((blocker, destination))
    return _modal(
        request,
        "portal/_station_lifecycle_modal.html"
        if request.headers.get("HX-Request") == "true"
        else "portal/station_lifecycle.html",
        station=station,
        action=action,
        title=title,
        form=form,
        assessment=assessment,
        blockers=blockers,
        error=error,
        detail_url=detail_url,
        is_modal=request.headers.get("HX-Request") == "true",
    )


@login_required
@require_http_methods(["GET", "POST"])
def vehicle_retire_modal(request: HttpRequest, vehicle_id) -> HttpResponse:
    vehicle = get_object_or_404(Vehicle, pk=vehicle_id)
    if vehicle.department_id not in active_department_ids(request.user):
        raise PermissionDenied("Department administrator role is required.")
    if vehicle.station.retired_at is not None:
        raise PermissionDenied("Vehicles at retired stations are historical records.")
    if request.method == "POST":
        require_recent_reauthentication(request, return_url=request.path)
        try:
            retire_vehicle(actor=request.user, vehicle=vehicle)
        except AssignmentError as error:
            return _modal(
                request,
                "portal/_retire_vehicle_modal.html",
                {
                    "vehicle": vehicle,
                    "error": str(error),
                    "modal_container_id": "portal-action-modal-container",
                },
            )
        return _modal_redirect(request, reverse("portal-vehicle-manage", args=[vehicle.id]))
    return _modal(
        request,
        "portal/_retire_vehicle_modal.html",
        {"vehicle": vehicle, "modal_container_id": "portal-action-modal-container"},
    )


@login_required
@require_http_methods(["GET", "POST"])
def station_manage(request: HttpRequest, station_id) -> HttpResponse:
    station = _station_or_404(request, station_id)
    department_admin = station.department_id in active_department_ids(request.user)
    if request.method == "POST":
        if not department_admin or station.retired_at is not None:
            raise PermissionDenied("This station cannot be changed.")
        if request.POST.get("action") == "station":
            return station_edit_modal(request, station_id)
        if request.POST.get("action") != "provision":
            return HttpResponseBadRequest("Unknown station action.")
        if not station.active:
            raise PermissionDenied("Only active stations can receive administrator assignments.")
        return administrator_provision_modal(request, station.department_id, station_id=station_id)

    historical_library = None
    historical_scopes = None
    historical_phonebook = False
    if department_admin and station.retired_at is not None:
        from apps.file_library.models import Library
        from apps.publications.models import DatasetScopeState
        from apps.reference_data.models import PhonebookEntry

        historical_phonebook = PhonebookEntry.objects.filter(station=station).exists()
        historical_library = Library.objects.filter(station=station).only("id").first()
        historical_scopes = DatasetScopeState.objects.filter(
            department_id=station.department_id, station=station
        ).order_by("dataset_type_code")
    vehicle_status = request.GET.get("vehicle_status", "active" if station.active else "all")
    vehicles = station.vehicles.all()
    if vehicle_status == "active":
        vehicles = vehicles.filter(active=True)
    elif vehicle_status == "retired":
        vehicles = vehicles.filter(active=False)
    else:
        vehicle_status = "all"
    return render(
        request,
        "portal/station_manage.html",
        {
            "station": station,
            "department_admin": department_admin,
            "historical_library": historical_library,
            "historical_scopes": historical_scopes,
            "historical_phonebook": historical_phonebook,
            "vehicles": vehicles.order_by("-active", "display_name", "id"),
            "vehicle_status": vehicle_status,
        },
    )


@login_required
@require_http_methods(["GET"])
def vehicles(request: HttpRequest, station_id) -> HttpResponse:
    station = _station_or_404(request, station_id)
    return redirect("portal-station-manage", station_id=station.id)


@login_required
@require_http_methods(["GET", "POST"])
def vehicle_manage(request: HttpRequest, vehicle_id) -> HttpResponse:
    vehicle = get_object_or_404(Vehicle, pk=vehicle_id)
    department_admin = vehicle.department_id in active_department_ids(request.user)
    station_admin = vehicle.station_id in active_station_ids(request.user)
    if not department_admin and not station_admin:
        raise PermissionDenied("Station scope or department administrator scope is required.")
    if not department_admin or vehicle.station.retired_at is not None:
        if request.method == "POST":
            raise PermissionDenied("Department administrator role is required.")
        return render(request, "portal/vehicle_manage.html", {"vehicle": vehicle, "form": None})
    form = VehicleForm(
        request.POST or None,
        initial={
            "display_name": vehicle.display_name,
            "call_sign": vehicle.call_sign,
            "asset_identifier": vehicle.asset_identifier,
            "active": vehicle.active,
        },
    )
    if request.method == "POST" and form.is_valid():
        update_vehicle(
            actor=request.user, vehicle=vehicle, **(form.cleaned_data | {"active": vehicle.active})
        )
        return redirect("portal-vehicle-manage", vehicle_id=vehicle.id)
    return render(request, "portal/vehicle_manage.html", {"vehicle": vehicle, "form": form})


@login_required
@require_http_methods(["GET"])
def department_audit(request: HttpRequest, department_id) -> HttpResponse:
    department = _department_or_403(request, department_id)
    station_id = request.GET.get("station")
    query = request.GET.get("q", "").strip()
    events = AuditEvent.objects.filter(department=department).select_related(
        "actor_user", "station"
    )
    if station_id and station_id != "__all__":
        station = get_object_or_404(Station, pk=station_id, department=department)
        events = events.filter(station=station)
    if query:
        events = events.filter(
            Q(action__icontains=query)
            | Q(target_type__icontains=query)
            | Q(actor_user__display_name__icontains=query)
            | Q(actor_user__email__icontains=query)
        )
    events = events.order_by("-timestamp", "-id")
    paginator = Paginator(events, 100)
    page = paginator.get_page(request.GET.get("page", 1))
    stations = Station.objects.filter(department=department).order_by("name", "id")
    page_query = request.GET.copy()
    page_query.pop("page", None)
    context = {
        "department": department,
        "events": page.object_list,
        "page": page,
        "total_count": paginator.count,
        "stations": stations,
        "selected_station": station_id or "__all__",
        "query": query,
        "page_query": page_query.urlencode(),
    }
    if request.headers.get("HX-Request") == "true":
        return render(request, "portal/_department_audit_results.html", context)
    return render(request, "portal/department_audit.html", context)


@login_required
@require_http_methods(["GET"])
def department_audit_detail(request: HttpRequest, department_id, event_id) -> HttpResponse:
    department = _department_or_403(request, department_id)
    event = get_object_or_404(
        AuditEvent.objects.select_related("actor_user", "station"),
        pk=event_id,
        department=department,
    )
    return render(
        request,
        "portal/audit_event_detail.html",
        {
            "event": event,
            "department": department,
            "back_url": reverse("portal-department-audit", args=[department.id]),
        },
    )
