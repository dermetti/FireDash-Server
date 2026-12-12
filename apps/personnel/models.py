# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import uuid
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from apps.organizations.models import Department


class Person(models.Model):
    class LifecycleStatus(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        DEPARTED = "DEPARTED", "Departed"
        ANONYMIZED = "ANONYMIZED", "Anonymized"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(
        Department, on_delete=models.PROTECT, related_name="person_identities"
    )
    privacy_subject = models.ForeignKey(
        "privacy.PrivacySubject",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="person_records",
        db_constraint=False,
    )
    personnel_number = models.CharField(max_length=128, null=True, blank=True)
    first_name = models.CharField(max_length=128, null=True, blank=True)
    last_name = models.CharField(max_length=128, null=True, blank=True)
    display_name = models.CharField(max_length=255, default="")
    lifecycle_status = models.CharField(
        max_length=16, choices=LifecycleStatus.choices, default=LifecycleStatus.ACTIVE
    )
    active = models.BooleanField(default=True)
    incident_commander_eligible = models.BooleanField(default=False)
    incident_commander_email = models.EmailField(null=True, blank=True)
    departed_at = models.DateTimeField(null=True, blank=True)
    retention_until = models.DateTimeField(null=True, blank=True)
    anonymized_at = models.DateTimeField(null=True, blank=True)
    anonymized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="anonymized_people",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("id", "department"), name="person_identity_tenant_key"),
            models.UniqueConstraint(
                fields=("privacy_subject",),
                condition=Q(lifecycle_status="ACTIVE", privacy_subject__isnull=False),
                name="person_one_active_per_privacy_subject",
            ),
            models.UniqueConstraint(
                fields=("department", "personnel_number"),
                condition=Q(lifecycle_status="ACTIVE", personnel_number__isnull=False),
                name="unique_active_personnel_number_per_department",
            ),
            models.CheckConstraint(
                condition=(
                    Q(lifecycle_status="ACTIVE", active=True, departed_at__isnull=True)
                    | Q(lifecycle_status="DEPARTED", active=False, departed_at__isnull=False)
                    | Q(lifecycle_status="ANONYMIZED", active=False, anonymized_at__isnull=False)
                ),
                name="person_lifecycle_state_consistency",
            ),
        ]

    def clean(self) -> None:
        from apps.privacy.models import PrivacySubject

        super().clean()
        if (
            self.privacy_subject_id is not None
            and not PrivacySubject.objects.filter(
                pk=self.privacy_subject_id, department_id=self.department_id
            ).exists()
        ):
            raise ValidationError({"privacy_subject": "Select a subject in this department."})


class PersonnelRetentionPolicy(models.Model):
    department = models.OneToOneField(
        Department, on_delete=models.PROTECT, related_name="personnel_retention_policy"
    )
    retention_period = models.DurationField()
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="updated_personnel_retention_policies",
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(retention_period__gt=timedelta(0)),
                name="personnel_retention_period_positive",
            )
        ]
