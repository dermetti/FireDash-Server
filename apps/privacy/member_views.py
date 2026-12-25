# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from collections.abc import Callable
from functools import wraps
from typing import Any
from uuid import UUID, uuid4

from django import forms
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.http import HttpRequest, HttpResponse, QueryDict
from django.template.response import TemplateResponse
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods, require_safe

from apps.accounts.views import published_impressum_url
from apps.organizations.models import Station
from apps.privacy.access import COOKIE, authenticated_member
from apps.privacy.decisions import (
    ConsentConflict,
    ConsentPurpose,
    _applicable_purpose_decisions,
    _historical_grant_block,
    _latest_declaration,
    _purpose_decisions,
    _report_reauthorization_required,
    _submit_consent,
    _withdraw_consent,
    current_scope_block,
    validate_report_answers,
)
from apps.privacy.delivery import queue_confirmation
from apps.privacy.evidence import (
    applicable_information,
    attachment,
    display_identity,
    evidence_decisions,
    evidence_download,
    family_declarations,
    verified_evidence,
)
from apps.privacy.models import (
    ConsentEvent,
    EffectiveConsent,
    EffectiveScopeConsent,
    PrivacyDeclaration,
    PrivacyPortalSession,
    PrivacyPortalVersion,
    PrivacySubject,
)
from apps.privacy.portal_versions import (
    PortalBlock,
    _digest,
    _latest_portal_versions,
    _verified_blocks,
    verified_portal_snapshot,
)
from apps.privacy.public_views import page
from apps.privacy.types import (
    ConsentAuthenticationMethod,
    ConsentEventKind,
    ConsentState,
    DataScope,
)
from apps.privacy.validators import normalize_identity_name
from apps.report_transfer.security import MEMBER_SCRIPT

SALT = "firedash.privacy.member-presentation.v1"
STALE = (
    "Das Formular, Ihre Entscheidungen oder die Wachauswahl haben sich geändert. "
    "Öffnen Sie die Seite erneut und bestätigen Sie Ihre Auswahl neu."
)
INVALID_DOCUMENT = "Das gespeicherte Dokument konnte nicht geprüft werden."
REQUIRED = "Füllen Sie dieses Feld aus."
BAD_SELECTION = "Wählen Sie eine der angezeigten Möglichkeiten."
HISTORY_LIMIT = 25
KIND_LABELS = {
    ConsentEventKind.CONSENT_GRANTED: "Eingewilligt",
    ConsentEventKind.CONSENT_DECLINED: "Abgelehnt",
    ConsentEventKind.CONSENT_WITHDRAWN: "Widerrufen",
}


class _DeclarationResponse(TemplateResponse):
    member_declaration_form = True


def _member_page(
    request: HttpRequest, subject: PrivacySubject, screen: str, *, status: int = 200, **values: Any
) -> HttpResponse:
    route = request.resolver_match.url_name if request.resolver_match else None
    response_type = _DeclarationResponse if screen == "declaration" else TemplateResponse
    return response_type(
        request,
        "privacy/member.html",
        {
            "department_id": subject.department_id,
            "subject": subject,
            "impressum_url": published_impressum_url(),
            "screen": screen,
            "member_script": MEMBER_SCRIPT if screen == "declaration" else None,
            "section": (
                "history"
                if screen in ("history", "evidence")
                or route in ("privacy-member-evidence", "privacy-member-historical-information")
                else "information"
                if screen == "information" or route == "privacy-member-information"
                else "decisions"
            ),
            **values,
        },
        status=status,
    ).render()


