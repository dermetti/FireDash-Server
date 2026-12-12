# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from apps.accounts.models import User
from apps.audit.services import record_event
from apps.authorization.services import require_department_admin
from apps.organizations.models import Department
from apps.privacy.models import PrivacyPolicy
from apps.privacy.validators import normalize_portal_email_domains, normalize_portal_url


def _read_policy(department: Department) -> PrivacyPolicy:
    policy = PrivacyPolicy.objects.filter(department=department).first()
    return policy if policy is not None else PrivacyPolicy(department=department)


def get_privacy_policy(*, actor, department: Department) -> PrivacyPolicy:
    """Return saved settings or unsaved disabled defaults for an authorized department."""
    require_department_admin(actor, department)
    return _read_policy(department)


@transaction.atomic
def update_privacy_policy(
    *,
    actor,
    department: Department,
    portal_enabled: bool = False,
    portal_email_domains: list[str] | tuple[str, ...] | None = None,
    portal_url: str | None = None,
    expect_personnel_consent: bool | None = None,
    expect_phonebook_consent: bool | None = None,
    expect_report_recipient_consent: bool | None = None,
) -> PrivacyPolicy:
    """Update draft settings only. Omitted values retain the persisted configuration."""
    require_department_admin(actor, department)
    # Share the Department-first lock order with administrator lifecycle changes.
    # This also serializes first writes and independent form submissions.
    locked_department = Department.objects.select_for_update().filter(pk=department.pk).first()
    if (
        locked_department is None
        or not User.objects.select_for_update().filter(pk=actor.pk, is_active=True).exists()
    ):
        raise PermissionDenied("Department administrator scope is required.")
    require_department_admin(actor, locked_department)

    if portal_enabled is not False:
        raise ValidationError("The privacy portal cannot be enabled yet.")
    changes: dict[str, bool | str | list[str]] = {}
    if portal_email_domains is not None:
        changes["portal_email_domains"] = normalize_portal_email_domains(portal_email_domains)
    if portal_url is not None:
        changes["portal_url"] = normalize_portal_url(portal_url)
    for field, expected in (
        ("expect_personnel_consent", expect_personnel_consent),
        ("expect_phonebook_consent", expect_phonebook_consent),
        ("expect_report_recipient_consent", expect_report_recipient_consent),
    ):
        if expected is not None:
            if not isinstance(expected, bool):
                raise ValidationError({field: "Enter a boolean consent expectation."})
            changes[field] = expected

    policy = _read_policy(locked_department)
    changed_fields = []
    for field, value in changes.items():
        if getattr(policy, field) != value:
            setattr(policy, field, value)
            changed_fields.append(field)
    if not changed_fields:
        return policy

    policy.updated_by_id = actor.pk
    policy.full_clean()
    policy.save()
    record_event(
        action="privacy.department_policy_changed",
        actor_user=actor,
        department=locked_department,
        target_type="privacy_policy",
        target_uuid=locked_department.id,
        metadata={f"{field}_changed": True for field in changed_fields},
    )
    return policy
