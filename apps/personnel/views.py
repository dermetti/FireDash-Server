# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import datetime, timedelta
from typing import cast
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Prefetch, Q
from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from apps.accounts.reauth import require_recent_reauthentication
from apps.assignments.models import (
    PersonnelStationAssignment,
    effective_personnel_assignment_at,
)
from apps.assignments.services import (
    AssignmentError,
    create_temporary_assignment,
    current_home_assignment,
    end_temporary_assignment,
    transfer_home,
)
from apps.authorization.scopes import (
    StationAdminContextError,
    active_department_ids,
    active_station_ids,
    station_admin_station,
    visible_departments,
)
from apps.authorization.services import record_ambiguous_station_scope, require_department_admin
from apps.ingestion.models import ImportBatch
from apps.ingestion.services import ImportError, create_single_preview
from apps.organizations.models import Department, Station
from apps.personnel.forms import (
    CommanderEligibilityForm,
    CommanderEmailForm,
    PersonCreateForm,
    PersonForm,
    PersonnelFilterForm,
    RetentionPolicyForm,
    TemporaryAssignmentForm,
    TransferHomeForm,
)
from apps.personnel.models import Person
from apps.personnel.services import (
    PersonnelError,
    anonymize_person,
    create_person,
    delete_person,
    offboard_person,
    set_commander_eligibility,
    set_commander_email,
    set_retention_policy,
    update_person,
    verify_commander_email,
    visible_to_user,
)


def _modal_redirect(request: HttpRequest, url: str) -> HttpResponse:
    if request.headers.get("HX-Request") == "true":
        response = HttpResponse(status=204)
        response["HX-Redirect"] = url
        return response
    return redirect(url)


PERSONNEL_LIST_PAGE_SIZE = 100
ASSIGNMENT_HISTORY_LIMIT = 20
HOME = PersonnelStationAssignment.AssignmentType.HOME
TEMPORARY = PersonnelStationAssignment.AssignmentType.TEMPORARY


def _configure_live_list_filters(form: PersonnelFilterForm, *, request: HttpRequest) -> None:
    """Render the Personnel live-search contract directly on its controls."""
    for name, field in form.fields.items():
        if name == "q":
            field.widget.input_type = "search"
        field.widget.attrs.update(
            {
                "hx-get": request.path,
                "hx-trigger": "input changed delay:1s" if name == "q" else "change",
                "hx-target": "#person-results",
                "hx-swap": "outerHTML",
                "hx-include": "#person-filter-form",
                "hx-push-url": "true",
            }
        )


def _person_or_404(request: HttpRequest, department_id, person_id) -> Person:
    return cast(
        Person,
        get_object_or_404(
            visible_to_user(user=request.user, department_id=department_id), pk=person_id
        ),
    )


def _station_admin_station_or_403(request: HttpRequest, department: Department) -> Station:
    """Resolve the single authorized station for a station-only administrator.

    A Station Administrator administers exactly one station, so no ``?station=``
    query parameter is required to reach their own data. An inconsistent
    multi-station assignment fails safely instead of silently picking one.
    """
    try:
        station = station_admin_station(request.user)
    except StationAdminContextError as error:
        record_ambiguous_station_scope(request, department)
        raise PermissionDenied(str(error)) from error
    if station is None or station.department_id != department.id:
        raise PermissionDenied("Station administrator scope does not include this department.")
    return station