def _member_endpoint(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    @wraps(view)
    @sensitive_variables()
    def dispatch(request: HttpRequest, department_id: UUID, **kwargs: Any) -> HttpResponse:
        binding = authenticated_member(request, department_id)
        if binding is None:
            response = page(request, "session", department_id)
            response.delete_cookie(COOKIE, path="/privacy/", samesite="Lax")
            return response
        return view(request, *binding, **kwargs)

    @wraps(view)
    def authorized(request: HttpRequest, department_id: UUID, **kwargs: Any) -> HttpResponse:
        if request.method == "POST":
            with transaction.atomic():
                return dispatch(request, department_id, **kwargs)
        return dispatch(request, department_id, **kwargs)

    return authorized


def _current_portal(subject: PrivacySubject) -> PrivacyPortalVersion | None:
    return _latest_portal_versions(subject.department_id).first()


def _portal_content(portal: PrivacyPortalVersion) -> dict[str, Any]:
    content = verified_portal_snapshot(portal).get("content")
    if not isinstance(content, dict) or any(
        not isinstance(content.get(key), str) or not content[key].strip()
        for key in (
            "title",
            "privacy_information_version",
            "privacy_information_content",
            "confirmation",
            "withdrawal",
        )
    ):
        raise ValidationError(INVALID_DOCUMENT)
    return content


def _purpose_target(definition_id: UUID | None, revision: int | None) -> ConsentPurpose | None:
    return (
        ConsentPurpose(definition_id, revision) if definition_id and revision is not None else None
    )


def _grant_rows(
    purposes: dict[ConsentPurpose, ConsentEvent], purpose: ConsentPurpose | None = None
) -> list[ConsentEvent]:
    return [
        event
        for key, event in sorted(
            purposes.items(),
            key=lambda row: (row[0].definition_id, row[0].revision),
        )
        if event.kind == ConsentEventKind.CONSENT_GRANTED and (purpose is None or purpose == key)
    ]


def _grant_details(grants: list[ConsentEvent]) -> list[dict[str, Any]]:
    forms: dict[UUID, dict[int, PortalBlock]] = {}
    return [
        {
            "event": event,
            "block": _historical_grant_block(event, forms),
            "declaration": event.declaration,
            "content": verified_evidence(event.declaration)["portal"]["snapshot"]["content"],
        }
        for event in grants
    ]


def _current_rows(
    subject: PrivacySubject, blocks: list[PortalBlock], purposes: dict[ConsentPurpose, ConsentEvent]
) -> list[dict[str, Any]]:
    applicable = _applicable_purpose_decisions(subject, blocks, purposes=purposes)
    refused = set(
        EffectiveScopeConsent.objects.filter(subject=subject)
        .exclude(event__kind=ConsentEventKind.CONSENT_GRANTED)
        .values_list("scope", flat=True)
    )
    has_prior_decisions = bool(purposes) or _latest_declaration(subject) is not None
    personnel = current_scope_block(DataScope.PERSONNEL, blocks)
    personnel_event = applicable.get(personnel["definition_id"]) if personnel else None
    report_blocked = (
        (
            personnel is not None
            and (not personnel_event or personnel_event.state != ConsentState.GRANTED)
        )
        or DataScope.PERSONNEL in refused
        or bool(_report_reauthorization_required(subject.department_id, blocks, subject.id))
    )
    rows = []
    for block in blocks:
        definition_id = block["definition_id"]
        purpose = ConsentPurpose(UUID(definition_id), block["purpose_revision"])
        event = applicable.get(definition_id)
        related = purposes.get(purpose)
        dependent = DataScope.REPORT_RECIPIENT in block["scopes"]
        if dependent and report_blocked and event and event.state == ConsentState.GRANTED:
            event = None
        historical_withdrawal = (
            event is None
            and related is not None
            and related.kind == ConsentEventKind.CONSENT_WITHDRAWN
        )
        rows.append(
            {
                "block": block,
                "dependent_report": dependent,
                "event": event,
                "grant": related
                if related and related.kind == ConsentEventKind.CONSENT_GRANTED
                else None,
                "previous_refusal": event is None and bool(refused.intersection(block["scopes"])),
                "label": (
                    KIND_LABELS[ConsentEventKind(event.kind)]
                    if event
                    else "Widerrufen · Erneute Entscheidung erforderlich"
                    if historical_withdrawal
                    else "Erneute Entscheidung erforderlich"
                    if has_prior_decisions
                    else "Entscheidung erforderlich"
                ),
            }
        )
    return rows


@require_safe
@_member_endpoint
def overview(
    request: HttpRequest, subject: PrivacySubject, session: PrivacyPortalSession
) -> HttpResponse:
    portal = _current_portal(subject)
    content = None
    current = []
    purposes = _purpose_decisions(subject)
    if portal:
        try:
            current = _current_rows(subject, _verified_blocks(portal), purposes)
            content = _portal_content(portal)
        except ValidationError:
            current = []
    try:
        current_grants = {row["event"].id for row in current if row["event"] is not None}
        grants = _grant_rows(purposes)
        historical = _grant_details([grant for grant in grants if grant.id not in current_grants])
    except ValidationError:
        return _member_page(request, subject, "unpublished", status=409)
    return _member_page(
        request,
        subject,
        "overview",
        content=content,
        current=current,
        missing=sum(row["event"] is None for row in current),
        historical=historical,
        has_grants=bool(grants),
        has_history=family_declarations(subject).exists(),
    )


def _stations(subject: PrivacySubject) -> list[Station]:
    return list(
        Station.objects.filter(department_id=subject.department_id, active=True)
        .order_by("name", "short_code", "id")
        .only("name", "short_code", "updated_at")
    )


def _presentation_state(
    subject: PrivacySubject,
    session: PrivacyPortalSession,
    portal: PrivacyPortalVersion | None,
    *,
    operation: str,
    purpose: ConsentPurpose | None = None,
    stations: list[Station] | None = None,
) -> dict[str, Any]:
    latest = _latest_declaration(subject)
    return {
        "department": str(subject.department_id),
        "subject": str(subject.id),
        "session": session.pk,
        "epoch": subject.access_changed_at.isoformat() if subject.access_changed_at else None,
        "portal": str(portal.id) if portal else None,
        "portal_digest": portal.content_digest if portal else None,
        "latest": str(latest.id) if latest else None,
        "decisions": _digest(
            {
                "purpose": sorted(
                    EffectiveConsent.objects.filter(subject=subject).values_list(
                        "event_id", flat=True
                    )
                ),
                "scope": sorted(
                    EffectiveScopeConsent.objects.filter(subject=subject).values_list(
                        "scope", "event_id"
                    )
                ),
            }
        ),
        "stations": _digest(
            [
                (str(station.id), station.name, station.short_code, station.updated_at.isoformat())
                for station in stations
            ]
        )
        if stations is not None
        else None,
        "selected_station": str(subject.station_id)
        if stations is not None and subject.station_id
        else None,
        "operation": operation,
        "purpose": f"{purpose.definition_id}:{purpose.revision}" if purpose else None,
    }


def _issue(state: dict[str, Any]) -> str:
    return signing.dumps({**state, "key": str(uuid4())}, salt=SALT)


def _read_presentation(
    request: HttpRequest,
    subject: PrivacySubject,
    session: PrivacyPortalSession,
    operation: str,
    purpose: ConsentPurpose | None = None,
) -> dict[str, Any]:
    try:
        (token,) = request.POST.getlist("presentation")
        data = signing.loads(token, salt=SALT, max_age=30 * 60)
    except (signing.BadSignature, ValueError):
        raise ConsentConflict(STALE) from None
    required = {
        "department": str(subject.department_id),
        "subject": str(subject.id),
        "session": session.pk,
        "epoch": subject.access_changed_at.isoformat() if subject.access_changed_at else None,
        "operation": operation,
        "purpose": f"{purpose.definition_id}:{purpose.revision}" if purpose else None,
    }
    if not isinstance(data, dict) or any(data.get(key) != value for key, value in required.items()):
        raise ConsentConflict(STALE)
    return data


def _check_presentation(presented: dict[str, Any], current: dict[str, Any]) -> None:
    if any(presented.get(key) != value for key, value in current.items()):
        raise ConsentConflict(STALE)


def _member_names(subject: PrivacySubject) -> dict[str, str]:
    return {"first_name": subject.first_name.strip(), "last_name": subject.last_name.strip()}


class DeclarationForm(forms.Form):
    first_name = forms.CharField(label="Vorname", max_length=150)
    last_name = forms.CharField(label="Nachname", max_length=150)
    station = forms.ChoiceField(label="Wache")
    confirm = forms.BooleanField(
        label="Ich bestätige meine Angaben und alle Entscheidungen in dieser Erklärung."
    )

    def __init__(
        self,
        *,
        rows: list[dict[str, Any]],
        stations: list[Station],
        subject: PrivacySubject,
        data: QueryDict | None = None,
        editing: bool = False,
    ) -> None:
        super().__init__(data)
        names = _member_names(subject)
        self.can_correct = not editing and any(names.values())
        self.name_changed = data is not None and any(
            old
            and data.get(name, "").strip()
            and normalize_identity_name(old) != normalize_identity_name(data.get(name))
            for name, old in names.items()
        )
        for name, value in names.items():
            field = self.fields[name]
            field.initial = value
            if value and not editing:
                field.widget.attrs["readonly"] = True
            field.widget.attrs.update(
                {
                    "class": "form-control-plaintext" if value and not editing else "form-control",
                    "x-init": f"{name} = $el.value.trim().length > 0 && $el.value.length <= 150",
                    "x-on:input": f"{name} = $el.value.trim().length > 0 && $el.validity.valid",
                    "autocomplete": "given-name" if name == "first_name" else "family-name",
                }
            )
            field.error_messages.update(
                required=REQUIRED,
                max_length="Geben Sie höchstens 150 Zeichen ein.",
                null_characters_not_allowed="Der Name enthält ein ungültiges Zeichen.",
            )
        field = self.fields["station"]
        available = {
            str(station.id): f"{station.name} ({station.short_code})" for station in stations
        }
        selected = str(subject.station_id) if subject.station_id else ""
        inactive = bool(selected and selected not in available)
        retired = False
        if isinstance(field, forms.ChoiceField):
            field.choices = [
                *(([("", "Bitte wählen")]) if inactive else []),
                ("none", "Keine Wachzuordnung"),
                *available.items(),
            ]
            if data is not None:
                # A retired station can only pass on an exact replay. New
                # requests revalidate the station set in the write primitive.
                station_value = data.get("station", "")
                try:
                    UUID(station_value)
                except ValueError:
                    pass
                else:
                    if station_value not in available:
                        field.choices = [*field.choices, (station_value, "Bisherige Auswahl")]
                        retired = True
            field.initial = "" if inactive else selected or "none"
            field.widget.attrs.update(
                {
                    "class": "form-select",
                    "x-init": "station = false" if retired else "station = $el.value != ''",
                    "x-on:change": (
                        "station = $el.value != '' && $el.selectedIndex != $el.length - 1"
                    )
                    if retired
                    else "station = $el.value != ''",
                }
            )
            field.error_messages.update(required=BAD_SELECTION, invalid_choice=BAD_SELECTION)
        self.fields["confirm"].widget.attrs.update(
            {"class": "form-check-input", "x-model": "confirmed"}
        )
        self.fields["confirm"].error_messages["required"] = "Bestätigen Sie Ihre Erklärung."
        self.blocks = [row["block"] for row in rows]
        self.personnel_refused = bool(
            current_scope_block(DataScope.PERSONNEL, self.blocks) is None
            and current_scope_block(DataScope.REPORT_RECIPIENT, self.blocks) is not None
            and EffectiveScopeConsent.objects.filter(subject=subject, scope=DataScope.PERSONNEL)
            .exclude(event__kind=ConsentEventKind.CONSENT_GRANTED)
            .exists()
        )
        for row in rows:
            block = row["block"]
            event = row["event"]
            key = "answer-" + block["definition_id"]
            self.fields[key] = forms.ChoiceField(
                label=block["title"],
                choices=[
                    (ConsentState.GRANTED, block["accept_label"]),
                    (ConsentState.DECLINED, block["decline_label"]),
                ],
                initial=event.state if event else None,
                widget=forms.RadioSelect(attrs={"class": "form-check-input"}),
                error_messages={"required": BAD_SELECTION, "invalid_choice": BAD_SELECTION},
            )
            row["answer_field"] = self[key]

    def error_summary(self) -> list[tuple[str, str, str]]:
        """Follow display order and target the manually rendered purpose fieldsets."""
        errors = [("", "", message) for message in dict.fromkeys(map(str, self.non_field_errors()))]
        targets = [
            (self[name], self[name].id_for_label, str(self[name].label))
            for name in ("first_name", "last_name", "station")
        ]
        for position, block in enumerate(self.blocks, 1):
            field = self["answer-" + block["definition_id"]]
            targets.append((field, f"purpose-{position}", f"{position}. {field.label}"))
        targets.append((self["confirm"], self["confirm"].id_for_label, "Erklärung bestätigen"))
        for field, target, label in targets:
            for message in dict.fromkeys(map(str, field.errors)):
                errors.append((target, label, message))
        return errors

    def clean(self) -> dict[str, Any] | None:
        cleaned = super().clean()
        if isinstance(self.data, QueryDict):
            for key in self.fields:
                if len(self.data.getlist(key)) > 1:
                    self.add_error(
                        key, "Übermitteln Sie jede Angabe und jede Antwort genau einmal."
                    )
        if set(self.data) - {"csrfmiddlewaretoken", "presentation", *self.fields}:
            self.add_error(None, "Die Erklärung enthält unerwartete Angaben oder Antworten.")
        if self.data.get("confirm") != "on":
            self.add_error("confirm", "Bestätigen Sie Ihre Erklärung.")
        if cleaned is not None:
            try:
                validate_report_answers(
                    self.blocks,
                    {
                        block["definition_id"]: ConsentState(cleaned[key])
                        for block in self.blocks
                        if (key := "answer-" + block["definition_id"]) in cleaned
                    },
                    personnel_refused=self.personnel_refused,
                )
            except ValidationError as error:
                report = current_scope_block(DataScope.REPORT_RECIPIENT, self.blocks)
                self.add_error("answer-" + report["definition_id"] if report else None, error)
        return cleaned


def _saved(
    request: HttpRequest,
    subject: PrivacySubject,
    session: PrivacyPortalSession,
    declaration: PrivacyDeclaration,
    template: PrivacyPortalVersion | None,
    *,
    replay: bool,
    name_changed: bool = False,
) -> HttpResponse:
    mail = (
        None
        if replay
        else queue_confirmation(
            declaration=declaration, subject=subject, session=session, template=template
        )
    )
    return _member_page(
        request, subject, "saved", declaration=declaration, mail=mail, name_changed=name_changed
    )


@require_http_methods(["GET", "HEAD", "POST"])
@csrf_protect
@sensitive_post_parameters()
@_member_endpoint
@sensitive_variables()
def declaration(
    request: HttpRequest, subject: PrivacySubject, session: PrivacyPortalSession
) -> HttpResponse:
    portal = _current_portal(subject)
    presented = None
    try:
        # On POST authenticated_member holds the Department source and subject
        # locks through _submit_consent, including station lifecycle changes.
        stations = _stations(subject)
        assigned = next((s for s in stations if s.pk == subject.station_id), None)
        if (
            subject.station_id
            and not assigned
            and not Station.objects.filter(
                department_id=subject.department_id, pk=subject.station_id, active=False
            ).exists()
        ):
            raise ConsentConflict(STALE)
        if request.method == "POST":
            presented = _read_presentation(request, subject, session, "submit")
            displayed = PrivacyPortalVersion.objects.filter(
                department_id=subject.department_id, pk=presented["portal"]
            ).first()
            if displayed is None or displayed.content_digest != presented["portal_digest"]:
                raise ConsentConflict(STALE)
        else:
            displayed = portal
        if displayed is None:
            return _member_page(request, subject, "unpublished", status=409)
        content = _portal_content(displayed)
        rows = _current_rows(subject, _verified_blocks(displayed), _purpose_decisions(subject))
        current = _presentation_state(
            subject, session, portal, operation="submit", stations=stations
        )
        current["station_locked"] = assigned is not None
        if presented and presented.get("station_locked") and "station" in request.POST:
            raise ConsentConflict(STALE)
        names = _member_names(subject)
        current["names"] = {name: _digest(value) for name, value in names.items() if value}
        editing = presented is not None and presented.get("editing") is True
        if presented is not None and not editing:
            # Check against the signed original even on replay after a later name change.
            locked = presented.get("names")
            if not isinstance(locked, dict) or any(
                len(request.POST.getlist(name)) != 1 or _digest(request.POST[name]) != digest
                for name, digest in locked.items()
            ):
                raise ConsentConflict(STALE)
        if presented is None:
            form = DeclarationForm(rows=rows, stations=stations, subject=subject)
            token = _issue(current)
        elif "edit_name" in request.POST:
            _check_presentation(presented, current)
            form = DeclarationForm(rows=rows, stations=stations, subject=subject, editing=True)
            if (
                editing
                or not current["names"]
                or request.POST.getlist("edit_name") != ["1"]
                or set(request.POST)
                - {"csrfmiddlewaretoken", "presentation", "edit_name", *form.fields}
                or any(len(request.POST.getlist(k)) > 1 for k in form.fields)
            ):
                raise ConsentConflict(STALE)
            form.initial.update(
                {k: request.POST[k] for k in form.fields if k in request.POST and k != "confirm"}
            )
            token = signing.dumps({**presented, "editing": True}, salt=SALT)
        else:
            submitted: QueryDict = request.POST
            if presented.get("station_locked"):
                # Reconstruct the original request for exact replay. New writes
                # must also match the locked current state in validate().
                submitted = request.POST.copy()
                submitted["station"] = presented["selected_station"]
            form = DeclarationForm(
                rows=rows, stations=stations, subject=subject, data=submitted, editing=editing
            )
            token = request.POST["presentation"]
            if form.is_valid():
                data = form.cleaned_data
                key = UUID(presented["key"])
                replay = PrivacyDeclaration.objects.filter(
                    subject=subject, idempotency_key=key
                ).exists()

                def validate() -> None:
                    _check_presentation(presented, current)
                    if assigned and data["station"] != str(assigned.pk):
                        raise ConsentConflict(STALE)
                    if data["station"] != "none" and data["station"] not in {
                        str(station.id) for station in stations
                    }:
                        raise ConsentConflict(STALE)

                with transaction.atomic():
                    recorded = _submit_consent(
                        department_id=subject.department_id,
                        subject_id=subject.id,
                        portal_version_id=displayed.id,
                        expected_latest_declaration_id=UUID(presented["latest"])
                        if presented["latest"]
                        else None,
                        idempotency_key=key,
                        authentication=ConsentAuthenticationMethod.MAGIC_LINK,
                        first_name=data["first_name"],
                        last_name=data["last_name"],
                        station_id=None if data["station"] == "none" else UUID(data["station"]),
                        answers={
                            UUID(row["block"]["definition_id"]): ConsentState(
                                data["answer-" + row["block"]["definition_id"]]
                            )
                            for row in rows
                        },
                        presentation_digest=_digest(presented),
                        validate_presentation=validate,
                    )
                    return _saved(
                        request,
                        subject,
                        session,
                        recorded,
                        displayed,
                        replay=replay,
                        name_changed=form.name_changed and not replay,
                    )
            _check_presentation(presented, current)
        personnel = current_scope_block(DataScope.PERSONNEL, form.blocks)
        for row in rows:
            field = row["answer_field"]
            # Only enumerated values can enter the declarative interaction state.
            value = field.value()
            row["selected"] = (
                value
                if not field.errors
                and (not form.is_bound or len(request.POST.getlist(field.name)) == 1)
                and value in (ConsentState.GRANTED, ConsentState.DECLINED)
                else ""
            )
        return _member_page(
            request,
            subject,
            "declaration",
            personnel_position=form.blocks.index(personnel) + 1 if personnel else None,
            confirmed=form.is_bound and request.POST.getlist("confirm") == ["on"],
            form=form,
            assigned_station=assigned,
            displayed_version=displayed.id,
            content=content,
            blocks=rows,
            presentation=token,
            status=400 if form.is_bound else 200,
        )
    except ConsentConflict:
        return _member_page(request, subject, "stale", status=409, explanation=STALE)
    except ValidationError:
        return _member_page(request, subject, "unpublished", status=409)


@require_http_methods(["GET", "HEAD", "POST"])
@csrf_protect
@sensitive_post_parameters()
@_member_endpoint
@sensitive_variables()
def withdrawal(
    request: HttpRequest,
    subject: PrivacySubject,
    session: PrivacyPortalSession,
    definition_id: UUID | None = None,
    revision: int | None = None,
) -> HttpResponse:
    purpose = _purpose_target(definition_id, revision)
    portal = _current_portal(subject)
    current = _presentation_state(subject, session, portal, operation="withdraw", purpose=purpose)
    try:
        if request.method == "POST":
            presented = _read_presentation(request, subject, session, "withdraw", purpose)
            if set(request.POST) - {"csrfmiddlewaretoken", "presentation", "confirm"} or (
                request.POST.getlist("confirm") != ["on"]
            ):
                _check_presentation(presented, current)
                return _member_page(
                    request,
                    subject,
                    "withdrawal",
                    status=400,
                    grants=_grant_details(_grant_rows(_purpose_decisions(subject), purpose)),
                    single=purpose is not None,
                    presentation=request.POST["presentation"],
                    confirmation_error=True,
                )
            key = UUID(presented["key"])
            replay = PrivacyDeclaration.objects.filter(
                subject=subject, idempotency_key=key
            ).exists()
            with transaction.atomic():
                recorded = _withdraw_consent(
                    department_id=subject.department_id,
                    subject_id=subject.id,
                    idempotency_key=key,
                    authentication=ConsentAuthenticationMethod.MAGIC_LINK,
                    purpose=purpose,
                    presentation_digest=_digest(presented),
                    validate_presentation=lambda: _check_presentation(presented, current),
                )
                return _saved(request, subject, session, recorded, portal, replay=replay)
        grants = _grant_details(_grant_rows(_purpose_decisions(subject), purpose))
        if not grants:
            return _member_page(request, subject, "no-grants", status=404)
        return _member_page(
            request,
            subject,
            "withdrawal",
            grants=grants,
            single=purpose is not None,
            presentation=_issue(current),
        )
    except ConsentConflict:
        return _member_page(request, subject, "stale", status=409, explanation=STALE)
    except ValidationError:
        return _member_page(request, subject, "unpublished", status=409)


@require_safe
@_member_endpoint
def history(
    request: HttpRequest, subject: PrivacySubject, session: PrivacyPortalSession
) -> HttpResponse:
    declarations = (
        family_declarations(subject).order_by("-recorded_at", "-id").defer("evidence_snapshot")
    )
    result = Paginator(declarations, HISTORY_LIMIT).get_page(request.GET.get("page"))
    return _member_page(request, subject, "history", history=result)


def _own_declaration(subject: PrivacySubject, declaration_id: UUID) -> PrivacyDeclaration | None:
    return (
        family_declarations(subject)
        .select_related("portal_version")
        .filter(pk=declaration_id)
        .first()
    )


@require_safe
@_member_endpoint
def evidence(
    request: HttpRequest,
    subject: PrivacySubject,
    session: PrivacyPortalSession,
    declaration_id: UUID,
) -> HttpResponse:
    recorded = _own_declaration(subject, declaration_id)
    if recorded is None:
        return _member_page(request, subject, "missing", status=404)
    try:
        snapshot = verified_evidence(recorded)
        decisions = evidence_decisions(snapshot)
        identity = display_identity(recorded)
        applicable_information(recorded, snapshot, decisions)
    except ValidationError:
        return _member_page(request, subject, "unpublished", status=409)
    if "download" in request.GET:
        if request.GET.getlist("download") != ["txt"] or len(request.GET) != 1:
            return _member_page(request, subject, "missing", status=400)
        return evidence_download(
            recorded,
            snapshot,
            decisions,
            "txt",
            filename="datenschutznachweis",
            identity=identity,
        )
    return _member_page(
        request,
        subject,
        "evidence",
        declaration=recorded,
        snapshot=snapshot,
        identity=identity,
        decisions=decisions,
    )


@require_safe
@_member_endpoint
def information(
    request: HttpRequest,
    subject: PrivacySubject,
    session: PrivacyPortalSession,
    declaration_id: UUID | None = None,
) -> HttpResponse:
    try:
        if declaration_id is not None:
            recorded = _own_declaration(subject, declaration_id)
            if recorded is None or recorded.portal_version_id is None:
                return _member_page(request, subject, "missing", status=404)
            content = verified_evidence(recorded)["portal"]["snapshot"]["content"]
            title = "Für diese Entscheidung maßgebliche Datenschutzinformationen"
        else:
            portal = _current_portal(subject)
            if portal is None:
                return _member_page(request, subject, "unpublished", status=409)
            expected = request.GET.get("version")
            if expected is not None and expected != str(portal.id):
                return _member_page(request, subject, "stale", status=409, explanation=STALE)
            content = _portal_content(portal)
            title = "Aktuelle Datenschutzinformationen"
    except ValidationError:
        return _member_page(request, subject, "unpublished", status=409)
    if "download" in request.GET:
        if (
            request.GET.getlist("download") != ["txt"]
            or set(request.GET) - {"download", "version"}
            or len(request.GET.getlist("version")) > 1
        ):
            return _member_page(request, subject, "missing", status=400)
        return attachment(
            f"{title}\nVersion {content['privacy_information_version']}\n\n"
            f"{content['privacy_information_content']}\n",
            "text/plain; charset=utf-8",
            "datenschutzinformationen.txt",
        )
    return _member_page(request, subject, "information", title=title, content=content)
