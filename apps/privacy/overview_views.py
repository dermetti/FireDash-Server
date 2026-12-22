# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import urlencode
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.postgres.expressions import ArraySubquery
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, OuterRef, Q, QuerySet, When
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST, require_safe
from django.views.decorators.vary import vary_on_headers

from apps.accounts.models import User
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department
from apps.portal.views import _department_or_403
from apps.privacy.access import eligible
from apps.privacy.evidence import (
    applicable_information,
    display_identity,
    evidence_decisions,
    evidence_download,
    verified_evidence,
)
from apps.privacy.identities import reconcile_duplicate_subjects
from apps.privacy.invitation_drafts import locked_draft
from apps.privacy.invitation_planning import (
    candidate,
    selection_rows,
    selection_token,
    subject_token,
)
from apps.privacy.models import (
    DeliveryState,
    EffectiveConsent,
    OperationalCleanup,
    PrivacyDeclaration,
    PrivacySubject,
)
from apps.privacy.overview import (
    METRICS,
    OVERVIEW,
    PAGE_SIZE,
    RowKind,
    home_assignments,
    overview_for_request,
)
from apps.privacy.overview_forms import MatchingFilters, OverviewFilters
from apps.privacy.reconciliation import reconcile_identities
from apps.privacy.retention import expired_closed_roots


def is_fragment(request: HttpRequest) -> bool:
    return request.headers.get("HX-Request") == "true" and (
        request.headers.get("HX-History-Restore-Request") != "true"
    )


