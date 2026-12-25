# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Department invitation planning, final review and protected access actions."""

import time
from typing import Any, cast
from uuid import UUID, uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Subquery
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.response import TemplateResponse
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from django.views.decorators.vary import vary_on_headers

from apps.organizations.models import Station
from apps.outbound_mail.services import get_department_recipient_policy
from apps.portal.views import _department_or_403
from apps.privacy.admission import (
    ACCESS_SALT,
    CONFIRM_ADDRESS,
    CSV_MAX_BYTES,
    AddressConflict,
    access_change_fingerprint,
    access_review,
    can_readmit,
    change_access,
    csv_stations,
    official_email,
    parse_csv,
    resolve_csv_station,
    validate_address_change,
)
from apps.privacy.delivery import MAX_SELECTION
from apps.privacy.invitation_confirmation import confirm, preview
from apps.privacy.invitation_drafts import STALE, advance, check_download, locked_draft
from apps.privacy.invitation_planning import (
    LIMIT,
    MISSING,
    Plan,
    add,
    candidate,
    capacity,
    identity_stamp,
    item,
    operational_origin,
    reference,
    selection_rows,
    selection_token,
    subject_salt,
    subject_token,
    submitted,
)
from apps.privacy.models import PrivacySubject
from apps.privacy.overview import (
    RowKind,
    normalized_search,
    operational_people,
    overview_for_request,
    personal_contacts,
    station_codes,
)
from apps.privacy.overview_forms import InventoryStationFilter
from apps.privacy.overview_views import is_fragment
from apps.privacy.services import _read_policy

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
    station = InventoryStationFilter(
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
        field.queryset = department.stations.filter(active=True).order_by("short_code", "pk")


class SelectionFilters(forms.Form):
    q = forms.CharField(
        label="Name oder E-Mail-Adresse", max_length=255, required=False, error_messages=REQUIRED
    )
    station = InventoryStationFilter(
        label="Wache",
        queryset=Station.objects.none(),
        required=False,
        empty_label="Alle Wachen",
        error_messages={**REQUIRED, "invalid_choice": "Wählen Sie eine Wache dieses Departments."},
    )
    origin = forms.ChoiceField(
        label="Herkunft",
        required=False,
        choices=[
            ("", "Alle"),
            ("person", "Personal"),
            ("phonebook", "Telefonbuch"),
            ("subject", "Weitere Personen"),
        ],
    )
    answers = forms.ChoiceField(
        label="Entscheidungen",
        required=False,
        choices=[("", "Antwort offen"), ("all", "Alle, auch vollständig beantwortet")],
    )

    declared = forms.ChoiceField(
        label="Erklärung",
        required=False,
        choices=[("", "Alle"), ("yes", "Vorhanden"), ("no", "Nicht vorhanden")],
    )
    address = forms.ChoiceField(
        label="E-Mail",
        required=False,
        choices=[("", "Alle"), ("yes", "Vorhanden"), ("no", "Fehlt")],
    )

    def __init__(self, data, department):
        super().__init__(data)
        field = cast("forms.ModelChoiceField[Station]", self.fields["station"])
        field.queryset = department.stations.filter(active=True).order_by("short_code", "pk")
        for name, filter_field in self.fields.items():
            filter_field.widget.attrs["class"] = "form-control" if name == "q" else "form-select"
            filter_field.error_messages["invalid_choice"] = "Bitte wählen Sie eine gültige Option."


def _draft_keys(department, items):
    keys: dict[RowKind, set[str]] = {kind: set() for kind in RowKind}
    for entry in items:
        if entry.get("pk"):
            keys[entry["kind"]].add(entry["pk"])
        elif owner := entry.get("confirmed_owner"):
            keys[RowKind.SUBJECT].add(owner)
    # Operational references can predate a confirmed link or admission.
    for kind, records in (
        (RowKind.PERSON, operational_people(department)),
        (RowKind.PHONEBOOK, personal_contacts(department)),
    ):
        if keys[kind]:
            keys[RowKind.SUBJECT].update(
                str(pk)
                for pk in records.filter(
                    pk__in=keys[kind], privacy_subject__isnull=False
                ).values_list("privacy_subject_id", flat=True)
            )
    return keys


def _picker_rows(inventory, filters, added, *, available=False, selected=None):
    branches = []
    for kind in RowKind:
        rows = inventory.invitation_branch(kind, filters)
        if available:
            rows = rows.exclude(pk__in=added[kind])
        if selected is not None:
            rows = rows.filter(pk__in=[pk for branch, pk in selected if branch == kind])
        branches.append(
            rows.order_by().values("id", "row_kind", "sort_name", "in_personnel", "in_phonebook")
        )
    return branches[0].union(*branches[1:], all=True).order_by("sort_name", "row_kind", "id")


def _resolve_page(inventory, rows):
    """Hydrate a page or bounded mutation in batches. Origin never chooses the target."""
    department = inventory.department
    ids = {kind: [r["id"] for r in rows if r["row_kind"] == kind] for kind in RowKind}
    people, contacts = inventory.invitation_sources()
    subjects: dict[UUID, Any] = (
        PrivacySubject.objects.filter(
            department=department, pk__in=ids[RowKind.SUBJECT], merged_into=None, closed_at=None
        )
        .annotate(
            **inventory.subject_stations(),
            declared=submitted(department, "pk"),
            personnel_id=Subquery(people.values("pk")[:1]),
            contact_id=Subquery(contacts.values("pk")[:1]),
        )
        .in_bulk()
    )
    # Load at most one representative per origin. Prefer the personnel target
    # for admission and use the other confirmed record for a missing display name.
    targets = {}
    for subject in subjects.values():
        links = [
            (kind, pk)
            for kind, pk in (
                (RowKind.PERSON, subject.personnel_id),
                (RowKind.PHONEBOOK, subject.contact_id),
            )
            if pk
        ]
        if links:
            targets[subject.pk] = links
            for kind, pk in links:
                ids[kind].append(pk)
    sources = {
        (kind, record.pk): candidate(record)
        for kind in (RowKind.PERSON, RowKind.PHONEBOOK)
        for record in selection_rows(department, kind).filter(pk__in=ids[kind])
    }
    station_ids = {
        pk
        for record_source in sources.values()
        if not record_source.subject_id
        for pk in record_source.station_ids
    }
    stations = dict(department.stations.filter(pk__in=station_ids).values_list("pk", "short_code"))
    source: Any
    for row in rows:
        kind, pk = row["row_kind"], row["id"]
        subject = subjects.get(pk) if kind == "subject" else None
        if kind == "subject" and not subject:
            raise ValidationError(STALE)
        names = [subject] if subject else []
        if subject and pk not in targets:
            if not subject.admitted_at or row["in_personnel"] or row["in_phonebook"]:
                raise ValidationError(STALE)
            source = subject
            stamp = identity_stamp(subject)
            entry = item("subject", pk=str(pk))
        else:
            links = targets[pk] if subject else [(kind, pk)]
            for link in links:
                linked = sources.get(link)
                if not linked or linked.subject_id != (subject.pk if subject else None):
                    raise ValidationError(STALE)
                names.append(linked)
            target = links[0]
            source = sources[target]
            stamp = source.fingerprint + identity_stamp(subject)
            entry = item(**reference(target[0], source))
        labels = (
            list(station_codes(subject.own_station, subject.home_stations, subject.phone_stations))
            if subject
            else sorted({stations[k] for k in source.station_ids if k in stations})
        )
        yield (
            (kind, str(pk)),
            stamp,
            entry,
            dict(
                candidate=subject or source,
                name=next(
                    (
                        f"{r.first_name or ''} {r.last_name or ''}".strip()
                        for r in names
                        if r.first_name or r.last_name
                    ),
                    "Ohne Namen",
                ),
                email=source.email,
                declared=bool(subject and subject.declared),
                stations=labels,
                origin=operational_origin(row["in_personnel"], row["in_phonebook"]),
            ),
        )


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


ACCESS_ACTIONS = {
    "correct": "Dienstliche E-Mail-Adresse ändern",
    "release": "E-Mail-Adresse freigeben",
    "revoke": "Zugang entziehen",
    "readmit": "Portalzugang wieder zulassen",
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
    if operation == "readmit" and not can_readmit(department, subject):
        raise Http404
    if operation == "release" and not subject.email:
        raise Http404
    destination = reverse(
        "privacy-matching-detail",
        args=(department.id, "subject", subject.merged_into_id or subject.pk),
    )
    proposal = ""
    conflict = None
    review = None
    if request.method == "POST":
        try:
            if operation == "correct" and request.POST.get("action") == "review":
                review = access_review(department, subject)
                try:
                    proposal = (
                        validate_address_change(
                            department, subject, review, request.POST.get("email", "")
                        )
                        or ""
                    )
                except AddressConflict as error:
                    conflict = error
            else:
                change_access(
                    request=request,
                    department=department,
                    subject_id=subject.id,
                    operation=operation,
                    email=request.POST.get("email", "") if operation == "correct" else "",
                    expected=request.POST.get("expected", ""),
                    confirm=request.POST.get("confirm") == "yes",
                    return_url=request.path,
                )
                messages.success(
                    request, "Die Änderung wurde gespeichert. Einwilligungen bleiben erhalten."
                )
                return redirect(destination)
        except ValidationError as error:
            _message(request, error)
            return redirect(request.path)
    expected = ""
    if operation != "correct" or proposal:
        review = review or access_review(department, subject)
        expected = signing.dumps(
            access_change_fingerprint(request, review, operation, proposal), salt=ACCESS_SALT
        )
    return render(
        request,
        "privacy/admission.html",
        {
            "department": department,
            "subject": subject,
            "title": ACCESS_ACTIONS[operation],
            "operation": operation,
            "expected": expected,
            "proposal": proposal,
            "conflict": conflict,
            "reserved_by": conflict.holder if conflict else None,
            "confirm_address": CONFIRM_ADDRESS,
            "destination": destination,
            "people": [(person, review.homes.get(person.pk, [])) for person in review.people]
            if review
            else [],
            "contacts": review.contacts if review else [],
        },
    )


HOME = "privacy-invitations"


def _home(request, department):
    response = redirect(HOME, department.pk)
    if is_fragment(request):
        return HttpResponse(headers={"HX-Redirect": response.url})
    return response


def _error(request, department, error):
    _message(request, error)
    return _home(request, department)


def _screen(request, department, template, draft, **context):
    return TemplateResponse(
        request,
        "privacy/" + template + ".html",
        {
            "department": department,
            "revision": draft["revision"],
            "privacy_enabled": True,
            **context,
        },
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
@vary_on_headers("HX-Request", "HX-History-Restore-Request")
def manual(request, department_id):
    department = _invitation_department(request, department_id)
    form = AdmissionForm(request.POST if request.method == "POST" else None, department)
    try:
        with locked_draft(request, department, mutate=request.method == "POST") as (
            draft,
            department,
            policy,
        ):
            if form.is_valid():
                data = form.cleaned_data
                try:
                    address = official_email(
                        data["email"], get_department_recipient_policy(department=department)
                    )
                except ValidationError as error:
                    form.add_error("email", error)
                else:
                    add(
                        draft,
                        department,
                        policy,
                        [
                            item(
                                "manual",
                                email=address,
                                first=data["first_name"],
                                last=data["last_name"],
                                station=str(data["station"].pk if data["station"] else ""),
                            )
                        ],
                    )
                    advance(draft)
                    return _home(request, department)
    except ValidationError as error:
        return _error(request, department, error)
    template = "invitation_form"
    if is_fragment(request):
        template = "_manual_fields" if form.is_bound else "_manual_modal"
    return _screen(request, department, template, draft, form=form)


@login_required
@never_cache
@require_http_methods(["GET", "HEAD"])
def csv_template(request, department_id):
    department = _invitation_department(request, department_id)
    check_download(request, department)
    return HttpResponse(
        "email;station\r\nalex@example.org;\r\n".encode("utf-8-sig"),
        content_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="einladungen.csv"'},
    )


def _csv_rows(department, policy, parsed):
    recipients = get_department_recipient_policy(department=department)
    rows = []
    valid = []
    seen = set()
    stations = csv_stations(department, {station for _, _, station in parsed})
    for number, address, station in parsed:
        row = dict(
            number=number, email=address, station=station, error="", disposition="Ungültige Angaben"
        )
        rows.append(row)
        try:
            email = official_email(address, recipients)
            station_id = str(resolve_csv_station(stations, station) or "")
            if (email, station_id) in seen:
                raise ValidationError("Doppelte Zeile.")
            seen.add((email, station_id))
            entry = item("csv", email=email, station=station_id)
            valid.append((row, entry))
        except ValidationError as error:
            row["error"] = " ".join(error.messages)
    plan = Plan(department, policy, [e for _, e in valid], collisions_enabled=False)
    staged = []
    for (row, entry), recipient in zip(valid, plan.rows, strict=True):
        subject = recipient.subject
        row["disposition"] = (
            "Neue Person"
            if not subject
            else "Bereits aufgenommen"
            if subject.admitted_at
            else "Vorhandene Person"
        )
        if recipient.intent:
            row["disposition"] += " · Erneute Einladung prüfen"
        if recipient.reason and not recipient.intent:
            row["error"] = recipient.reason
        else:
            staged.append([entry, row["station"], recipient.stamp])
        if recipient.station:
            row["station"] = recipient.station
    return rows, staged


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
def csv_admission(request, department_id):
    department = _invitation_department(request, department_id)
    try:
        with locked_draft(request, department, mutate=request.method == "POST") as (
            draft,
            department,
            policy,
        ):
            if request.method == "GET":
                return _screen(request, department, "invitation_form", draft, csv=True)
            if request.POST.get("action") == "preview":
                upload = request.FILES.get("csv")
                if not upload:
                    raise ValidationError("Wählen Sie eine CSV-Datei.")
                parsed = parse_csv(upload.read(CSV_MAX_BYTES + 1))
                rows, valid = _csv_rows(department, policy, parsed)
                advance(draft)
                draft["csv"] = {
                    "id": uuid4().hex,
                    "expires": time.time() + CSV_MAX_AGE,
                    "valid": valid,
                    "total": len(rows),
                }
                return _screen(
                    request,
                    department,
                    "invitation_form",
                    draft,
                    csv=True,
                    rows=rows,
                    nonce=draft["csv"]["id"],
                    accepted=len(valid),
                    skipped=len(rows) - len(valid),
                )
            staged = draft.get("csv")
            if (
                request.POST.get("action") != "import"
                or not staged
                or staged["id"] != request.POST.get("preview")
                or staged["expires"] <= time.time()
            ):
                raise ValidationError(CSV_REVIEW_AGAIN)
            plan = Plan(
                department, policy, [e for e, _, _ in staged["valid"]], collisions_enabled=False
            )
            stations = csv_stations(department, {station for _, station, _ in staged["valid"]})
            accepted = []
            for row, (entry, station, stamp) in zip(plan.rows, staged["valid"], strict=True):
                try:
                    current = str(resolve_csv_station(stations, station) or "")
                except ValidationError:
                    continue
                if stamp == row.stamp and current == entry["station"]:
                    accepted.append(entry)
            add(draft, department, policy, accepted)
            advance(draft)
            skipped = staged["total"] - len(accepted)
            count = len(accepted)
            result = f"{count} {'Zeile' if count == 1 else 'Zeilen'} verarbeitet."
            if skipped:
                result += f" {skipped} {'Zeile' if skipped == 1 else 'Zeilen'} ausgelassen."
                result += " " + CSV_REVIEW_AGAIN
            messages.info(request, result)
    except ValidationError as error:
        return _error(request, department, error)
    return _home(request, department)


def _selected(request, salt, kind, department):
    selected = {}
    legacy = {}
    tokens = request.POST.getlist("selection")
    if request.POST.get("action") == "page":
        tokens.extend(request.POST.getlist("visible"))
    for value in tokens:
        try:
            key, expected = signing.loads(value, salt=salt, max_age=7200)
        except signing.BadSignature:
            raise ValidationError(STALE) from None
        # Detail forms and pre-unification pages signed a bare UUID in a source-specific salt.
        if ":" in key:
            branch, pk = key.split(":", 1)
            selected[branch, pk] = (expected, value)
        else:
            legacy[key] = (expected, value)
    if legacy:
        records = (
            PrivacySubject.objects.filter(department=department)
            if kind == "subject"
            else selection_rows(department, kind)
        )
        for record in records.filter(pk__in=legacy):
            expected, value = legacy.pop(str(record.pk))
            stamp = identity_stamp(record) if kind == "subject" else candidate(record).fingerprint
            if stamp != expected:
                raise ValidationError(STALE)
            owner = record.pk if isinstance(record, PrivacySubject) else record.privacy_subject_id
            key = ("subject", str(owner)) if owner else (kind, str(record.pk))
            # The original signed stamp was checked above, including the link.
            # Hidden selections carry that same token until displayed again.
            selected.setdefault(key, (None, value))
        if legacy:
            raise ValidationError(STALE)
    return selected


@login_required
@never_cache
@vary_on_headers("HX-Request", "HX-History-Restore-Request")
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
def select_records(request, department_id, kind):
    department = _invitation_department(request, department_id)
    if kind not in ("people", "person", "phonebook", "subject"):
        raise Http404
    action = request.POST.get("action")
    # Keep signed choices and revision on the original request, even on reset.
    filters = {} if action == "reset" else request.POST
    if kind != "people" and "origin" not in filters and action != "reset":
        filters = filters.copy()
        filters["origin"] = kind
    form = SelectionFilters(filters, department)
    try:
        with locked_draft(request, department, mutate=action in ("all", "add")) as (
            draft,
            department,
            policy,
        ):
            if request.method == "POST" and request.POST.get("revision") != draft["revision"]:
                raise ValidationError(STALE)
            salt = "privacy.selection." + kind + draft["revision"]
            selected = {} if action == "clear" else _selected(request, salt, kind, department)
            if not form.is_valid():
                raise ValidationError(
                    "Bitte prüfen Sie die Filter und laden Sie die Auswahl erneut."
                )
            criteria = {"answers": "all"} if action == "add" else form.cleaned_data
            inventory = overview_for_request(request, department)
            added = _draft_keys(department, draft["items"])
            selected = {
                key: value for key, value in selected.items() if key[1] not in added[key[0]]
            }
            if action in ("all", "add"):
                selection = selected if action == "add" else None
                rows = list(
                    _picker_rows(inventory, criteria, added, available=True, selected=selection)[
                        : LIMIT + 1
                    ]
                )
                if len(rows) > LIMIT:
                    raise capacity(len(draft["items"]))
                if not rows or (selection is not None and len(rows) != len(selection)):
                    raise ValidationError("Wählen Sie verfügbare Personen aus.")
                entries = []
                for key, stamp, entry, _ in _resolve_page(inventory, rows):
                    if selection is not None and selection[key][0] not in (None, stamp):
                        raise ValidationError(STALE)
                    entries.append(entry)
                add(draft, department, policy, entries)
                advance(draft)
                return _home(request, department)
            number = filters.get("current_page" if action in ("page", "clear") else "page")
            records = _picker_rows(inventory, criteria, added)
            page = Paginator(records, 100).get_page(number)
            available = (
                _picker_rows(inventory, criteria, added, available=True).count()
                if any(added.values())
                else page.paginator.count
            )
            visible = []
            for key, stamp, _, row in _resolve_page(inventory, list(page)):
                previous = selected.pop(key, None)
                if previous and previous[0] not in (None, stamp):
                    raise ValidationError(STALE)
                present = key[1] in added[key[0]]
                token = (
                    ""
                    if present
                    else selection_token(kind, draft["revision"], ":".join(key), stamp)
                )
                visible.append(
                    dict(**row, added=present, token=token, checked=bool(previous and not present))
                )
            return _screen(
                request,
                department,
                "_invitation_selection" if is_fragment(request) else "invitation_selection",
                draft,
                kind=kind,
                filter_form=form,
                records=visible,
                available=available,
                page_available=sum(not row["added"] for row in visible),
                page=page,
                carried=[token for _, token in selected.values()],
            )
    except ValidationError as error:
        return _error(request, department, error)


def _detail_subject(request, department, revision):
    try:
        pk, stamp = signing.loads(
            request.POST.get("reference", ""),
            salt=subject_salt(request, department.pk, revision),
            max_age=7200,
        )
    except signing.BadSignature:
        raise ValidationError(STALE) from None
    subject = PrivacySubject.objects.filter(
        pk=pk, department=department, closed_at=None, merged_into=None, access_revoked_at=None
    ).first()
    if not subject or not subject.email or identity_stamp(subject) != stamp:
        raise ValidationError(
            "Die Person oder ihr Zugang hat sich geändert. Bitte laden Sie die Detailseite neu."
        )
    return subject


def _other_entry(department, draft, subject):
    """Only subject entries support the verified in-place detail refresh."""
    return (
        str(subject.pk)
        in _draft_keys(department, [e for e in draft["items"] if e["kind"] != "subject"])[
            RowKind.SUBJECT
        ]
    )


def _edit(request, draft, department, policy, action):
    if action == "clear":
        if request.POST.get("clear") != "yes":
            raise ValidationError("Bitte bestätigen Sie das Leeren der Liste.")
        draft["items"] = []
    elif action == "add_subject":
        subject = _detail_subject(request, department, draft["revision"])
        if _other_entry(department, draft, subject):
            raise ValidationError("Bereits hinzugefügt")
        add(
            draft,
            department,
            policy,
            [item("subject", pk=str(subject.pk), identity=identity_stamp(subject))],
        )
    elif action == "subjects":
        try:
            ids = {UUID(pk) for pk in request.POST.getlist("subjects")}
        except ValueError:
            raise ValidationError(STALE) from None
        if not 1 <= len(ids) <= MAX_SELECTION or PrivacySubject.objects.filter(
            department=department,
            pk__in=ids,
            closed_at=None,
            merged_into=None,
            admitted_at__isnull=False,
        ).count() != len(ids):
            raise ValidationError("Bitte wählen Sie verfügbare Personen aus.")
        add(draft, department, policy, [item("subject", pk=str(pk)) for pk in sorted(ids)])
    else:
        entry = next((e for e in draft["items"] if e["id"] == request.POST.get("entry")), None)
        if not entry:
            raise ValidationError(STALE)
        if action == "remove":
            draft["items"].remove(entry)
        else:
            plan = Plan(department, policy, draft["items"])
            row = next(row for row in plan.rows if row.entry == entry)
            if action == "complete" and row.reason == MISSING:
                entry["email"] = official_email(request.POST.get("email", ""), plan.recipients)
                entry["owner"] = str(
                    PrivacySubject.objects.filter(department=department, email=entry["email"])
                    .values_list("pk", flat=True)
                    .first()
                    or ""
                )
            elif action == "resend" and row.intent and row.intent == request.POST.get("intent"):
                entry["resend"] = row.intent
            else:
                raise ValidationError(STALE)
    advance(draft)


@login_required
@never_cache
@vary_on_headers("HX-Request", "HX-History-Restore-Request")
@require_http_methods(["GET", "HEAD", "POST"])
@sensitive_post_parameters()
def invitations(request, department_id):
    department = _department_or_403(request, department_id)
    if request.method != "POST" and not _read_policy(department).portal_enabled:
        return render(
            request,
            "privacy/invitations.html",
            {"department": department, "privacy_enabled": False},
        )
    action = request.POST.get("action")
    try:
        if action == "prepare_subject":
            subject = _detail_subject(request, department, "")
            with locked_draft(request, department) as (draft, department, policy):
                return _screen(
                    request,
                    department,
                    "invitation_form",
                    draft,
                    subject=subject,
                    already_added=any(
                        e["kind"] == "subject" and e["pk"] == str(subject.pk)
                        for e in draft["items"]
                    ),
                    blocked=_other_entry(department, draft, subject),
                    subject_token=subject_token(request, subject, draft["revision"]),
                )
        with locked_draft(request, department, mutate=bool(action)) as (draft, department, policy):
            if action == "preview":
                details = preview(department, policy, draft)
                return _screen(
                    request,
                    department,
                    "invitation_preview",
                    draft,
                    **details,
                    nonce=draft["preview"]["id"],
                )
            if action:
                _edit(request, draft, department, policy, action)
                return _home(request, department)
            plan = Plan(department, policy, draft["items"])
            query = normalized_search(request.POST.get("q", "")[:255]).casefold()
            status = request.POST.get("status", "")
            counts = {"ready": 0, "missing": 0, "check": 0}
            results = []
            for row in plan.rows:
                key = "ready" if row.ready else "missing" if row.reason == MISSING else "check"
                counts[key] += 1
                if (not status or key == status) and query in normalized_search(
                    row.name + " " + row.admission.email
                ).casefold():
                    results.append(row)
            page = Paginator(results, 100).get_page(request.POST.get("page"))
            return _screen(
                request,
                department,
                "_invitation_list" if is_fragment(request) else "invitations",
                draft,
                page=page,
                q=request.POST.get("q", "")[:255],
                status=status,
                counts=counts,
                total=len(plan.rows),
                batch_size=min(counts["ready"], MAX_SELECTION),
            )
    except ValidationError as error:
        return _error(request, department, error)


@login_required
@never_cache
@require_http_methods(["POST"])
@sensitive_post_parameters()
def send_invitations(request, department_id):
    department = _invitation_department(request, department_id)
    try:
        count = confirm(request, department)
    except ValidationError as error:
        return _error(request, department, error)
    messages.success(
        request, f"{count} {'Einladung' if count == 1 else 'Einladungen'} zum Versand vorgemerkt."
    )
    return _home(request, department)
