# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from __future__ import annotations

from typing import cast

from django import forms

from apps.organizations.models import Station
from apps.privacy.overview import ATTENTION
from apps.privacy.types import ConsentState, DataScope


class OverviewFilters(forms.Form):
    q = forms.CharField(
        label="Name or email",
        required=False,
        max_length=255,
        widget=forms.TextInput(attrs={"type": "search"}),
    )
    station: forms.ModelChoiceField[Station] = forms.ModelChoiceField(
        queryset=None, required=False, empty_label="All stations"
    )
    scope = forms.ChoiceField(
        label="Data scope", required=False, choices=[("", "All scopes"), *DataScope.choices]
    )
    state = forms.ChoiceField(
        label="Consent state",
        required=False,
        choices=[("", "All states"), *((s, s.label.title()) for s in ConsentState)],
    )
    identity = forms.ChoiceField(
        label="Identity status",
        required=False,
        choices=[
            ("", "All identities"),
            ("linked", "Privacy identity"),
            ("unlinked", "Unlinked record"),
            ("review", "Review required"),
        ],
    )
    attention = forms.ChoiceField(
        required=False, choices=[("", "All conditions"), *ATTENTION.items()]
    )
    presence = forms.ChoiceField(
        label="Operational context",
        required=False,
        choices=[
            ("", "All contexts"),
            ("present", "Operational record present"),
            ("transfer", "Available for future transfer"),
        ],
    )

    def __init__(self, data, *, department, url):
        super().__init__(data)
        station = cast("forms.ModelChoiceField[Station]", self.fields["station"])
        station.queryset = department.stations.order_by("name", "pk")
        for name, field in self.fields.items():
            field.widget.attrs.update(
                {
                    "class": "form-control" if name == "q" else "form-select",
                    "hx-get": url,
                    "hx-trigger": "input changed delay:1s" if name == "q" else "change",
                    "hx-target": "#privacy-results",
                    "hx-swap": "outerHTML",
                    "hx-include": "#privacy-filter-form",
                    "hx-push-url": "true",
                    "hx-sync": "#privacy-filter-form:replace",
                }
            )


class IdentityDecisionForm(forms.Form):
    expected_fingerprint = forms.RegexField(r"^[0-9a-f]{64}$", widget=forms.HiddenInput)
    expected_conflict = forms.CharField(required=False, widget=forms.HiddenInput, max_length=24)
    action = forms.ChoiceField(
        choices=[("confirm", "Confirm same person"), ("reject", "Mark as different people")]
    )


class OperationConfirmation(forms.Form):
    expected_fingerprint = forms.RegexField(r"^[0-9a-f]{64}$", widget=forms.HiddenInput)
    confirm = forms.BooleanField(
        label="I confirm this identity action.",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )


class DuplicateConfirmation(OperationConfirmation):
    action = forms.ChoiceField(
        choices=[("consolidate", "Consolidate"), ("reject", "Mark as different people")]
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
        if data.get("action") == "consolidate":
            if not data.get("survivor"):
                self.add_error("survivor", "Select the identity to keep.")
            if not data.get("confirm"):
                self.add_error("confirm", "Confirm that you want to consolidate these identities.")
        return data
