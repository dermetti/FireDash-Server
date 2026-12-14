# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Provider-independent, fresh report-recipient authorization."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import CharField, Func, QuerySet

from apps.organizations.models import Department
from apps.outbound_mail.services import (
    DepartmentRecipientPolicyState,
    get_department_recipient_policy,
)
from apps.personnel.models import Person

_RECIPIENT_ELIGIBILITY = {
    "active": True,
    "lifecycle_status": Person.LifecycleStatus.ACTIVE,
    "incident_commander_eligible": True,
}


class RegexpReplace(Func):
    function = "regexp_replace"
    output_field = CharField()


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
            "email",
            "department_id",
            "privacy_subject_id",
            "first_name",
            "last_name",
        )
        .first()
    )
    if person is None:
        raise ReportRecipientError("recipient_not_authorized")
    from apps.privacy.operations import OperationalConsent

    email = report_recipient_email(
        person=person, policy=get_department_recipient_policy(department=department)
    )
    if not OperationalConsent(department, report_people=[person]).commander_allowed(person):
        raise ReportRecipientError("recipient_not_authorized")
    return AdmittedReportRecipient(personnel_id=person.id, email=email)


def report_recipient_email(*, person: Person, policy: DepartmentRecipientPolicyState) -> str:
    """Check a personnel record already loaded within the policy's department scope."""
    if any(getattr(person, field) != value for field, value in _RECIPIENT_ELIGIBILITY.items()):
        raise ReportRecipientError("recipient_not_authorized")
    email = _normalized_valid_email(person.email)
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


def _commander_records(department: Department) -> QuerySet[Person]:
    return Person.objects.filter(department=department, **_RECIPIENT_ELIGIBILITY)


def report_recipient_policy_changed_people(
    *,
    department: Department,
    previous: DepartmentRecipientPolicyState,
    current: DepartmentRecipientPolicyState,
) -> Iterator[UUID]:
    """Find potential publication changes before checking station fingerprints."""
    if not (previous.restriction_enabled or current.restriction_enabled):
        return
    addresses = (
        _commander_records(department)
        .exclude(email__isnull=True)
        .exclude(email="")
        .values_list("pk", "email")
    )
    for person_id, address in addresses.iterator():
        email = _normalized_valid_email(address)
        if email is not None and previous.allows(email) != current.allows(email):
            yield person_id


def authorized_report_recipient_records(department: Department) -> QuerySet[Person]:
    return report_recipient_inventory(department)[0]


def report_recipient_inventory(
    department: Department,
) -> tuple[QuerySet[Person], QuerySet[Person]]:
    """Evaluate the same policy in one batch, then filter and paginate in SQL."""
    from apps.privacy.operations import OperationalConsent

    records = _commander_records(department)
    candidates = list(
        records.exclude(email__isnull=True)
        .exclude(email="")
        .only(
            "email",
            "department",
            "first_name",
            "last_name",
            "privacy_subject",
            *_RECIPIENT_ELIGIBILITY,
        )
    )
    if not candidates:
        return records.none(), records.none()
    policy = get_department_recipient_policy(department=department)
    people = []
    for person in candidates:
        try:
            report_recipient_email(person=person, policy=policy)
        except ReportRecipientError:
            continue
        people.append(person)
    if not people:
        return records.none(), records.none()
    gate = OperationalConsent(department, report_people=people)
    allowed: list[UUID] = []
    blocked: list[UUID] = []
    for person in people:
        (allowed if gate.commander_allowed(person) else blocked).append(person.pk)
    return records.filter(pk__in=allowed), records.filter(pk__in=blocked)
