# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# ruff: noqa: E501
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.forms import BaseForm
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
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
    effective_department_admin_memberships,
    is_system_admin,
)
from apps.authorization.services import (
    change_department_status,
    change_own_department,
    create_department,
    grant_station_admin,
    is_system_managed_mail_allowed,
    own_department_scope_reference,
    permanently_remove_administrator,
    provision_department_admin,
    provision_station_admin,
    reinstate_department_admin,
    reinstate_station_admin,
    revoke_department_admin,
    revoke_station_admin,
    set_api_version_compatibility_policy,
    set_department_locale_time_policy,
    set_department_tablet_asset_number_policy,
    set_department_tablet_lease,
    set_system_department_tablet_lease,
    set_vehicle_rescue_guides_web_url,
    suspend_department_admin,
    suspend_station_admin,
)
from apps.organizations.legal import (
    _infrastructure_department_status,
    current_infrastructure_status,
    department_legal_status,
    own_department_association,
    request_infrastructure_status,
)
from apps.organizations.models import Department, Station, Vehicle
from apps.organizations.services import (
    create_station,
    create_vehicle,
    delete_station,
    retire_vehicle,
    update_station,
    update_vehicle,
)
from apps.personnel.services import set_retention_policy
from apps.portal.forms import (
    AdministratorForm,
    AdministratorRemovalForm,
    ApiVersionCompatibilityPolicyForm,
    BrevoMailConfigurationForm,
    DepartmentForm,
    DepartmentLocaleTimePolicyForm,
    DepartmentMailDeliveryModeForm,
    DepartmentOutboundEmailSettingsForm,
    DepartmentPersonnelRetentionForm,
    DepartmentRecipientPolicyForm,
    DepartmentStatusForm,
    DepartmentSystemSettingsForm,
    DepartmentTabletAssetNumberPolicyForm,
    DepartmentTabletLeaseForm,
    FileLibraryQuotaForm,
    OutboundMailHttpsProxyForm,
    OwnDepartmentForm,
    ReplaceBrevoApiKeyForm,
    ReplaceSmtpCredentialsForm,
    SmtpMailConfigurationForm,
    StationForm,
    StationListFilterForm,
    SystemMailDeliveryModeForm,
    VehicleForm,
    VehicleRescueGuidesWebUrlForm,
    quota_display_value,
)
from apps.portal.operational_safety import request_safety_scope
from apps.portal.overview import attention_for_request, attention_total, operational_summary
from deploy.lib.eula import EULAError
from deploy.lib.eula_status import read_acceptance_identity


@dataclass(frozen=True)
class AdministratorListRow:
    """One current authority presentation for an active or pending User.

    The management list intentionally projects current authority only.  Full
    Department and Station lifecycle history remains on the administrator detail
    view and is never reconstructed from the list's joins.
    """

    administrator: User
    scope: str
    lifecycle: str
    lifecycle_display: str
    membership: DepartmentMembership | None
    station_assignment: StationAdminAssignment | None
    can_lifecycle_actions: bool

    @property
    def lifecycle_css(self) -> str:
        badges: dict[str, str] = {
            DepartmentMembership.Status.ACTIVE: "success",
            DepartmentMembership.Status.SUSPENDED: "warning",
            DepartmentMembership.Status.REVOKED: "secondary",
            "PENDING_SETUP": "warning",
        }
        return badges[self.lifecycle]


def _current_administrator_rows(
    *, users, department_admin_actions_allowed: bool
) -> list[AdministratorListRow]:
    """Build one sparse list row per User from current authority only.

    Current Department administration takes precedence over any Station
    assignments, including accounts awaiting setup. Station-only rows contain
    only active assignments at active Stations; suspended and revoked Station
    history is detail-only.
    """
    rows: list[AdministratorListRow] = []
    for administrator in users:
        memberships = administrator.current_department_memberships
        if memberships:
            membership = memberships[0]
            rows.append(
                AdministratorListRow(
                    administrator=administrator,
                    scope="Department",
                    lifecycle=membership.status if administrator.is_active else "PENDING_SETUP",
                    lifecycle_display=(
                        membership.get_status_display()
                        if administrator.is_active
                        else "Pending setup"
                    ),
                    membership=membership,
                    station_assignment=None,
                    can_lifecycle_actions=(
                        department_admin_actions_allowed or not administrator.is_active
                    ),
                )
            )
            continue

        assignments = administrator.current_station_assignments
        if not assignments:
            continue
        scope = ", ".join(assignment.station.short_code for assignment in assignments)
        assignment = assignments[0]
        rows.append(
            AdministratorListRow(
                administrator=administrator,
                scope=scope,
                lifecycle=assignment.status if administrator.is_active else "PENDING_SETUP",
                lifecycle_display=(
                    assignment.get_status_display() if administrator.is_active else "Pending setup"
                ),
                membership=None,
                station_assignment=assignment,
                can_lifecycle_actions=True,
            )
        )
    return rows


