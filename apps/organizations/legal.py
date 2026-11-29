# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Local legal status and scope for system administration."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from django.conf import settings

from apps.organizations.models import Department, InfrastructureDepartmentAssociation
from deploy.lib.eula_status import InfrastructureState, InfrastructureStatus, infrastructure_status


def current_infrastructure_status() -> InfrastructureStatus:
    return infrastructure_status(settings.BASE_DIR / "legal")


def own_department_association() -> InfrastructureDepartmentAssociation | None:
    return (
        InfrastructureDepartmentAssociation.objects.select_related("department")
        .filter(pk=1)
        .first()
    )


class DepartmentAcceptanceState(StrEnum):
    ACCEPTED = "accepted"
    NOT_ACCEPTED = "not_accepted"
    NEW_REVISION = "new_revision"
    UNAVAILABLE = "verification_unavailable"
    UNCONFIRMED_SCOPE = "unconfirmed_scope"


@dataclass(frozen=True)
class DepartmentLegalStatus:
    is_own_department: bool
    state: DepartmentAcceptanceState
    version: str | None = None
    revision: int | None = None
    accepted_at: datetime | None = None

    @property
    def is_accepted(self) -> bool:
        return self.state is DepartmentAcceptanceState.ACCEPTED

    @property
    def can_confirm_scope(self) -> bool:
        return self.state is DepartmentAcceptanceState.UNCONFIRMED_SCOPE

    @property
    def label(self) -> str:
        return {
            DepartmentAcceptanceState.ACCEPTED: "Accepted",
            DepartmentAcceptanceState.NOT_ACCEPTED: "Not accepted",
            DepartmentAcceptanceState.NEW_REVISION: "New revision available",
            DepartmentAcceptanceState.UNAVAILABLE: "Verification unavailable",
            DepartmentAcceptanceState.UNCONFIRMED_SCOPE: "Acceptance scope needs confirmation",
        }[self.state]

    @property
    def semantic_color(self) -> str:
        if self.is_accepted:
            return "success"
        if self.state is DepartmentAcceptanceState.NOT_ACCEPTED:
            return "secondary"
        return "warning-emphasis"


def department_legal_status(
    department: Department,
    association: InfrastructureDepartmentAssociation | None,
    status: InfrastructureStatus,
) -> DepartmentLegalStatus:
    if association is None or association.department_id != department.pk:
        return DepartmentLegalStatus(False, DepartmentAcceptanceState.NOT_ACCEPTED)
    acceptance_id = status.applicable_acceptance_id
    if acceptance_id is not None and status.acceptance is not None:
        if association.confirmed_acceptance_id == acceptance_id:
            return DepartmentLegalStatus(
                True,
                DepartmentAcceptanceState.ACCEPTED,
                status.acceptance.agreement_version,
                status.acceptance.agreement_revision,
                datetime.fromisoformat(status.acceptance.accepted_at),
            )
        return DepartmentLegalStatus(True, DepartmentAcceptanceState.UNCONFIRMED_SCOPE)
    if status.state is InfrastructureState.NEW_REVISION and status.acceptance is not None:
        if str(association.confirmed_acceptance_id) == status.acceptance.acceptance_id:
            return DepartmentLegalStatus(True, DepartmentAcceptanceState.NEW_REVISION)
    if status.state is InfrastructureState.UNAVAILABLE:
        return DepartmentLegalStatus(True, DepartmentAcceptanceState.UNAVAILABLE)
    return DepartmentLegalStatus(True, DepartmentAcceptanceState.NOT_ACCEPTED)
