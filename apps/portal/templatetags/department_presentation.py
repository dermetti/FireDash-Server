# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django import template

from apps.organizations.presentation import (
    format_admin_datetime,
    format_department_datetime,
    system_presentation_policy,
)

register = template.Library()


@register.filter
def department_datetime(value, department) -> str:
    """Department-local HTML presentation; never used for protocol timestamps."""
    return format_department_datetime(value, department)


@register.simple_tag(takes_context=True)
def system_datetime(context, value) -> str:
    """Opt in to system display in the template's actual administrative scope."""
    if value is None:
        return "—"
    return format_admin_datetime(value, system_presentation_policy(context["request"]))
