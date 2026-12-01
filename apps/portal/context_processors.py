# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


def navigation(request):
    if not request.user.is_authenticated:
        return {}
    from apps.portal.views import _nav_context

    context = _nav_context(request)
    from django.urls import reverse

    from apps.organizations.legal import (
        _infrastructure_department_status,
        current_infrastructure_status,
        own_department_association,
    )
    from apps.organizations.legal_services import get_department_status
    from deploy.lib.eula_status import InfrastructureState

    reminder = ""
    destination = ""
    if context.get("nav_role") == "system":
        infrastructure = current_infrastructure_status()
        association = own_department_association()
        if association and association.department:
            scope = _infrastructure_department_status(
                association.department, association, infrastructure
            )
            if scope.can_confirm_scope:
                reminder = "Infrastructure acceptance scope needs confirmation."
        if not reminder:
            reminder = {
                InfrastructureState.NOT_ACCEPTED: (
                    "Infrastructure supplementary agreement is not accepted."
                ),
                InfrastructureState.NEW_REVISION: (
                    "A new infrastructure supplementary agreement revision is available."
                ),
                InfrastructureState.UNAVAILABLE: (
                    "Infrastructure supplementary verification is unavailable."
                ),
            }.get(infrastructure.state, "")
        destination = reverse("portal-system-legal")
    elif context.get("nav_role") == "department":
        department = context["nav_department"]
        status = get_department_status(request=request, department_id=department.pk)
        if status.explicit_agpl_only:
            if status.supplementary_state and status.supplementary_state.value == "new_revision":
                reminder = (
                    "AGPL-only is selected. A new revision of the earlier supplementary "
                    "agreement is available."
                )
        elif not status.is_accepted:
            reminder = status.label + "."
        destination = reverse("portal-department-legal", args=(department.pk,))
    context.update(legal_reminder=reminder, legal_reminder_url=destination)
    return context
