# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone

from apps.accounts.services import create_setup_token, permanently_deactivate_and_anonymize_user
from apps.audit.models import AuditEvent
from apps.audit.services import record_event
from apps.authorization.models import (
    ApiVersionCompatibilityPolicy,
    DepartmentManagedMailEligibility,
    DepartmentMembership,
    StationAdminAssignment,
    SystemRole,
    VehicleRescueGuidesConfiguration,
)
from apps.authorization.scopes import (
    active_department_ids,
    effective_department_admin_memberships,
    is_system_admin,
)
from apps.organizations.legal import current_infrastructure_status
from apps.organizations.models import (
    Department,
    InfrastructureDepartmentAssociation,
    Station,
    SystemImpressum,
    SystemPresentationPolicy,
)
from apps.organizations.presentation import (
    DEPARTMENT_LOCALE_CHOICES,
    DEPARTMENT_TIMEZONE_CHOICES,
)
from apps.tablets.versions import AppVersionError, parse_app_version
from deploy.lib.eula import EULAError
from deploy.lib.eula_status import read_acceptance_identity

OWN_DEPARTMENT_EVENTS = {
    "designate": "organization.own_department_designated",
    "remove": "organization.own_department_association_removed",
    "confirm": "organization.own_department_acceptance_scope_confirmed",
}


def own_department_scope_reference(department: Department) -> int | None:
    """Use the append-only association history to reject stale confirmation forms."""
    return (
        AuditEvent.objects.filter(
            department=department, action__in=OWN_DEPARTMENT_EVENTS.values()
        ).count()
        or None
    )


def require_system_admin(actor) -> None:
    if not is_system_admin(actor):
        raise PermissionDenied("System administrator role is required.")


def record_ambiguous_station_scope(request: HttpRequest, department: Department | None) -> None:
    record_event(
        action="authorization.station_admin_ambiguous_scope",
        request=request,
        actor_user=request.user,
        department=department,
        target_type="station_admin",
    )


@dataclass(frozen=True)
class DepartmentManagedMailEligibilityState:
    """Safe system-admin presentation of a department's managed-mail authority."""

    department: Department
    allowed: bool


def is_system_managed_mail_allowed(*, department: Department) -> bool:
    """Fail closed for absent, denied, or otherwise non-allowed state."""
    return DepartmentManagedMailEligibility.objects.filter(
        department_id=department.id, allowed=True
    ).exists()


def system_managed_mail_eligibility_states() -> list[DepartmentManagedMailEligibilityState]:
    """Return all department authorization states without leaking service configuration."""
    departments = list(Department.objects.order_by("name", "short_code", "id"))
    allowed_ids = set(
        DepartmentManagedMailEligibility.objects.filter(allowed=True).values_list(
            "department_id", flat=True
        )
    )
    return [
        DepartmentManagedMailEligibilityState(
            department=department, allowed=department.id in allowed_ids
        )
        for department in departments
    ]


@transaction.atomic
def set_system_managed_mail_eligibility(
    *, actor, department: Department, allowed: bool
) -> DepartmentManagedMailEligibility:
    """Grant or revoke one department's service authority, auditing real changes only."""
    require_system_admin(actor)
    eligibility_manager = DepartmentManagedMailEligibility.objects.select_for_update()
    eligibility, created = eligibility_manager.get_or_create(
        department=department,
        defaults={"allowed": allowed, "updated_by": actor},
    )
    if not created and eligibility.allowed == allowed:
        return eligibility
    if not created:
        eligibility.allowed = allowed
        eligibility.updated_by = actor
        eligibility.save(update_fields=("allowed", "updated_by", "updated_at"))
    record_event(
        action=(
            "authorization.department_managed_mail_eligibility_granted"
            if allowed
            else "authorization.department_managed_mail_eligibility_revoked"
        ),
        actor_user=actor,
        department=department,
        target_type="department_managed_mail_eligibility",
        target_uuid=eligibility.id,
        metadata={"allowed": allowed},
    )
    return eligibility


def grant_system_managed_mail_eligibility(
    *, actor, department: Department
) -> DepartmentManagedMailEligibility:
    return set_system_managed_mail_eligibility(actor=actor, department=department, allowed=True)


