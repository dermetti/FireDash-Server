# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import uuid

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from apps.organizations.models import Department


class Person(models.Model):
    class LifecycleStatus(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        REMOVED = "REMOVED", "Removed"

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
    email = models.EmailField(null=True, blank=True)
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
                    Q(lifecycle_status="ACTIVE", active=True)
                    | Q(
                        lifecycle_status="REMOVED",
                        active=False,
                        privacy_subject__isnull=True,
                        personnel_number__isnull=True,
                        first_name__isnull=True,
                        last_name__isnull=True,
                        display_name="",
                        email__isnull=True,
                        incident_commander_eligible=False,
                    )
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
                pk=self.privacy_subject_id,
                department_id=self.department_id,
                merged_into__isnull=True,
                closed_at__isnull=True,
            ).exists()
        ):
            raise ValidationError({"privacy_subject": "Select a subject in this department."})
