# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from typing import TYPE_CHECKING, cast

from django import forms
from django.core.exceptions import ValidationError
from django.forms import BaseFormSet, formset_factory
from django.http import QueryDict

from apps.privacy.builder import MAX_BLOCKS, BuilderDraft, DraftBlock
from apps.privacy.portal_versions import PortalContent, PortalEmailTemplate
from apps.privacy.templatetags.privacy_display import privacy_label
from apps.privacy.types import ConsentVersionChange, DataScope
from apps.privacy.validators import MAX_TEXT, normalize_consent_scopes

DIGEST_PATTERN = r"\A[0-9a-f]{64}\Z"
SCOPE_CHOICES = (
    (DataScope.PERSONNEL, "Personalverwaltung und zugehörige Veröffentlichungen"),
    (DataScope.PHONEBOOK, "Personenbezogene Telefonbucheinträge und zugehörige Veröffentlichungen"),
    (
        DataScope.REPORT_RECIPIENT,
        "Dienstliche E-Mail für Berichtsempfang und Zugang über Berichtslinks",
    ),
)


def text_field(label: str, help_text: str, *, rows: int = 0) -> forms.CharField:
    attrs = {"class": "form-control"}
    widget = forms.Textarea(attrs={**attrs, "rows": str(rows)}) if rows else forms.TextInput(attrs)
    return forms.CharField(
        label=label,
        help_text=help_text
        + (
            " Bitte geben Sie Klartext ein. Absätze und Zeilenumbrüche bleiben erhalten. "
            "Markdown und HTML werden nicht unterstützt."
            if rows
            else ""
        ),
        required=False,
        strip=False,
        max_length=MAX_TEXT if rows else 255,
        widget=widget,
    )


class DraftForm(forms.Form):
    expected_digest = forms.RegexField(DIGEST_PATTERN, widget=forms.HiddenInput, max_length=64)
    title = text_field("Formulartitel", "Erscheint am Anfang des Formulars.")
    preamble = text_field(
        "Einleitung", "Erläutern Sie, warum das Department um Einwilligung bittet.", rows=3
    )
    information_change = forms.ChoiceField(
        label="Art der Änderung",
        required=False,
        widget=forms.RadioSelect(attrs={"class": "form-check-input"}),
        choices=[("EDITORIAL", "Redaktionelle Änderung"), ("SEMANTIC", "Inhaltliche Änderung")],
        error_messages={"invalid_choice": "Wählen Sie eine gültige Änderungsart."},
    )
    privacy_information_content = text_field(
        "Datenschutzinformationen",
        "Nennen Sie im vollständigen Text die verantwortliche Organisation, "
        "ihre Kontaktangaben und den Kontakt für Datenschutzanfragen.",
        rows=8,
    )
    confirmation = text_field(
        "Bestätigungstext", "Erläutern Sie, was Mitglieder mit dem Absenden bestätigen.", rows=3
    )
    withdrawal = text_field(
        "Hinweise zum Widerruf",
        "Erläutern Sie, wie Mitglieder ihre Einwilligung widerrufen können.",
        rows=3,
    )
    invitation_email_subject = text_field(
        "Betreff der Einladung",
        "Beim Versand ergänzt FireDash „FireDash – Datenschutzportal – “. Vorschlag: Einladung",
    )
    invitation_email_markdown_body = text_field(
        "Einladungstext",
        "Text der Einladungs-E-Mail. Die allgemeine Portaladresse wird automatisch ergänzt.",
        rows=4,
    )
    confirmation_email_subject = text_field(
        "Betreff der Bestätigungs-E-Mail",
        "Beim Versand ergänzt FireDash „FireDash – Datenschutzportal – “. "
        "Vorschlag: Bestätigung deiner Entscheidungen",
    )
    confirmation_email_markdown_body = text_field(
        "Text der Bestätigungs-E-Mail", "Text für spätere Bestätigungs-E-Mails.", rows=4
    )

    def content(self) -> PortalContent:
        values = {
            name: self.cleaned_data[name]
            for name in self.fields
            if name not in {"expected_digest", "controller_transferred", "information_change"}
        }
        for template in ("invitation_email", "confirmation_email"):
            values[template] = PortalEmailTemplate(
                values.pop(f"{template}_subject"), values.pop(f"{template}_markdown_body")
            )
        return PortalContent(privacy_information_version="", **values)