def revoke_system_managed_mail_eligibility(
    *, actor, department: Department
) -> DepartmentManagedMailEligibility:
    return set_system_managed_mail_eligibility(actor=actor, department=department, allowed=False)


def minimum_supported_app_version(*, api_major: int):
    """Return the configured minimum for a server-selected API generation."""
    policy = (
        ApiVersionCompatibilityPolicy.objects.filter(api_major=api_major)
        .only("minimum_app_version")
        .first()
    )
    return (
        None
        if policy is None or policy.minimum_app_version is None
        else parse_app_version(policy.minimum_app_version)
    )


@transaction.atomic
def set_api_version_compatibility_policy(
    *, actor, api_major: int, minimum_app_version: str | None
) -> ApiVersionCompatibilityPolicy:
    require_system_admin(actor)
    if api_major < 1:
        raise ValueError("API major must be positive.")
    normalized = None
    if minimum_app_version:
        try:
            normalized = str(parse_app_version(minimum_app_version))
        except AppVersionError as error:
            raise ValueError(str(error)) from error
    policy, created = ApiVersionCompatibilityPolicy.objects.select_for_update().get_or_create(
        api_major=api_major,
        defaults={"minimum_app_version": normalized, "updated_by": actor},
    )
    old_value = policy.minimum_app_version
    policy.minimum_app_version = normalized
    policy.updated_by = actor
    policy.save(update_fields=("minimum_app_version", "updated_by", "updated_at"))
    if created or old_value != normalized:
        record_event(
            action="api_compatibility_policy.updated",
            actor_user=actor,
            target_type="api_version_compatibility_policy",
            target_uuid=None,
            metadata={"api_major": api_major, "old_minimum": old_value, "new_minimum": normalized},
        )
    return policy


def vehicle_rescue_guides_capability() -> dict[str, str]:
    """Return the required current tablet capability from the singleton configuration."""
    configuration, _ = VehicleRescueGuidesConfiguration.objects.get_or_create(singleton=True)
    # Database checks fix provider/mode, while model validation also fails
    # closed if a persisted URL was written outside this service boundary.
    configuration.full_clean()
    return {
        "provider": configuration.provider,
        "mode": configuration.mode,
        "web_url": configuration.web_url,
    }


@transaction.atomic
def set_vehicle_rescue_guides_web_url(*, actor, web_url: str) -> VehicleRescueGuidesConfiguration:
    """Set the global Euro RESCUE URL and invalidate tablet manifests only."""
    require_system_admin(actor)
    configuration, _ = VehicleRescueGuidesConfiguration.objects.select_for_update().get_or_create(
        singleton=True
    )
    configuration.full_clean()
    old_url = configuration.web_url
    if old_url == web_url:
        return configuration
    configuration.web_url = web_url
    configuration.updated_by = actor
    configuration.full_clean()
    configuration.save(update_fields=("web_url", "updated_by", "updated_at"))

    # This is configuration delivery, not publication lifecycle work.  The
    # next authenticated manifest request coalesces the replacement per installation.
    from apps.publications.manifests import invalidate_signed_manifests

    invalidate_signed_manifests(reason="Vehicle Rescue Guides configuration changed.")
    record_event(
        action="vehicle_rescue_guides_configuration.updated",
        actor_user=actor,
        target_type="vehicle_rescue_guides_configuration",
        target_uuid=configuration.id,
        metadata={"old_web_url": old_url, "new_web_url": web_url},
    )
    return configuration


def classify_system_admin_state(roles: list[Any]) -> str:
    """Classify bootstrap system-administrator state from active SystemRole rows.

    Ambiguity (more than one active role) always wins over active/inactive.
    """
    if len(roles) == 0:
        return "none"
    if len(roles) > 1:
        return "multiple"
    return "active" if roles[0].user.is_active else "inactive"


