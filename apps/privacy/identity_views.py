# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from typing import Any, TypedDict, cast
from urllib.parse import urlencode
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.postgres.expressions import ArraySubquery
from django.core.exceptions import ValidationError
from django.core.paginator import Page, Paginator
from django.db.models import OuterRef, QuerySet
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from django.views.decorators.vary import vary_on_headers

from apps.accounts.models import User
from apps.accounts.reauth import require_recent_reauthentication
from apps.organizations.models import Department
from apps.personnel.models import Person
from apps.portal.views import _department_or_403
from apps.privacy.consolidation_review import compare_identities
from apps.privacy.models import IdentityReconciliation, PrivacySubject
from apps.privacy.overview import (
    RowKind,
    home_assignments,
    normalized_search,
    operational_people,
    overview_for_request,
    personal_contacts,
    record_name,
    search_identity,
)
from apps.privacy.overview_forms import (
    IdentityDecisionForm,
    OperationConfirmation,
)
from apps.privacy.overview_views import is_fragment
from apps.privacy.reconciliation import (
    IdentityTarget,
    correct_identity_link,
    get_identity_link_fingerprint,
    get_identity_selection_fingerprint,
    resolve_identity_reconciliation,
    select_identity_record,
)
from apps.privacy.templatetags.privacy_display import privacy_label
from apps.reference_data.models import PhonebookEntry

IDENTITY_ACTION = "privacy-identity-action"


class _Authority(TypedDict):
    actor: User
    department: Department


class _Selection(_Authority):
    subject_id: UUID
    target: IdentityTarget


class _Correction(_Authority):
    target: IdentityTarget
    current_subject_id: UUID
    replacement_subject_id: UUID | None


def _review_errors(error: ValidationError) -> list[str]:
    translations = {
        "This operational record is ineligible for identity linking.": (
            "Dieser Datensatz kann nicht verknüpft werden."
        ),
        "Identity evidence changed. Review the refreshed case.": (
            "Identitätsmerkmale haben sich geändert. Prüfen Sie den aktualisierten Fall."
        ),
        "This identity review has already been resolved.": (
            "Diese Identitätsprüfung ist bereits abgeschlossen."
        ),
        "Identity evidence changed. Review the selected record again.": (
            "Identitätsmerkmale haben sich geändert. Prüfen Sie den ausgewählten Datensatz erneut."
        ),
        "The operational identity link changed. Review it again.": (
            "Die Verknüpfung wurde geändert. Prüfen Sie sie erneut."
        ),
        "Identity evidence changed. Review the current link.": (
            "Identitätsmerkmale haben sich geändert. Prüfen Sie die aktuelle Verknüpfung."
        ),
        "The replacement identity cannot accept this operational link.": (
            "Die gewählte Identität kann mit diesem Datensatz nicht verknüpft werden."
        ),
        "Duplicate identity evidence changed. Review it again.": (
            "Merkmale der Dublette haben sich geändert. Prüfen Sie die Zuordnung erneut."
        ),
        "This duplicate identity review has already been resolved.": (
            "Diese Dublettenprüfung ist bereits abgeschlossen."
        ),
        "Consolidation would link two active Person records.": (
            "Lösen Sie den Konflikt der beiden aktiven Personaldatensätze vor dem Zusammenführen."
        ),
        "Select an available identity action.": ("Wählen Sie eine verfügbare Identitätsaktion."),
    }
    return [
        translations.get(message, "Die Identitätsaktion konnte nicht durchgeführt werden.")
        for message in error.messages
    ]


def _subject_url(department_id: UUID, subject_id: UUID) -> str:
    return reverse("privacy-matching-detail", args=(department_id, RowKind.SUBJECT, subject_id))


def _return(request: HttpRequest, url: str) -> HttpResponse:
    if is_fragment(request):
        return HttpResponse(headers={"HX-Redirect": url})
    return redirect(url)


def _identity_summary(inventory, entity):
    if isinstance(entity, PrivacySubject):
        return {
            "name": f"{entity.first_name} {entity.last_name}".strip() or entity.email,
            "email": entity.email,
            "station": entity.station.short_code if entity.station else "",
            "function": "Datenschutzidentität",
            "identifier": entity.id,
        }
    if isinstance(entity, Person):
        homes = (
            home_assignments(inventory.department, inventory.at)
            .filter(person=entity)
            .order_by("station__short_code")
            .values_list("station__short_code", flat=True)
            .distinct()
        )
        function = "Personal · " + privacy_label(entity.lifecycle_status)
        if entity.incident_commander_eligible:
            function += " · Für Einsatzleitung zugelassen"
        return {
            "name": f"{entity.first_name or ''} {entity.last_name or ''}".strip()
            or entity.display_name,
            "email": entity.email,
            "station": ", ".join(homes),
            "function": function,
            "identifier": entity.id,
        }
    return {
        "name": f"{entity.first_name} {entity.last_name}".strip() or entity.organization_unit,
        "email": entity.personal_email,
        "station": entity.station.short_code if entity.station else "",
        "function": entity.function or "Telefonbuchkontakt",
        "identifier": entity.id,
    }


