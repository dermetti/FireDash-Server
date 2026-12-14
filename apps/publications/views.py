# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.http import Http404, HttpRequest, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from apps.accounts.reauth import require_recent_reauthentication
from apps.authorization.scopes import visible_departments
from apps.authorization.services import (
    require_department_admin,
    require_publication_scope,
    require_system_admin,
)
from apps.organizations.models import Department, Station
from apps.publications.builders import build_source_payload
from apps.publications.diffs import source_diff
from apps.publications.models import DatasetPublication, DatasetScopeState, PublicationJob
from apps.publications.registry import (
    FAIL_FORWARD_DATASETS,
    get_dataset_definition,
    obsolete_personnel_schema_q,
    personnel_schema_is_obsolete,
)
from apps.publications.restore import (
    RESTORE_PRESENTATION_FIELDS,
    publication_restore_blocked_reason,
    publication_restore_metadata_blocked_reason,
    restore_candidates,
    scopes_with_eligible_predecessor,
    station_generation_withdrawn_expression,
)
from apps.publications.services import (
    PublicationError,
    build_staged_publication,
    bulk_request_rebuilds,
    cancel_publication_build,
    delete_publication,
    delete_staged_publication,
    request_rebuild,
    rollback_publication,
    stage_publication_update,
)
from apps.publications.state import (
    BUILDING,
    FAILED,
    NEEDS_REBUILD,
    NOT_PUBLISHED,
    QUEUED,
    UPDATE_QUEUED,
    publication_scope_queryset,
    scope_operational_states_for_scopes,
)

SCOPE_PAGE_SIZE = 50
HISTORY_PAGE_SIZE = 25
SCOPE_FILTERS = {
    "": "All",
    "current": "Current",
    "scheduled": "Update scheduled",
    "building": "Building",
    "failed": "Failed",
    "not_published": "Not published",
}


def _department_or_403(request: HttpRequest, department_id) -> Department:
    department = get_object_or_404(visible_departments(request.user), pk=department_id)
    require_department_admin(request.user, department)
    return department


def _scope_or_404(request: HttpRequest, scope_id) -> DatasetScopeState:
    scope = get_object_or_404(
        DatasetScopeState.objects.select_related("department", "station"), pk=scope_id
    )
    try:
        require_publication_scope(
            request.user,
            department=scope.department,
            station=scope.station,
            dataset_type_code=scope.dataset_type_code,
        )
    except PermissionDenied as error:
        raise Http404("No DatasetScopeState matches the given query.") from error
    return scope


def _row_actions(row: dict[str, Any]) -> dict[str, bool]:
    """UI affordances only; Phase 4A services remain authoritative."""
    state = row["state"]
    has_predecessor = bool(row["has_eligible_predecessor"])
    requires_candidate_snapshot = state in (UPDATE_QUEUED, QUEUED)
    can_inspect = bool(row["current_snapshot_retained"]) and (
        not requires_candidate_snapshot or bool(row["latest_snapshot_retained"])
    )
    return {
        "rebuild": state not in (UPDATE_QUEUED, QUEUED, BUILDING, "READY_TO_PUBLISH"),
        "delete_staged": state in (UPDATE_QUEUED, QUEUED)
        and (row["active_job_publication_id"] or row["latest_publication_id"]) is not None,
        "cancel_build": state == BUILDING
        and (row["active_job_publication_id"] or row["latest_publication_id"]) is not None,
        "build_now": state in (UPDATE_QUEUED, QUEUED)
        and (row["active_job_publication_id"] or row["latest_publication_id"]) is not None,
        "stage_update": state in (FAILED, NEEDS_REBUILD, NOT_PUBLISHED),
        "inspect_changes": can_inspect and state in (FAILED, NEEDS_REBUILD, UPDATE_QUEUED, QUEUED),
        "rollback": has_predecessor and state not in (UPDATE_QUEUED, QUEUED, BUILDING),
    }


