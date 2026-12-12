# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import hashlib
import json
import uuid
from itertools import combinations

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, RegexValidator
from django.db import models
from django.db.models.functions import Lower, Trim

from apps.organizations.models import Department, Station
from apps.privacy.types import DataScope
from apps.privacy.validators import (
    normalize_consent_scopes,
    normalize_portal_email_domains,
    normalize_portal_url,
    normalize_subject_email,
)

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


class PrivacySubject(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="+")
    email = models.EmailField()
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    # PostgreSQL checks this relation together with department_id.
    station = models.ForeignKey(
        Station,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_constraint=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["department", "email"], name="privacy_subject_email_uniq"
            ),
            models.CheckConstraint(
                condition=models.Q(email=Lower(Trim("email")), email__regex=r"^[ -~]+$"),
                name="privacy_subject_email_canonical",
            ),
        ]

    def clean_fields(self, exclude=None) -> None:
        if not exclude or "email" not in exclude:
            try:
                self.email = normalize_subject_email(self.email)
            except ValidationError as error:
                raise ValidationError({"email": error}) from error
        super().clean_fields(exclude=exclude)

    def clean(self) -> None:
        if (
            self.station_id is not None
            and not Station.objects.filter(
                pk=self.station_id, department_id=self.department_id
            ).exists()
        ):
            raise ValidationError({"station": "Select a station in this department."})

    def save(self, *args, **kwargs) -> None:
        self.full_clean(validate_unique=False, validate_constraints=False)
        super().save(*args, **kwargs)


class ConsentDefinition(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="+")


_scope_sets = [
    list(subset)
    for size in range(len(DataScope) + 1)
    for subset in combinations(sorted(DataScope.values), size)
]
_nonblank = RegexValidator(r"\S", "Enter nonblank consent text.")


class ConsentDefinitionVersion(models.Model):
    definition = models.ForeignKey(
        ConsentDefinition, on_delete=models.PROTECT, related_name="versions"
    )
    version_number = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    purpose_revision = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    title = models.CharField(max_length=255, validators=[_nonblank])
    markdown_body = models.TextField(validators=[_nonblank])
    accept_label = models.CharField(max_length=255, validators=[_nonblank])
    decline_label = models.CharField(max_length=255, validators=[_nonblank])
    scopes = ArrayField(
        models.CharField(max_length=16, choices=DataScope.choices), default=list, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    content_fingerprint = models.CharField(max_length=64, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["definition", "version_number"], name="privacy_consent_version_uniq"
            ),
            models.CheckConstraint(
                condition=models.Q(version_number__gte=1, purpose_revision__gte=1),
                name="privacy_consent_revisions_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(scopes__in=_scope_sets), name="privacy_consent_scopes_canonical"
            ),
            models.CheckConstraint(
                condition=models.Q(content_fingerprint__regex=r"^[0-9a-f]{64}$"),
                name="privacy_consent_fingerprint_format",
            ),
        ]

    def clean(self) -> None:
        try:
            self.scopes = normalize_consent_scopes(self.scopes)
        except ValidationError as error:
            raise ValidationError({"scopes": error}) from error

    def full_clean(self, exclude=None, validate_unique=True, validate_constraints=True) -> None:
        if self._state.adding:
            exclude = {"content_fingerprint", *(exclude or ())}
        super().full_clean(exclude, validate_unique, validate_constraints)

    def canonical_content(self) -> bytes:
        return json.dumps(
            {
                "format": "firedash-consent-definition-v1",
                "definition_id": str(self.definition_id),
                "version_number": self.version_number,
                "purpose_revision": self.purpose_revision,
                "title": self.title,
                "markdown_body": self.markdown_body,
                "accept_label": self.accept_label,
                "decline_label": self.decline_label,
                "scopes": normalize_consent_scopes(self.scopes),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    def save(
        self, *, force_insert=False, force_update=False, using=None, update_fields=None
    ) -> None:
        if not self._state.adding or force_update or update_fields is not None:
            raise ValidationError("Consent definition versions are immutable.")
        self.full_clean(validate_unique=False, validate_constraints=False)
        self.content_fingerprint = hashlib.sha256(self.canonical_content()).hexdigest()
        super().save(force_insert=True, using=using)
