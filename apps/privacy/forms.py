# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django import forms

from apps.privacy.models import CONSENT_EXPECTATION_FIELDS
from apps.privacy.validators import normalize_portal_email_domains, normalize_portal_url


class PrivacyPortalSettingsForm(forms.Form):
    portal_url = forms.CharField(
        required=False,
        max_length=2048,
        label="General portal URL",
        help_text="Enter the absolute HTTPS address for this department’s portal.",
        widget=forms.URLInput(attrs={"class": "form-control"}),
    )
    portal_email_domains = forms.CharField(
        required=False,
        label="Personal portal email domains",
        help_text="Enter one exact email domain per line.",
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 4}),
    )

    def clean_portal_url(self) -> str:
        return normalize_portal_url(self.cleaned_data["portal_url"])

    def clean_portal_email_domains(self) -> list[str]:
        values = self.cleaned_data["portal_email_domains"].splitlines()
        return normalize_portal_email_domains([value for value in values if value.strip()])


class PrivacyConsentExpectationsForm(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for scope, field in CONSENT_EXPECTATION_FIELDS.items():
            self.fields[field] = forms.BooleanField(
                required=False,
                label=scope.label,
                widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
            )