def require_publication_scope(actor, *, department, station, dataset_type_code):
    """File-library capability does not confer general publication administration."""
    from apps.publications.registry import get_dataset_definition

    if get_dataset_definition(dataset_type_code).scope == "system":
        if department is not None or station is not None:
            raise PermissionDenied("Invalid system publication scope.")
        require_system_admin(actor)
        return
    if dataset_type_code == "station_files":
        if department is None or station is None or station.department_id != department.id:
            raise PermissionDenied("Station does not belong to this department.")
        # Central Publications manages the owning department's publication lifecycle,
        # including scopes whose station source is no longer operational.
        if not is_system_admin(actor) and department.id in active_department_ids(actor):
            require_department_admin(actor, department)
            return
    if dataset_type_code in {"department_files", "station_files"}:
        from apps.file_library.services import require_scope

        require_scope(
            actor,
            department_id=department.id if dataset_type_code == "department_files" else None,
            station_id=station.id if dataset_type_code == "station_files" and station else None,
        )
    else:
        require_department_admin(actor, department)


def require_department_admin(actor, department: Department | None) -> None:
    if (
        department is None
        or department.status != Department.Status.ACTIVE
        or department.id not in active_department_ids(actor)
    ):
        raise PermissionDenied("Department administrator scope is required.")