class BlockForm(forms.Form):
    block_id = forms.UUIDField(widget=forms.HiddenInput)
    title = text_field("Titel der Einwilligung", "Benennen Sie den konkreten Einwilligungszweck.")
    markdown_body = text_field(
        "Einwilligungstext", "Beschreiben Sie, welche Verarbeitung dieser Zweck umfasst.", rows=4
    )
    accept_label = text_field("Antwort für Zustimmung", "Diese Antwort erfasst eine Einwilligung.")
    decline_label = text_field("Antwort für Ablehnung", "Diese Antwort erfasst eine Ablehnung.")
    scopes = forms.MultipleChoiceField(
        choices=SCOPE_CHOICES,
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
    )
    change = forms.ChoiceField(
        label="Art der Änderung",
        choices=[
            ("", "Art der Änderung auswählen"),
            *((change, privacy_label(change)) for change in ConsentVersionChange),
        ],
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
        help_text=(
            "Wählen Sie Redaktionell, wenn Zweck und Umfang gleich bleiben. "
            "Änderungen an technischen Datenbereichen sind inhaltlich."
        ),
    )

    def clean_scopes(self) -> tuple[DataScope, ...]:
        return tuple(normalize_consent_scopes(self.cleaned_data["scopes"]))

    def block(self) -> DraftBlock:
        return DraftBlock(**{**self.cleaned_data, "block_id": str(self.cleaned_data["block_id"])})


if TYPE_CHECKING:
    BlockFormSetBase = BaseFormSet[BlockForm]
else:
    BlockFormSetBase = BaseFormSet


class BaseBlockFormSet(BlockFormSetBase):
    def clean(self) -> None:
        expected_ids = [block["block_id"] for block in self.initial or ()]
        count = len(expected_ids)
        if self.total_form_count() != count or self.initial_form_count() != count:
            raise ValidationError(
                "Ungültige Anzahl an Einwilligungsblöcken. Laden Sie die Portal-Konfiguration neu."
            )
        if (
            not any(self.errors)
            and [str(form.cleaned_data["block_id"]) for form in self.forms] != expected_ids
        ):
            raise ValidationError(
                "Ungültige Blöcke oder Reihenfolge. Laden Sie die Portal-Konfiguration neu."
            )


BlockFormSet = formset_factory(
    BlockForm,
    formset=BaseBlockFormSet,
    extra=0,
    max_num=MAX_BLOCKS,
    validate_max=True,
    absolute_max=MAX_BLOCKS,
)


def builder_forms(
    draft: BuilderDraft, data: QueryDict | None = None
) -> tuple[DraftForm, BaseBlockFormSet]:
    initial = vars(draft.content).copy()
    for template in ("invitation_email", "confirmation_email"):
        for key, value in vars(initial.pop(template)).items():
            initial[f"{template}_{key}"] = value
    initial["information_change"] = draft.information_change
    form = DraftForm(data, initial={**initial, "expected_digest": draft.digest})
    if draft.content.controller and not draft.stale_base:
        form.fields["controller_transferred"] = forms.BooleanField(
            required=False,
            initial=False,
            label="Ich habe die bisherigen Angaben zur verantwortlichen Stelle geprüft "
            "und in die Datenschutzinformationen übernommen.",
            widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
        )
    return (
        form,
        cast(
            BaseBlockFormSet,
            BlockFormSet(
                data,
                prefix="blocks",
                initial=[{**vars(block), "scopes": list(block.scopes)} for block in draft.blocks],
            ),
        ),
    )
