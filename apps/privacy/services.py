# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from uuid import UUID

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from apps.accounts.models import User
from apps.audit.services import record_event
from apps.authorization.services import require_department_admin
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department, Station
from apps.privacy.models import (
    ConsentDefinition,
    ConsentDefinitionVersion,
    PrivacyPolicy,
    PrivacySubject,
)
from apps.privacy.types import ConsentVersionChange, DataScope
from apps.privacy.validators import (
    normalize_consent_scopes,
    normalize_subject_email,
)


def _lock_department_admin(actor: User, department: Department) -> Department:
    require_department_admin(actor, department)
    # Administrator lifecycle changes take the Department lock first.
    locked_department = Department.objects.select_for_update().filter(pk=department.pk).first()
    if (
        locked_department is None
        or not User.objects.select_for_update().filter(pk=actor.pk, is_active=True).exists()
    ):
        raise PermissionDenied("Department administrator scope is required.")
    require_department_admin(actor, locked_department)
    return locked_department


def _read_policy(department: Department, *, lock: bool = False) -> PrivacyPolicy:
    policies = PrivacyPolicy.objects.filter(department=department)
    if lock:
        policies = policies.select_for_update(no_key=True)
    policy = policies.first()
    return policy if policy is not None else PrivacyPolicy(department=department)


def portal_is_enabled(department: Department) -> bool:
    """Use a policy joined by the caller when available."""
    try:
        return bool(department.privacy_policy.portal_enabled)
    except PrivacyPolicy.DoesNotExist:
        return False


def get_privacy_policy(*, actor, department: Department) -> PrivacyPolicy:
    """Return saved settings or unsaved disabled defaults for an authorized department."""
    require_department_admin(actor, department)
    return _read_policy(department)


RETENTION_SALT = "privacy-retention"


class RetentionConfirmationRequired(ValidationError):
    def __init__(self, old: int, new: int, count: int, token: str):
        super().__init__("Bestätigen Sie die kürzere Aufbewahrungsfrist.")
        self.old, self.new, self.count, self.token = old, new, count, token


@transaction.atomic
def update_privacy_policy(
    *,
    actor,
    department: Department,
    portal_enabled: bool = False,
    expect_personnel_consent: bool | None = None,
    expect_phonebook_consent: bool | None = None,
    expect_report_recipient_consent: bool | None = None,
    closed_evidence_retention_years: int | None = None,
    retention_token: str | None = None,
) -> PrivacyPolicy:
    """Update draft settings only. Omitted values retain the persisted configuration."""
    lock_department_sources(department.id)
    locked_department = _lock_department_admin(actor, department)

    if portal_enabled is not False:
        raise ValidationError("Verwenden Sie für die Aktivierung die separate Portalaktion.")
    changes: dict[str, bool | int] = {}
    for field, expected in (
        ("expect_personnel_consent", expect_personnel_consent),
        ("expect_phonebook_consent", expect_phonebook_consent),
        ("expect_report_recipient_consent", expect_report_recipient_consent),
    ):
        if expected is not None:
            if not isinstance(expected, bool):
                raise ValidationError({field: "Enter a boolean consent expectation."})
            changes[field] = expected

    policy = _read_policy(locked_department, lock=True)
    if closed_evidence_retention_years is not None:
        if (
            type(closed_evidence_retention_years) is not int
            or not 1 <= closed_evidence_retention_years <= 32767
        ):
            raise ValidationError(
                {"closed_evidence_retention_years": "Geben Sie eine gültige Anzahl Jahre ein."}
            )
        old = policy.closed_evidence_retention_years
        new = closed_evidence_retention_years
        if new < old or retention_token is not None:
            from apps.privacy.retention import newly_due_families

            count = newly_due_families(locked_department.id, old, new)
            state = [
                str(actor.pk),
                str(locked_department.id),
                old,
                new,
                count,
                str(policy.updated_at),
            ]
            if retention_token is None:
                raise RetentionConfirmationRequired(
                    old, new, count, signing.dumps(state, salt=RETENTION_SALT)
                )
            try:
                valid = signing.loads(retention_token, salt=RETENTION_SALT, max_age=600) == state
            except signing.BadSignature:
                valid = False
            if not valid or new >= old:
                raise ValidationError(
                    "Die Bestätigung ist ungültig oder abgelaufen. Prüfen Sie die Frist erneut."
                )
        changes["closed_evidence_retention_years"] = closed_evidence_retention_years
    changed_fields = []
    for field, value in changes.items():
        if getattr(policy, field) != value:
            setattr(policy, field, value)
            changed_fields.append(field)
    if not changed_fields:
        return policy

    policy.updated_by_id = actor.pk
    policy.full_clean(exclude={"portal_url", "portal_email_domains"})
    policy.save(update_fields=[*changed_fields, "updated_by", "updated_at"] if policy.pk else None)
    record_event(
        action="privacy.department_policy_changed",
        actor_user=actor,
        department=locked_department,
        target_type="privacy_policy",
        target_uuid=locked_department.id,
        metadata={f"{field}_changed": True for field in changed_fields},
    )
    return policy


