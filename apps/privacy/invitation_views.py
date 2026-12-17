# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Invitation admission, selection and access administration in the overview."""

import time
from typing import Any, cast
from uuid import UUID, uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from apps.accounts.models import User
from apps.organizations.models import Station
from apps.outbound_mail.services import get_department_recipient_policy
from apps.personnel.models import Person
from apps.portal.views import _department_or_403
from apps.privacy.admission import (
    CONFIRM_ADDRESS,
    CSV_MAX_BYTES,
    Admission,
    _admit_locked,
    access_change_fingerprint,
    admit_one,
    candidate_for,
    change_access,
    csv_admission_identity,
    official_email,
    parse_csv,
    resolve_csv_station,
)
from apps.privacy.delivery import MAX_SELECTION, invitation_confirmation, queue_invitations
from apps.privacy.models import PrivacySubject
from apps.privacy.overview import (
    OVERVIEW,
    home_assignments,
    normalized_search,
    operational_people,
    personal_contacts,
    search_identity,
)
from apps.privacy.overview_views import is_fragment
from apps.privacy.reconciliation import IdentityTarget, _lock_inventory_department
from apps.privacy.services import _read_policy
from apps.reference_data.models import PhonebookEntry

CSV_SESSION = "privacy_csv_preview_v2"
CSV_MAX_AGE = 900
CSV_REVIEW_AGAIN = "Erstellen Sie eine neue Vorschau."
REQUIRED = {"required": "Dieses Feld ist erforderlich.", "invalid": "Überprüfen Sie die Eingabe."}


class AdmissionForm(forms.Form):
    email = forms.CharField(
        label="Dienstliche E-Mail-Adresse",
        max_length=254,
        widget=forms.TextInput(attrs={"type": "email", "class": "form-control"}),
        error_messages=REQUIRED,
    )
    first_name = forms.CharField(
        label="Vorname",
        required=False,
        max_length=150,
        widget=forms.TextInput(attrs={"class": "form-control"}),
        error_messages=REQUIRED,
    )
    last_name = forms.CharField(
        label="Nachname",
        required=False,
        max_length=150,
        widget=forms.TextInput(attrs={"class": "form-control"}),
        error_messages=REQUIRED,
    )
    station = forms.ModelChoiceField(
        label="Wache",
        queryset=Station.objects.none(),
        required=False,
        empty_label="Keine Wache",
        widget=forms.Select(attrs={"class": "form-select"}),
        error_messages={**REQUIRED, "invalid_choice": "Wählen Sie eine Wache dieses Departments."},
    )

    def __init__(self, data, department, **kwargs):
        super().__init__(data, **kwargs)
        field = cast("forms.ModelChoiceField[Station]", self.fields["station"])
        field.queryset = department.stations.filter(active=True).order_by("name", "pk")


class SelectionFilters(forms.Form):
    q = forms.CharField(
        label="Name oder E-Mail-Adresse", max_length=255, required=False, error_messages=REQUIRED
    )
    station = forms.ModelChoiceField(
        label="Wache",
        queryset=Station.objects.none(),
        required=False,
        empty_label="Alle Wachen",
        error_messages={**REQUIRED, "invalid_choice": "Wählen Sie eine Wache dieses Departments."},
    )
    missing = forms.BooleanField(label="Auch Personen ohne E-Mail-Adresse anzeigen", required=False)

    def __init__(self, data, department):
        super().__init__(data)
        field = cast("forms.ModelChoiceField[Station]", self.fields["station"])
        field.queryset = department.stations.filter(active=True).order_by("name", "pk")
        for name, filter_field in self.fields.items():
            filter_field.widget.attrs["class"] = {
                "station": "form-select",
                "missing": "form-check-input",
            }.get(name, "form-control")


def _invitation_department(request: HttpRequest, department_id: UUID):
    department = _department_or_403(request, department_id)
    if not _read_policy(department).portal_enabled:
        raise PermissionDenied(
            "Die Einladungsverwaltung ist bei deaktiviertem Portal nicht verfügbar."
        )
    return department


def _message(request, error: ValidationError) -> None:
    for detail in error.messages:
        messages.error(request, detail)


def _identity_confirmation(request: HttpRequest) -> bool:
    return request.POST.get("confirm") == "yes"