def _decorate_scope_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    scope_ids = [row["scope_id"] for row in rows]
    eligible_scope_ids = scopes_with_eligible_predecessor(scope_ids)
    busy_scopes = set(
        PublicationJob.objects.filter(
            scope_state_id__in=scope_ids, status__in=("PENDING", "RUNNING")
        )
        .exclude(obsolete_personnel_schema_q("build_publication__"))
        .values_list("scope_state_id", flat=True)
    )
    busy_scopes.update(
        DatasetPublication.objects.filter(
            scope_state_id__in=scope_ids, status__in=("STAGED", "BUILDING", "READY_FOR_REVIEW")
        )
        .exclude(obsolete_personnel_schema_q())
        .exclude(
            Q(dataset_type_code__in=FAIL_FORWARD_DATASETS, status="READY_FOR_REVIEW")
            & (
                ~Q(source_fingerprint=F("scope_state__current_source_fingerprint"))
                | Q(source_snapshot__isnull=True)
                | Q(published_at__isnull=False)
                | Q(
                    version_number__lte=F(
                        "scope_state__current_published_publication__version_number"
                    )
                )
            )
        )
        .values_list("scope_state_id", flat=True)
    )
    for row in rows:
        row["is_file_publication"] = row["dataset_type_code"] in {
            "department_files",
            "station_files",
        }
        row["has_eligible_predecessor"] = row["scope_id"] in eligible_scope_ids
        row["actions"] = _row_actions(row)
        row["actions"]["rebuild"] = row["actions"]["rebuild"] and row["scope_id"] not in busy_scopes
        row["rebuild_unavailable_reason"] = (
            "Another publication attempt is queued, building or awaiting review. "
            "Complete or cancel it before rebuilding."
        )
        row["update_publication_id"] = (
            row["active_job_publication_id"] or row["latest_publication_id"]
        )
        row["update_version"] = (
            row["active_job_publication_version"] or row["latest_publication_version"]
        )
        if row["state"] not in (UPDATE_QUEUED, QUEUED, BUILDING, FAILED):
            row["update_publication_id"] = None
            row["update_version"] = None
        row["last_changed"] = row["last_activity"]
    return rows


