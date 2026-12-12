# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from typing import Any, cast
from urllib.parse import urlencode
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe
from django.views.decorators.vary import vary_on_headers

from apps.accounts.models import User
from apps.portal.views import _department_or_403
from apps.privacy.identities import reconcile_duplicate_subjects
from apps.privacy.models import EffectiveConsent, PrivacyDeclaration, PrivacySubject
from apps.privacy.overview import OVERVIEW, PAGE_SIZE, RowKind, overview_for_request
from apps.privacy.overview_forms import OverviewFilters
from apps.privacy.portal_versions import _digest, canonical_portal_bytes
from apps.privacy.reconciliation import reconcile_identities
from apps.privacy.templatetags.privacy_display import privacy_label
from apps.privacy.types import ConsentEventKind


def is_fragment(request: HttpRequest) -> bool:
    return request.headers.get("HX-Request") == "true" and (
        request.headers.get("HX-History-Restore-Request") != "true"
    )


@login_required
@never_cache
@vary_on_headers("HX-Request", "HX-History-Restore-Request")
@require_safe
def overview(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    inventory = overview_for_request(request, department)
    url = reverse(OVERVIEW, args=(department.id,))
    form = OverviewFilters(request.GET, department=department, url=url)
    valid = form.is_valid()
    page = Paginator(inventory.queryset(form.cleaned_data) if valid else [], PAGE_SIZE).get_page(
        request.GET.get("page")
    )
    query = request.GET.copy()
    query.pop("page", None)
    context = {
        "department": department,
        "overview_url": url,
        "page": page,
        "rows": [inventory.row(row) for row in page],
        "page_query": query.urlencode(),
        "filter_form": form,
    }
    if is_fragment(request):
        return render(request, "privacy/_overview_results.html", context)
    return render(
        request,
        "privacy/overview.html",
        {
            **context,
            "privacy_attention": inventory.attention,
            "publication": inventory.publication,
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
        f"Abgleich abgeschlossen. Offene operative Zuordnungen: {len(cases)}. "
        f"Offene Dublettenprüfungen: {len(duplicates)}.",
    )
    return redirect(OVERVIEW, department_id)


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
    data = get_object_or_404(inventory.branch(row_kind).values(), pk=record_id)
    cases = inventory.identity_cases.select_related("subject", "person", "phonebook_entry")
    related: dict[str, QuerySet[Any]] = {}
    if row_kind == RowKind.SUBJECT:
        subject = get_object_or_404(
            PrivacySubject.objects.select_related("station"),
            department=department,
            pk=record_id,
            merged_into__isnull=True,
        )
        family = PrivacySubject.objects.filter(department=department).filter(
            Q(pk=record_id) | Q(merged_into_id=record_id)
        )
        cases = cases.filter(
            Q(subject_id=record_id)
            | Q(person__privacy_subject_id=record_id)
            | Q(phonebook_entry__privacy_subject_id=record_id)
        )
        related.update(
            people=subject.person_records.filter(department=department).order_by(
                "-active", "display_name", "pk"
            ),
            contacts=subject.phonebook_records.filter(department=department)
            .select_related("station")
            .order_by("last_name", "first_name", "pk"),
            retired=family.exclude(pk=record_id).order_by("email", "pk"),
            purposes=EffectiveConsent.objects.filter(subject=subject, event__scopes=[])
            .select_related("event__definition_version")
            .defer("event__definition_version__markdown_body")
            .order_by("definition_id", "purpose_revision"),
            history=PrivacyDeclaration.objects.filter(department=department, subject__in=family)
            .defer("evidence_snapshot")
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

    return render(
        request,
        "privacy/detail.html",
        {
            "department": department,
            "row": inventory.row(data),
            "subject": subject,
            "lists": lists,
            "purposes": purposes,
        },
    )


@login_required
@never_cache
@require_safe
def evidence(
    request: HttpRequest, department_id: UUID, subject_id: UUID, declaration_id: UUID
) -> HttpResponse:
    department = _department_or_403(request, department_id)
    subject = get_object_or_404(
        PrivacySubject, pk=subject_id, department=department, merged_into__isnull=True
    )
    declaration = get_object_or_404(
        PrivacyDeclaration.objects.filter(department=department).filter(
            Q(subject_id=subject.id) | Q(subject__merged_into_id=subject.id)
        ),
        pk=declaration_id,
    )
    snapshot = declaration.evidence_snapshot
    if _digest(snapshot) != declaration.evidence_digest:
        return HttpResponse(
            "Der gespeicherte Erklärungsnachweis konnte nicht geprüft werden.", status=409
        )
    decisions = [
        {
            **decision,
            "answer": (
                decision["block"]["accept_label"]
                if decision["event_kind"] == ConsentEventKind.CONSENT_GRANTED
                else decision["block"]["decline_label"]
                if decision["event_kind"] == ConsentEventKind.CONSENT_DECLINED
                else "Einwilligung widerrufen"
            ),
            "label": privacy_label(ConsentEventKind(decision["event_kind"])),
        }
        for decision in snapshot["decisions"]
    ]
    context = {
        "department": department,
        "subject": subject,
        "declaration": declaration,
        "snapshot": snapshot,
        "decisions": decisions,
    }
    download = request.GET.get("download")
    if download in ("txt", "json"):
        response = (
            HttpResponse(
                _evidence_text(snapshot, declaration.evidence_digest, decisions),
                content_type="text/plain; charset=utf-8",
            )
            if download == "txt"
            else HttpResponse(canonical_portal_bytes(snapshot), content_type="application/json")
        )
        response["Content-Disposition"] = (
            f'attachment; filename="privacy-declaration-{declaration.id}.{download}"'
        )
        response["X-Content-Type-Options"] = "nosniff"
        return response

    return render(
        request,
        "privacy/evidence.html",
        {
            **context,
            "download_query": urlencode({"download": "txt"}),
            "json_query": urlencode({"download": "json"}),
        },
    )


def _evidence_text(snapshot: dict[str, Any], digest: str, decisions: list[dict[str, Any]]) -> str:
    identity = snapshot["identity"]
    parts = [
        f"Datenschutzerklärung {snapshot['id']}",
        f"SHA-256 des Nachweises {digest}",
        f"Department {snapshot['department_id']}",
        f"Aufgezeichnet am {snapshot['recorded_at']} · {snapshot['kind']}",
        f"Ursprüngliche Identität {identity['first_name']} {identity['last_name']} · "
        f"{identity['email']}",
        f"ID der ursprünglichen Identität {snapshot['subject_id']}",
        f"Authentifizierung {snapshot['authentication']}",
    ]
    if station := snapshot["station"]:
        parts.append(f"Ursprüngliche Wache {station['name']} · {station['short_code']}")
    if previous := snapshot["previous_id"]:
        parts.append(f"Vorherige Erklärung {previous}")
    if portal := snapshot["portal"]:
        form = portal["snapshot"]
        parts.extend(
            (
                f"Ursprüngliche Formularversion {form['version_number']} · {form['id']}",
                f"SHA-256 des Formulars {portal['digest']}",
            )
        )
        content = form["content"]
        for key, label in (
            ("title", "Formulartitel"),
            ("preamble", "Einleitung"),
            ("controller", "Verantwortliche Stelle"),
            ("privacy_contact", "Datenschutzkontakt"),
            ("privacy_information_version", "Version der Datenschutzinformationen"),
            ("privacy_information_content", "Datenschutzinformationen"),
            ("confirmation", "Bestätigung"),
            ("withdrawal", "Widerruf"),
        ):
            parts.extend(("", label, content[key]))
    for decision in decisions:
        block = decision["block"]
        parts.extend(
            (
                "",
                block["title"],
                block["markdown_body"],
                f"Textversion {block['version_number']} · "
                f"Zweckrevision {block['purpose_revision']}",
                f"SHA-256 der Einwilligungsdefinition {block['fingerprint']}",
                "Technische Datenbereiche "
                + (", ".join(block["scopes"]) or "Kein technischer Datenbereich"),
                f"Antwort für Zustimmung {block['accept_label']}",
                f"Antwort für Ablehnung {block['decline_label']}",
                f"Erfasste Antwort {decision['answer']} · {decision['event_kind']}",
            )
        )
        if grant := decision.get("original_grant"):
            parts.extend(
                (
                    f"Ursprüngliche Einwilligung declaration {grant['declaration_id']}",
                    f"Original form {grant['portal_version_id']} · "
                    f"SHA-256 {grant['portal_digest']}",
                    "Ursprüngliche Hinweise zum Widerruf",
                    grant["withdrawal_text"],
                )
            )
    return "\n".join(parts) + "\n"
