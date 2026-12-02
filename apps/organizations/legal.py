# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Local legal status and scope for system administration."""

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import cast
from uuid import UUID

from django.conf import settings
from django.http import HttpRequest

from apps.organizations.models import (
    Department,
    DepartmentAcceptance,
    DepartmentLegalDecision,
    InfrastructureDepartmentAssociation,
)
from deploy.lib.eula import EULAError, agreement_identity_bytes, read_release_inputs, sha256
from deploy.lib.eula_status import InfrastructureState, InfrastructureStatus, infrastructure_status


def current_infrastructure_status() -> InfrastructureStatus:
    return infrastructure_status(settings.BASE_DIR / "legal")


def request_infrastructure_status(request: HttpRequest) -> InfrastructureStatus:
    if "_firedash_infrastructure_status" not in request.__dict__:
        request.__dict__["_firedash_infrastructure_status"] = current_infrastructure_status()
    return cast(InfrastructureStatus, request.__dict__["_firedash_infrastructure_status"])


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
    AGPL_ONLY = "agpl_only"


@dataclass(frozen=True)
class DepartmentLegalStatus:
    is_own_department: bool
    state: DepartmentAcceptanceState
    version: str | None = None
    revision: int | None = None
    accepted_at: datetime | None = None
    acceptance_source: str | None = None
    acceptance_id: UUID | None = None
    explicit_agpl_only: bool = False
    supplementary_state: DepartmentAcceptanceState | None = None

    @property
    def is_accepted(self) -> bool:
        return (self.supplementary_state or self.state) is DepartmentAcceptanceState.ACCEPTED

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
            DepartmentAcceptanceState.AGPL_ONLY: (
                "AGPLv3 with applicable Section 7 terms, without the supplementary EULA"
            ),
        }[self.state]

    @property
    def supplementary_label(self) -> str:
        """Present contractual applicability separately from an explicit AGPL choice."""
        if self.supplementary_state is not None:
            return replace(self, state=self.supplementary_state).label
        return self.label

    @property
    def eula_state(self) -> DepartmentAcceptanceState:
        return self.supplementary_state or self.state

    @property
    def semantic_color(self) -> str:
        if self.is_accepted:
            return "success"
        if self.state is DepartmentAcceptanceState.NOT_ACCEPTED:
            return "secondary"
        return "warning-emphasis"


def _infrastructure_department_status(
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
                "infrastructure",
                acceptance_id,
            )
        return DepartmentLegalStatus(True, DepartmentAcceptanceState.UNCONFIRMED_SCOPE)
    if status.state is InfrastructureState.NEW_REVISION and status.acceptance is not None:
        if str(association.confirmed_acceptance_id) == status.acceptance.acceptance_id:
            return DepartmentLegalStatus(True, DepartmentAcceptanceState.NEW_REVISION)
    if status.state is InfrastructureState.UNAVAILABLE:
        return DepartmentLegalStatus(True, DepartmentAcceptanceState.UNAVAILABLE)
    return DepartmentLegalStatus(True, DepartmentAcceptanceState.NOT_ACCEPTED)


# No representative details or document bytes are loaded for ordinary status rendering.
ACCEPTANCE_STATUS_FIELDS = (
    "id",
    "department_id",
    "agreement_version",
    "agreement_revision",
    "provider_revision",
    "effective_date",
    "authoritative_language",
    "presentation_language",
    "german_sha256",
    "english_sha256",
    "agreement_set_sha256",
    "manifest_sha256",
    "public_key_sha256",
    "payload_sha256",
    "accepted_at",
    "method",
    "evidence_schema",
    "authority_confirmed",
    "annex_a_confirmed",
    "final_confirmed",
)


def _independent_state(record: DepartmentAcceptance) -> DepartmentAcceptanceState:
    import re

    from django.utils import timezone

    try:
        manifest, raw, key, _ = read_release_inputs(settings.BASE_DIR / "legal")
        if (
            manifest.status != "approved"
            or manifest.effective_date > timezone.now().date().isoformat()
            or not record.authority_confirmed
            or not record.annex_a_confirmed
            or not record.final_confirmed
            or record.method != "web"
            or record.evidence_schema != 1
            or record.authoritative_language != "de"
            or record.presentation_language not in ("de", "en")
            or record.accepted_at > timezone.now()
            or any(
                not re.fullmatch(r"[0-9a-f]{64}", value)
                for value in (
                    record.german_sha256,
                    record.english_sha256,
                    record.agreement_set_sha256,
                    record.payload_sha256,
                    record.manifest_sha256,
                    record.public_key_sha256,
                )
            )
        ):
            return DepartmentAcceptanceState.UNAVAILABLE
        if (record.agreement_version, record.agreement_revision, record.provider_revision) != (
            manifest.agreement_version,
            manifest.agreement_revision,
            manifest.provider_revision,
        ):
            return DepartmentAcceptanceState.NEW_REVISION
        canonical = agreement_identity_bytes(
            record.agreement_version,
            record.agreement_revision,
            record.provider_revision,
            record.german_sha256,
            record.english_sha256,
        )
        if (
            record.manifest_sha256 != sha256(raw)
            or record.public_key_sha256 != sha256(key)
            or record.agreement_set_sha256 != sha256(canonical)
            or str(record.effective_date) != manifest.effective_date
        ):
            return DepartmentAcceptanceState.UNAVAILABLE
        return DepartmentAcceptanceState.ACCEPTED
    except (EULAError, OSError, ValueError, TypeError):
        return DepartmentAcceptanceState.UNAVAILABLE


def department_legal_status(
    department: Department,
    association: InfrastructureDepartmentAssociation | None,
    status: InfrastructureStatus,
    *,
    decision: DepartmentLegalDecision | None = None,
) -> DepartmentLegalStatus:
    infrastructure = _infrastructure_department_status(department, association, status)
    if decision is None:
        decision = DepartmentLegalDecision.objects.filter(department=department).first()
    if decision is None:
        return infrastructure
    if decision.mode not in DepartmentLegalDecision.Mode.values:
        return DepartmentLegalStatus(
            infrastructure.is_own_department, DepartmentAcceptanceState.UNAVAILABLE
        )
    result = infrastructure
    if decision.current_acceptance_id is not None:
        record = (
            DepartmentAcceptance.objects.only(*ACCEPTANCE_STATUS_FIELDS)
            .filter(pk=decision.current_acceptance_id, department=department)
            .first()
        )
        state = (
            _independent_state(record)
            if record is not None
            else DepartmentAcceptanceState.UNAVAILABLE
        )
        # The current independent record takes precedence; never search older evidence
        # or reinterpret a potentially conflicting legal organization from another source.
        result = DepartmentLegalStatus(infrastructure.is_own_department, state)
        if record is not None and state is DepartmentAcceptanceState.ACCEPTED:
            result = replace(
                result,
                version=record.agreement_version,
                revision=record.agreement_revision,
                accepted_at=record.accepted_at,
                acceptance_source="departmental_web",
                acceptance_id=record.id,
            )
    if decision.mode == "AGPL_ONLY":
        result = replace(
            result,
            state=DepartmentAcceptanceState.AGPL_ONLY,
            explicit_agpl_only=True,
            supplementary_state=result.state,
        )
    elif decision.mode == "SUPPLEMENTARY" and decision.current_acceptance_id is None:
        result = DepartmentLegalStatus(
            infrastructure.is_own_department, DepartmentAcceptanceState.UNAVAILABLE
        )
    return result