def _filtered_scope_queryset(
    department: Department,
    selected_filter: str,
    *,
    scope_mode: str = "department",
    station: Station | None = None,
    station_invalid: bool = False,
):
    """Filter scope rows before pagination without materializing every row.

    The normal list path has no publication subqueries at all.  State filters
    need a small number of boolean/latest-status predicates for an accurate
    count, but intentionally never project a publication's heavy payload.
    """
    queryset = publication_scope_queryset(department)
    if scope_mode == "department":
        queryset = queryset.filter(station__isnull=True)
    elif scope_mode == "station":
        if station_invalid:
            return queryset.none()
        queryset = (
            queryset.filter(station=station) if station else queryset.filter(station__isnull=False)
        )
    if not selected_filter:
        return queryset

    active_jobs = PublicationJob.objects.filter(
        scope_state_id=OuterRef("pk"),
        status__in=(PublicationJob.Status.PENDING, PublicationJob.Status.RUNNING),
    )
    active_jobs = active_jobs.exclude(obsolete_personnel_schema_q("build_publication__"))
    running_jobs = active_jobs.filter(status=PublicationJob.Status.RUNNING)
    pending_jobs = active_jobs.filter(status=PublicationJob.Status.PENDING)
    latest = DatasetPublication.objects.filter(scope_state_id=OuterRef("pk")).order_by(
        "-version_number"
    )
    latest = latest.exclude(
        obsolete_personnel_schema_q() & Q(status__in=("STAGED", "BUILDING", "FAILED"))
    )
    queryset = queryset.annotate(
        has_running_job=Exists(running_jobs),
        has_pending_job=Exists(pending_jobs),
        latest_status=Subquery(latest.values("status")[:1]),
    )
    dirty = (
        Q(current_published_publication__isnull=True)
        | obsolete_personnel_schema_q("current_published_publication__")
        | Q(current_source_fingerprint="")
        | Q(current_published_publication__source_fingerprint="")
        | ~Q(current_source_fingerprint=F("current_published_publication__source_fingerprint"))
    )
    no_active_job = Q(has_running_job=False, has_pending_job=False)
    if selected_filter == "building":
        return queryset.filter(
            Q(has_running_job=True) | Q(latest_status=DatasetPublication.Status.BUILDING)
        )
    if selected_filter == "scheduled":
        return queryset.filter(
            Q(has_running_job=False)
            & (Q(has_pending_job=True) | Q(latest_status=DatasetPublication.Status.STAGED))
        )
    if selected_filter == "failed":
        # Failed is current only when the latest failed attempt belongs to the
        # current source. This extra scalar exists only for the explicit
        # Failed filter; normal list rendering remains page-first and batched.
        queryset = queryset.annotate(
            latest_source_fingerprint=Subquery(latest.values("source_fingerprint")[:1])
        )
        return (
            queryset.filter(no_active_job, latest_status=DatasetPublication.Status.FAILED)
            .filter(dirty)
            .filter(
                Q(latest_source_fingerprint="")
                | Q(latest_source_fingerprint=F("current_source_fingerprint"))
            )
        )
    if selected_filter == "current":
        return (
            queryset.filter(
                no_active_job,
                current_published_publication__isnull=False,
                current_source_fingerprint=F("current_published_publication__source_fingerprint"),
            )
            .exclude(
                latest_status__in=(
                    DatasetPublication.Status.STAGED,
                    DatasetPublication.Status.BUILDING,
                )
            )
            .exclude(dirty)
            .exclude(
                Q(latest_built_publication__status=DatasetPublication.Status.READY_FOR_REVIEW)
                & ~obsolete_personnel_schema_q("latest_built_publication__")
            )
        )
    if selected_filter == "not_published":
        return queryset.filter(
            no_active_job,
            current_published_publication__isnull=True,
            latest_status__isnull=True,
        )
    return queryset


def _publication_list_context(request: HttpRequest, department: Department) -> dict[str, Any]:
    selected_filter = request.GET.get("state", "")
    if selected_filter not in SCOPE_FILTERS:
        selected_filter = ""
    scope_mode = request.GET.get("scope", "department")
    if scope_mode not in {"department", "station", "all"}:
        scope_mode = "department"
    station = None
    station_invalid = False
    if scope_mode == "station" and request.GET.get("station_id"):
        try:
            station_id = UUID(request.GET["station_id"])
        except ValueError:
            station_invalid = True
        else:
            station = Station.objects.filter(
                pk=station_id, department=department, active=True
            ).first()
            station_invalid = station is None
    queryset = _filtered_scope_queryset(
        department,
        selected_filter,
        scope_mode=scope_mode,
        station=station,
        station_invalid=station_invalid,
    )
    paginator = Paginator(queryset, SCOPE_PAGE_SIZE)
    page = paginator.get_page(request.GET.get("page"))
    rows = _decorate_scope_rows(scope_operational_states_for_scopes(list(page.object_list)))
    page_query = QueryDict(mutable=True)
    page_query["scope"] = scope_mode
    if station:
        page_query["station_id"] = str(station.id)
    elif station_invalid:
        page_query["station_id"] = request.GET["station_id"][:255]
    if selected_filter:
        page_query["state"] = selected_filter
    clear_query = page_query.copy()
    clear_query.pop("state", None)
    station_query = request.GET.get("station_q", "").strip()[:255]
    station_options = (
        list(_matching_stations(department, station_query)) if scope_mode == "station" else []
    )
    if station and station not in station_options:
        station_options.insert(0, station)
    has_scopes = bool(rows) or (
        bool(selected_filter)
        and _filtered_scope_queryset(
            department, "", scope_mode=scope_mode, station=station, station_invalid=station_invalid
        ).exists()
    )
    scope_queries = {}
    for mode in ("department", "station", "all"):
        query = QueryDict(mutable=True)
        query["scope"] = mode
        if selected_filter:
            query["state"] = selected_filter
        scope_queries[mode] = query.urlencode()
    system_scopes = DatasetScopeState.objects.filter(
        scope_type=DatasetScopeState.ScopeType.SYSTEM,
        current_published_publication__isnull=False,
    )
    # The registry exposure gate is intentionally not evaluated here: this is
    # an administrative read-only view, not a tablet authorization decision.
    system_rows = _decorate_scope_rows(scope_operational_states_for_scopes(list(system_scopes)))
    return {
        "department": department,
        "scope_rows": rows,
        "page": page,
        "total_count": paginator.count,
        "selected_filter": selected_filter,
        "scope_mode": scope_mode,
        "scope_queries": scope_queries,
        "station_value": page_query.get("station_id", ""),
        "selected_station": station,
        "station_invalid": station_invalid,
        "station_query": station_query,
        "station_options": station_options,
        "has_scopes": has_scopes,
        "clear_status_query": clear_query.urlencode(),
        "publications_url": reverse("publications-list", args=(department.id,)),
        "scope_filters": SCOPE_FILTERS,
        "page_query": page_query.urlencode(),
        "system_scope_rows": system_rows,
    }