@login_required
@never_cache
@vary_on_headers("HX-Request", "HX-History-Restore-Request")
@require_http_methods(["GET", "HEAD", "POST"])
@sensitive_post_parameters()
def overview(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    inventory = overview_for_request(request, department)
    data = request.POST.copy() if request.method == "POST" else request.GET.copy()
    if request.method != "POST":
        data.pop("q", None)
    if "reset" in data:
        data.clear()
    elif (quick := data.get("quick")) in METRICS:
        for key in list(data):
            if key not in ("q", "station"):
                del data[key]
        data["status"] = "" if quick == "all" else quick
    form = OverviewFilters(data, department=department)
    valid = form.is_valid()
    totals = inventory.totals(form.cleaned_data) if valid else {}
    paginator = Paginator(inventory.queryset(form.cleaned_data) if valid else [], PAGE_SIZE)
    # The branch aggregates already counted the filtered records.
    paginator.count = totals.get("hits", 0)
    page = paginator.get_page(data.get("page"))
    rows = [inventory.row(row) for row in page]
    advanced = list(form)[3:]
    context = {
        "department": department,
        "overview_url": reverse(OVERVIEW, args=(department.id,)),
        "page": page,
        "rows": rows,
        "can_select": inventory.policy.portal_enabled and any(row.can_invite for row in rows),
        "metrics": [(key, label, totals.get(key)) for key, label in METRICS.items()],
        "filter_form": form,
        "advanced": advanced,
        "active_filters": [field.label for field in advanced if field.value()],
        "fragment": is_fragment(request),
        "selecting": valid
        and inventory.policy.portal_enabled
        and "select" in request.POST
        and not is_fragment(request),
        "privacy_enabled": inventory.policy.portal_enabled,
    }
    if context["selecting"]:
        from apps.privacy.invitation_drafts import locked_draft

        with locked_draft(request, department) as (draft, _, _):
            context["revision"] = draft["revision"]
    if is_fragment(request):
        return render(request, "privacy/_overview_results.html", context)
    return render(
        request,
        "privacy/overview.html",
        {
            **context,
            "privacy_attention": [
                item
                for item in inventory.attention
                if inventory.policy.portal_enabled
                or item.description in {"Prüffälle", "Bereinigung"}
            ],
            "publication": inventory.publication,
        },
    )


@login_required
@never_cache
@vary_on_headers("HX-Request", "HX-History-Restore-Request")
@require_http_methods(["GET", "HEAD", "POST"])
@sensitive_post_parameters()
def matching(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    inventory = overview_for_request(request, department)
    data = (
        request.POST
        if request.method == "POST"
        else {"status": request.GET.get("attention", "open")}
    )
    form = MatchingFilters(data, department)
    records = inventory.matching(form.cleaned_data) if form.is_valid() else []
    page = Paginator(records, PAGE_SIZE).get_page(request.POST.get("page"))
    for entry in page:
        entry["name"], entry["stations"] = inventory.row_heading(entry)
    return render(
        request,
        "privacy/_matching_results.html" if is_fragment(request) else "privacy/matching.html",
        {
            "department": department,
            "filter_form": form,
            "page": page,
            "rows": [SimpleNamespace(**entry) for entry in page],
            "identity_count": inventory.identity_cases.count(),
            "duplicate_count": inventory.duplicate_reviews.count(),
            "unlinked_count": inventory.matching({"status": "unlinked"}).count(),
        },
    )


@login_required
@never_cache
@require_POST
@transaction.atomic
def reconcile(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    actor = cast(User, request.user)
    cases = reconcile_identities(actor=actor, department=department)
    duplicates = reconcile_duplicate_subjects(actor=actor, department=department)
    messages.success(
        request,
        f"Abgleich abgeschlossen. Offene Zuordnungen: {len(cases)}. "
        f"Offene Dublettenprüfungen: {len(duplicates)}.",
    )
    return redirect("privacy-matching", department_id)


@login_required
@never_cache
@require_safe
def detail(request: HttpRequest, department_id: UUID, kind: str, record_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    inventory = overview_for_request(request, department)
    try:
        row_kind = RowKind(kind)
    except ValueError as error:
        raise Http404 from error
    matching_detail = (
        request.resolver_match is not None
        and request.resolver_match.url_name == "privacy-matching-detail"
    )
    branch = inventory.branch(row_kind)
    homes = ArraySubquery(
        home_assignments(department, inventory.at)
        .filter(person_id=OuterRef("pk"))
        .order_by("station__short_code")
        .values("station__short_code")
        .distinct()
    )
    if not matching_detail:
        statuses = inventory.statuses
        branch = branch.annotate(
            unanswered=Case(When(statuses["open"], then=True), default=False),
            delivery_problem=Case(When(statuses["problem"], then=True), default=False),
        )
        if row_kind == RowKind.PERSON:
            branch = branch.annotate(home_stations=homes)
    data = get_object_or_404(branch.values(), pk=record_id)
    cases = inventory.identity_cases.select_related("subject", "person", "phonebook_entry")
    related: dict[str, QuerySet[Any]] = {}
    pending_scopes: set[str] = set()
    if row_kind == RowKind.SUBJECT:
        subject = get_object_or_404(
            PrivacySubject.objects.select_related("station"),
            department=department,
            pk=record_id,
            merged_into__isnull=True,
            closed_at__isnull=True,
        )
        family = PrivacySubject.objects.filter(department=department).filter(
            Q(pk=record_id) | Q(merged_into_id=record_id)
        )
        cases = cases.filter(
            Q(subject_id=record_id)
            | Q(person__privacy_subject_id=record_id)
            | Q(phonebook_entry__privacy_subject_id=record_id)
        )
        cleanup = OperationalCleanup.objects.filter(subject__in=family)
        if matching_detail:
            related["retired"] = family.exclude(pk=record_id).order_by("email", "pk")
        elif inventory.policy.portal_enabled and (
            not data["in_personnel"] or not data["in_phonebook"]
        ):
            pending_scopes.update(cleanup.values_list("scope", flat=True).distinct())
        related.update(
            cleanup=cleanup.order_by("scope", "pk"),
            people=subject.person_records.filter(department=department).order_by(
                "-active", "display_name", "pk"
            ),
            contacts=subject.phonebook_records.filter(department=department)
            .select_related("station")
            .order_by("last_name", "first_name", "pk"),
            purposes=EffectiveConsent.objects.filter(subject=subject, event__scopes=[])
            .select_related("event__definition_version")
            .defer("event__definition_version__markdown_body")
            .order_by("definition_id", "purpose_revision"),
            history=PrivacyDeclaration.objects.filter(department=department, subject__in=family)
            .only("id", "kind", "recorded_at")
            .order_by("-recorded_at", "id"),
            duplicates=inventory.duplicate_reviews.filter(
                Q(first_id=record_id) | Q(second_id=record_id)
            ).select_related("first", "second"),
        )
    else:
        subject = None
        cases = cases.filter(
            **{"person_id" if row_kind == RowKind.PERSON else "phonebook_entry_id": record_id}
        )
    if subject and not matching_detail:
        related["people"] = related["people"].annotate(homes=homes)
    related["cases"] = cases.order_by("created_at", "pk")
    lists = {
        name: Paginator(records, 20).get_page(
            request.GET.get("page") if request.GET.get("list") == name else None
        )
        for name, records in related.items()
    }
    current = {
        (b["definition_id"], b["purpose_revision"]) for b in inventory.blocks if not b["scopes"]
    }
    purposes = [
        {
            "decision": purpose,
            "currently_displayed": (str(purpose.definition_id), purpose.purpose_revision)
            in current,
        }
        for purpose in lists.get("purposes", ())
    ]

    selection = None
    revision = None
    row = inventory.row(data)
    review = data["has_case"] or data["has_duplicate"]
    offer = not matching_detail and data["unanswered"] and not review
    busy = data["delivery_status"] in (DeliveryState.PENDING, DeliveryState.SENDING)
    reference = ""
    address_blocked = False
    if offer and subject and subject.email and not subject.access_revoked_at and not busy:
        if subject.admitted_at and not eligible(subject, department, inventory.policy):
            address_blocked = True
        else:
            reference = subject_token(request, subject)
    if (matching_detail or offer) and not subject and inventory.policy.portal_enabled:
        source = candidate(
            get_object_or_404(
                selection_rows(department, kind, {}), pk=record_id, privacy_subject=None
            )
        )
        with locked_draft(request, department) as (draft, _, _):
            revision = draft["revision"]
        selection = selection_token(kind, revision, source)
    return render(
        request,
        "privacy/matching_detail.html" if matching_detail else "privacy/detail.html",
        {
            "department": department,
            "row": row,
            "detail_scopes": [status for status in row.scopes if status.relevant],
            "delivery_problem": data.get("delivery_problem"),
            "show_matching": not review
            and (not subject or not (data["in_personnel"] or data["in_phonebook"]) or offer),
            "own_station": data["own_station"],
            "person_name": data["row_name"] if "@" not in (data["row_name"] or "") else "",
            "matching_detail": matching_detail,
            "can_access": matching_detail
            and subject
            and eligible(subject, department, inventory.policy),
            "selection": selection,
            "revision": revision,
            "in_personnel": data["in_personnel"],
            "subject_token": reference,
            "address_blocked": address_blocked,
            "busy": busy and offer,
            "subject": subject,
            "lists": lists,
            "purposes": purposes,
            "privacy_enabled": inventory.policy.portal_enabled,
            "transfer_dispositions": [
                (scope, data.get(f"no_need_{scope.lower()}", False))
                for scope, present in (("PERSONNEL", "in_personnel"), ("PHONEBOOK", "in_phonebook"))
                if scope not in pending_scopes
                and not data[present]
                and data[f"state_{scope}"] == "GRANTED"
            ]
            if subject and inventory.policy.portal_enabled and not matching_detail
            else [],
        },
    )


def _retained_subjects(department: Department) -> QuerySet[PrivacySubject]:
    expired = expired_closed_roots().filter(department=department)
    return PrivacySubject.objects.filter(department=department, merged_into__isnull=True).exclude(
        pk__in=expired.values("pk")
    )


@login_required
@never_cache
@require_safe
def evidence(
    request: HttpRequest, department_id: UUID, subject_id: UUID, declaration_id: UUID
) -> HttpResponse:
    department = _department_or_403(request, department_id)
    with transaction.atomic():
        lock_department_sources(department.id, shared=True)
        subject = get_object_or_404(
            _retained_subjects(department),
            pk=subject_id,
        )
        family_ids = tuple(
            PrivacySubject.objects.filter(department=department)
            .filter(Q(pk=subject.id) | Q(merged_into=subject))
            .values_list("pk", flat=True)
        )
        declaration = get_object_or_404(
            PrivacyDeclaration.objects.select_related("subject", "portal_version", "supplement"),
            department=department,
            subject_id__in=family_ids,
            pk=declaration_id,
        )
    try:
        snapshot = verified_evidence(declaration)
        identity = display_identity(declaration)
        decisions = evidence_decisions(snapshot)
        applicable_information(declaration, snapshot, decisions, family_subject_ids=family_ids)
    except ValidationError:
        return HttpResponse(
            "Der gespeicherte Erklärungsnachweis konnte nicht geprüft werden.", status=409
        )
    context = {
        "department": department,
        "subject": subject,
        "declaration": declaration,
        "snapshot": snapshot,
        "identity": identity,
        "decisions": decisions,
    }
    download = request.GET.get("download")
    if download in ("txt", "json"):
        return evidence_download(
            declaration,
            snapshot,
            decisions,
            download,
            filename=f"privacy-declaration-{declaration.id}",
            identity=identity,
        )

    return render(
        request,
        "privacy/evidence.html",
        {
            **context,
            "download_query": urlencode({"download": "txt"}),
            "json_query": urlencode({"download": "json"}),
        },
    )


@login_required
@never_cache
@require_POST
def operational_need(request: HttpRequest, department_id: UUID, subject_id: UUID) -> HttpResponse:
    from apps.privacy.operational_need import set_no_operational_need
    from apps.privacy.types import DataScope

    department = _department_or_403(request, department_id)
    action = request.POST.get("action")
    if action not in ("dismiss", "restore"):
        raise Http404
    try:
        scope = DataScope(request.POST.get("scope", ""))
    except ValueError as error:
        raise Http404 from error
    try:
        set_no_operational_need(
            actor=request.user,
            department=department,
            subject_id=subject_id,
            scope=scope,
            dismiss=action == "dismiss",
        )
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    return redirect("privacy-detail", department.id, "subject", subject_id)


@login_required
@never_cache
@require_safe
def compliance(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    view = request.GET.get("view", "cleanup")
    subject_id = request.GET.get("subject")
    subject = None
    rows: QuerySet[Any]
    if view == "cleanup":
        rows = (
            OperationalCleanup.objects.filter(subject__department=department)
            .select_related("subject", "subject__merged_into")
            .order_by("subject_id", "scope", "pk")
        )
    elif view == "closed":
        if subject_id:
            try:
                identifier = UUID(subject_id)
            except ValueError as exc:
                raise Http404 from exc
            subject = get_object_or_404(
                _retained_subjects(department),
                pk=identifier,
                closed_at__isnull=False,
            )
            rows = (
                PrivacyDeclaration.objects.filter(department=department)
                .filter(Q(subject=subject) | Q(subject__merged_into=subject))
                .defer("evidence_snapshot")
                .order_by("-recorded_at", "pk")
            )
        else:
            rows = (
                _retained_subjects(department)
                .filter(closed_at__isnull=False)
                .order_by("-closed_at", "pk")
            )
    else:
        raise Http404
    page = Paginator(rows, PAGE_SIZE).get_page(request.GET.get("page"))
    query = request.GET.copy()
    query.pop("page", None)
    if query:
        page_query = query.urlencode() + "&"
    else:
        page_query = ""
    return render(
        request,
        "privacy/compliance.html",
        {
            "department": department,
            "view": view,
            "subject": subject,
            "page": page,
            "page_query": page_query,
        },
    )