@login_required
def people(request: HttpRequest, department_id) -> HttpResponse:
    department = get_object_or_404(visible_departments(request.user), pk=department_id)
    department_admin = department.id in active_department_ids(request.user)
    selected_station = None
    if not department_admin:
        selected_station = _station_admin_station_or_403(request, department)
    # A Station Administrator may read their fixed station view, but has no
    # department-wide personnel mutation authority.  Check that boundary
    # before rejecting the legacy list endpoint's unsupported POST.
    if request.method != "GET":
        if not department_admin:
            raise PermissionDenied("Department administrator scope is required.")
        return HttpResponseNotAllowed(["GET"])
    queryset = visible_to_user(user=request.user, department_id=department.id)
    now = timezone.now()
    if selected_station:
        queryset = queryset.filter(station_assignments__station=selected_station).distinct()
    filter_form = PersonnelFilterForm(request.GET or None)
    _configure_live_list_filters(filter_form, request=request)
    if filter_form.is_valid():
        filters = filter_form.cleaned_data
        if filters.get("q"):
            queryset = queryset.filter(
                Q(display_name__icontains=filters["q"])
                | Q(personnel_number__icontains=filters["q"])
            )
        if filters.get("status"):
            queryset = queryset.filter(lifecycle_status=filters["status"])
        if filters.get("home_station"):
            if department_admin:
                matching_homes = PersonnelStationAssignment.objects.filter(
                    effective_personnel_assignment_at(now),
                    station_id=filters["home_station"],
                    station__department=department,
                    assignment_type=HOME,
                )
                queryset = queryset.filter(pk__in=matching_homes.values("person_id"))
            else:
                queryset = queryset.filter(
                    station_assignments__station_id=filters["home_station"],
                    station_assignments__assignment_type=HOME,
                    station_assignments__ended_at__isnull=True,
                    station_assignments__valid_until__isnull=True,
                )
    if "status" not in request.GET:
        queryset = queryset.filter(lifecycle_status=Person.LifecycleStatus.ACTIVE)
    queryset = queryset.order_by("display_name", "personnel_number", "id").distinct()
    if department_admin:
        queryset = queryset.prefetch_related(
            Prefetch(
                "station_assignments",
                queryset=PersonnelStationAssignment.objects.filter(
                    effective_personnel_assignment_at(now),
                    station__department=department,
                ).select_related("station"),
                to_attr="effective_assignments",
            )
        )
    paginator = Paginator(queryset, PERSONNEL_LIST_PAGE_SIZE)
    page = paginator.get_page(request.GET.get("page", 1))
    if department_admin:
        for person in page.object_list:
            homes = [row for row in person.effective_assignments if row.assignment_type == HOME]
            person.current_home = homes[0].station if len(homes) == 1 else None
            person.temporary_assignment_count = sum(
                row.assignment_type == TEMPORARY for row in person.effective_assignments
            )
    station_queryset = department.stations.filter(active=True).order_by("name")
    if selected_station:
        station_queryset = station_queryset.filter(pk=selected_station.pk)
    page_query = urlencode(
        [(key, value) for key, values in request.GET.lists() if key != "page" for value in values]
    )
    context = {
        "department": department,
        "people": page.object_list,
        "page": page,
        "total_count": paginator.count,
        "filter_form": filter_form,
        "department_admin": department_admin,
        "stations": station_queryset,
        "station_options": [
            (
                str(station.id),
                f"{station.name} ({station.short_code})"
                + (f", {station.city}" if station.city else ""),
            )
            for station in station_queryset
        ],
        "station_selector_endpoint": reverse(
            "portal-scoped-selector", args=(department.id, "stations")
        ),
        "selected_station": selected_station,
        "page_query": page_query,
        "recent_batches": ImportBatch.objects.filter(
            department=department, domain=ImportBatch.Domain.PERSONNEL
        ).order_by("-created_at")[:10],
    }
    return render(
        request,
        "personnel/_person_results.html"
        if request.headers.get("HX-Request") == "true"
        else "personnel/list.html",
        context,
    )


@require_http_methods(["GET", "POST"])
@login_required
def person_create_modal(request: HttpRequest, department_id) -> HttpResponse:
    department = get_object_or_404(visible_departments(request.user), pk=department_id)
    if department.id not in active_department_ids(request.user):
        raise PermissionDenied("Department administrator scope is required.")
    form = PersonCreateForm(request.POST or None, department=department)
    if request.method == "POST" and form.is_valid():
        try:
            create_person(
                actor=request.user,
                department=department,
                home_station=form.cleaned_data["home_station"],
                personnel_number=form.cleaned_data["personnel_number"],
                first_name=form.cleaned_data["first_name"],
                last_name=form.cleaned_data["last_name"],
                incident_commander_eligible=form.cleaned_data["incident_commander_eligible"],
                incident_commander_email=form.cleaned_data["incident_commander_email"],
            )
        except PersonnelError as error:
            form.add_error(None, str(error))
        else:
            return _modal_redirect(request, reverse("personnel-list", args=[department.id]))
    return render(
        request,
        "personnel/_person_create_modal.html",
        {"form": form, "department": department},
    )