def _scope_row_context(scope: DatasetScopeState) -> dict[str, Any]:
    rows = _decorate_scope_rows(scope_operational_states_for_scopes([scope]))
    if not rows:
        raise PermissionDenied("Dataset scope is unavailable.")
    context: dict[str, Any] = {
        "row": rows[0],
        "department": scope.department,
        "system_scope": scope.scope_type == DatasetScopeState.ScopeType.SYSTEM,
    }
    if (
        scope.current_published_publication_id
        and get_dataset_definition(scope.dataset_type_code).artifact_format
        == "document-manifest-v2"
    ):
        current = restore_candidates(
            DatasetPublication.objects.filter(pk=scope.current_published_publication_id)
        ).get()
        rows[0]["delivery_blocked_reason"] = publication_restore_blocked_reason(
            current, scope=scope, historical=False
        )

    if rows[0]["is_file_publication"]:
        from apps.file_library.models import Library
        from apps.file_library.publication import publication_state

        library = Library.objects.filter(
            Q(station_id=scope.station_id)
            if scope.station_id
            else Q(department_id=scope.department_id)
        ).first()
        state = publication_state(library) if library else None
        context["file_publication"] = state
        rows[0]["actions"]["build_now"] = bool(
            rows[0]["actions"]["build_now"] and state and state["can_build"]
        )
    if scope.station and not scope.station.active:
        rows[0]["actions"].update(
            rebuild=False, stage_update=False, build_now=False, rollback=False
        )
        rows[0]["rebuild_unavailable_reason"] = "Only active stations can publish operational data."
    return context


def _scope_title(scope: DatasetScopeState) -> str:
    definition = get_dataset_definition(scope.dataset_type_code)
    return (
        f"{definition.display_name} · {scope.station.short_code}"
        if scope.station
        else definition.display_name
    )


