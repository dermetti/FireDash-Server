# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Administrator-facing date and time presentation."""

from datetime import UTC, datetime
from typing import Protocol
from zoneinfo import ZoneInfo

from django.http import HttpRequest
from django.utils import timezone as django_timezone

DEPARTMENT_TIMEZONE_CHOICES = [
    ("Europe/Berlin", "Europe/Berlin"),
    ("Europe/Vienna", "Europe/Vienna"),
    ("Europe/Zurich", "Europe/Zurich"),
    ("Europe/Paris", "Europe/Paris"),
    ("Europe/Amsterdam", "Europe/Amsterdam"),
    ("Europe/Brussels", "Europe/Brussels"),
    ("Europe/Luxembourg", "Europe/Luxembourg"),
    ("Europe/Rome", "Europe/Rome"),
    ("Europe/Madrid", "Europe/Madrid"),
    ("Europe/Lisbon", "Europe/Lisbon"),
    ("Europe/London", "Europe/London"),
    ("Europe/Dublin", "Europe/Dublin"),
    ("Europe/Copenhagen", "Europe/Copenhagen"),
    ("Europe/Stockholm", "Europe/Stockholm"),
    ("Europe/Oslo", "Europe/Oslo"),
    ("Europe/Helsinki", "Europe/Helsinki"),
    ("Europe/Warsaw", "Europe/Warsaw"),
    ("Europe/Prague", "Europe/Prague"),
    ("Europe/Bratislava", "Europe/Bratislava"),
    ("Europe/Budapest", "Europe/Budapest"),
    ("Europe/Ljubljana", "Europe/Ljubljana"),
    ("Europe/Zagreb", "Europe/Zagreb"),
    ("Europe/Sarajevo", "Europe/Sarajevo"),
    ("Europe/Belgrade", "Europe/Belgrade"),
    ("Europe/Sofia", "Europe/Sofia"),
    ("Europe/Bucharest", "Europe/Bucharest"),
    ("Europe/Athens", "Europe/Athens"),
    ("Europe/Tallinn", "Europe/Tallinn"),
    ("Europe/Riga", "Europe/Riga"),
    ("Europe/Vilnius", "Europe/Vilnius"),
]

DEPARTMENT_LOCALE_CHOICES = [
    ("de-DE", "Deutsch (Deutschland)"),
    ("de-AT", "Deutsch (Österreich)"),
    ("de-CH", "Deutsch (Schweiz)"),
    ("en-GB", "English (United Kingdom)"),
    ("fr-FR", "Français (France)"),
    ("it-IT", "Italiano (Italia)"),
    ("nl-NL", "Nederlands (Nederland)"),
    ("pl-PL", "Polski (Polska)"),
    ("cs-CZ", "Čeština (Česko)"),
    ("sk-SK", "Slovenčina (Slovensko)"),
    ("hu-HU", "Magyar (Magyarország)"),
    ("da-DK", "Dansk (Danmark)"),
    ("sv-SE", "Svenska (Sverige)"),
    ("nb-NO", "Norsk bokmål (Norge)"),
    ("fi-FI", "Suomi (Suomi)"),
    ("es-ES", "Español (España)"),
    ("pt-PT", "Português (Portugal)"),
]

DEFAULT_DEPARTMENT_TIMEZONE = "Europe/Berlin"
DEFAULT_DEPARTMENT_LOCALE = "de-DE"


class PresentationPolicy(Protocol):
    @property
    def locale(self) -> str: ...

    @property
    def timezone(self) -> str: ...


def system_presentation_policy(request: HttpRequest) -> PresentationPolicy:
    """Load the policy only for system presentation and cache it on this request."""
    from apps.organizations.models import SystemPresentationPolicy

    policy: SystemPresentationPolicy | None = getattr(
        request, "_firedash_system_presentation", None
    )
    if policy is None:
        policy = SystemPresentationPolicy.objects.filter(pk=1).first() or SystemPresentationPolicy()
        request._firedash_system_presentation = policy  # type: ignore[attr-defined]
    return policy


def format_admin_datetime(value: datetime | None, policy: PresentationPolicy) -> str:
    """Render an aware timestamp in the supplied policy without global activation."""
    if value is None:
        return "—"
    if django_timezone.is_naive(value):
        # Model timestamps are UTC-aware.  This preserves a useful, deterministic
        # presentation for legacy/template test values without changing storage.
        value = django_timezone.make_aware(value, UTC)
    local_value = value.astimezone(ZoneInfo(policy.timezone))
    if policy.locale == "en-GB":
        return local_value.strftime("%d %b %Y · %H:%M")
    if policy.locale in {"fr-FR", "it-IT", "es-ES", "pt-PT"}:
        return local_value.strftime("%d/%m/%Y · %H:%M")
    return local_value.strftime("%d.%m.%Y · %H:%M")


def format_department_datetime(value: datetime | None, department: PresentationPolicy) -> str:
    return format_admin_datetime(value, department)
