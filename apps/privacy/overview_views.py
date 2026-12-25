# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from typing import Any, cast
from urllib.parse import urlencode
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.postgres.expressions import ArraySubquery
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, Exists, OuterRef, Q, QuerySet, When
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
from apps.privacy.admission import can_readmit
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
from apps.privacy.matching import Comparison, confirm_comparison
from apps.privacy.models import (
    DeliveryState,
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
    advanced = [
        (field, dict(cast(Any, field.field).choices)[field.value()])
        for field in list(form)[4:]
        if form.cleaned_data.get(field.name)
    ]
    context = {
        "department": department,
        "overview_url": reverse(OVERVIEW, args=(department.id,)),
        "page": page,
        "rows": rows,
        "metrics": [(key, label, totals.get(key)) for key, label in METRICS.items()],
        "filter_form": form,
        "advanced": advanced,
        "fragment": is_fragment(request),
        "privacy_enabled": inventory.policy.portal_enabled,
    }
    if is_fragment(request):
        return render(request, "privacy/_overview_results.html", context)
    return render(
        request,
        "privacy/overview.html",
        {
            **context,
            "cleanup_blocked": OperationalCleanup.objects.filter(
                subject__department=department, status__in=("FAILED", "CONFLICT")
            ).exists(),
            "missing_mappings": inventory.missing_mappings,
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
    manual = request.GET.get("manual") == "1"
    if "decision" in request.POST:
        try:
            confirm_comparison(request.user, department, request.POST)
        except ValidationError as error:
            messages.error(request, error.messages[0])
        else:
            messages.success(request, "Zuordnung geprüft.")
        return redirect("privacy-matching", department_id)
    work = inventory.worklist
    selected = request.POST.getlist("selected")
    if not set(selected) <= work.cards.keys():
        raise Http404
    selected = list(dict.fromkeys(work.cards[ref].candidate_ref for ref in selected))
    insufficient = "compare" in request.POST and len(selected) < 2
    if "compare" in request.POST:
        manual = True
    if not insufficient and ("case" in request.GET or "compare" in request.POST):
        refs = selected if "compare" in request.POST else [request.GET["case"]]
        try:
            comparison = Comparison(work, refs)
        except ValidationError as error:
            raise Http404 from error
        if len(comparison.cards) < 2:
            messages.error(request, "Bitte mindestens zwei Datensätze auswählen.")
        else:
            return render(
                request,
                "privacy/comparison.html",
                {
                    "department": department,
                    "comparison": comparison,
                    "review": comparison.token(request.user),
                },
            )
    data = request.POST.copy()
    if "reset" in data:
        data.clear()
        selected = []
    form = MatchingFilters(data, department)
    attention = request.GET.get("attention", "") if request.method == "GET" else ""
    rows = work.filtered(form.cleaned_data, attention, manual) if form.is_valid() else []
    page = Paginator(rows, PAGE_SIZE).get_page(data.get("page"))
    carried = set(selected) - {row.ref for row in page}
    return render(
        request,
        "privacy/_matching_results.html" if is_fragment(request) else "privacy/matching.html",
        {
            "department": department,
            "filter_form": form,
            "page": page,
            "rows": list(page),
            "manual": manual,
            "insufficient": insufficient,
            "selected": selected,
            "carried": sorted(carried),
            "attention": attention,
        },
    )


@login_required
@never_cache
@require_POST
@transaction.atomic
def reconcile(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    actor = cast(User, request.user)
    reconcile_identities(actor=actor, department=department)
    reconcile_duplicate_subjects(actor=actor, department=department)
    messages.success(request, "Abgleich abgeschlossen.")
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
    statuses = inventory.statuses
    branch = branch.alias(**inventory.decision_flags(row_kind)).annotate(
        mixed=Q(positive=True) & (Q(refusal=True) | Q(withdrawal=True)),
        unanswered=Case(When(statuses["open"], then=True), default=False),
        delivery_problem=inventory.delivery_problem(row_kind),
    )
    if row_kind == RowKind.PERSON:
        branch = branch.annotate(home_stations=homes)
    elif row_kind == RowKind.SUBJECT:
        reservations = PrivacySubject.objects.filter(
            department=department,
            merged_into_id=record_id,
            closed_at__isnull=True,
            email__isnull=False,
        ).exclude(email="")
        branch = branch.annotate(has_reservations=Exists(reservations))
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
        if data["has_reservations"]:
            related["retired"] = reservations.order_by("email", "pk")
        related.update(
            cleanup=cleanup.order_by("scope", "pk"),
            people=subject.person_records.filter(department=department)
            .annotate(homes=homes)
            .order_by("-active", "display_name", "pk"),
            contacts=subject.phonebook_records.filter(department=department)
            .select_related("station")
            .order_by("last_name", "first_name", "pk"),
            history=PrivacyDeclaration.objects.filter(department=department, subject__in=family)
            .only("id", "kind", "recorded_at")
            .order_by("-recorded_at", "id"),
        )
        if data["has_duplicate"]:
            related["duplicates"] = inventory.duplicate_reviews.filter(
                Q(first_id=record_id) | Q(second_id=record_id)
            ).select_related("first", "second")
    else:
        subject = None
        cases = cases.filter(
            **{"person_id" if row_kind == RowKind.PERSON else "phonebook_entry_id": record_id}
        )
    if data["has_case"]:
        related["cases"] = cases.order_by("created_at", "pk")
    lists = {
        name: Paginator(records, 20).get_page(
            request.GET.get("page") if request.GET.get("list") == name else None
        )
        for name, records in related.items()
    }
    if (
        subject
        and inventory.policy.portal_enabled
        and lists["cleanup"].paginator.count
        and (not data["in_personnel"] or not data["in_phonebook"])
    ):
        pending_scopes.update(cleanup.values_list("scope", flat=True).distinct())
    already_added = False
    selection = None
    revision = None
    row = inventory.row(data)
    review = data["has_case"] or data["has_duplicate"]
    offer = (
        not review
        and inventory.policy.portal_enabled
        and (data["unanswered"] or (data["has_submission"] and data["mixed"]))
    )
    busy = data["delivery_status"] in (DeliveryState.PENDING, DeliveryState.SENDING)
    reference = ""
    address_blocked = False
    if offer and subject and subject.email and not subject.access_revoked_at and not busy:
        if (subject.admitted_at and not eligible(subject, department, inventory.policy)) or (
            not subject.admitted_at and not inventory.recipients.allows(subject.email)
        ):
            address_blocked = True
        else:
            reference = subject_token(request, subject)
    if offer and not subject:
        source = candidate(
            get_object_or_404(selection_rows(department, kind), pk=record_id, privacy_subject=None)
        )
        with locked_draft(request, department) as (draft, _, _):
            revision = draft["revision"]
            already_added = any(
                e["kind"] == kind and e.get("pk") == str(record_id) for e in draft["items"]
            )
        if not already_added:
            selection = selection_token(kind, revision, source.target.id, source.fingerprint)
    return render(
        request,
        "privacy/detail.html",
        {
            "department": department,
            "row": row,
            "report_issue": next((s.context for s in row.scopes if s.restriction), ""),
            "delivery_problem": data.get("delivery_problem"),
            "repeat": offer and not data["unanswered"],
            "phonebook_function": data.get("function"),
            "own_station": data["own_station"],
            "person_name": data["row_name"] if "@" not in (data["row_name"] or "") else "",
            "matching_detail": matching_detail,
            "manual_entry": request.GET.get("manual") == "1",
            "can_readmit": subject and can_readmit(department, subject),
            "privacy_only": subject
            and not lists["people"].paginator.count
            and not lists["contacts"].paginator.count,
            "already_added": already_added,
            "selection": selection,
            "revision": revision,
            "in_personnel": data["in_personnel"],
            "subject_token": reference,
            "address_blocked": address_blocked,
            "busy": busy and offer,
            "subject": subject,
            "lists": lists,
            "purposes": inventory.individual_rows(subject, data["individual_required"]),
            "privacy_enabled": inventory.policy.portal_enabled,
            "transfer_dispositions": [
                (scope, data.get(f"no_need_{scope.lower()}", False))
                for scope, present in (("PERSONNEL", "in_personnel"), ("PHONEBOOK", "in_phonebook"))
                if scope not in pending_scopes
                and not data[present]
                and data[f"state_{scope}"] == "GRANTED"
            ]
            if subject and inventory.policy.portal_enabled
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
