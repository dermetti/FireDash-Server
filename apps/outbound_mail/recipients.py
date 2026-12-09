# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Provider-independent, fresh report-recipient authorization."""

from dataclasses import dataclass, field
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from apps.organizations.models import Department
from apps.outbound_mail.services import (
    DepartmentRecipientPolicyState,
    get_department_recipient_policy,
)
from apps.personnel.models import Person


class ReportRecipientError(ValueError):
    """A stable, deliberately non-disclosing recipient-policy failure."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"Report recipient authorization failed ({code}).")


@dataclass(frozen=True, repr=False)
class AdmittedReportRecipient:
    """Current recipient resolution, with the email hidden from normal diagnostics."""

    personnel_id: UUID
    email: str = field(repr=False)

    def __repr__(self) -> str:
        return f"AdmittedReportRecipient(personnel_id={self.personnel_id!r}, email=<redacted>)"

    __str__ = __repr__


def resolve_report_recipient(
    *, department: Department, recipient_personnel_id: UUID
) -> AdmittedReportRecipient:
    """Fresh server-side recipient/policy authorization for report delivery."""
    # Scope in the lookup itself so a foreign UUID and an absent UUID have the
    # same public outcome.
    person = (
        Person.objects.filter(pk=recipient_personnel_id, department_id=department.id)
        .only(
            "id",
            "active",
            "lifecycle_status",
            "incident_commander_eligible",
            "incident_commander_email",
        )
        .first()
    )
    if person is None:
        raise ReportRecipientError("recipient_not_authorized")
    email = report_recipient_email(
        person=person, policy=get_department_recipient_policy(department=department)
    )
    return AdmittedReportRecipient(personnel_id=person.id, email=email)


def report_recipient_email(*, person: Person, policy: DepartmentRecipientPolicyState) -> str:
    """Check a personnel record already loaded within the policy's department scope."""
    if (
        not person.active
        or person.lifecycle_status != Person.LifecycleStatus.ACTIVE
        or not person.incident_commander_eligible
    ):
        raise ReportRecipientError("recipient_not_authorized")
    email = _normalized_valid_email(person.incident_commander_email)
    if email is None:
        raise ReportRecipientError("recipient_email_unavailable")
    if not policy.allows(email):
        raise ReportRecipientError("recipient_domain_not_allowed")
    return email


def _normalized_valid_email(value: str | None) -> str | None:
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    normalized = value.casefold()
    try:
        validate_email(normalized)
    except ValidationError:
        return None
    return normalized
