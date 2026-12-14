# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django import forms

from apps.privacy.models import CONSENT_EXPECTATION_FIELDS
from apps.privacy.templatetags.privacy_display import privacy_label
from apps.privacy.validators import normalize_portal_email_domains, normalize_portal_url


class PrivacyPortalSettingsForm(forms.Form):
    portal_url = forms.CharField(
        required=False,
        max_length=2048,
        label="Allgemeine Portaladresse",
        help_text="Geben Sie die vollständige HTTPS-Adresse des Datenschutzportals an.",
        widget=forms.URLInput(attrs={"class": "form-control"}),
    )
    portal_email_domains = forms.CharField(
        required=False,
        label="Dienstliche E-Mail-Domains",
        help_text="Geben Sie pro Zeile eine genaue E-Mail-Domain ein.",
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
                label=privacy_label(scope),
                widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
            )


class PrivacyRetentionForm(forms.Form):
    closed_evidence_retention_years = forms.IntegerField(
        min_value=1,
        max_value=32767,
        label="Aufbewahrungsfrist in Jahren",
        help_text=(
            "Die Frist beginnt mit dem endgültigen Ausscheiden und gilt auch für "
            "bereits geschlossene Identitäten."
        ),
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )
    confirm_shorter_retention = forms.BooleanField(
        required=False,
        label=("Ich bestätige die kürzere Frist und die endgültige Löschung fälliger Nachweise."),
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    def clean_confirm_shorter_retention(self) -> bool:
        return self.data.get("confirm_shorter_retention") == "on"