def _scope_history_context(
    scope: DatasetScopeState, page_number, *, has_eligible_predecessor=None
) -> dict[str, Any]:
    publications = (
        DatasetPublication.objects.filter(scope_state=scope)
        .annotate(withdrawn_for_station_lifecycle=station_generation_withdrawn_expression())
        .only(*RESTORE_PRESENTATION_FIELDS)
        .order_by("-version_number")
    )
    page = Paginator(publications, HISTORY_PAGE_SIZE).get_page(page_number)
    current_id = scope.current_published_publication_id
    has_live_attempt = (
        DatasetPublication.objects.filter(
            scope_state=scope,
            status__in=(DatasetPublication.Status.STAGED, DatasetPublication.Status.BUILDING),
        )
        .exclude(obsolete_personnel_schema_q())
        .exists()
    )
    if has_eligible_predecessor is None:
        has_eligible_predecessor = scope.id in scopes_with_eligible_predecessor([scope.id])
    document = (
        get_dataset_definition(scope.dataset_type_code).artifact_format == "document-manifest-v2"
    )
    visible = list(page.object_list)
    document_ids = [
        p.id
        for p in visible
        if document
        and p.status not in ("OBSOLETE", "FAILED", "CANCELLED", "REJECTED")
        and not publication_restore_metadata_blocked_reason(p, scope=scope, historical=False)
    ]
    details = (
        {
            p.id: p
            for p in restore_candidates(
                DatasetPublication.objects.filter(
                    pk__in=document_ids,
                    document_generation_manifest__isnull=False,
                    document_generation_key__isnull=False,
                )
            )
        }
        if document_ids
        else {}
    )
    operational = scope.station is None or scope.station.active
    for publication in page.object_list:
        reason = publication_restore_metadata_blocked_reason(
            publication, scope=scope, historical=False, activation=False
        )
        if document and not reason:
            reason = (
                publication_restore_blocked_reason(
                    details[publication.id], scope=scope, historical=False
                )
                if publication.id in details
                else "Incomplete document generation"
            )
        publication.obsolete_personnel_attempt = personnel_schema_is_obsolete(
            publication.dataset_type_code, publication.schema_version
        ) and publication.status in ("STAGED", "BUILDING", "READY_FOR_REVIEW")
        publication.delivery_available = (
            operational
            and not reason
            and publication.status != "OBSOLETE"
            and not publication.obsolete_personnel_attempt
        )
        publication.rollback_blocked_reason = (
            reason or publication_restore_metadata_blocked_reason(publication, scope=scope)
            if publication.status == DatasetPublication.Status.SUPERSEDED
            else ""
        )
        publication.can_rollback = (
            operational
            and publication.status == DatasetPublication.Status.SUPERSEDED
            and not publication.rollback_blocked_reason
            and not has_live_attempt
        )
        publication.can_delete = publication.status == DatasetPublication.Status.SUPERSEDED or (
            operational
            and publication.id == current_id
            and has_eligible_predecessor
            and not has_live_attempt
        )
        publication.can_delete_active = publication.id == current_id and publication.can_delete
        publication.can_delete_historical = (
            publication.status == DatasetPublication.Status.SUPERSEDED
        )
    return {"history_page": page, "has_live_attempt": has_live_attempt}


def _modal_redirect(request: HttpRequest, url: str) -> HttpResponse:
    if request.headers.get("HX-Request") == "true":
        response = HttpResponse(status=204)
        response["HX-Redirect"] = url
        return response
    return redirect(url)


def _matching_stations(department: Department, query: str):
    stations = Station.objects.filter(department=department, active=True)
    if query:
        stations = stations.filter(Q(name__icontains=query) | Q(short_code__icontains=query))
    return stations.order_by("name", "id")[:20]


@login_required
@require_http_methods(["GET"])
def publication_station_search(request: HttpRequest, department_id) -> HttpResponse:
    department = _department_or_403(request, department_id)
    query = request.GET.get("q", "").strip()[:255]
    return render(
        request,
        "file_library/_station_search_results.html",
        {"results": _matching_stations(department, query)},
    )


@login_required
@require_http_methods(["GET"])
def publications(request: HttpRequest, department_id) -> HttpResponse:
    department = _department_or_403(request, department_id)
    context = _publication_list_context(request, department)
    if (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-History-Restore-Request") != "true"
    ):
        return render(request, "publications/_publication_browser.html", context)
    return render(request, "publications/list.html", context)


