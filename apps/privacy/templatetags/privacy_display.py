# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from django import template

register = template.Library()

LABELS = {
    "PERSONNEL": "Personal",
    "PHONEBOOK": "Telefonbuch",
    "REPORT_RECIPIENT": "Berichtsempfänger",
    "GRANTED": "Eingewilligt",
    "DECLINED": "Abgelehnt",
    "UNDECIDED": "Unentschieden",
    "CONSENT_GRANTED": "Einwilligung erteilt",
    "CONSENT_DECLINED": "Einwilligung abgelehnt",
    "CONSENT_WITHDRAWN": "Einwilligung widerrufen",
    "SUBMISSION": "Vollständige Erklärung",
    "WITHDRAWAL": "Widerruf",
    "MAGIC_LINK": "Persönlicher Zugangslink",
    "EDITORIAL": "Redaktionell",
    "SEMANTIC": "Inhaltlich",
    "LINKED": "Bestehende Verknüpfung",
    "EMAIL": "Übereinstimmende E-Mail-Adresse",
    "NAME_STATION": "Übereinstimmender Name und Wache",
    "NAME": "Übereinstimmender Name",
    "SELECTED": "Administrative Auswahl",
    "OTHER_SUBJECT": "Datensatz ist mit einer anderen Identität verknüpft",
    "ACTIVE_PERSON": "Identität ist bereits mit einem aktiven Personaldatensatz verknüpft",
    "CONTRADICTORY": "Widersprüchliche Identitätsmerkmale",
    "AMBIGUOUS": "Mehrere mögliche Zuordnungen",
    "IDENTITY_CHANGED": "Identitätsmerkmale haben sich geändert",
    "ACTIVE": "Aktiv",
    "DEPARTED": "Ausgeschieden",
    "ANONYMIZED": "Anonymisiert",
}


@register.filter
def privacy_label(value: str) -> str:
    return LABELS.get(value, value)


@register.filter
def privacy_scopes(values: list[str]) -> str:
    return ", ".join(privacy_label(value) for value in values)
