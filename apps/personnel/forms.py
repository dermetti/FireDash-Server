# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import datetime
from typing import Any, cast
from zoneinfo import ZoneInfo

from django import forms
from django.forms.utils import from_current_timezone
from django.utils import timezone

from apps.organizations.models import Station
from apps.personnel.models import Person


class PersonForm(forms.Form):
    personnel_number = forms.CharField(
        max_length=128, widget=forms.TextInput(attrs={"class": "form-control"})
    )
    first_name = forms.CharField(
        max_length=128, widget=forms.TextInput(attrs={"class": "form-control"})
    )
    last_name = forms.CharField(
        max_length=128, widget=forms.TextInput(attrs={"class": "form-control"})
    )


class PersonCreateForm(PersonForm):
    home_station = forms.ModelChoiceField(
        queryset=Station.objects.none(),
        label="Home Station",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    incident_commander_eligible = forms.BooleanField(
        required=False,
        label="Commander eligible",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    incident_commander_email = forms.EmailField(
        required=False,
        label="Commander email",
        widget=forms.EmailInput(attrs={"class": "form-control"}),
        help_text="Optional. An email address may be set only for commander-eligible personnel.",
    )

    def __init__(self, *args, department, **kwargs):
        super().__init__(*args, **kwargs)
        cast(
            "forms.ModelChoiceField[Station]", self.fields["home_station"]
        ).queryset = Station.objects.filter(department=department, active=True).order_by(
            "name", "short_code", "id"
        )

    def clean(self):
        cleaned = cast(dict[str, Any], super().clean())
        if cleaned.get("incident_commander_email") and not cleaned.get(
            "incident_commander_eligible"
        ):
            self.add_error(
                "incident_commander_email",
                "Commander eligibility is required before adding a commander email.",
            )
        return cleaned


class PersonnelFilterForm(forms.Form):
    q = forms.CharField(
        max_length=255,
        required=False,
        label="Search",
        widget=forms.SearchInput(
            attrs={"class": "form-control", "placeholder": "Search name or personnel number"}
        ),
    )
    status = forms.ChoiceField(
        choices=[("", "All statuses"), *Person.LifecycleStatus.choices],
        required=False,
        initial=Person.LifecycleStatus.ACTIVE,
    )
    home_station = forms.UUIDField(
        required=False, widget=forms.Select(attrs={"class": "form-select"})
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["status"].widget.attrs["class"] = "form-select"


class CommanderEligibilityForm(forms.Form):
    eligible = forms.BooleanField(required=False)


class CommanderEmailForm(forms.Form):
    email = forms.EmailField(max_length=254)


class RetentionPolicyForm(forms.Form):
    retention_days = forms.IntegerField(min_value=1, max_value=36500)


class StationAssignmentChoiceField(forms.ModelChoiceField):  # type: ignore[type-arg]
    def label_from_instance(self, obj: Station) -> str:
        return f"{obj.name} ({obj.short_code})"


class StationAssignmentForm(forms.Form):
    station = StationAssignmentChoiceField(
        queryset=Station.objects.none(),
        empty_label="Choose a station",
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    def __init__(self, *args, stations, **kwargs):
        super().__init__(*args, **kwargs)
        cast(StationAssignmentChoiceField, self.fields["station"]).queryset = stations


class TransferHomeForm(StationAssignmentForm):
    expected_home_id = forms.UUIDField(widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["station"].label = "New home station"


class TemporaryAssignmentForm(StationAssignmentForm):
    valid_until = forms.CharField(
        label="Valid until",
        widget=forms.DateTimeInput(attrs={"type": "datetime-local", "class": "form-control"}),
    )
    reason = forms.CharField(
        max_length=512,
        required=False,
        label="Reason (optional)",
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}),
    )

    def __init__(self, *args, department_timezone: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.department_timezone = department_timezone
        self.fields["valid_until"].help_text = f"Department timezone: {department_timezone}"
        self.fields["station"].error_messages["invalid_choice"] = (
            "Choose an available station other than the home station. "
            "A station with an active temporary assignment cannot be selected again."
        )

    def clean_valid_until(self) -> datetime:
        try:
            local = datetime.strptime(self.cleaned_data["valid_until"], "%Y-%m-%dT%H:%M")
        except ValueError as error:
            raise forms.ValidationError("Enter a local date and time.") from error
        with timezone.override(ZoneInfo(self.department_timezone)):
            expiry = from_current_timezone(local)
        if expiry <= timezone.now():
            raise forms.ValidationError("Enter an expiry in the future.")
        return expiry