@login_required
@require_http_methods(["POST"])
def department_files_publish(request: HttpRequest, department_id) -> HttpResponse:
    """Publish Now through the existing file service, without a second workflow."""
    from apps.file_library.publication import publish_now
    from apps.file_library.services import LibraryError, active_temporary_access, get_library

    department = _department_or_403(request, department_id)
    return_url = reverse("publications-list", args=(department.id,))
    require_recent_reauthentication(request, return_url=return_url)
    # Keep legacy grant expiry auditing outside the publication rollback boundary.
    active_temporary_access(request.user)
    try:
        with transaction.atomic():
            library = get_library(request.user, department_id=department.id)
            publish_now(actor=request.user, library_id=library.id)
    except PermissionDenied:
        active_temporary_access(request.user)
        raise
    except LibraryError as error:
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(str(error), status=409)
        messages.warning(request, str(error))
        return redirect(return_url)
    if request.headers.get("HX-Request") == "true":
        response = HttpResponse(status=204)
        response["HX-Redirect"] = return_url
        return response
    return redirect(return_url)


@login_required
@require_http_methods(["GET"])
def system_publications(request: HttpRequest) -> HttpResponse:
    """The system-owned lifecycle surface. It is intentionally empty until a
    registered SYSTEM dataset exists; ownership does not create data."""
    require_system_admin(request.user)
    scopes = DatasetScopeState.objects.filter(scope_type=DatasetScopeState.ScopeType.SYSTEM)
    rows = _decorate_scope_rows(scope_operational_states_for_scopes(list(scopes)))
    return render(request, "publications/system_list.html", {"scope_rows": rows})


@login_required
@require_http_methods(["GET"])
def publication_status(request: HttpRequest, department_id) -> HttpResponse:
    """Compatibility polling endpoint; scope-row polling is preferred in Phase 4B."""
    department = _department_or_403(request, department_id)
    return render(
        request,
        "publications/_publication_browser.html",
        _publication_list_context(request, department),
    )


@login_required
@require_http_methods(["GET"])
def publication_scope_row(request: HttpRequest, scope_id) -> HttpResponse:
    scope = _scope_or_404(request, scope_id)
    return render(request, "publications/_scope_row.html", _scope_row_context(scope))


@login_required
@require_http_methods(["GET"])
def publication_scope_status(request: HttpRequest, scope_id) -> HttpResponse:
    scope = _scope_or_404(request, scope_id)
    return render(
        request,
        "publications/_scope_detail_status.html",
        _scope_row_context(scope) | {"scope": scope},
    )


@login_required
@require_http_methods(["GET"])
def publication_scope_detail(request: HttpRequest, scope_id) -> HttpResponse:
    scope = _scope_or_404(request, scope_id)
    if scope.station and scope.station.retired_at is not None:
        history = scope.publications.only("version_number", "status", "published_at", "created_at")
        history_page = Paginator(history.order_by("-version_number"), HISTORY_PAGE_SIZE).get_page(
            request.GET.get("page")
        )
        return render(
            request,
            "publications/station_history.html",
            {"scope": scope, "scope_title": _scope_title(scope), "history_page": history_page},
        )
    context = _scope_row_context(scope)
    context.update(
        _scope_history_context(
            scope,
            request.GET.get("page"),
            has_eligible_predecessor=context["row"]["has_eligible_predecessor"],
        )
    )
    context.update({"scope": scope, "scope_title": _scope_title(scope)})
    return render(request, "publications/scope_detail.html", context)