@transaction.atomic
def create_privacy_subject(
    *,
    actor: User,
    department: Department,
    email: str,
    first_name: str = "",
    last_name: str = "",
    station: Station | None = None,
) -> PrivacySubject:
    require_department_admin(actor, department)
    lock_department_sources(department.id)
    department = _lock_department_admin(actor, department)
    email = normalize_subject_email(email)
    if (
        station is not None
        and not Station.objects.filter(pk=station.id, department=department).exists()
    ):
        raise ValidationError({"station": "Select a station in this department."})
    existing = PrivacySubject.objects.filter(department=department, email=email).first()
    if existing is not None:
        if existing.merged_into_id is not None:
            raise ValidationError({"email": "This email belongs to a retired privacy subject."})
        return existing
    return _insert_subject_locked(
        actor=actor,
        department=department,
        email=email,
        first_name=first_name,
        last_name=last_name,
        station=station,
    )


def _insert_subject_locked(
    *,
    actor: User,
    department: Department,
    email: str | None,
    first_name: str,
    last_name: str,
    station: Station | None,
) -> PrivacySubject:
    """Insert after authorization, source locking, station and ownership checks."""
    subject = PrivacySubject(
        department=department,
        email=email,
        first_name=first_name,
        last_name=last_name,
        station=station,
    )
    if email is None:
        # Only a reviewed operational group can start without a mailbox.
        # Keep normal creation and portal admission subject to the email guard.
        subject.full_clean(exclude={"email"}, validate_unique=False, validate_constraints=False)
        PrivacySubject.objects.bulk_create([subject])
    else:
        subject.save(force_insert=True)
    record_event(
        action="privacy.subject_created",
        actor_user=actor,
        department=department,
        target_type="privacy_subject",
        target_uuid=subject.id,
    )
    return subject


@transaction.atomic
def append_consent_definition_version(
    *,
    actor: User,
    department: Department,
    definition_id: UUID | None = None,
    change: ConsentVersionChange,
    title: str,
    markdown_body: str,
    accept_label: str,
    decline_label: str,
    scopes: list[DataScope] | tuple[DataScope, ...],
) -> ConsentDefinitionVersion:
    """Append immutable consent content with an explicitly classified purpose change."""
    department = _lock_department_admin(actor, department)
    if change not in ConsentVersionChange.values:
        raise ValidationError({"change": "Classify the change as editorial or semantic."})
    normalized_scopes = normalize_consent_scopes(scopes)
    definition: ConsentDefinition | None
    if definition_id is None:
        definition = ConsentDefinition.objects.create(department=department)
        previous = None
    else:
        definition = (
            ConsentDefinition.objects.select_for_update()
            .filter(pk=definition_id, department=department)
            .first()
        )
        if definition is None:
            raise PermissionDenied("Consent definition is unavailable in this department.")
        previous = definition.versions.order_by("-version_number").first()

    scopes_changed = previous is not None and previous.scopes != normalized_scopes
    if change == ConsentVersionChange.EDITORIAL and (previous is None or scopes_changed):
        raise ValidationError(
            {"change": "An initial version or changed scope mapping is semantic."}
        )
    version = ConsentDefinitionVersion.objects.create(
        definition=definition,
        version_number=previous.version_number + 1 if previous else 1,
        purpose_revision=(
            previous.purpose_revision + (change == ConsentVersionChange.SEMANTIC) if previous else 1
        ),
        title=title,
        markdown_body=markdown_body,
        accept_label=accept_label,
        decline_label=decline_label,
        scopes=normalized_scopes,
        created_by=actor,
    )
    record_event(
        action="privacy.consent_definition_version_created",
        actor_user=actor,
        department=department,
        target_type="consent_definition",
        target_uuid=definition.id,
        metadata={
            "version_number": version.version_number,
            "purpose_revision": version.purpose_revision,
            "change": change,
            "scopes_changed": scopes_changed,
        },
    )
    return version