def _add_context(department, title, mode, **details):
    return {
        "department": department,
        "title": title,
        "mode": mode,
        "confirm_address": CONFIRM_ADDRESS,
        "overview_url": reverse(OVERVIEW, args=(department.id,)),
        **details,
    }


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
def manual(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _invitation_department(request, department_id)
    initial = {}
    if request.method == "GET" and (subject_id := request.GET.get("subject")):
        try:
            subject = get_object_or_404(
                PrivacySubject,
                department=department,
                pk=UUID(subject_id),
                merged_into__isnull=True,
                closed_at__isnull=True,
            )
        except ValueError as error:
            raise Http404 from error
        initial = {
            "email": subject.email,
            "first_name": subject.first_name,
            "last_name": subject.last_name,
            "station": subject.station_id,
        }
    form = AdmissionForm(
        request.POST if request.method == "POST" else None, department, initial=initial
    )
    if request.method == "POST" and form.is_valid():
        values = form.cleaned_data
        try:
            admit_one(
                actor=cast(User, request.user),
                department=department,
                confirm=_identity_confirmation(request),
                row=Admission(
                    values["email"],
                    values["first_name"],
                    values["last_name"],
                    values["station"].id if values["station"] else None,
                ),
            )
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(
                request, "Die Aufnahme wurde verarbeitet. Es wurde keine Einladung versendet."
            )
            response = redirect(OVERVIEW, department.id)
            if is_fragment(request):
                return HttpResponse(headers={"HX-Redirect": response.url})
            return response
    template = "privacy/_admission_modal.html" if is_fragment(request) else "privacy/admission.html"
    return render(
        request,
        template,
        _add_context(
            department,
            "Person manuell hinzufügen",
            "manual",
            form=form,
        ),
    )


def _csv_preview(department, payload):
    policy = get_department_recipient_policy(department=department)
    rows = []
    seen: set[str] = set()
    for number, address, station in parse_csv(payload):
        row = {
            "number": number,
            "email": address,
            "station": station,
            "station_id": "",
            "fingerprint": "",
            "disposition": "Ungültige Angaben",
            "error": "",
        }
        try:
            email = official_email(address, policy)
            if email in seen:
                raise ValidationError("Die E-Mail-Adresse kommt mehrfach in dieser Datei vor.")
            seen.add(email)
            resolved = resolve_csv_station(department, station)
            disposition, conflict, fingerprint = csv_admission_identity(department, email, resolved)
            row.update(
                email=email,
                station_id=str(resolved or ""),
                fingerprint=fingerprint,
                disposition=disposition,
                error=conflict,
            )
        except ValidationError as error:
            row["error"] = " ".join(error.messages)
        rows.append(row)
    return rows


def _owns_preview(request, department, staged):
    return (
        staged.get("department") == str(department.id)
        and staged.get("actor") == str(request.user.pk)
        and staged.get("nonce") == request.POST.get("preview")
        and time.time() - staged.get("at", 0) <= CSV_MAX_AGE
    )


@transaction.atomic
def _confirm_csv(request, department):
    department = _lock_inventory_department(cast(User, request.user), department)
    session_key = request.session.session_key
    if not Session.objects.select_for_update().filter(session_key=session_key).exists():
        return None
    persisted = SessionStore(session_key=session_key)
    staged = persisted.get(CSV_SESSION, {})
    if not _owns_preview(request, department, staged):
        return None
    succeeded = 0
    excluded = []
    policy = get_department_recipient_policy(department=department)
    for row in staged["rows"]:
        if row["error"]:
            continue
        try:
            email = official_email(row["email"], policy)
            station_id = resolve_csv_station(department, row["station"])
            if str(station_id or "") != row["station_id"]:
                raise ValidationError("Die Wache hat sich geändert.")
            _, conflict, fingerprint = csv_admission_identity(department, email, station_id)
            if conflict:
                raise ValidationError(conflict)
            if fingerprint != row["fingerprint"]:
                raise ValidationError("Die Zuordnung oder der Zugang hat sich geändert.")
            _admit_locked(
                actor=cast(User, request.user),
                department=department,
                policy=policy,
                row=Admission(email, station_id=station_id),
            )
            succeeded += 1
        except ValidationError as error:
            excluded.append({**row, "error": " ".join([*error.messages, CSV_REVIEW_AGAIN])})
    persisted.pop(CSV_SESSION, None)
    persisted.save()
    persisted.modified = False
    request.session = persisted
    return succeeded, excluded


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
def csv_admission(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _invitation_department(request, department_id)
    context = _add_context(department, "CSV-Datei importieren", "csv")
    if request.method == "POST":
        if request.POST.get("action") == "preview":
            upload = request.FILES.get("csv")
            try:
                if upload is None:
                    raise ValidationError("Wählen Sie eine CSV-Datei aus.")
                rows = _csv_preview(department, upload.read(CSV_MAX_BYTES + 1))
            except ValidationError as error:
                _message(request, error)
            else:
                nonce = str(uuid4())
                request.session[CSV_SESSION] = {
                    "department": str(department.id),
                    "actor": str(request.user.pk),
                    "at": int(time.time()),
                    "nonce": nonce,
                    "rows": [row for row in rows if row["fingerprint"]],
                }
                context.update(
                    csv_preview=rows, nonce=nonce if any(not row["error"] for row in rows) else ""
                )
        elif request.POST.get("action") == "confirm":
            staged = request.session.get(CSV_SESSION, {})
            if not _owns_preview(request, department, staged):
                messages.warning(
                    request, "Diese Vorschau wurde bereits verarbeitet oder ist abgelaufen."
                )
            elif not _identity_confirmation(request):
                messages.error(request, CONFIRM_ADDRESS)
                context.update(
                    csv_preview=staged["rows"],
                    nonce=staged["nonce"],
                )
            else:
                result = _confirm_csv(request, department)
                if result is None:
                    messages.warning(
                        request, "Diese Vorschau wurde bereits verarbeitet oder ist abgelaufen."
                    )
                    return redirect(OVERVIEW, department.id)
                count, excluded = result
                messages.success(
                    request, f"{count} Zeile(n) verarbeitet. Es wurden keine Einladungen versendet."
                )
                if not excluded:
                    return redirect(OVERVIEW, department.id)
                context.update(csv_preview=excluded)
        else:
            raise Http404
    return render(request, "privacy/admission.html", context)


def _selection_rows(department, kind, filters):
    station = filters.get("station")
    queryset: QuerySet[Any]
    if kind == "person":
        queryset = operational_people(department)
        if station:
            from django.utils import timezone

            queryset = queryset.filter(
                pk__in=home_assignments(department, timezone.now())
                .filter(station=station)
                .values("person_id")
            )
        email_field = "email"
    else:
        queryset = personal_contacts(department)
        if station:
            queryset = queryset.filter(station=station)
        email_field = "personal_email"
    queryset = queryset.filter(
        Q(privacy_subject__isnull=True)
        | Q(privacy_subject__merged_into__isnull=True, privacy_subject__closed_at__isnull=True)
    )
    if not filters.get("missing"):
        queryset = queryset.filter(
            (~Q(**{email_field: ""}) & Q(**{f"{email_field}__isnull": False}))
            | Q(privacy_subject__email__isnull=False)
        )
    if query := normalized_search(filters.get("q", "")):
        queryset = search_identity(queryset, query, email_field) | queryset.filter(
            privacy_subject__email__icontains=query
        )
    return queryset.order_by("last_name", "first_name", "pk")


def _signed(request, department, fields, salt):
    return signing.dumps([str(request.user.pk), str(department.id), fields], salt=salt)


def _verify(request, department, payload, salt):
    try:
        actor, dept, data = signing.loads(payload, salt=salt, max_age=CSV_MAX_AGE)
        if actor == str(request.user.pk) and dept == str(department.id):
            return data
    except (signing.BadSignature, ValueError):
        pass
    raise ValidationError("Die Auswahl ist ungültig oder abgelaufen. Rufen Sie sie erneut auf.")


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
@transaction.atomic
def select_records(request: HttpRequest, department_id: UUID, kind: str) -> HttpResponse:
    department = _invitation_department(request, department_id)
    if kind not in {"person", "phonebook"}:
        raise Http404
    model = Person if kind == "person" else PhonebookEntry
    title = "Personal auswählen" if kind == "person" else "Telefonbucheinträge auswählen"
    filters = SelectionFilters(request.GET, department)
    if request.method == "POST":
        selected = request.POST.getlist("selection")
        if not 1 <= len(set(selected)) == len(selected) <= 25 or not _identity_confirmation(
            request
        ):
            messages.error(
                request,
                "Wählen Sie Personen aus und bestätigen Sie die Zuordnung der E-Mail-Adressen.",
            )
        else:
            department = _lock_inventory_department(cast(User, request.user), department)
            policy = get_department_recipient_policy(department=department)
            count = 0
            for index, selection in enumerate(selected, 1):
                try:
                    record_kind, record_id, expected = _verify(
                        request, department, selection, "privacy-admission"
                    )
                    if record_kind != kind:
                        raise ValidationError("Der ausgewählte Datensatz ist ungültig.")
                    _admit_locked(
                        actor=cast(User, request.user),
                        department=department,
                        policy=policy,
                        row=Admission(
                            request.POST.get(f"email_{record_id}", "")[:255],
                            target=IdentityTarget(UUID(record_id), model),
                            expected=expected,
                        ),
                    )
                    count += 1
                except ValidationError as error:
                    messages.error(request, f"Auswahl {index} · {' '.join(error.messages)}")
            messages.success(
                request, f"{count} Auswahl(en) verarbeitet. Es wurden keine Einladungen versendet."
            )
            if count == len(selected):
                return redirect(OVERVIEW, department.id)
    data = filters.cleaned_data if filters.is_valid() else None
    page = Paginator(
        _selection_rows(department, kind, data) if data is not None else [], 25
    ).get_page(request.GET.get("page"))
    records = []
    for record in page:
        candidate = candidate_for(department, IdentityTarget(record.pk, model))
        records.append(
            {
                "candidate": candidate,
                "token": _signed(
                    request,
                    department,
                    [kind, str(record.pk), candidate.fingerprint],
                    "privacy-admission",
                ),
            }
        )
    query = request.GET.copy()
    query.pop("page", None)
    return render(
        request,
        "privacy/admission.html",
        _add_context(
            department,
            title,
            "selection",
            filter_form=filters,
            page=page,
            records=records,
            page_query=query.urlencode(),
        ),
    )


ACCESS_ACTIONS = {
    "correct": "Dienstliche E-Mail-Adresse ändern",
    "release": "E-Mail-Adresse freigeben",
    "revoke": "Zugang entziehen",
    "readmit": "Zugang erneut zulassen",
}


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
def access_action(
    request: HttpRequest, department_id: UUID, subject_id: UUID, operation: str
) -> HttpResponse:
    department = _department_or_403(request, department_id)
    if operation not in ACCESS_ACTIONS:
        raise Http404
    identities = PrivacySubject.objects.filter(department=department, closed_at__isnull=True)
    if operation != "release":
        identities = identities.filter(merged_into__isnull=True, closed_at__isnull=True)
    subject = get_object_or_404(identities, pk=subject_id)
    if request.method == "POST":
        try:
            change_access(
                request=request,
                department=department,
                subject_id=subject.id,
                operation=operation,
                email=request.POST.get("email", "")[:255],
                expected=request.POST.get("expected", ""),
                confirm=_identity_confirmation(request),
                return_url=reverse(
                    "privacy-access-action", args=(department.id, subject.id, operation)
                ),
            )
        except ValidationError as error:
            _message(request, error)
        else:
            messages.success(
                request, "Die Zugangsänderung wurde gespeichert. Einwilligungen bleiben erhalten."
            )
            return redirect(OVERVIEW, department.id)
    return render(
        request,
        "privacy/admission.html",
        _add_context(
            department,
            ACCESS_ACTIONS[operation],
            "access",
            subject=subject,
            operation=operation,
            expected=access_change_fingerprint(department, subject),
        ),
    )


@login_required
@never_cache
@require_http_methods(["POST"])
@sensitive_post_parameters()
def send_invitations(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _invitation_department(request, department_id)
    try:
        if payload := request.POST.get("batch"):
            batch, selected = _verify(request, department, payload, "privacy-invitations")
            count = queue_invitations(
                actor=cast(User, request.user),
                department=department,
                subjects=[UUID(pk) for pk, _ in selected],
                expected={UUID(pk): value for pk, value in selected},
                batch_id=UUID(batch),
                confirm=_identity_confirmation(request),
                resend=request.POST.get("resend") == "yes",
            )
            messages.success(request, f"{count} Einladung(en) zum Versand vorgemerkt.")
            return redirect(OVERVIEW, department.id)
        raw = request.POST.getlist("subjects")
        if not 1 <= len(raw) <= MAX_SELECTION:
            raise ValidationError("Wählen Sie höchstens 100 Personen auf der aktuellen Seite aus.")
        selected_ids = {UUID(pk) for pk in raw}
        subjects = list(
            PrivacySubject.objects.filter(
                department=department,
                pk__in=selected_ids,
                merged_into__isnull=True,
                closed_at__isnull=True,
                admitted_at__isnull=False,
                access_revoked_at__isnull=True,
                email__isnull=False,
            ).order_by("last_name", "first_name", "pk")
        )
        if len(subjects) != len(raw):
            raise ValidationError(
                "Die Auswahl enthält eine nicht zugelassene Datenschutzidentität."
            )
    except (ValidationError, ValueError) as error:
        _message(
            request,
            error if isinstance(error, ValidationError) else ValidationError("Ungültige Auswahl."),
        )
        return redirect(OVERVIEW, department.id)
    return render(
        request,
        "privacy/admission.html",
        _add_context(
            department,
            "Einladungen versenden",
            "send",
            subjects=subjects,
            batch=_signed(
                request,
                department,
                [str(uuid4()), [[str(s.pk), invitation_confirmation(s)] for s in subjects]],
                "privacy-invitations",
            ),
        ),
    )
