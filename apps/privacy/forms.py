# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django import forms

from apps.privacy.models import CONSENT_EXPECTATION_FIELDS
from apps.privacy.templatetags.privacy_display import privacy_label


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
        label="Aufbewahrungsfrist nach dem Ausscheiden",
        help_text="Die Frist gilt auch für bereits ausgeschiedene Personen.",
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )
