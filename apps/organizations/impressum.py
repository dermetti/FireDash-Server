# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import re
from unicodedata import category
from urllib.parse import unquote, urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator

IMPRESSUM_EXAMPLE = """Betreiber und Diensteanbieter
[Name der verantwortlichen Organisation / Gemeinde]
[Rechtsform, soweit zutreffend]
[Straße und Hausnummer]
[Postleitzahl und Ort]

Vertreten durch
[Name und Funktion der vertretungsberechtigten Person]

Kontakt
Telefon: [Telefonnummer]

Weitere Pflichtangaben, soweit zutreffend
[Zuständige Aufsichtsbehörde]
[Register und Registernummer]
[Umsatzsteuer-Identifikationsnummer / Wirtschafts-Identifikationsnummer]
[Weitere gesetzlich erforderliche Angaben]"""

_EXAMPLE_PLACEHOLDERS = re.findall(r"\[[^\]]+\]", IMPRESSUM_EXAMPLE.casefold())
_HTTPS_URL = URLValidator(schemes=["https"])


def validate_impressum_url(value: str) -> None:
    if (
        any(char in value for char in '\\<>"')
        or re.search(r"%(?![0-9a-fA-F]{2})", value)
        or any(char.isspace() for char in value)
        or any(category(char) == "Cc" for char in unquote(value))
    ):
        raise ValidationError("Enter a valid absolute HTTPS URL.")
    _HTTPS_URL(value)
    parsed = urlsplit(value)
    if parsed.username is not None:
        raise ValidationError("Enter an HTTPS URL without embedded credentials.")
    try:
        _ = parsed.port
    except ValueError as error:
        raise ValidationError("Enter a valid port in the HTTPS URL.") from error


def validate_impressum_content(value: str) -> None:
    if not value.strip():
        raise ValidationError("Enter the Impressum content.")
    if "\x00" in value:
        raise ValidationError("Remove null characters from the Impressum content.")
    normalized = " ".join(value.casefold().split())
    if any(placeholder in normalized for placeholder in _EXAMPLE_PLACEHOLDERS):
        raise ValidationError("Replace or remove the remaining example placeholders.")


def validate_impressum_email(value: str) -> None:
    if any(category(char) == "Cc" for char in value):
        raise ValidationError("Enter an email address without control characters.")
