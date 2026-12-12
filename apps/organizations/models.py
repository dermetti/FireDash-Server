# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import uuid

from django.conf import settings
from django.core.validators import MaxLengthValidator, MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models.functions import Length
from django.db.models.lookups import GreaterThan, LessThanOrEqual

from apps.organizations.impressum import (
    validate_impressum_content,
    validate_impressum_email,
    validate_impressum_url,
)
from apps.organizations.presentation import (
    DEFAULT_DEPARTMENT_LOCALE,
    DEFAULT_DEPARTMENT_TIMEZONE,
    DEPARTMENT_LOCALE_CHOICES,
    DEPARTMENT_TIMEZONE_CHOICES,
)


class Department(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        SUSPENDED = "SUSPENDED", "Suspended"
        DEACTIVATED = "DEACTIVATED", "Deactivated"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    short_code = models.CharField(max_length=64)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    tablet_lease_days = models.PositiveSmallIntegerField(
        default=7, validators=[MinValueValidator(3)]
    )
    tablet_asset_number_auto_enabled = models.BooleanField(default=False)
    tablet_asset_number_prefix = models.CharField(max_length=128, blank=True, default="")
    tablet_asset_number_width = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(20)]
    )
    # This is the authoritative numeric allocator state.  It is deliberately
    # separate from the presentation prefix and zero-padding width.
    tablet_asset_number_sequence = models.PositiveBigIntegerField(default=0)
    locale = models.CharField(
        max_length=8,
        choices=DEPARTMENT_LOCALE_CHOICES,
        default=DEFAULT_DEPARTMENT_LOCALE,
    )
    timezone = models.CharField(
        max_length=64,
        choices=DEPARTMENT_TIMEZONE_CHOICES,
        default=DEFAULT_DEPARTMENT_TIMEZONE,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_departments",
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(tablet_lease_days__gte=3),
                name="department_tablet_lease_days_min",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    tablet_asset_number_width__gte=1,
                    tablet_asset_number_width__lte=20,
                ),
                name="department_tablet_asset_number_width_range",
            ),
            models.CheckConstraint(
                condition=models.Q(tablet_asset_number_sequence__gte=0),
                name="department_tablet_asset_number_sequence_nonnegative",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class SystemPresentationPolicy(models.Model):
    """The shared date and time display policy for system administration."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    locale = models.CharField(
        max_length=8, choices=DEPARTMENT_LOCALE_CHOICES, default=DEFAULT_DEPARTMENT_LOCALE
    )
    timezone = models.CharField(
        max_length=64, choices=DEPARTMENT_TIMEZONE_CHOICES, default=DEFAULT_DEPARTMENT_TIMEZONE
    )

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(id=1), name="one_system_presentation_policy")
        ]


class SystemImpressum(models.Model):
    class Mode(models.TextChoices):
        NONE = "none", "Not configured"
        EXTERNAL = "external", "External Impressum URL"
        LOCAL = "local", "Locally hosted Impressum"

    URL_MAX_LENGTH = 2048
    CONTENT_MAX_LENGTH = 10000
    EMAIL_MAX_LENGTH = 254

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    mode = models.CharField(max_length=8, choices=Mode.choices, default=Mode.NONE)
    external_url = models.CharField(max_length=URL_MAX_LENGTH, validators=[validate_impressum_url])
    content = models.TextField(
        max_length=CONTENT_MAX_LENGTH,
        validators=[MaxLengthValidator(CONTENT_MAX_LENGTH), validate_impressum_content],
    )
    contact_email = models.EmailField(
        max_length=EMAIL_MAX_LENGTH, validators=[validate_impressum_email]
    )

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(id=1), name="one_system_impressum"),
        ]

    @property
    def active_content_fields(self) -> tuple[str, ...]:
        if self.mode == self.Mode.EXTERNAL:
            return ("external_url",)
        if self.mode == self.Mode.LOCAL:
            return ("content", "contact_email")
        return ()

    def validate_active_fields(self) -> None:
        inactive = {"id", "external_url", "content", "contact_email"} - set(
            self.active_content_fields
        )
        self.clean_fields(exclude=inactive)


class InfrastructureDepartmentAssociation(models.Model):
    """One designated department, optionally confirmed against one acceptance UUID."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    department = models.OneToOneField(
        Department, null=True, on_delete=models.PROTECT, related_name="+"
    )
    confirmed_acceptance_id = models.UUIDField(null=True, editable=False)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(id=1), name="one_infrastructure_department"),
            models.CheckConstraint(
                condition=(
                    models.Q(department__isnull=False)
                    | models.Q(confirmed_acceptance_id__isnull=True)
                ),
                name="infrastructure_acceptance_requires_department",
            ),
        ]


