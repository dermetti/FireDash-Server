# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Provider-independent, fresh report-recipient authorization."""

from dataclasses import dataclass, field
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import BooleanField, CharField, Func, Q, QuerySet, Value
from django.db.models.functions import Length, Lower

from apps.organizations.models import Department
from apps.outbound_mail.services import (
    DepartmentRecipientPolicyState,
    get_department_recipient_policy,
)
from apps.personnel.models import Person

_EDGE_WHITESPACE = "".join(
    character for character in map(chr, range(0x3001)) if character.isspace()
)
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
    from apps.privacy.operations import OperationalConsentError, operational_consent

    try:
        operational_consent(department).check(person, commander=True)
    except OperationalConsentError:
        raise ReportRecipientError("recipient_not_authorized") from None
    email = report_recipient_email(
        person=person, policy=get_department_recipient_policy(department=department)
    )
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


def authorized_report_recipient_records(department: Department) -> QuerySet[Person]:
    """Set-based read of current recipients for inventory filtering.

    Uses the same active/eligible, Django email and exact-domain requirements as
    delivery. It is an observational query, independent of delivery authorization.
    """
    email = "email"
    records = (
        Person.objects.filter(department=department, **_RECIPIENT_ELIGIBILITY, email__isnull=False)
        .alias(
            address_length=Length(email),
            local_part=RegexpReplace(email, Value(r"@[^@]*\Z"), Value("")),
            domain_part=Lower(RegexpReplace(email, Value(r"^.*@"), Value(""))),
        )
        .filter(address_length__lte=320, email__contains="@")
        .exclude(email__regex=f"^[{_EDGE_WHITESPACE}]|[{_EDGE_WHITESPACE}]\\Z")
        .filter(local_part__iregex=validate_email.user_regex.pattern)
    )
    policy = get_department_recipient_policy(department=department)
    if policy.restriction_enabled:
        return records.filter(
            domain_part__in=policy.approved_domains,
            domain_part__iregex=validate_email.domain_regex.pattern,
        ).exclude(email__regex=r"@.*@")

    literal = RegexpReplace("domain_part", Value(r"^\[|\]\Z"), Value(""), Value("g"))
    # PostgreSQL inet accepts abbreviated IPv4 input. Restrict its syntax to
    # what Django's IP validator accepts before checking validity.
    ipv4 = r"(?:0|[1-9][0-9]{0,2})(?:\.(?:0|[1-9][0-9]{0,2})){3}"
    records = records.alias(
        literal_length=Length(literal),
        valid_literal=Func(
            literal, Value("inet"), function="pg_input_is_valid", output_field=BooleanField()
        ),
    )
    return records.filter(
        Q(domain_part__in=validate_email.domain_allowlist)
        | Q(domain_part__iregex=validate_email.domain_regex.pattern)
        | (
            Q(domain_part__iregex=validate_email.literal_regex.pattern, valid_literal=True)
            & (
                Q(domain_part__regex=rf"^\[{ipv4}\]\Z")
                | Q(domain_part__contains=":", literal_length__lte=39)
            )
        )
    )
