# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.db import models

from apps.organizations.models import Department
from apps.privacy.types import DataScope
from apps.privacy.validators import normalize_portal_email_domains, normalize_portal_url

CONSENT_EXPECTATION_FIELDS = {
    DataScope.PERSONNEL: "expect_personnel_consent",
    DataScope.PHONEBOOK: "expect_phonebook_consent",
    DataScope.REPORT_RECIPIENT: "expect_report_recipient_consent",
}


class PrivacyPolicy(models.Model):
    department = models.OneToOneField(
        Department, on_delete=models.CASCADE, related_name="privacy_policy"
    )
    portal_enabled = models.BooleanField(default=False)
    portal_email_domains = ArrayField(models.CharField(max_length=253), default=list, blank=True)
    portal_url = models.URLField(max_length=2048, blank=True)
    expect_personnel_consent = models.BooleanField(default=False)
    expect_phonebook_consent = models.BooleanField(default=False)
    expect_report_recipient_consent = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="updated_privacy_policies",
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(portal_enabled=False), name="privacy_policy_portal_disabled"
            )
        ]

    @property
    def expected_consent_scopes(self) -> tuple[DataScope, ...]:
        return tuple(
            scope for scope, field in CONSENT_EXPECTATION_FIELDS.items() if getattr(self, field)
        )

    def clean(self) -> None:
        errors = {}
        for field, normalize in (
            ("portal_email_domains", normalize_portal_email_domains),
            ("portal_url", normalize_portal_url),
        ):
            try:
                setattr(self, field, normalize(getattr(self, field)))
            except ValidationError as error:
                errors[field] = error
        if errors:
            raise ValidationError(errors)
