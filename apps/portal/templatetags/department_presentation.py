# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django import template

from apps.organizations.presentation import format_department_datetime

register = template.Library()


@register.filter
def department_datetime(value, department) -> str:
    """Department-local HTML presentation; never used for protocol timestamps."""
    return format_department_datetime(value, department)