def _operational_record(department, kind: str, record_id: UUID):
    if kind == RowKind.PERSON:
        return get_object_or_404(Person, department=department, pk=record_id)
    if kind == RowKind.PHONEBOOK:
        return get_object_or_404(
            PhonebookEntry.objects.select_related("station"), department=department, pk=record_id
        )
    raise Http404


def _target(record) -> IdentityTarget:
    return IdentityTarget(record.pk, type(record))


@login_required
@never_cache
@vary_on_headers("HX-Request", "HX-History-Restore-Request")
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
def review_match(request: HttpRequest, department_id: UUID, case_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    inventory = overview_for_request(request, department)
    case = get_object_or_404(
        inventory.identity_cases.select_related(
            "subject__station", "person", "phonebook_entry__station"
        ),
        pk=case_id,
    )
    record = case.person or case.phonebook_entry
    if record is None:
        raise Http404
    eligible_record = (
        (operational_people(department) if case.person_id else personal_contacts(department))
        .filter(pk=record.pk)
        .exists()
    )
    target_url = reverse("privacy-identity-review", args=(department.id, case.id))
    back = _subject_url(department.id, case.subject_id)
    fragment = is_fragment(request)
    form = IdentityDecisionForm(
        request.POST if request.method == "POST" else None,
        initial={
            "expected_fingerprint": case.identity_fingerprint,
            "expected_conflict": case.conflict,
        },
    )
    if request.method == "POST" and form.is_valid():
        try:
            resolved = resolve_identity_reconciliation(
                actor=cast(User, request.user),
                department=department,
                case_id=case.id,
                expected_fingerprint=form.cleaned_data["expected_fingerprint"],
                expected_conflict=form.cleaned_data["expected_conflict"],
                accept=form.cleaned_data["action"] == "confirm",
            )
        except ValidationError as error:
            form.add_error(None, ValidationError(_review_errors(error)))
        else:
            if resolved.status == IdentityReconciliation.Status.CONFLICT:
                form.add_error(
                    None,
                    "Klären Sie die bestehende Zuordnung oder den aktiven "
                    "Personaldatensatz separat.",
                )
            else:
                messages.success(
                    request,
                    "Identitätszuordnung bestätigt."
                    if resolved.status == IdentityReconciliation.Status.CONFIRMED
                    else "Identitätszuordnung abgelehnt.",
                )
                return _return(request, back)
    subject_row = inventory.row(
        get_object_or_404(inventory.branch(RowKind.SUBJECT).values(), pk=case.subject_id)
    )
    return render(
        request,
        "privacy/_match_modal.html" if fragment else "privacy/review_match.html",
        {
            "department": department,
            "back": back,
            "case": case,
            "eligible_record": eligible_record,
            "record": record,
            "record_kind": "person" if case.person_id else "phonebook",
            "form": form,
            "subject_scopes": subject_row.scopes,
            "action_url": target_url,
            "fragment": fragment,
            "summaries": [
                ("Datensatz", _identity_summary(inventory, record)),
                ("Datenschutzidentität", _identity_summary(inventory, case.subject)),
            ],
        },
    )


def _uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError as error:
        raise Http404 from error


def _candidate_page(
    request: HttpRequest, inventory, operation: str, anchor_id: UUID | None, record
):
    department = inventory.department
    query = normalized_search(request.POST.get("q", "")[:255])
    if "\x00" in query:
        raise Http404
    kind = request.POST.get("kind", request.GET.get("kind", RowKind.PERSON))
    records: QuerySet[Any]
    if operation in {"correct", "consolidate", "link"}:
        records = PrivacySubject.objects.filter(
            department=department, merged_into__isnull=True, closed_at__isnull=True
        )
        if anchor_id is not None:
            records = records.exclude(pk=anchor_id)
        kind, email = RowKind.SUBJECT, "email"
    elif kind == RowKind.PERSON:
        records = operational_people(department).filter(privacy_subject=None)
        if operational_people(department).filter(privacy_subject_id=anchor_id).exists():
            records = records.none()
        email = "email"
    elif kind == RowKind.PHONEBOOK:
        records = personal_contacts(department).filter(privacy_subject=None)
        email = "personal_email"
    else:
        raise Http404
    if isinstance(record, Person) and record.active:
        records = records.exclude(
            pk__in=operational_people(department)
            .exclude(privacy_subject=None)
            .values("privacy_subject_id")
        )
    if query:
        records = search_identity(records, query, email)
    fields = ["pk", "candidate_name", email]
    if kind == RowKind.PERSON:
        records = records.annotate(
            homes=ArraySubquery(
                home_assignments(department, inventory.at)
                .filter(person_id=OuterRef("pk"))
                .order_by("station__short_code")
                .values("station__short_code")
                .distinct()
            )
        )
        fields.extend(["homes", "display_name"])
    else:
        fields.append("station__short_code")
        if kind == RowKind.PHONEBOOK:
            fields.append("function")
    page: Page[dict[str, Any]] = Paginator(
        records.annotate(candidate_name=record_name())
        .order_by("candidate_name", "pk")
        .values(*fields)
        if query
        else [],
        20,
    ).get_page(request.POST.get("page"))
    for entry in page:
        entry.update(
            candidate_name=entry["candidate_name"] or entry.get("display_name"),
            station=", ".join(entry["homes"])
            if kind == RowKind.PERSON
            else entry["station__short_code"]
            or ("Abteilungsweit" if kind == RowKind.PHONEBOOK else ""),
            candidate_email=entry[email],
            candidate_query=urlencode(
                {"candidate": entry["pk"], **({"kind": kind} if operation == "select" else {})}
            ),
        )
    return page, query, kind


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@vary_on_headers("HX-Request", "HX-History-Restore-Request")
@sensitive_post_parameters()
def identity_action(
    request: HttpRequest, department_id: UUID, operation: str, kind: str, record_id: UUID
) -> HttpResponse:
    department = _department_or_403(request, department_id)
    actor = cast(User, request.user)
    inventory = overview_for_request(request, department)
    active_subjects = PrivacySubject.objects.filter(
        department=department, merged_into__isnull=True, closed_at__isnull=True
    ).select_related("station")
    review = None
    record = None
    candidate_param = request.GET.get("candidate")
    candidate_id = _uuid(candidate_param) if candidate_param else None
    candidate_kind = request.GET.get("kind", RowKind.PERSON)
    detach = request.GET.get("detach") == "1"
    if operation == "correct":
        record = _operational_record(department, kind, record_id)
        subject = get_object_or_404(active_subjects, pk=record.privacy_subject_id)
    elif operation == "link":
        record = _operational_record(department, kind, record_id)
        if record.privacy_subject_id is not None:
            return redirect(_subject_url(department.id, record.privacy_subject_id))
        get_object_or_404(inventory.branch(RowKind(kind)).values("id"), pk=record_id)
        subject = None
    elif operation == "duplicate" and kind == RowKind.SUBJECT:
        review = get_object_or_404(inventory.duplicate_reviews, pk=record_id)
        subject = get_object_or_404(active_subjects, pk=review.first_id)
        if candidate_id and candidate_id != review.second_id:
            raise Http404
        candidate_id = review.second_id
    elif operation in {"select", "consolidate"} and kind == RowKind.SUBJECT:
        subject = get_object_or_404(active_subjects, pk=record_id)
    else:
        raise Http404
    if detach and (operation != "correct" or candidate_id is not None):
        raise Http404
    back = (
        _subject_url(department.id, subject.id)
        if subject
        else reverse("privacy-matching-detail", args=(department.id, kind, record_id))
    )
    url = reverse(IDENTITY_ACTION, args=(department.id, operation, kind, record_id))
    searching = candidate_id is None and not detach
    summaries = []
    if subject:
        heading = "Aktuelle Datenschutzidentität"
        summary = _identity_summary(inventory, subject)
        if searching:
            heading = "Aktuelle Zuordnung" if record else "Ausgangsperson"
            summary["name"] = f"{subject.first_name} {subject.last_name}".strip()
        summaries.append((heading, summary))
    if record is not None:
        heading = "Datensatz"
        summary = _identity_summary(inventory, record)
        if searching:
            if isinstance(record, Person):
                heading = "Ausgewählter Personaldatensatz"
            else:
                heading = "Ausgewählter Telefonbucheintrag"
                if not record.station_id:
                    summary["station"] = "Abteilungsweit"
        summaries.append((heading, summary))
    if searching:
        titles = {
            "consolidate": "Weitere Datenschutzidentität suchen",
            "link": "Datenschutzidentität zuordnen",
            "correct": "Zuordnung korrigieren",
            "select": "Datensatz zuordnen",
        }
        page, query, search_kind = _candidate_page(
            request, inventory, operation, subject.id if subject else None, record
        )
        return render(
            request,
            "privacy/_candidate_results.html"
            if is_fragment(request)
            else "privacy/identity_search.html",
            {
                "department": department,
                "back": back,
                "action_url": url,
                "operation": operation,
                "summaries": summaries,
                "page": page,
                "q": query,
                "title": titles[operation],
                "kind": search_kind,
            },
        )
    if detach:
        action_url = url + "?detach=1"
    elif review:
        action_url = url
    elif operation != "select":
        action_url = url + "?" + urlencode({"candidate": candidate_id})
    else:
        if candidate_kind not in (RowKind.PERSON, RowKind.PHONEBOOK):
            raise Http404
        action_url = url + "?" + urlencode({"candidate": candidate_id, "kind": candidate_kind})
    common: _Authority = {"actor": actor, "department": department}
    post = request.POST if request.method == "POST" else None
    if operation in {"link", "select"} and candidate_id is not None:
        if operation == "link":
            subject = get_object_or_404(active_subjects, pk=candidate_id)
            summaries.append(
                ("Ausgewählte Datenschutzidentität", _identity_summary(inventory, subject))
            )
        else:
            record = _operational_record(department, candidate_kind, candidate_id)
            summaries.append(("Ausgewählter Datensatz", _identity_summary(inventory, record)))
        if subject is None or record is None or record.privacy_subject_id is not None:
            raise Http404
        if (
            isinstance(record, Person)
            and record.active
            and operational_people(department).filter(privacy_subject=subject).exists()
        ):
            messages.error(request, "Prüfen Sie zuerst die bestehende Personalverknüpfung.")
            return redirect(_subject_url(department.pk, subject.pk))
        selection: _Selection = {**common, "subject_id": subject.id, "target": _target(record)}
        try:
            fingerprint = get_identity_selection_fingerprint(**selection)
        except ValidationError as error:
            messages.error(request, " ".join(_review_errors(error)))
            return redirect(url)
        form = OperationConfirmation(post, initial={"expected_fingerprint": fingerprint})
        if post is not None and form.is_valid():
            try:
                match = select_identity_record(
                    **selection, expected_fingerprint=form.cleaned_data["expected_fingerprint"]
                )
            except ValidationError as error:
                form.add_error(None, ValidationError(_review_errors(error)))
            else:
                if match.status == IdentityReconciliation.Status.CONFLICT:
                    messages.warning(
                        request,
                        "Der Datensatz hat eine widersprüchliche Verknüpfung. "
                        "Prüfen Sie den gespeicherten Fall.",
                    )
                else:
                    messages.success(request, "Datensatz verknüpft.")
                return redirect(_subject_url(department.id, subject.id))
    elif operation == "correct" and record is not None and subject is not None:
        if candidate_id is not None:
            if isinstance(record, Person) and record.active:
                active_subjects = active_subjects.exclude(
                    pk__in=operational_people(department)
                    .exclude(privacy_subject=None)
                    .values("privacy_subject_id")
                )
            candidate = get_object_or_404(active_subjects.exclude(pk=subject.id), pk=candidate_id)
            summaries.append(("Neue Datenschutzidentität", _identity_summary(inventory, candidate)))
        correction: _Correction = {
            **common,
            "target": _target(record),
            "current_subject_id": subject.id,
            "replacement_subject_id": candidate_id,
        }
        try:
            fingerprint = get_identity_link_fingerprint(**correction)
        except ValidationError as error:
            messages.error(request, " ".join(_review_errors(error)))
            return redirect(back)
        form = OperationConfirmation(post, initial={"expected_fingerprint": fingerprint})
        if post is not None and form.is_valid():
            require_recent_reauthentication(request, return_url=action_url)
            try:
                correct_identity_link(
                    **correction,
                    confirm=True,
                    expected_fingerprint=form.cleaned_data["expected_fingerprint"],
                )
            except ValidationError as error:
                form.add_error(None, ValidationError(_review_errors(error)))
            else:
                messages.success(request, "Identitätsverknüpfung korrigiert.")
                return redirect(back)
    elif subject is not None:
        candidate = get_object_or_404(active_subjects.exclude(pk=subject.id), pk=candidate_id)
        return compare_identities(
            request, department, subject.id, candidate.id, review, action_url, back
        )
    else:
        raise Http404
    return render(
        request,
        "privacy/identity_confirm.html",
        {
            "department": department,
            "back": back,
            "form": form,
            "operation": operation,
            "action_url": action_url,
            "summaries": summaries,
            "detach": detach,
        },
    )
