# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django import forms


class InitialChoiceForm(forms.Form):
    action = forms.ChoiceField(
        label="Choose your department's legal mode",
        choices=(
            (
                "review",
                "AGPLv3 + applicable §7 terms + supplementary EULA "
                "(recommended) — review agreement",
            ),
            ("agpl", "AGPLv3 + applicable §7 terms — without supplementary EULA"),
        ),
        widget=forms.RadioSelect(attrs={"class": "form-check-input"}),
    )


class AcceptanceForm(forms.Form):
    organization_name = forms.CharField(label="Operating Organization (legal name)", max_length=200)
    representative_name = forms.CharField(
        label="Representative first and last name", max_length=200
    )
    representative_role = forms.CharField(label="Role within the organization", max_length=200)
    authority_confirmed = forms.BooleanField()
    annex_a_confirmed = forms.BooleanField()
    final_confirmed = forms.BooleanField()

    def __init__(self, *args, statement: str, **kwargs):
        super().__init__(*args, **kwargs)
        lines = statement.splitlines()
        # annex_a_statement() has already validated the complete contractual structure.
        self.fields["authority_confirmed"].label = next(
            line[3:] for line in lines if line.startswith("1. ")
        )
        self.fields["annex_a_confirmed"].label = next(
            line[3:] for line in lines if line.startswith("3. ")
        )
        self.fields["final_confirmed"].label = next(
            line[2:-2] for line in lines if line.startswith("**") and line.endswith("**")
        )
        for field in self.fields.values():
            if isinstance(field, forms.BooleanField):
                field.widget.attrs["class"] = "form-check-input"
            else:
                field.widget.attrs.update({"class": "form-control", "autocomplete": "off"})

    def clean(self):
        cleaned = super().clean()
        for name in ("authority_confirmed", "annex_a_confirmed", "final_confirmed"):
            if self.data.get(name) != "on":
                self.add_error(name, "Explicit confirmation is required.")
        return cleaned
