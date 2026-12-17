# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import uuid
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from apps.organizations.models import Department, Station
from apps.tablets.versions import validate_app_version

VEHICLE_RESCUE_GUIDES_DEFAULT_WEB_URL = "https://rescue.euroncap.com/"


def validate_vehicle_rescue_guides_web_url(value: str) -> None:
    """Accept only a canonicalizable, credential-free HTTPS web application URL."""
    if not value or value != value.strip() or not value.isascii():
        raise ValidationError("Vehicle Rescue Guides URL must be a non-empty ASCII HTTPS URL.")
    try:
        parsed = urlsplit(value)
        # Accessing port deliberately rejects malformed port syntax as well.
        _ = parsed.port
    except ValueError as error:
        raise ValidationError("Vehicle Rescue Guides URL is invalid.") from error
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValidationError(
            "Vehicle Rescue Guides URL must be absolute HTTPS without credentials."
        )


class ApiVersionCompatibilityPolicy(models.Model):
    """Global minimum FireDash app version for one server API generation."""

    api_major = models.PositiveSmallIntegerField(unique=True)
    minimum_app_version = models.CharField(
        max_length=64, null=True, blank=True, validators=[validate_app_version]
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="updated_api_version_compatibility_policies",
    )

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(api_major__gt=0), name="api_policy_positive_major")
        ]


class VehicleRescueGuidesConfiguration(models.Model):
    """The one system-owned Euro RESCUE web capability configuration."""

    class Provider(models.TextChoices):
        EURO_RESCUE = "euro_rescue", "Euro RESCUE"

    class Mode(models.TextChoices):
        WEB = "web", "Web"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    singleton = models.BooleanField(default=True, unique=True, editable=False)
    provider = models.CharField(
        max_length=32, choices=Provider.choices, default=Provider.EURO_RESCUE
    )
    mode = models.CharField(max_length=16, choices=Mode.choices, default=Mode.WEB)
    web_url = models.CharField(
        max_length=2048,
        default=VEHICLE_RESCUE_GUIDES_DEFAULT_WEB_URL,
        validators=[validate_vehicle_rescue_guides_web_url],
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="updated_vehicle_rescue_guides_configurations",
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(singleton=True), name="vehicle_rescue_guides_singleton"
            ),
            models.CheckConstraint(
                condition=Q(provider="euro_rescue"), name="vehicle_rescue_guides_provider"
            ),
            models.CheckConstraint(condition=Q(mode="web"), name="vehicle_rescue_guides_mode"),
        ]


class SystemRole(models.Model):
    class Role(models.TextChoices):
        SYSTEM_ADMIN = "SYSTEM_ADMIN", "System administrator"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="system_roles"
    )
    role = models.CharField(max_length=32, choices=Role.choices, default=Role.SYSTEM_ADMIN)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.PROTECT,
        related_name="created_system_roles",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("user", "role"), condition=Q(active=True), name="one_active_system_role"
            ),
            models.CheckConstraint(
                condition=Q(role="SYSTEM_ADMIN"), name="system_role_is_system_admin"
            ),
        ]


class DepartmentManagedMailEligibility(models.Model):
    """Explicit, fail-closed authority to use the system-managed mail service.

    This deliberately is not a DepartmentFeature: absent rows are denied here,
    unlike the default-enabled semantics of ordinary registered features.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.OneToOneField(
        Department,
        on_delete=models.PROTECT,
        related_name="managed_mail_eligibility",
    )
    allowed = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="updated_department_managed_mail_eligibilities",
    )

    class Meta:
        verbose_name = "department managed mail eligibility"
        verbose_name_plural = "department managed mail eligibilities"


class DepartmentMembership(models.Model):
    class Role(models.TextChoices):
        DEPARTMENT_ADMIN = "DEPARTMENT_ADMIN", "Department administrator"

    class Status(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        SUSPENDED = "SUSPENDED", "Suspended"
        REVOKED = "REVOKED", "Revoked"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="department_memberships"
    )
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="memberships")
    role = models.CharField(max_length=32, choices=Role.choices, default=Role.DEPARTMENT_ADMIN)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_department_memberships",
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="revoked_department_memberships",
    )
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspended_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="suspended_department_memberships",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("user", "department", "role"),
                condition=Q(status="ACTIVE"),
                name="one_active_department_role",
            ),
            models.UniqueConstraint(
                fields=("user", "role"),
                condition=Q(status="ACTIVE"),
                name="one_active_department_admin",
            ),
            models.CheckConstraint(
                condition=Q(role="DEPARTMENT_ADMIN"), name="membership_role_is_department_admin"
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        status__in=("ACTIVE", "SUSPENDED"),
                        revoked_at__isnull=True,
                        revoked_by__isnull=True,
                    )
                    | Q(status="REVOKED", revoked_at__isnull=False, revoked_by__isnull=False)
                ),
                name="department_membership_lifecycle_provenance",
            ),
        ]


class StationAdminAssignment(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        SUSPENDED = "SUSPENDED", "Suspended"
        REVOKED = "REVOKED", "Revoked"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="station_admin_assignments"
    )
    station = models.ForeignKey(Station, on_delete=models.PROTECT, related_name="admin_assignments")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_station_admin_assignments",
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    revocation_reason = models.CharField(max_length=40, blank=True, default="", editable=False)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="revoked_station_admin_assignments",
    )
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspended_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="suspended_station_admin_assignments",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("user", "station"),
                condition=Q(status="ACTIVE"),
                name="one_active_station_admin_assignment",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        status__in=("ACTIVE", "SUSPENDED"),
                        revocation_reason="",
                        revoked_at__isnull=True,
                        revoked_by__isnull=True,
                    )
                    | Q(
                        status="REVOKED",
                        revoked_at__isnull=False,
                        revoked_by__isnull=False,
                        revocation_reason="",
                    )
                    | Q(
                        status="REVOKED",
                        revoked_at__isnull=False,
                        revoked_by__isnull=True,
                        revocation_reason="legacy_redundant_department_scope",
                    )
                ),
                name="station_assignment_lifecycle_provenance",
            ),
        ]