@login_required
@require_http_methods(["GET"])
def publication_inspect_changes(request: HttpRequest, scope_id) -> HttpResponse:
    scope = _scope_or_404(request, scope_id)
    row = _scope_row_context(scope)["row"]
    candidate = None
    if row["state"] in (UPDATE_QUEUED, QUEUED):
        candidate = DatasetPublication.objects.filter(pk=row["update_publication_id"]).first()
    current = scope.current_published_publication
    if current is None or current.source_snapshot is None:
        return render(
            request,
            "publications/_inspect_changes_modal.html",
            {"scope": scope, "scope_title": _scope_title(scope), "legacy": True},
        )
    if candidate is not None and candidate.source_snapshot is None:
        return render(
            request,
            "publications/_inspect_changes_modal.html",
            {"scope": scope, "scope_title": _scope_title(scope), "legacy": True},
        )
    if candidate is not None:
        target_snapshot = candidate.source_snapshot
    elif row["is_file_publication"]:
        from apps.file_library.models import Library
        from apps.file_library.publication import snapshot_for_library

        library = Library.objects.filter(
            Q(station_id=scope.station_id)
            if scope.station_id
            else Q(department_id=scope.department_id)
        ).first()
        if library is None:
            return render(
                request,
                "publications/_inspect_changes_modal.html",
                {"scope": scope, "scope_title": _scope_title(scope), "legacy": True},
            )
        target_snapshot = snapshot_for_library(library)
    else:
        target_snapshot = build_source_payload(
            definition=get_dataset_definition(scope.dataset_type_code),
            department=scope.department,
            station=scope.station,
        )
    return render(
        request,
        "publications/_inspect_changes_modal.html",
        {
            "scope": scope,
            "scope_title": _scope_title(scope),
            "candidate": candidate,
            "diff": source_diff(current.source_snapshot, cast(dict[str, Any], target_snapshot)),
        },
    )


@login_required
@require_http_methods(["POST"])
def scope_rebuild(request: HttpRequest, scope_id) -> HttpResponse:
    scope = _scope_or_404(request, scope_id)
    return_url = reverse("publications-scope-detail", args=(scope.id,))
    require_recent_reauthentication(request, return_url=return_url)
    if request.POST.get("confirm_rebuild") != "yes":
        return HttpResponse("Explicit rebuild confirmation is required.", status=400)
    try:
        request_rebuild(
            actor=request.user,
            department=scope.department,
            station=scope.station,
            dataset_type_code=scope.dataset_type_code,
        )
    except PublicationError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Publication rebuild requested.")
    return redirect("publications-scope-detail", scope_id=scope.id)


def _scope_mutation_response(request: HttpRequest, scope: DatasetScopeState) -> HttpResponse:
    if request.headers.get("HX-Request") == "true":
        return render(request, "publications/_scope_row.html", _scope_row_context(scope))
    return redirect("publications-scope-detail", scope_id=scope.id)


@login_required
@require_http_methods(["POST"])
def scope_stage_update(request: HttpRequest, scope_id) -> HttpResponse:
    scope = _scope_or_404(request, scope_id)
    require_recent_reauthentication(
        request, return_url=reverse("publications-scope-detail", args=(scope.id,))
    )
    try:
        stage_publication_update(
            actor=request.user,
            department=scope.department,
            station=scope.station,
            dataset_type_code=scope.dataset_type_code,
        )
    except PublicationError as error:
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(str(error), status=409)
        messages.info(request, str(error))
    return _scope_mutation_response(request, scope)


@login_required
@require_http_methods(["POST"])
def scope_build_now(request: HttpRequest, scope_id) -> HttpResponse:
    scope = _scope_or_404(request, scope_id)
    require_recent_reauthentication(
        request, return_url=reverse("publications-scope-detail", args=(scope.id,))
    )
    try:
        build_staged_publication(actor=request.user, scope=scope)
    except PublicationError as error:
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(str(error), status=409)
        messages.info(request, str(error))
    return _scope_mutation_response(request, scope)


@login_required
@require_http_methods(["POST"])
def bulk_rebuild(request: HttpRequest, department_id) -> HttpResponse:
    department = _department_or_403(request, department_id)
    require_recent_reauthentication(
        request,
        return_url=reverse("publications-list", args=(department.id,)),
    )
    result = bulk_request_rebuilds(actor=request.user, department=department)
    requested = result["requested"]
    already_queued = result["already_queued"]
    already_current = result["already_current"]
    if requested:
        messages.success(
            request,
            f"{requested} dataset rebuild{'s' if requested != 1 else ''} requested. "
            f"{already_queued} were already queued, {already_current} were already current.",
        )
    else:
        messages.info(request, "All publication datasets are current. No rebuilds were requested.")
    return redirect("publications-list", department_id=department.id)


