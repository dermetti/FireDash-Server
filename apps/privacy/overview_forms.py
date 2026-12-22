# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from __future__ import annotations

from typing import cast

from django import forms

from apps.organizations.models import Station
from apps.privacy.overview import ADMIN_STATUS, ATTENTION, INVITATION_LABELS, SUMMARIES
from apps.privacy.templatetags.privacy_display import privacy_label
from apps.privacy.types import DataScope


class StationFilter(forms.ModelChoiceField):  # type: ignore[type-arg]
    def to_python(self, value):
        # Model UUID errors can otherwise echo arbitrary input.
        try:
            return super().to_python(value)
        except forms.ValidationError as error:
            raise forms.ValidationError("Bitte eine gültige Wache auswählen.") from error


class InventoryStationFilter(StationFilter):
    def label_from_instance(self, obj):
        return obj.short_code


class OverviewFilters(forms.Form):
    q = forms.CharField(
        label="Suche",
        required=False,
        max_length=255,
        widget=forms.TextInput(
            attrs={
                "type": "search",
                "placeholder": "Name oder E-Mail-Adresse",
                "autocomplete": "off",
                "aria-describedby": "id_q_error",
                "x-bind:aria-invalid": "searchInvalid",
            }
        ),
    )
    station = InventoryStationFilter(
        label="Wache", queryset=None, required=False, empty_label="Alle Wachen"
    )
    status = forms.ChoiceField(required=False, choices=[("", "Alle"), *ADMIN_STATUS.items()])
    consent = forms.ChoiceField(
        label="Einwilligungen",
        required=False,
        choices=[("", "Alle"), *((key, label) for key, (label, _) in SUMMARIES.items())],
    )
    scope = forms.ChoiceField(
        label="Verarbeitungszweck",
        required=False,
        choices=[
            ("", "Alle Datenbereiche"),
            *((scope, privacy_label(scope)) for scope in DataScope),
        ],
    )
    state = forms.ChoiceField(
        label="Entscheidung",
        required=False,
        choices=[
            ("", "Alle Entscheidungen"),
            ("GRANTED", "Eingewilligt"),
            ("DECLINED", "Abgelehnt"),
            ("WITHDRAWN", "Widerrufen"),
            ("OPEN", "Offen"),
            ("UNDECIDED", "Keine Entscheidung"),
        ],
    )
    identity = forms.ChoiceField(
        label="Identitätsstatus",
        required=False,
        choices=[
            ("", "Alle Identitäten"),
            ("linked", "Person mit Datenschutzakte"),
            ("admitted", "Aufgenommen mit bestätigtem Zugang"),
            ("unlinked", "Nicht verknüpfter Datensatz"),
            ("review", "Prüfung erforderlich"),
        ],
    )
    attention = forms.ChoiceField(
        label="Hinweise",
        required=False,
        choices=[
            ("", "Alle Hinweise"),
            *ATTENTION.items(),
            ("transfer_PERSONNEL", "Übernahmebedarf prüfen · Personal"),
            ("transfer_PHONEBOOK", "Übernahmebedarf prüfen · Telefonbuch"),
        ],
    )
    invitation = forms.ChoiceField(
        label="Einladungsstatus",
        required=False,
        choices=[("", "Alle Einladungsstatus"), *INVITATION_LABELS.items()],
    )
    presence = forms.ChoiceField(
        label="Datenbestand",
        required=False,
        choices=[
            ("", "Alle"),
            ("present", "Datensatz vorhanden"),
            ("transfer", "Einwilligung ohne Datensatz und ohne ausstehende Bereinigung"),
        ],
    )

    def __init__(self, data, *, department):
        super().__init__(data)
        contextual = {
            "unsent": INVITATION_LABELS["UNSENT"],
            "open": "Alle offenen Antworten",
            "complete": "Alle mit vollständiger Antwort",
            "declared": "Erklärung vorhanden",
            "action": "Handlungsbedarf",
        }
        status = data.get("status")
        if status in contextual:
            cast(forms.ChoiceField, self.fields["status"]).choices = [
                ("", "Alle"),
                *ADMIN_STATUS.items(),
                (status, contextual[status]),
            ]
        station = cast("forms.ModelChoiceField[Station]", self.fields["station"])
        station.queryset = department.stations.order_by("short_code", "pk")
        for name, field in self.fields.items():
            field.widget.attrs["x-on:privacy-reset.window"] = "$el.value = ''"
            field.widget.attrs["class"] = "form-control" if name == "q" else "form-select"
            if isinstance(field, forms.ChoiceField):
                field.error_messages["invalid_choice"] = "Bitte eine gültige Option auswählen."


class MatchingFilters(forms.Form):
    q = forms.CharField(
        label="Name oder E-Mail-Adresse",
        required=False,
        max_length=255,
        widget=forms.TextInput(
            attrs={"type": "search", "class": "form-control", "autocomplete": "off"}
        ),
    )
    station = StationFilter(
        label="Wache",
        queryset=None,
        required=False,
        empty_label="Alle Wachen",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    status = forms.ChoiceField(
        label="Prüfstatus",
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
        choices=[
            ("open", "Offene Prüfungen"),
            ("identity", "Zuordnungen prüfen"),
            ("proposal", "Vorschläge"),
            ("conflict", "Konflikte"),
            ("duplicates", "Duplikate"),
            ("unlinked", "Ohne Zuordnung"),
            ("linked", "Verknüpft"),
            ("all", "Alle"),
        ],
        error_messages={"invalid_choice": "Bitte einen gültigen Prüfstatus wählen."},
    )

    def __init__(self, data, department):
        super().__init__(data)
        cast(
            "forms.ModelChoiceField[Station]", self.fields["station"]
        ).queryset = department.stations.order_by("name", "pk")


class IdentityDecisionForm(forms.Form):
    expected_fingerprint = forms.RegexField(r"^[0-9a-f]{64}$", widget=forms.HiddenInput)
    expected_conflict = forms.CharField(required=False, widget=forms.HiddenInput, max_length=24)
    action = forms.ChoiceField(
        choices=[
            ("confirm", "Dieselbe Person bestätigen"),
            ("reject", "Als verschiedene Personen markieren"),
        ]
    )


class OperationConfirmation(forms.Form):
    expected_fingerprint = forms.RegexField(r"^[0-9a-f]{64}$", widget=forms.HiddenInput)
    confirm = forms.BooleanField(
        label="Ich bestätige diese Identitätsänderung.",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )


class DuplicateConfirmation(OperationConfirmation):
    action = forms.ChoiceField(
        choices=[
            ("review", "Folgen prüfen"),
            ("consolidate", "Zusammenführen"),
            ("reject", "Als verschiedene Personen markieren"),
        ]
    )
    survivor = forms.TypedChoiceField(
        coerce=str, widget=forms.RadioSelect(attrs={"class": "form-check-input"})
    )

    def __init__(self, data, *, choices, initial):
        super().__init__(data, initial=initial)
        cast(forms.TypedChoiceField, self.fields["survivor"]).choices = choices
        self.fields["confirm"].required = False
        self.fields["survivor"].required = False

    def clean(self):
        data = super().clean() or {}
        if data.get("action") in ("review", "consolidate"):
            if not data.get("survivor"):
                self.add_error("survivor", "Wählen Sie die Identität, die bestehen bleibt.")
            if data.get("action") == "consolidate" and not data.get("confirm"):
                self.add_error("confirm", "Bestätigen Sie das Zusammenführen der Identitäten.")
        return data