@require_http_methods(["GET", "POST"])
@login_required
def person_detail(request: HttpRequest, department_id, person_id) -> HttpResponse:
    person = _person_or_404(request, department_id, person_id)
    department_admin = person.department_id in active_department_ids(request.user)
    form = PersonForm(
        request.POST or None,
        initial={
            "personnel_number": person.personnel_number,
            "first_name": person.first_name,
            "last_name": person.last_name,
        },
    )
    if request.method == "POST" and not department_admin:
        return HttpResponse(status=403)
    if request.method == "POST" and form.is_valid():
        try:
            batch = create_single_preview(
                actor=request.user,
                department=person.department,
                domain=ImportBatch.Domain.PERSONNEL,
                values={
                    **form.cleaned_data,
                    "incident_commander_eligible": person.incident_commander_eligible,
                },
                original_filename="manual-personnel-v1.csv",
            )
            return redirect("ingestion-preview", department_id=department_id, batch_id=batch.id)
        except (PersonnelError, ImportError) as error:
            form.add_error(None, str(error))
    context = {"person": person, "form": form, "department_admin": department_admin}
    if department_admin:
        context.update(_assignment_overview(person))
    return render(request, "personnel/detail.html", context)


def _assignment_home(
    person: Person, now: datetime
) -> tuple[PersonnelStationAssignment | None, str]:
    try:
        return current_home_assignment(person, now), ""
    except AssignmentError as error:
        return None, str(error)


def _assignment_overview(person: Person) -> dict[str, object]:
    now = timezone.now()
    home, home_error = _assignment_home(person, now)
    assignments = person.station_assignments.filter(
        station__department_id=person.department_id
    ).select_related("station")
    current = effective_personnel_assignment_at(now)
    temporary_assignments = assignments.filter(current, assignment_type=TEMPORARY).order_by(
        "station__name", "station__short_code", "valid_from", "id"
    )
    historical = assignments.exclude(current).order_by("-valid_from", "-id")[
        :ASSIGNMENT_HISTORY_LIMIT
    ]
    history = []
    for assignment in historical:
        end = min(
            (value for value in (assignment.valid_until, assignment.ended_at) if value is not None),
            default=None,
        )
        if end is not None and end <= now:
            expired = assignment.assignment_type == TEMPORARY and (
                assignment.ended_at is None
                or (
                    assignment.valid_until is not None
                    and assignment.valid_until < assignment.ended_at
                )
                or (
                    assignment.ended_by_id is None and assignment.valid_until == assignment.ended_at
                )
            )
            status = "Expired" if expired else "Ended"
        else:
            status = "Scheduled"
        history.append({"assignment": assignment, "end": end, "status": status})
    return {
        "current_home": home,
        "home_error": home_error,
        "temporary_assignments": temporary_assignments,
        "assignment_history": history,
        "assignment_history_limit": ASSIGNMENT_HISTORY_LIMIT,
    }


def _assignment_person(request: HttpRequest, department_id, person_id) -> Person:
    department = get_object_or_404(visible_departments(request.user), pk=department_id)
    require_department_admin(request.user, department)
    return get_object_or_404(
        Person.objects.select_related("department"), department=department, pk=person_id
    )


def _assignment_dialog(request: HttpRequest, *, person: Person, **context) -> HttpResponse:
    fragment = request.headers.get("HX-Request") == "true"
    return render(
        request,
        "personnel/_assignment_modal.html" if fragment else "personnel/assignment_action.html",
        {
            "person": person,
            "department": person.department,
            "detail_url": reverse("personnel-detail", args=(person.department_id, person.id)),
            **context,
        },
    )


def _assignment_success(request: HttpRequest, person: Person, message: str) -> HttpResponse:
    messages.success(request, message)
    return _modal_redirect(
        request, reverse("personnel-detail", args=(person.department_id, person.id))
    )