@login_required
@require_http_methods(["GET", "POST"])
def publication_lifecycle_modal(request: HttpRequest, publication_id, action: str) -> HttpResponse:
    action_config: dict[str, dict[str, Any]] = {
        "delete-staged": {
            "title": "Delete staged publication",
            "button": "Delete staged publication",
            "button_class": "btn-danger",
            "description": (
                "This staged publication has not been distributed. Deleting it abandons this "
                "publication attempt. Changes to the underlying canonical data are not undone. "
                "If they still differ from the current publication, this scope remains marked "
                "as Changes not published. Its version remains in publication history and is "
                "not reused."
            ),
            "service": delete_staged_publication,
        },
        "cancel": {
            "title": "Cancel build",
            "button": "Cancel build",
            "button_class": "btn-warning",
            "description": (
                "The build is currently running. If it finishes before cancellation takes effect, "
                "the new version is published normally. Cancelling does not undo underlying "
                "canonical data changes; they remain Changes not published until staged again."
            ),
            "service": cancel_publication_build,
        },
        "rollback": {
            "title": "Roll back publication",
            "button": "Roll back",
            "button_class": "btn-warning",
            "description": (
                "This successful historical version becomes the current distributed publication."
            ),
            "service": rollback_publication,
        },
        "delete": {
            "title": "Delete publication",
            "button": "Delete publication",
            "button_class": "btn-danger",
            "description": (
                "The historical publication record remains, but its artifact becomes unavailable "
                "and "
                "the version can no longer be restored."
            ),
            "service": delete_publication,
        },
    }
    if action not in action_config:
        raise PermissionDenied("Unknown publication lifecycle action.")
    publication = get_object_or_404(
        DatasetPublication.objects.select_related("department", "station", "scope_state"),
        pk=publication_id,
    )
    require_publication_scope(
        request.user,
        department=publication.department,
        station=publication.station,
        dataset_type_code=publication.dataset_type_code,
    )
    config = action_config[action]
    context = {
        "publication": publication,
        "scope_title": _scope_title(publication.scope_state),
        "action": action,
        "modal_title": config["title"],
        "submit_label": config["button"],
        "submit_class": config["button_class"],
        "description": config["description"],
        "modal_container_id": "publication-action-modal-container",
    }
    if request.method == "POST":
        return_url = reverse("publications-scope-detail", args=(publication.scope_state_id,))
        require_recent_reauthentication(request, return_url=return_url)
        try:
            config["service"](actor=request.user, publication=publication)
        except PublicationError as caught_error:
            publication.refresh_from_db(fields=("status",))
            error_message = str(caught_error)
            if action == "cancel" and publication.status == DatasetPublication.Status.PUBLISHED:
                error_message = (
                    f"Publication v{publication.version_number} finished before cancellation could "
                    "take effect and is now current."
                )
            return render(
                request, "publications/_lifecycle_modal.html", context | {"error": error_message}
            )
        return _modal_redirect(request, return_url)
    return render(request, "publications/_lifecycle_modal.html", context)


@login_required
@require_http_methods(["GET", "POST"])
def publication_review(request: HttpRequest, publication_id) -> HttpResponse:
    """Compatibility route for bookmarked version review URLs."""
    publication = get_object_or_404(
        DatasetPublication.objects.select_related("department", "scope_state"),
        pk=publication_id,
    )
    require_publication_scope(
        request.user,
        department=publication.department,
        station=publication.station,
        dataset_type_code=publication.dataset_type_code,
    )
    return redirect("publications-scope-detail", scope_id=publication.scope_state_id)