@transaction.atomic
def set_department_tablet_lease(
    *, actor, department: Department, tablet_lease_days: int
) -> Department:
    """Persist the existing per-department lease setting with an audit trail."""
    require_department_admin(actor, department)
    if tablet_lease_days < 3 or tablet_lease_days > 365:
        raise ValueError("Tablet lease duration must be between 3 and 365 days.")
    department = Department.objects.select_for_update().get(pk=department.pk)
    old_value = department.tablet_lease_days
    if old_value == tablet_lease_days:
        return department
    department.tablet_lease_days = tablet_lease_days
    department.save(update_fields=("tablet_lease_days",))
    record_event(
        action="authorization.department_tablet_lease_changed",
        actor_user=actor,
        department=department,
        target_type="department",
        target_uuid=department.id,
        metadata={"old_days": old_value, "new_days": tablet_lease_days},
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
    return department


@transaction.atomic
def set_department_tablet_asset_number_policy(
    *, actor, department: Department, auto_enabled: bool, prefix: str, width: int
) -> Department:
    """Update the Department-owned Tablet asset-number formatting policy.

    The persistent numeric sequence is intentionally not an administrator-editable
    preference.  Changing the optional prefix or minimum width only affects future
    formatting and never resets or reinterprets previously allocated values.
    """
    require_department_admin(actor, department)
    prefix = prefix.strip()
    if width < 1 or width > 20:
        raise ValueError("Tablet asset-number width must be between 1 and 20 digits.")

    # Keep the policy structurally compatible with the canonical Tablet identifier
    # field.  Allocation separately verifies that future numeric growth still fits.
    from apps.tablets.models import Tablet

    asset_number_max_length = cast(int, Tablet._meta.get_field("asset_number").max_length)
    if len(prefix) + width > asset_number_max_length:
        raise ValueError(
            "The prefix and number width must fit within the Tablet asset-number length."
        )

    department = Department.objects.select_for_update().get(pk=department.pk)
    old_values: dict[str, str | int | bool | None] = {
        "auto_enabled": department.tablet_asset_number_auto_enabled,
        "prefix": department.tablet_asset_number_prefix,
        "width": department.tablet_asset_number_width,
    }
    new_values: dict[str, str | int | bool | None] = {
        "auto_enabled": auto_enabled,
        "prefix": prefix,
        "width": width,
    }
    if old_values == new_values:
        return department
    department.tablet_asset_number_auto_enabled = auto_enabled
    department.tablet_asset_number_prefix = prefix
    department.tablet_asset_number_width = width
    department.save(
        update_fields=(
            "tablet_asset_number_auto_enabled",
            "tablet_asset_number_prefix",
            "tablet_asset_number_width",
        )
    )
    record_event(
        action="authorization.department_tablet_asset_number_policy_changed",
        actor_user=actor,
        department=department,
        target_type="department",
        target_uuid=department.id,
        metadata={
            "old_auto_enabled": old_values["auto_enabled"],
            "new_auto_enabled": new_values["auto_enabled"],
            "old_prefix": old_values["prefix"],
            "new_prefix": new_values["prefix"],
            "old_width": old_values["width"],
            "new_width": new_values["width"],
        },
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
    return department


@transaction.atomic
def set_department_locale_time_policy(
    *, actor, department: Department, locale: str, timezone_name: str
) -> Department:
    """Update Department-local HTML presentation policy only.

    This deliberately does not activate a process-wide timezone or affect any
    protocol, signing, or security timestamp semantics.
    """
    require_department_admin(actor, department)
    supported_locales = {value for value, _ in DEPARTMENT_LOCALE_CHOICES}
    supported_timezones = {value for value, _ in DEPARTMENT_TIMEZONE_CHOICES}
    if locale not in supported_locales:
        raise ValueError("Unsupported Department locale.")
    if timezone_name not in supported_timezones:
        raise ValueError("Unsupported Department timezone.")
    department = Department.objects.select_for_update().get(pk=department.pk)
    old_values = {"locale": department.locale, "timezone": department.timezone}
    new_values = {"locale": locale, "timezone": timezone_name}
    if old_values == new_values:
        return department
    department.locale = locale
    department.timezone = timezone_name
    department.save(update_fields=("locale", "timezone"))
    record_event(
        action="authorization.department_locale_time_policy_changed",
        actor_user=actor,
        department=department,
        target_type="department",
        target_uuid=department.id,
        metadata={
            "old_locale": old_values["locale"],
            "new_locale": new_values["locale"],
            "old_timezone": old_values["timezone"],
            "new_timezone": new_values["timezone"],
        },
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
    return department


@transaction.atomic
def set_system_locale_time_policy(*, actor, locale: str, timezone_name: str) -> None:
    require_system_admin(actor)
    policy, _ = SystemPresentationPolicy.objects.select_for_update().get_or_create(pk=1)
    old_locale, old_timezone = policy.locale, policy.timezone
    if (locale, timezone_name) == (old_locale, old_timezone):
        return
    policy.locale = locale
    policy.timezone = timezone_name
    policy.clean_fields()
    policy.save(update_fields=("locale", "timezone"))
    record_event(
        action="authorization.system_locale_time_policy_changed",
        actor_user=actor,
        target_type="system_presentation_policy",
        target_uuid=None,
        metadata={
            "old_locale": old_locale,
            "new_locale": locale,
            "old_timezone": old_timezone,
            "new_timezone": timezone_name,
        },
    )


@transaction.atomic
def set_system_impressum(*, actor, configuration: SystemImpressum) -> None:
    require_system_admin(actor)
    configuration.validate_active_fields()
    current, _ = SystemImpressum.objects.select_for_update().get_or_create(pk=1)
    updates = {
        field: getattr(configuration, field)
        for field in ("mode", *configuration.active_content_fields)
        if getattr(configuration, field) != getattr(current, field)
    }
    if not updates:
        return
    old_mode = current.mode
    for field, value in updates.items():
        setattr(current, field, value)
    current.save(update_fields=updates)
    record_event(
        action="authorization.system_impressum_changed",
        actor_user=actor,
        target_type="system_impressum",
        metadata={"old_mode": old_mode, "new_mode": current.mode},
    )


@transaction.atomic
def create_department(
    *, actor, name: str, short_code: str, is_own_department: bool = False
) -> Department:
    require_system_admin(actor)
    department = Department.objects.create(
        name=name.strip(), short_code=short_code.strip(), created_by=actor
    )
    from apps.organizations.models import DepartmentLegalDecision

    DepartmentLegalDecision.objects.create(department=department, onboarding_required=True)
    record_event(
        action="organization.department_created",
        actor_user=actor,
        department=department,
        target_type="department",
        target_uuid=department.id,
    )
    if is_own_department:
        change_own_department(actor=actor, department=department, action="designate")
    return department


@transaction.atomic
def change_own_department(
    *,
    actor,
    department: Department,
    action: str,
    acceptance_id: UUID | None = None,
    scope_reference: int | None = None,
) -> None:
    require_system_admin(actor)
    association, _ = InfrastructureDepartmentAssociation.objects.select_for_update().get_or_create(
        pk=1
    )
    if action == "designate":
        if association.department_id is not None:
            raise ValidationError(
                "An own department is already designated. Remove that association first."
            )
        association.department = department
    elif action == "remove":
        if association.department_id != department.pk:
            raise ValidationError("This department is no longer designated.")
        association.department = None
        association.confirmed_acceptance_id = None
    elif action == "confirm":
        if association.department_id != department.pk:
            raise ValidationError("This department is no longer designated.")
        status = current_infrastructure_status()
        if (
            status.acceptance is None
            or acceptance_id is None
            or status.applicable_acceptance_id != acceptance_id
        ):
            raise ValidationError(
                "The applicable infrastructure acceptance changed. Review it again.",
                code="infrastructure_acceptance_changed",
            )
        if scope_reference != own_department_scope_reference(department):
            raise ValidationError(
                "The own-department association changed. Review it again.",
                code="infrastructure_association_changed",
            )
        try:
            read_acceptance_identity(status.acceptance)
        except (OSError, EULAError, KeyError):
            raise ValidationError(
                "The recorded acceptance identity could not be validated. Review it again.",
                code="infrastructure_identity_unavailable",
            ) from None
        if association.confirmed_acceptance_id == acceptance_id:
            return
        association.confirmed_acceptance_id = acceptance_id
    else:
        raise ValueError("Unsupported own department action")
    association.save(update_fields=("department", "confirmed_acceptance_id"))
    record_event(
        action=OWN_DEPARTMENT_EVENTS[action],
        actor_user=actor,
        department=department,
        target_type="department",
        target_uuid=department.id,
        metadata={"acceptance_id": str(acceptance_id)} if action == "confirm" else {},
    )


@transaction.atomic
def change_department_status(*, actor, department: Department, status: str) -> Department:
    require_system_admin(actor)
    if status not in Department.Status.values:
        raise ValueError("Invalid department status.")
    from apps.file_library.locking import lock_department_sources
    from apps.report_transfer.transfers import revoke_transfers

    lock_department_sources(department.pk)
    department.status = status
    department.save(update_fields=("status",))
    if status != Department.Status.ACTIVE:
        from apps.file_library.services import revoke_department_temporary_accesses

        revoke_transfers(installation__tablet__department=department)
        revoke_department_temporary_accesses(department=department, actor=actor)
    record_event(
        action="organization.department_status_changed",
        actor_user=actor,
        department=department,
        target_type="department",
        target_uuid=department.id,
    )
    return department


@transaction.atomic
def provision_department_admin(
    *, actor, department: Department, email: str, display_name: str
) -> str:
    department = Department.objects.select_for_update().get(pk=department.pk)
    system_actor = is_system_admin(actor)
    if system_actor:
        if department.status != Department.Status.ACTIVE:
            raise PermissionDenied("Department must be operational before administrator bootstrap.")
        if effective_department_admin_memberships(department).exists():
            raise PermissionDenied("System administrators may only bootstrap orphaned departments.")
    elif department.id not in active_department_ids(actor):
        raise PermissionDenied("Department administrator scope is required.")
    had_prior_authority = DepartmentMembership.objects.filter(department=department).exists()
    token, raw_token = create_setup_token(actor=actor, email=email, display_name=display_name)
    DepartmentMembership.objects.create(user=token.user, department=department, created_by=actor)
    record_event(
        action=(
            "authorization.department_admin_orphan_recovered"
            if system_actor and had_prior_authority
            else "authorization.department_admin_bootstrapped"
            if system_actor
            else "authorization.department_admin_provisioned"
        ),
        actor_user=actor,
        department=department,
        target_type="user",
        target_uuid=token.user.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
    return raw_token


@transaction.atomic
def provision_station_admin(*, actor, station: Station, email: str, display_name: str) -> str:
    department = _locked_department(station.department_id)
    station = Station.objects.select_for_update().get(pk=station.pk)
    _require_tenant_lifecycle_actor(actor, department)
    if not station.active or station.department_id != department.pk:
        raise PermissionDenied("Station must be active and belong to the department.")
    token, raw_token = create_setup_token(actor=actor, email=email, display_name=display_name)
    StationAdminAssignment.objects.create(user=token.user, station=station, created_by=actor)
    record_event(
        action="authorization.station_admin_provisioned",
        actor_user=actor,
        department=station.department,
        station=station,
        target_type="user",
        target_uuid=token.user.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
    return raw_token


@transaction.atomic
def _locked_membership(membership: DepartmentMembership) -> DepartmentMembership:
    return (
        DepartmentMembership.objects.select_for_update()
        .select_related("user", "department")
        .get(pk=membership.pk)
    )


def _locked_department(department_id) -> Department:
    return Department.objects.select_for_update().get(pk=department_id)


def _locked_user(user):
    # The stable account row serializes transitions even when no authority row
    # exists yet, and across grants for different stations/departments.
    return get_user_model().objects.select_for_update().get(pk=user.pk)


def _require_target_eligibility(*, user, department, station=None, excluding=None) -> None:
    if SystemRole.objects.filter(user=user, active=True).exists():
        raise PermissionDenied("System Administrator accounts cannot receive tenant authority.")
    memberships = DepartmentMembership.objects.filter(user=user, status__in=("ACTIVE", "SUSPENDED"))
    assignments = StationAdminAssignment.objects.filter(
        user=user, status__in=("ACTIVE", "SUSPENDED")
    )
    if station is not None:
        if not station.active or station.department_id != department.pk:
            raise PermissionDenied("Station must be active and belong to the department.")
        if excluding is not None:
            assignments = assignments.exclude(pk=excluding)
        if memberships.exists() or assignments.exclude(station=station).exists():
            raise PermissionDenied("Target account has conflicting administrator authority.")
        if assignments.filter(status="SUSPENDED").exists():
            raise PermissionDenied("Suspended authority must be explicitly reinstated.")
        if not (
            DepartmentMembership.objects.filter(user=user, department=department).exists()
            or StationAdminAssignment.objects.filter(
                user=user, station__department=department
            ).exists()
        ):
            raise PermissionDenied("Target account has no relationship to this department.")
    else:
        if excluding is not None:
            memberships = memberships.exclude(pk=excluding)
        if memberships.exists() or assignments.exists():
            raise PermissionDenied("Target account has conflicting administrator authority.")


def _require_tenant_lifecycle_actor(actor, department: Department) -> None:
    """Lifecycle administration belongs to the tenant, never the SaaS operator."""
    if is_system_admin(actor):
        raise PermissionDenied(
            "System administrators may not manage tenant administrator lifecycle."
        )
    require_department_admin(actor, department)


def _prevent_last_effective_admin_removal(
    *, department: Department, membership: DepartmentMembership
) -> None:
    if membership.status != DepartmentMembership.Status.ACTIVE:
        return
    effective = effective_department_admin_memberships(department).select_for_update()
    if not effective.filter(pk=membership.pk).exists():
        return
    if effective.count() <= 1:
        raise ValueError(
            "An operational department must retain one effective Department Administrator."
        )


@transaction.atomic
def suspend_department_admin(*, actor, membership: DepartmentMembership) -> None:
    department = _locked_department(membership.department_id)
    _locked_user(membership.user)
    membership = _locked_membership(membership)
    _require_tenant_lifecycle_actor(actor, department)
    if membership.status != DepartmentMembership.Status.ACTIVE:
        raise ValueError("Only an active Department Administrator can be suspended.")
    _prevent_last_effective_admin_removal(department=department, membership=membership)
    membership.status = DepartmentMembership.Status.SUSPENDED
    membership.suspended_at = timezone.now()
    membership.suspended_by = actor
    membership.save(update_fields=("status", "suspended_at", "suspended_by"))
    from apps.file_library.services import revoke_temporary_access_for_user

    revoke_temporary_access_for_user(user=membership.user, actor=actor)
    record_event(
        action="authorization.department_admin_suspended",
        actor_user=actor,
        department=department,
        target_type="department_membership",
        target_uuid=membership.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")


@transaction.atomic
def reinstate_department_admin(*, actor, membership: DepartmentMembership) -> None:
    department = _locked_department(membership.department_id)
    _locked_user(membership.user)
    membership = _locked_membership(membership)
    _require_tenant_lifecycle_actor(actor, department)
    if membership.status != DepartmentMembership.Status.SUSPENDED:
        raise ValueError("Only a suspended Department Administrator can be reinstated.")
    _require_target_eligibility(
        user=membership.user, department=department, excluding=membership.pk
    )
    if (
        DepartmentMembership.objects.filter(
            user=membership.user,
            role=membership.role,
            status=DepartmentMembership.Status.ACTIVE,
        )
        .exclude(pk=membership.pk)
        .exists()
    ):
        raise ValueError("This account already actively administers a department.")
    membership.status = DepartmentMembership.Status.ACTIVE
    membership.save(update_fields=("status",))
    record_event(
        action="authorization.department_admin_reinstated",
        actor_user=actor,
        department=department,
        target_type="department_membership",
        target_uuid=membership.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")


@transaction.atomic
def revoke_department_admin(*, actor, membership: DepartmentMembership) -> None:
    department = _locked_department(membership.department_id)
    _locked_user(membership.user)
    membership = _locked_membership(membership)
    _require_tenant_lifecycle_actor(actor, department)
    if membership.status not in (
        DepartmentMembership.Status.ACTIVE,
        DepartmentMembership.Status.SUSPENDED,
    ):
        raise ValueError(
            "Only active or suspended Department Administrator authority can be revoked."
        )
    _prevent_last_effective_admin_removal(department=department, membership=membership)
    membership.status = DepartmentMembership.Status.REVOKED
    membership.revoked_at = timezone.now()
    membership.revoked_by = actor
    membership.save(update_fields=("status", "revoked_at", "revoked_by"))
    from apps.file_library.services import revoke_temporary_access_for_user

    revoke_temporary_access_for_user(user=membership.user, actor=actor)
    record_event(
        action="authorization.department_admin_revoked",
        actor_user=actor,
        department=membership.department,
        target_type="department_membership",
        target_uuid=membership.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")


@transaction.atomic
def revoke_station_admin(
    *, actor, assignment: StationAdminAssignment, revoke_actor_access: bool = True
) -> None:
    department = _locked_department(assignment.station.department_id)
    _locked_user(assignment.user)
    assignment = (
        StationAdminAssignment.objects.select_for_update()
        .select_related("station__department")
        .get(pk=assignment.pk)
    )
    _require_tenant_lifecycle_actor(actor, department)
    if assignment.status not in (
        StationAdminAssignment.Status.ACTIVE,
        StationAdminAssignment.Status.SUSPENDED,
    ):
        raise ValueError("Only active or suspended Station Administrator authority can be revoked.")
    assignment.status = StationAdminAssignment.Status.REVOKED
    assignment.revoked_at = timezone.now()
    assignment.revoked_by = actor
    assignment.save(update_fields=("status", "revoked_at", "revoked_by"))
    record_event(
        action="authorization.station_admin_revoked",
        actor_user=actor,
        department=assignment.station.department,
        station=assignment.station,
        target_type="station_admin_assignment",
        target_uuid=assignment.id,
    )
    from apps.file_library.services import revoke_temporary_access

    if revoke_actor_access:
        revoke_temporary_access(actor=actor, reason="department_mutation")


@transaction.atomic
def suspend_station_admin(*, actor, assignment: StationAdminAssignment) -> None:
    department = _locked_department(assignment.station.department_id)
    _locked_user(assignment.user)
    assignment = (
        StationAdminAssignment.objects.select_for_update()
        .select_related("station__department")
        .get(pk=assignment.pk)
    )
    _require_tenant_lifecycle_actor(actor, department)
    if assignment.status != StationAdminAssignment.Status.ACTIVE:
        raise ValueError("Only an active Station Administrator can be suspended.")
    assignment.status = StationAdminAssignment.Status.SUSPENDED
    assignment.suspended_at = timezone.now()
    assignment.suspended_by = actor
    assignment.save(update_fields=("status", "suspended_at", "suspended_by"))
    record_event(
        action="authorization.station_admin_suspended",
        actor_user=actor,
        department=assignment.station.department,
        station=assignment.station,
        target_type="station_admin_assignment",
        target_uuid=assignment.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")


@transaction.atomic
def reinstate_station_admin(*, actor, assignment: StationAdminAssignment) -> None:
    department = _locked_department(assignment.station.department_id)
    _locked_user(assignment.user)
    assignment = (
        StationAdminAssignment.objects.select_for_update()
        .select_related("station__department")
        .get(pk=assignment.pk)
    )
    _require_tenant_lifecycle_actor(actor, department)
    if assignment.status != StationAdminAssignment.Status.SUSPENDED:
        raise ValueError("Only a suspended Station Administrator can be reinstated.")
    station = Station.objects.select_for_update().get(pk=assignment.station_id)
    _require_target_eligibility(
        user=assignment.user, department=department, station=station, excluding=assignment.pk
    )
    if (
        StationAdminAssignment.objects.filter(
            user=assignment.user,
            station=assignment.station,
            status=StationAdminAssignment.Status.ACTIVE,
        )
        .exclude(pk=assignment.pk)
        .exists()
    ):
        raise ValueError("This account already has active authority for this station.")
    assignment.status = StationAdminAssignment.Status.ACTIVE
    assignment.save(update_fields=("status",))
    record_event(
        action="authorization.station_admin_reinstated",
        actor_user=actor,
        department=assignment.station.department,
        station=assignment.station,
        target_type="station_admin_assignment",
        target_uuid=assignment.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")


@transaction.atomic
def grant_station_admin(*, actor, user, station: Station) -> StationAdminAssignment:
    department = _locked_department(station.department_id)
    user = _locked_user(user)
    station = Station.objects.select_for_update().get(pk=station.pk)
    _require_tenant_lifecycle_actor(actor, department)
    _require_target_eligibility(user=user, department=department, station=station)
    assignment, created = StationAdminAssignment.objects.get_or_create(
        user=user,
        station=station,
        status=StationAdminAssignment.Status.ACTIVE,
        defaults={"created_by": actor},
    )
    if not created:
        return assignment
    record_event(
        action="authorization.station_admin_granted",
        actor_user=actor,
        department=station.department,
        station=station,
        target_type="station_admin_assignment",
        target_uuid=assignment.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
    return assignment


@transaction.atomic
def permanently_remove_administrator(*, actor, user, department: Department) -> None:
    """Revoke tenant authority and anonymize the retained historical account."""
    department = Department.objects.select_for_update().get(pk=department.pk)
    user = _locked_user(user)
    _require_tenant_lifecycle_actor(actor, department)
    if SystemRole.objects.filter(user=user, active=True).exists():
        raise ValueError(
            "A System Administrator cannot be permanently removed from tenant administration."
        )
    memberships = list(
        DepartmentMembership.objects.select_for_update().filter(user=user, department=department)
    )
    assignments = list(
        StationAdminAssignment.objects.select_for_update().filter(
            user=user, station__department=department
        )
    )
    if not memberships and not assignments:
        raise ValueError("User has no administrator authority in this department.")
    if (
        DepartmentMembership.objects.filter(user=user, status__in=("ACTIVE", "SUSPENDED"))
        .exclude(department=department)
        .exists()
        or StationAdminAssignment.objects.filter(user=user, status__in=("ACTIVE", "SUSPENDED"))
        .exclude(station__department=department)
        .exists()
    ):
        raise ValueError(
            "Administrator has authority outside this department and cannot be permanently "
            "removed here."
        )
    for membership in memberships:
        _prevent_last_effective_admin_removal(department=department, membership=membership)
        if membership.status != DepartmentMembership.Status.REVOKED:
            membership.status = DepartmentMembership.Status.REVOKED
            membership.revoked_at = timezone.now()
            membership.revoked_by = actor
            membership.save(update_fields=("status", "revoked_at", "revoked_by"))
    for assignment in assignments:
        if assignment.status != StationAdminAssignment.Status.REVOKED:
            assignment.status = StationAdminAssignment.Status.REVOKED
            assignment.revoked_at = timezone.now()
            assignment.revoked_by = actor
            assignment.save(update_fields=("status", "revoked_at", "revoked_by"))
    from apps.file_library.services import revoke_temporary_access_for_user

    revoke_temporary_access_for_user(user=user, actor=actor)
    permanently_deactivate_and_anonymize_user(user=user)
    record_event(
        action="authorization.administrator_permanently_removed",
        actor_user=actor,
        department=department,
        target_type="user",
        target_uuid=user.id,
        metadata={
            "department_authority_count": len(memberships),
            "station_authority_count": len(assignments),
            "station_id": str(assignments[0].station_id) if len(assignments) == 1 else None,
        },
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