def _assignment_target_dialog(
    request: HttpRequest, person: Person, *, transfer: bool
) -> HttpResponse:
    now = timezone.now()
    home, error = _assignment_home(person, now)
    stations = Station.objects.none()
    if not person.active:
        error = "Only active personnel can change station assignments."
    elif home:
        stations = (
            Station.objects.filter(
                department=person.department, active=True, retired_at__isnull=True
            )
            .exclude(pk=home.station_id)
            .order_by("name", "short_code", "id")
        )
        if not transfer:
            conflicts = person.station_assignments.filter(
                effective_personnel_assignment_at(now), assignment_type=TEMPORARY
            )
            stations = stations.exclude(pk__in=conflicts.values("station_id"))

    data = request.POST if request.method == "POST" else None
    form: TransferHomeForm | TemporaryAssignmentForm
    if transfer:
        form = TransferHomeForm(
            data, stations=stations, initial={"expected_home_id": home.id if home else None}
        )
    else:
        form = TemporaryAssignmentForm(
            data, stations=stations, department_timezone=person.department.timezone
        )
    if data is not None and not error:
        valid = form.is_valid()
        expected = form.cleaned_data.get("expected_home_id")
        if transfer and expected is not None and home and expected != home.id:
            form.add_error(
                None, "The home assignment has changed. Close this form and open it again."
            )
        elif valid:
            try:
                if transfer:
                    transfer_home(
                        person=person,
                        actor=request.user,
                        station=form.cleaned_data["station"],
                        expected_home_id=form.cleaned_data["expected_home_id"],
                    )
                else:
                    create_temporary_assignment(
                        person=person, actor=request.user, **form.cleaned_data
                    )
            except AssignmentError as exc:
                form.add_error(None, str(exc))
            else:
                return _assignment_success(
                    request,
                    person,
                    "Home station transferred successfully. Personnel updates have been scheduled."
                    if transfer
                    else "Temporary assignment added. Personnel update scheduled.",
                )
    return _assignment_dialog(
        request,
        person=person,
        home=home,
        form=form,
        error=error,
        title="Transfer Home Station" if transfer else "Add Temporary Assignment",
        submit_label="Transfer" if transfer else "Add assignment",
        transfer=transfer,
    )


@require_http_methods(["GET", "POST"])
@login_required
def person_transfer_home(request: HttpRequest, department_id, person_id) -> HttpResponse:
    return _assignment_target_dialog(
        request, _assignment_person(request, department_id, person_id), transfer=True
    )


@require_http_methods(["GET", "POST"])
@login_required
def person_add_temporary_assignment(request: HttpRequest, department_id, person_id) -> HttpResponse:
    return _assignment_target_dialog(
        request, _assignment_person(request, department_id, person_id), transfer=False
    )


@require_http_methods(["GET", "POST"])
@login_required
def person_end_temporary_assignment(
    request: HttpRequest, department_id, person_id, assignment_id
) -> HttpResponse:
    person = _assignment_person(request, department_id, person_id)
    assignment = get_object_or_404(
        person.station_assignments.select_related("station"),
        pk=assignment_id,
        assignment_type=TEMPORARY,
        station__department_id=department_id,
    )
    error = ""
    now = timezone.now()
    if (
        not person.active
        or assignment.ended_at
        or assignment.valid_from > now
        or (assignment.valid_until is not None and assignment.valid_until <= now)
    ):
        error = "Only current temporary assignments for active personnel can be ended."
    elif request.method == "POST":
        try:
            ended = end_temporary_assignment(assignment=assignment, actor=request.user)
        except AssignmentError as exc:
            error = str(exc)
        else:
            if ended:
                return _assignment_success(
                    request, person, "Temporary assignment ended. Personnel update scheduled."
                )
            error = "This temporary assignment has already ended."
    return _assignment_dialog(
        request,
        person=person,
        assignment=assignment,
        error=error,
        title="End Temporary Assignment",
        submit_label="End assignment",
    )


@require_http_methods(["GET", "POST"])
@login_required
def person_edit_modal(request: HttpRequest, department_id, person_id) -> HttpResponse:
    person = _person_or_404(request, department_id, person_id)
    if person.department_id not in active_department_ids(request.user):
        raise PermissionDenied("Department administrator scope is required.")
    form = PersonForm(
        request.POST or None,
        initial={
            "personnel_number": person.personnel_number,
            "first_name": person.first_name,
            "last_name": person.last_name,
        },
    )
    if request.method == "POST" and form.is_valid():
        update_person(actor=request.user, person=person, **form.cleaned_data)
        return _modal_redirect(
            request,
            reverse("personnel-detail", args=[person.department_id, person.id]),
        )
    return render(request, "personnel/_person_form_modal.html", {"form": form})


