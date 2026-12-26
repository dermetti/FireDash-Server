# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import re
from collections.abc import Sequence
from unicodedata import normalize
from urllib.parse import unquote, urlsplit, urlunsplit

import idna
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_email

from apps.outbound_mail.runtime import invalid_header
from apps.privacy.types import DataScope

MAX_TEXT = 50_000
# Start a scheme scan only once per run of possible scheme characters. Skip
# leading digits and punctuation as before. Bare www links are never canonical.
_EMAIL_LINK = re.compile(
    r"""(?i)(?<![a-z0-9+.-])[0-9+.-]*([a-z][a-z0-9+.-]*://[^\s<>"']+)|www\.[^\s<>"']+"""
)
_validate_https = URLValidator(schemes=["https"])


def normalize_identity_name(value: str | None) -> str:
    return " ".join(normalize("NFKC", normalize("NFKC", value or "").casefold()).split())


def normalize_subject_email(value: str) -> str:
    if not isinstance(value, str):
        raise ValidationError("Geben Sie eine gültige dienstliche E-Mail-Adresse ein.")
    try:
        local, domain = value.strip().rsplit("@", 1)
        domain = idna.encode(domain, uts46=True).decode("ascii")
        if not local.isascii() or domain.endswith(".") or "." not in domain:
            raise ValueError
        email = f"{local.lower()}@{domain}"
        validate_email(email)
    except (ValueError, ValidationError) as error:
        raise ValidationError("Geben Sie eine gültige dienstliche E-Mail-Adresse ein.") from error
    return email


def normalize_consent_scopes(values: Sequence[str]) -> list[DataScope]:
    if not isinstance(values, list | tuple):
        raise ValidationError("Geben Sie eine Liste der Datenbereiche ein.")
    try:
        scopes = sorted(DataScope(value) for value in values)
    except ValueError as error:
        raise ValidationError("Wählen Sie gültige technische Datenbereiche aus.") from error
    if len(scopes) != len(set(scopes)):
        raise ValidationError("Jeder Datenbereich darf nur einmal ausgewählt werden.")
    return scopes


def normalize_portal_url(value: str) -> str:
    if not isinstance(value, str):
        raise ValidationError("Geben Sie eine vollständige HTTPS-Adresse ein.")
    value = value.strip()
    if not value:
        return ""
    if (
        any(char in value for char in '\\<>"')
        or any(char.isspace() for char in value)
        or re.search(r"%(?![0-9a-fA-F]{2})|[\x00-\x1f\x7f]", value)
        or re.search(r"[\x00-\x1f\x7f]", unquote(value))
    ):
        raise ValidationError("Geben Sie eine gültige vollständige HTTPS-Adresse ein.")
    if "?" in value or "#" in value:
        raise ValidationError(
            "Geben Sie eine HTTPS-Adresse ohne Abfrageparameter oder Fragment ein."
        )
    _validate_https(value)
    parsed = urlsplit(value)
    if parsed.username is not None:
        raise ValidationError("Geben Sie eine HTTPS-Adresse ohne eingebettete Zugangsdaten ein.")
    try:
        port = parsed.port
    except ValueError as error:
        raise ValidationError("Geben Sie einen gültigen Port in der HTTPS-Adresse an.") from error
    host = parsed.netloc.lower()
    if port == 443:
        host = host.rsplit(":", 1)[0]
    return urlunsplit(("https", host, parsed.path, "", ""))


_MAIL_COMPONENT = re.compile(r"(?:FireDash|Datenschutzportal)\s*(?:[–—:-]\s*|$)", re.I)


def _mail_header(authored: str) -> str:
    # Only collapse space runs containing a horizontal tab. Validate before trimming.
    text = re.sub(r" *\t[ \t]*", " ", authored) if "\t" in authored else authored
    if invalid_header(text) or not text.strip():
        raise ValidationError("Der Betreff muss gültigen einzeiligen Text enthalten.")
    return text.strip()


def privacy_mail_subject(authored: str, *, confirmation: bool = False) -> str:
    """Only template validation limits authored length. Effective headers may be longer."""
    text = _mail_header(authored)
    start = 0
    while component := _MAIL_COMPONENT.match(text, start):
        start = component.end()
    wording = text[start:] or ("Bestätigung deiner Entscheidungen" if confirmation else "Einladung")
    return "FireDash – Datenschutzportal – " + wording


def email_template_errors(subject: str, body: str, portal_url: str) -> dict[str, str]:
    """Check authored plain text against the department's resolved canonical URL."""
    errors = {}
    for key, text, limit in (("subject", subject, 255), ("markdown_body", body, MAX_TEXT)):
        if not isinstance(text, str) or not text.strip():
            errors[key] = "Füllen Sie dieses Feld vor der Veröffentlichung aus."
        elif len(text) > limit or "\x00" in text:
            errors[key] = f"Verwenden Sie gültigen Text mit höchstens {limit} Zeichen."
        else:
            if key == "subject":
                try:
                    text = _mail_header(text)
                except ValidationError as error:
                    errors[key] = error.messages[0]
                    continue
            decoded = unquote(text)
            if any(
                link.rstrip(".,;!?)]}") != portal_url for link in _EMAIL_LINK.findall(decoded)
            ) or re.search(r"(?i)/(?:privacy/[^/\s]+/access|reports/access)/", decoded):
                errors[key] = (
                    "Nicht zulässiger Link. Verwenden Sie ausschließlich die Portaladresse "
                    "dieses Departments."
                )
    return errors