class Station(models.Model):
    class LifecycleState(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        INACTIVE = "INACTIVE", "Inactive"
        RETIRED = "RETIRED", "Retired"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="stations")
    name = models.CharField(max_length=255)
    short_code = models.CharField(max_length=64)
    street = models.CharField(max_length=255, blank=True)
    house_number = models.CharField(max_length=32, blank=True)
    postal_code = models.CharField(max_length=32, blank=True)
    city = models.CharField(max_length=255, blank=True)
    active = models.BooleanField(default=True)
    retired_at = models.DateTimeField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["id", "department"], name="station_id_department_uniq"),
            models.CheckConstraint(
                condition=models.Q(retired_at__isnull=True) | models.Q(active=False),
                name="station_retired_requires_inactive",
            ),
        ]

    @property
    def lifecycle_state(self) -> LifecycleState:
        if self.retired_at is not None:
            return self.LifecycleState.RETIRED
        return self.LifecycleState.ACTIVE if self.active else self.LifecycleState.INACTIVE

    def __str__(self) -> str:
        return self.name


class Vehicle(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="vehicles")
    station = models.ForeignKey(Station, on_delete=models.PROTECT, related_name="vehicles")
    display_name = models.CharField(max_length=255)
    call_sign = models.CharField(max_length=128, blank=True)
    asset_identifier = models.CharField(max_length=128, blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return self.display_name


# Departmental evidence is intentionally not registered in Django admin.
class DepartmentAcceptance(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="+")
    department_name = models.CharField(max_length=255)
    department_short_code = models.CharField(max_length=64)
    # Stable historical account reference, not a deletion-blocking FK.
    actor_id = models.UUIDField()
    organization_name = models.CharField(max_length=200)
    representative_name = models.CharField(max_length=200)
    representative_role = models.CharField(max_length=200)
    authority_confirmed = models.BooleanField()
    annex_a_confirmed = models.BooleanField()
    final_confirmed = models.BooleanField()
    agreement_version = models.CharField(max_length=64)
    agreement_revision = models.PositiveIntegerField()
    provider_revision = models.PositiveIntegerField()
    effective_date = models.DateField()
    authoritative_language = models.CharField(max_length=2, default="de")
    presentation_language = models.CharField(max_length=2)
    german_sha256 = models.CharField(max_length=64)
    english_sha256 = models.CharField(max_length=64)
    agreement_set_sha256 = models.CharField(max_length=64)
    manifest_sha256 = models.CharField(max_length=64)
    public_key_sha256 = models.CharField(max_length=64)
    payload = models.BinaryField()  # Bounded exact-byte artifact envelope, never a text round trip.
    payload_sha256 = models.CharField(max_length=64)
    accepted_at = models.DateTimeField()
    method = models.CharField(max_length=16, default="web")
    evidence_schema = models.PositiveSmallIntegerField(default=1)
    software_commit = models.CharField(max_length=64, blank=True)
    review_id = models.UUIDField(unique=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    authority_confirmed=True,
                    annex_a_confirmed=True,
                    final_confirmed=True,
                    authoritative_language="de",
                    method="web",
                    evidence_schema=1,
                    agreement_revision__gte=1,
                    provider_revision__gte=1,
                    presentation_language__in=("de", "en"),
                ),
                name="department_acceptance_explicit",
            ),
            models.CheckConstraint(
                condition=GreaterThan(Length("payload"), 0)
                & LessThanOrEqual(Length("payload"), 2097152),
                name="department_acceptance_bytes_bound",
            ),
        ]


class DepartmentLegalDecision(models.Model):
    class Mode(models.TextChoices):
        NONE = "NONE", "No decision"
        AGPL_ONLY = "AGPL_ONLY", "Explicit AGPL-only"
        SUPPLEMENTARY = "SUPPLEMENTARY", "Supplementary acceptance"

    department = models.OneToOneField(Department, primary_key=True, on_delete=models.CASCADE)
    mode = models.CharField(max_length=16, choices=Mode.choices, default=Mode.NONE)
    decided_at = models.DateTimeField(null=True)
    actor_id = models.UUIDField(null=True)
    current_acceptance = models.ForeignKey(
        DepartmentAcceptance, null=True, on_delete=models.PROTECT, related_name="+"
    )
    generation = models.PositiveIntegerField(default=0)
    decision_identity = models.CharField(max_length=64, blank=True, default="")
    licensing_identity = models.JSONField(null=True)
    licensing_acknowledged_at = models.DateTimeField(null=True)
    onboarding_required = models.BooleanField(default=False)
    onboarding_completed_at = models.DateTimeField(null=True)


class DepartmentAgreementReview(models.Model):
    class State(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        CANCELLED = "CANCELLED", "Cancelled"
        CONSUMED = "CONSUMED", "Consumed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="+")
    actor_id = models.UUIDField()
    session_binding = models.CharField(max_length=64)
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)
    state = models.CharField(max_length=16, choices=State.choices, default=State.ACTIVE)
    decision_generation = models.PositiveIntegerField()
    payload = models.BinaryField()
    payload_sha256 = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("actor_id", "department"),
                condition=models.Q(state="ACTIVE"),
                name="one_active_legal_review",
            ),
            models.CheckConstraint(
                condition=GreaterThan(Length("payload"), 0)
                & LessThanOrEqual(Length("payload"), 2097152),
                name="department_review_bytes_bound",
            ),
            models.CheckConstraint(
                condition=models.Q(expires_at__gt=models.F("created_at")),
                name="department_review_expiration",
            ),
        ]