@require_http_methods(["GET", "POST"])
@login_required
def person_delete_modal(request: HttpRequest, department_id, person_id) -> HttpResponse:
    person = _person_or_404(request, department_id, person_id)
    if person.department_id not in active_department_ids(request.user):
        raise PermissionDenied("Department administrator scope is required.")
    if request.method == "POST":
        try:
            delete_person(actor=request.user, person=person)
        except PersonnelError as error:
            return render(
                request,
                "portal/_delete_modal.html",
                {
                    "object": person,
                    "error": str(error),
                    "action_url": request.path,
                    "modal_container_id": "person-action-modal-container",
                },
            )
        return _modal_redirect(request, reverse("personnel-list", args=[person.department_id]))
    return render(
        request,
        "portal/_delete_modal.html",
        {
            "object": person,
            "action_url": request.path,
            "modal_container_id": "person-action-modal-container",
        },
    )


@require_http_methods(["POST"])
@login_required
def commander_eligibility(request: HttpRequest, department_id, person_id) -> HttpResponse:
    person = _person_or_404(request, department_id, person_id)
    form = CommanderEligibilityForm(request.POST)
    if form.is_valid():
        try:
            station = None
            if person.department_id not in active_department_ids(request.user):
                station = get_object_or_404(
                    Station,
                    pk=request.POST.get("station_id"),
                    department_id=department_id,
                    id__in=active_station_ids(request.user),
                )
            set_commander_eligibility(
                actor=request.user,
                person=person,
                eligible=form.cleaned_data["eligible"],
                station=station,
            )
        except PersonnelError as error:
            messages.error(request, str(error))
    return redirect("personnel-detail", department_id=department_id, person_id=person.id)


@require_http_methods(["POST"])
@login_required
def commander_email(request: HttpRequest, department_id, person_id) -> HttpResponse:
    person = _person_or_404(request, department_id, person_id)
    form = CommanderEmailForm(request.POST)
    if form.is_valid():
        try:
            set_commander_email(actor=request.user, person=person, email=form.cleaned_data["email"])
        except PersonnelError as error:
            messages.error(request, str(error))
    return redirect("personnel-detail", department_id=department_id, person_id=person.id)


@require_http_methods(["POST"])
@login_required
def verify_email(request: HttpRequest, department_id, person_id) -> HttpResponse:
    require_recent_reauthentication(
        request,
        return_url=reverse("personnel-detail", args=(department_id, person_id)),
    )
    person = _person_or_404(request, department_id, person_id)
    try:
        verify_commander_email(actor=request.user, person=person)
    except PersonnelError as error:
        messages.error(request, str(error))
    return redirect("personnel-detail", department_id=department_id, person_id=person.id)


@require_http_methods(["POST"])
@login_required
def offboard(request: HttpRequest, department_id, person_id) -> HttpResponse:
    require_recent_reauthentication(
        request,
        return_url=reverse("personnel-detail", args=(department_id, person_id)),
    )
    person = _person_or_404(request, department_id, person_id)
    try:
        offboard_person(actor=request.user, person=person)
    except PersonnelError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Personnel record offboarded.")
    return redirect("personnel-list", department_id=department_id)


@require_http_methods(["POST"])
@login_required
def anonymize(request: HttpRequest, department_id, person_id) -> HttpResponse:
    require_recent_reauthentication(
        request,
        return_url=reverse("personnel-detail", args=(department_id, person_id)),
    )
    person = _person_or_404(request, department_id, person_id)
    try:
        anonymize_person(actor=request.user, person=person)
    except PersonnelError as error:
        messages.error(request, str(error))
    return redirect("personnel-list", department_id=department_id)


@require_http_methods(["GET", "POST"])
@login_required
def retention_policy(request: HttpRequest, department_id) -> HttpResponse:
    department = get_object_or_404(visible_departments(request.user), pk=department_id)
    require_department_admin(request.user, department)
    if request.method == "POST":
        require_recent_reauthentication(
            request,
            return_url=reverse("personnel-retention-policy", args=(department.id,)),
        )
        form = RetentionPolicyForm(request.POST)
        if form.is_valid():
            set_retention_policy(
                actor=request.user,
                department=department,
                retention_period=timedelta(days=form.cleaned_data["retention_days"]),
            )
            return redirect("personnel-retention-policy", department_id=department.id)
    else:
        policy = getattr(department, "personnel_retention_policy", None)
        form = RetentionPolicyForm(
            initial={"retention_days": policy.retention_period.days if policy else None}
        )
    return render(
        request, "personnel/retention_policy.html", {"department": department, "form": form}
    )