def _mark_active(sections: list[dict[str, object]], path: str) -> None:
    """Mark the nav section/item whose URL matches the current request path."""
    for section in sections:
        if section.get("url") == path:
            section["active"] = True
        children = section.get("children")
        if isinstance(children, list):
            for item in children:
                if isinstance(item, dict) and item.get("url") == path:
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
        attention = attention_for_request(request)
        sections: list[dict[str, object]] = [
            {"label": "Overview", "url": reverse("dashboard")},
            {"label": "Departments", "url": reverse("portal-system-departments")},
            {
                "label": "System Administration",
                "children": [
                    {"label": "System Data Hub", "url": reverse("portal-system-data-hub")},
                    {"label": "System Publications", "url": reverse("system-publications-list")},
                    {
                        "label": "API Compatibility",
                        "url": reverse("portal-system-api-compatibility"),
                    },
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
            "nav_attention": attention,
            "nav_attention_total": attention_total(attention),
        }

    if scope is not None and scope.department is not None and scope.station is None:
        department = scope.department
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
        _mark_active(sections, path)
        return {
            "is_system_admin": False,
            "nav_role": "department",
            "nav_sections": sections,
            "nav_department": department,
            "nav_scope_label": department.name,
            "nav_attention": attention_for_request(request, department=department),
            "nav_attention_total": attention_total(
                attention_for_request(request, department=department)
            ),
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
            "nav_attention": attention_for_request(request, station=station) if station else [],
            "nav_attention_total": attention_total(
                attention_for_request(request, station=station) if station else []
            ),
        }

    return {
        "is_system_admin": False,
        "nav_role": None,
        "nav_sections": [],
        "nav_scope_label": "",
    }


def _department_or_403(request: HttpRequest, department_id) -> Department:
    department = get_object_or_404(Department, pk=department_id)
    if department.id not in active_department_ids(request.user):
        raise PermissionDenied("Department administrator scope is required.")
    return department


def _station_or_403(request: HttpRequest, station_id) -> Station:
    station = get_object_or_404(Station, pk=station_id)
    has_station = station.id in active_station_ids(request.user)
    has_dept = station.department_id in active_department_ids(request.user)
    if not has_station and not has_dept:
        raise PermissionDenied("Station scope or department administrator scope is required.")
    return station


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
    if context.get("nav_role") == "department":
        context["attention"] = attention_for_request(request, department=context["nav_department"])
        context["operational_summary"] = operational_summary(department=context["nav_department"])
    elif context.get("nav_role") == "station" and context.get("nav_station") is not None:
        context["attention"] = attention_for_request(request, station=context["nav_station"])
        context["operational_summary"] = operational_summary(station=context["nav_station"])
    elif context.get("nav_role") == "system":
        context["attention"] = attention_for_request(request)
        context["operational_summary"] = operational_summary()
    else:
        context["attention"] = []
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
@require_http_methods(["GET", "POST"])
def system_api_compatibility(request: HttpRequest) -> HttpResponse:
    if not is_system_admin(request.user):
        raise PermissionDenied("System administrator role is required.")
    policy = ApiVersionCompatibilityPolicy.objects.filter(api_major=1).first()
    form = ApiVersionCompatibilityPolicyForm(
        request.POST or None,
        initial={"minimum_app_version": policy.minimum_app_version if policy else None},
    )
    if request.method == "POST" and form.is_valid():
        require_recent_reauthentication(
            request, return_url=reverse("portal-system-api-compatibility")
        )
        set_api_version_compatibility_policy(
            actor=request.user,
            api_major=1,
            minimum_app_version=form.cleaned_data["minimum_app_version"],
        )
        return redirect("portal-system-api-compatibility")
    policies = list(
        ApiVersionCompatibilityPolicy.objects.select_related("updated_by").order_by("api_major")
    )
    by_major = {policy.api_major: policy for policy in policies}
    v1_policy = by_major.get(1)
    rows = [
        {
            "api_major": 1,
            "policy": v1_policy,
            "minimum": v1_policy.minimum_app_version if v1_policy else None,
        }
    ]
    rows.extend(
        {"api_major": item.api_major, "policy": item, "minimum": item.minimum_app_version}
        for item in policies
        if item.api_major != 1
    )
    return render(
        request,
        "portal/system_api_compatibility.html",
        {"form": form, "policy": policy, "rows": rows},
    )


@login_required
@require_http_methods(["GET", "POST"])
def system_api_compatibility_edit_modal(request: HttpRequest, api_major: int) -> HttpResponse:
    if not is_system_admin(request.user):
        raise PermissionDenied("System administrator role is required.")
    policy = ApiVersionCompatibilityPolicy.objects.filter(api_major=api_major).first()
    form = ApiVersionCompatibilityPolicyForm(
        request.POST or None,
        initial={"minimum_app_version": policy.minimum_app_version if policy else None},
    )
    if request.method == "POST" and form.is_valid():
        require_recent_reauthentication(
            request, return_url=reverse("portal-system-api-compatibility")
        )
        set_api_version_compatibility_policy(
            actor=request.user,
            api_major=api_major,
            minimum_app_version=form.cleaned_data["minimum_app_version"],
        )
        if request.headers.get("HX-Request") != "true":
            return redirect("portal-system-api-compatibility")
        response = HttpResponse()
        response["HX-Redirect"] = reverse("portal-system-api-compatibility")
        return response
    return render(
        request,
        "portal/_api_compatibility_modal.html",
        {"form": form, "api_major": api_major},
    )


@login_required
@require_http_methods(["GET"])
def system_settings(request: HttpRequest) -> HttpResponse:
    if not is_system_admin(request.user):
        raise PermissionDenied("System administrator role is required.")
    return render(request, "portal/system_settings.html")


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


@login_required
@never_cache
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
                    form.add_error(None, error)
                else:
                    messages.error(
                        request, "Outbound email configuration is incomplete or invalid."
                    )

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
    status_form = DepartmentStatusForm(request.POST or None, initial={"status": department.status})
    lease_form = DepartmentTabletLeaseForm(
        initial={"tablet_lease_days": department.tablet_lease_days}
    )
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
    if request.method == "POST" and request.POST.get("action") == "tablet-lease":
        lease_form = DepartmentTabletLeaseForm(request.POST)
        if lease_form.is_valid():
            require_recent_reauthentication(
                request,
                return_url=reverse("portal-system-department", args=(department.id,)),
            )
            set_system_department_tablet_lease(
                actor=request.user,
                department=department,
                tablet_lease_days=lease_form.cleaned_data["tablet_lease_days"],
            )
            return redirect("portal-system-department", department_id=department.id)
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
            "lease_form": lease_form,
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
@require_http_methods(["GET", "POST"])
def department_manage(request: HttpRequest, department_id) -> HttpResponse:
    department = _department_or_403(request, department_id)
    if request.method == "POST":
        require_recent_reauthentication(request, return_url=request.path)
        action = request.POST.get("action")
        if action == "grant-station":
            user = get_object_or_404(User, pk=request.POST.get("user_id"))
            station = get_object_or_404(
                Station, pk=request.POST.get("station_id"), department=department, active=True
            )
            grant_station_admin(actor=request.user, user=user, station=station)
        elif action == "revoke-station":
            assignment = get_object_or_404(
                StationAdminAssignment,
                pk=request.POST.get("assignment_id"),
                station__department=department,
                status__in=(
                    StationAdminAssignment.Status.ACTIVE,
                    StationAdminAssignment.Status.SUSPENDED,
                ),
            )
            revoke_station_admin(actor=request.user, assignment=assignment)
        else:
            raise PermissionDenied("Unsupported administrator action.")
        return redirect("portal-department-manage", department_id=department.id)
    effective_memberships = effective_department_admin_memberships(department)
    current_station_assignments = StationAdminAssignment.objects.filter(
        station__department=department,
        station__active=True,
        status=StationAdminAssignment.Status.ACTIVE,
    )
    # This presentation query includes pending users without treating them as
    # effective administrators for authorization or last-administrator protection.
    current_memberships = DepartmentMembership.objects.filter(
        department=department,
        department__status=Department.Status.ACTIVE,
        status=DepartmentMembership.Status.ACTIVE,
    )
    current_membership_for_user = current_memberships.filter(user_id=OuterRef("pk"))
    current_station_assignment_for_user = current_station_assignments.filter(user_id=OuterRef("pk"))
    administrators = (
        User.objects.annotate(
            has_pending_setup=Exists(
                AccountSetupToken.objects.filter(user_id=OuterRef("pk"), used_at__isnull=True)
            ),
            has_current_department_admin=Exists(current_membership_for_user),
            has_current_station_admin=Exists(current_station_assignment_for_user),
        )
        .filter(Q(is_active=True) | Q(has_pending_setup=True))
        .filter(Q(has_current_department_admin=True) | Q(has_current_station_admin=True))
    )
    query = request.GET.get("q", "").strip()
    scope_filter = request.GET.get("scope", request.GET.get("station", ""))
    if query:
        administrators = administrators.filter(
            Q(display_name__icontains=query) | Q(email__icontains=query)
        )
    if scope_filter == "department":
        administrators = administrators.filter(has_current_department_admin=True)
    elif scope_filter:
        administrators = administrators.filter(
            has_current_department_admin=False,
            station_admin_assignments__station_id=scope_filter,
            station_admin_assignments__station__department=department,
            station_admin_assignments__station__active=True,
            station_admin_assignments__status=StationAdminAssignment.Status.ACTIVE,
        )
    administrators = administrators.prefetch_related(
        Prefetch(
            "department_memberships",
            queryset=current_memberships.order_by("pk"),
            to_attr="current_department_memberships",
        ),
        Prefetch(
            "station_admin_assignments",
            queryset=current_station_assignments.select_related("station").order_by(
                "station__short_code", "pk"
            ),
            to_attr="current_station_assignments",
        ),
    ).order_by("email", "pk")
    paginator = Paginator(administrators, 100)
    page = paginator.get_page(request.GET.get("page", 1))
    page_query = request.GET.copy()
    page_query.pop("page", None)
    current_user_id = request.user.id
    context = {
        "department": department,
        "administrators": _current_administrator_rows(
            users=page.object_list,
            department_admin_actions_allowed=effective_memberships.count() > 1,
        ),
        "page": page,
        "total_count": paginator.count,
        "stations": department.stations.filter(active=True).order_by("name"),
        "query": query,
        "scope_filter": scope_filter,
        "current_user_id": current_user_id,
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
@require_http_methods(["GET", "POST"])
def administrator_detail(request: HttpRequest, department_id, user_id) -> HttpResponse:
    department = _department_or_403(request, department_id)
    administrator = get_object_or_404(User, pk=user_id)
    memberships = DepartmentMembership.objects.filter(
        user=administrator, department=department
    ).order_by("-created_at")
    assignments = (
        StationAdminAssignment.objects.filter(user=administrator, station__department=department)
        .select_related("station")
        .order_by("station__short_code")
    )
    if not memberships.exists() and not assignments.exists():
        raise PermissionDenied("Administrator is outside this department.")
    removal_form = AdministratorRemovalForm(request.POST or None)
    if request.method == "POST":
        require_recent_reauthentication(request, return_url=request.path)
        action = request.POST.get("action")
        try:
            if action == "permanent-remove" and removal_form.is_valid():
                permanently_remove_administrator(
                    actor=request.user, user=administrator, department=department
                )
                messages.success(request, "Administrator was permanently removed and anonymized.")
                return redirect("portal-department-manage", department_id=department.id)
            target = (
                get_object_or_404(
                    DepartmentMembership,
                    pk=request.POST.get("membership_id"),
                    department=department,
                    user=administrator,
                )
                if request.POST.get("membership_id")
                else get_object_or_404(
                    StationAdminAssignment,
                    pk=request.POST.get("assignment_id"),
                    station__department=department,
                    user=administrator,
                )
            )
            operations: dict[str, Callable[..., Any]] = {
                "suspend": suspend_department_admin
                if isinstance(target, DepartmentMembership)
                else suspend_station_admin,
                "reinstate": reinstate_department_admin
                if isinstance(target, DepartmentMembership)
                else reinstate_station_admin,
                "revoke": revoke_department_admin
                if isinstance(target, DepartmentMembership)
                else revoke_station_admin,
            }
            if action not in operations:
                raise ValueError("Unsupported administrator lifecycle action.")
            operations[action](actor=request.user, membership=target) if isinstance(
                target, DepartmentMembership
            ) else operations[action](actor=request.user, assignment=target)
            return redirect(request.path)
        except ValueError as error:
            messages.error(request, str(error))
    return render(
        request,
        "portal/administrator_detail.html",
        {
            "department": department,
            "administrator": administrator,
            "memberships": memberships,
            "assignments": assignments,
            "removal_form": removal_form,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def department_admin_revoke_modal(
    request: HttpRequest, department_id, membership_id
) -> HttpResponse:
    department = _department_or_403(request, department_id)
    membership = get_object_or_404(
        DepartmentMembership.objects.select_related("user"),
        pk=membership_id,
        department=department,
        status=DepartmentMembership.Status.ACTIVE,
    )
    if request.method == "POST":
        require_recent_reauthentication(
            request,
            return_url=reverse("portal-department-manage", args=(department.id,)),
        )
        revoke_department_admin(actor=request.user, membership=membership)
        return _modal_redirect(request, reverse("portal-department-manage", args=(department.id,)))
    return render(
        request,
        "portal/_revoke_department_admin_modal.html",
        {"department": department, "membership": membership},
    )


@login_required
@require_http_methods(["GET", "POST"])
def department_settings(request: HttpRequest, department_id) -> HttpResponse:
    """Edit only existing, authoritative per-department settings."""
    department = _department_or_403(request, department_id)
    from apps.file_library.models import DepartmentQuotaPolicy, Library
    from apps.file_library.services import set_department_quotas

    department_library, _ = Library.objects.get_or_create(department=department)
    policy = getattr(department, "personnel_retention_policy", None)
    lease_initial = {"tablet_lease_days": department.tablet_lease_days}
    retention_initial = {"retention_days": policy.retention_period.days if policy else 30}
    asset_number_initial = {
        "auto_enabled": department.tablet_asset_number_auto_enabled,
        "prefix": department.tablet_asset_number_prefix,
        "width": department.tablet_asset_number_width,
    }
    action = request.POST.get("action", "") if request.method == "POST" else ""
    lease_form = DepartmentTabletLeaseForm(
        request.POST if action == "tablet-lease" else None, initial=lease_initial
    )

    retention_form = DepartmentPersonnelRetentionForm(
        request.POST if action == "personnel-retention" else None, initial=retention_initial
    )
    asset_number_form = DepartmentTabletAssetNumberPolicyForm(
        request.POST if action == "asset-numbering" else None,
        initial=asset_number_initial,
    )
    locale_time_form = DepartmentLocaleTimePolicyForm(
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
    from apps.outbound_mail.services import (
        configure_department_smtp,
        get_department_mail_configuration,
        get_department_recipient_policy,
        replace_department_smtp_credentials,
        set_department_delivery_mode,
        set_department_recipient_policy,
        verify_department_smtp_configuration,
    )

    mail = get_department_mail_configuration(department=department)
    recipient_policy = get_department_recipient_policy(department=department)
    mail_initial = {
        "delivery_mode": mail.delivery_mode,
        "host": mail.smtp_host,
        "port": mail.smtp_port,
        "tls_mode": mail.smtp_tls_mode,
        "sender_name": mail.smtp_sender_name,
        "sender_email": mail.smtp_sender_email,
        "username": mail.smtp_username,
        "approved_domains": "\n".join(recipient_policy.approved_domains),
        "smtp_password_configured": mail.smtp_password_configured,
    }
    mail_mode = request.GET.get("delivery_mode", mail.delivery_mode)
    if request.headers.get("HX-Request") and request.method == "GET":
        mail_initial["delivery_mode"] = mail_mode
        return render(
            request,
            "portal/_department_outbound_email_card.html",
            {
                "department": department,
                "mail": mail,
                "system_managed_allowed": is_system_managed_mail_allowed(department=department),
                "email_form": DepartmentOutboundEmailSettingsForm(initial=mail_initial),
            },
        )
    email_form = DepartmentOutboundEmailSettingsForm(
        request.POST if action == "email-settings" else None, initial=mail_initial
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
    if action == "email-settings" and email_form.is_valid():
        try:
            require_recent_reauthentication(
                request, return_url=reverse("portal-department-settings", args=(department.id,))
            )
            values = email_form.cleaned_data
            set_department_recipient_policy(
                actor=request.user,
                department=department,
                restriction_enabled=bool(values["approved_domains"]),
                approved_domains=values["approved_domains"],
            )
            if values["delivery_mode"] == "CUSTOM_SMTP":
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
                    actor=request.user, department=department, delivery_mode=values["delivery_mode"]
                )
                result = verify_department_smtp_configuration(
                    actor=request.user, department=department
                )
                messages.info(
                    request,
                    "SMTP verification succeeded."
                    if result.outcome == "SUCCESS"
                    else "SMTP verification did not succeed.",
                )
            else:
                set_department_delivery_mode(
                    actor=request.user, department=department, delivery_mode=values["delivery_mode"]
                )
                messages.success(request, "Outbound email settings were updated.")
            return redirect("portal-department-settings", department_id=department.id)
        except (ValidationError, ApplicationSecretError) as error:
            email_form.add_error(None, error if isinstance(error, ValidationError) else str(error))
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
    if action == "personnel-retention" and retention_form.is_valid():
        require_recent_reauthentication(
            request,
            return_url=reverse("portal-department-settings", args=(department.id,)),
        )
        from datetime import timedelta

        set_retention_policy(
            actor=request.user,
            department=department,
            retention_period=timedelta(days=retention_form.cleaned_data["retention_days"]),
        )
        messages.success(request, "Personnel retention policy was updated.")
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
    # Existing POST callers predate independent cards. Keep their atomic
    # behavior as a compatibility path while all rendered cards use actions.
    legacy_form = DepartmentSystemSettingsForm(
        request.POST if request.method == "POST" and not action else None,
        initial={**lease_initial, **retention_initial},
    )
    if request.method == "POST" and not action and legacy_form.is_valid():
        require_recent_reauthentication(
            request, return_url=reverse("portal-department-settings", args=(department.id,))
        )
        with transaction.atomic():
            set_department_tablet_lease(
                actor=request.user,
                department=department,
                tablet_lease_days=legacy_form.cleaned_data["tablet_lease_days"],
            )
            from datetime import timedelta

            set_retention_policy(
                actor=request.user,
                department=department,
                retention_period=timedelta(days=legacy_form.cleaned_data["retention_days"]),
            )
        messages.success(request, "Department system settings were updated.")
        return redirect("portal-department-settings", department_id=department.id)
    return render(
        request,
        "portal/department_settings.html",
        {
            "department": department,
            "legal_status": _legal_status_context(request, department),
            "lease_form": lease_form,
            "retention_form": retention_form,
            "asset_number_form": asset_number_form,
            "locale_time_form": locale_time_form,
            "quota_form": quota_form,
            "department_library": department_library,
            "retention_policy": policy,
            "mail": mail,
            "system_managed_allowed": is_system_managed_mail_allowed(department=department),
            "email_form": email_form,
        },
    )


def _department_mail_forms(*, state, policy, data=None, action=""):
    """Build only safe form projections; credentials never populate initials."""
    return {
        "mode_form": DepartmentMailDeliveryModeForm(
            data if action == "mode" else None, initial={"delivery_mode": state.delivery_mode}
        ),
        "smtp_form": SmtpMailConfigurationForm(
            data if action == "smtp_configuration" else None,
            initial={
                "host": state.smtp_host,
                "port": state.smtp_port,
                "tls_mode": state.smtp_tls_mode,
                "sender_name": state.smtp_sender_name,
                "sender_email": state.smtp_sender_email,
            },
        ),
        "smtp_credentials_form": ReplaceSmtpCredentialsForm(
            data if action == "smtp_credentials" else None
        ),
        "recipient_policy_form": DepartmentRecipientPolicyForm(
            data if action == "recipient_policy" else None,
            initial={
                "restriction_enabled": policy.restriction_enabled,
                "approved_domains": "\n".join(policy.approved_domains),
            },
        ),
    }


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def department_outbound_email(request: HttpRequest, department_id) -> HttpResponse:
    """Compatibility redirect after consolidation into Department System Settings."""
    department = _department_or_403(request, department_id)
    return redirect("portal-department-settings", department_id=department.id)
    """Department-admin UI over the bounded Phase 4A outbound-mail services."""
    department = _department_or_403(request, department_id)
    from apps.application_secrets.crypto import ApplicationSecretError
    from apps.authorization.services import is_system_managed_mail_allowed
    from apps.outbound_mail.services import (
        clear_department_smtp_credentials,
        configure_department_smtp,
        get_department_mail_configuration,
        get_department_recipient_policy,
        replace_department_smtp_credentials,
        set_department_delivery_mode,
        set_department_recipient_policy,
        verify_department_smtp_configuration,
    )

    state = get_department_mail_configuration(department=department)
    policy = get_department_recipient_policy(department=department)
    system_managed_allowed = is_system_managed_mail_allowed(department=department)
    action = request.POST.get("action", "") if request.method == "POST" else ""
    forms = _department_mail_forms(state=state, policy=policy, data=request.POST, action=action)
    form = {
        "mode": forms["mode_form"],
        "smtp_configuration": forms["smtp_form"],
        "smtp_credentials": forms["smtp_credentials_form"],
        "recipient_policy": forms["recipient_policy_form"],
    }.get(action)
    if request.method == "POST":
        if action not in {
            "mode",
            "smtp_configuration",
            "smtp_credentials",
            "smtp_clear",
            "recipient_policy",
            "verify_smtp",
        }:
            raise PermissionDenied("A supported outbound-email action is required.")
        if form is None or form.is_valid():
            try:
                require_recent_reauthentication(
                    request,
                    return_url=reverse("portal-department-outbound-email", args=(department.id,)),
                )
                if action == "mode":
                    set_department_delivery_mode(
                        actor=request.user, department=department, **form.cleaned_data
                    )
                    messages.success(request, "Outbound email delivery mode was updated.")
                elif action == "smtp_configuration":
                    configure_department_smtp(
                        actor=request.user, department=department, **form.cleaned_data
                    )
                    messages.success(request, "SMTP configuration was updated.")
                elif action == "smtp_credentials":
                    replace_department_smtp_credentials(
                        actor=request.user, department=department, **form.cleaned_data
                    )
                    messages.success(request, "SMTP credentials were replaced.")
                elif action == "smtp_clear":
                    clear_department_smtp_credentials(actor=request.user, department=department)
                    messages.success(request, "SMTP credentials were cleared.")
                elif action == "verify_smtp":
                    result = verify_department_smtp_configuration(
                        actor=request.user, department=department
                    )
                    messages.info(
                        request,
                        "SMTP verification succeeded."
                        if result.outcome == "SUCCESS"
                        else "SMTP verification did not succeed.",
                    )
                else:
                    set_department_recipient_policy(
                        actor=request.user, department=department, **form.cleaned_data
                    )
                    messages.success(request, "Recipient restriction policy was updated.")
                return redirect("portal-department-outbound-email", department_id=department.id)
            except ApplicationSecretError:
                if form is not None:
                    form.add_error(
                        None, "Credential storage is unavailable. Check deployment configuration."
                    )
                else:
                    messages.error(request, "Outbound email operation is unavailable.")
            except ValidationError as error:
                if form is not None:
                    form.add_error(None, error)
                else:
                    messages.error(
                        request, "Outbound email configuration is incomplete or invalid."
                    )
    return render(
        request,
        "portal/department_outbound_email.html",
        {
            "department": department,
            "mail": state,
            "recipient_policy": policy,
            "system_managed_allowed": system_managed_allowed,
            **forms,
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
    form = StationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        create_station(actor=request.user, department=department, **form.cleaned_data)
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
            queryset = queryset.filter(active=False)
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
    if request.headers.get("HX-Request") == "true":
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
    station = _station_or_403(request, station_id)
    if station.department_id not in active_department_ids(request.user):
        raise PermissionDenied("Department administrator role is required.")
    form = StationForm(
        request.POST or None,
        initial={
            "name": station.name,
            "short_code": station.short_code,
            "street": station.street,
            "house_number": station.house_number,
            "postal_code": station.postal_code,
            "city": station.city,
            "active": station.active,
        },
    )
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        data["active"] = station.active
        update_station(actor=request.user, station=station, **data)
        return _modal_redirect(request, reverse("portal-station-manage", args=[station.id]))
    return _modal(
        request,
        "portal/_station_form_modal.html",
        {"form": form, "station": station, "modal_container_id": "portal-action-modal-container"},
    )


@login_required
@require_http_methods(["GET", "POST"])
def vehicle_create_modal(request: HttpRequest, station_id) -> HttpResponse:
    station = _station_or_403(request, station_id)
    if station.department_id not in active_department_ids(request.user):
        raise PermissionDenied("Department administrator role is required.")
    form = VehicleForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        data["active"] = True
        create_vehicle(actor=request.user, department=station.department, station=station, **data)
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
def station_delete_modal(request: HttpRequest, station_id) -> HttpResponse:
    station = _station_or_403(request, station_id)
    if station.department_id not in active_department_ids(request.user):
        raise PermissionDenied("Department administrator role is required.")
    if request.method == "POST":
        try:
            delete_station(actor=request.user, station=station)
        except AssignmentError as error:
            return _modal(
                request,
                "portal/_delete_modal.html",
                {
                    "object": station,
                    "error": str(error),
                    "action_url": request.path,
                    "modal_container_id": "portal-action-modal-container",
                },
            )
        return _modal_redirect(request, reverse("portal-stations", args=[station.department_id]))
    return _modal(
        request,
        "portal/_delete_modal.html",
        {
            "object": station,
            "action_url": request.path,
            "modal_container_id": "portal-action-modal-container",
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def vehicle_retire_modal(request: HttpRequest, vehicle_id) -> HttpResponse:
    vehicle = get_object_or_404(Vehicle, pk=vehicle_id)
    if vehicle.department_id not in active_department_ids(request.user):
        raise PermissionDenied("Department administrator role is required.")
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
    station = _station_or_403(request, station_id)
    department_admin = station.department_id in active_department_ids(request.user)
    form = StationForm(
        request.POST or None,
        initial={
            "name": station.name,
            "short_code": station.short_code,
            "street": station.street,
            "house_number": station.house_number,
            "postal_code": station.postal_code,
            "city": station.city,
            "active": station.active,
        },
    )
    admin_form = AdministratorForm()
    if request.method == "POST" and not department_admin:
        raise PermissionDenied("Department administrator role is required.")
    if request.method == "POST" and request.POST.get("action") == "station" and form.is_valid():
        update_station(actor=request.user, station=station, **form.cleaned_data)
        return redirect("portal-station-manage", station_id=station.id)
    if request.method == "POST" and request.POST.get("action") == "delete":
        if request.POST.get("confirm") != "DELETE":
            messages.error(request, "Type DELETE to permanently remove this erroneous station.")
        else:
            try:
                delete_station(actor=request.user, station=station)
            except AssignmentError as error:
                messages.error(request, str(error))
            else:
                messages.success(request, "Station data permanently deleted.")
                return redirect("portal-stations", department_id=station.department_id)
    if request.method == "POST" and request.POST.get("action") == "provision":
        require_recent_reauthentication(
            request,
            return_url=reverse("portal-station-manage", args=(station.id,)),
        )
        admin_form = AdministratorForm(request.POST)
        if admin_form.is_valid():
            try:
                token = provision_station_admin(
                    actor=request.user, station=station, **admin_form.cleaned_data
                )
            except DuplicateEmailError as error:
                admin_form.add_error("email", str(error))
            else:
                return render(
                    request,
                    "portal/setup_link.html",
                    {
                        "setup_url": request.build_absolute_uri(
                            reverse("accounts-setup", args=(token,))
                        )
                    },
                )
    vehicle_status = request.GET.get("vehicle_status", "active")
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
            "form": form,
            "admin_form": admin_form,
            "assignments": StationAdminAssignment.objects.filter(
                station=station, status=StationAdminAssignment.Status.ACTIVE
            ),
            "vehicles": vehicles.order_by("-active", "display_name", "id"),
            "vehicle_status": vehicle_status,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def vehicles(request: HttpRequest, station_id) -> HttpResponse:
    station = _station_or_403(request, station_id)
    return redirect("portal-station-manage", station_id=station.id)


@login_required
@require_http_methods(["GET", "POST"])
def vehicle_manage(request: HttpRequest, vehicle_id) -> HttpResponse:
    vehicle = get_object_or_404(Vehicle, pk=vehicle_id)
    department_admin = vehicle.department_id in active_department_ids(request.user)
    station_admin = vehicle.station_id in active_station_ids(request.user)
    if not department_admin and not station_admin:
        raise PermissionDenied("Station scope or department administrator scope is required.")
    if not department_admin:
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
        update_vehicle(actor=request.user, vehicle=vehicle, **form.cleaned_data)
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
