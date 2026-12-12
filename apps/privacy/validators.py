# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import re
from collections.abc import Sequence
from unicodedata import normalize
from urllib.parse import unquote, urlsplit, urlunsplit

import idna
from django.core.exceptions import ValidationError
from django.core.validators import DomainNameValidator, URLValidator, validate_email

from apps.privacy.types import DataScope

_validate_domain = DomainNameValidator()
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


def normalize_portal_email_domains(values: list[str] | tuple[str, ...]) -> list[str]:
    if not isinstance(values, list | tuple):
        raise ValidationError("Geben Sie eine Liste dienstlicher E-Mail-Domains ein.")
    domains = set()
    for value in values:
        try:
            domain = idna.encode(value.strip(), uts46=True).decode("ascii")
            _validate_domain(domain)
            if domain.endswith("."):
                raise ValidationError("Ein abschließender Punkt ist nicht zulässig.")
        except (AttributeError, UnicodeError, ValidationError) as error:
            raise ValidationError("Geben Sie je Zeile eine genaue E-Mail-Domain ein.") from error
        domains.add(domain)
    return sorted(domains)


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
