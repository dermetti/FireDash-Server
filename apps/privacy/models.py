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
from apps.privacy.types import (
    ConsentAuthenticationMethod,
    ConsentEventKind,
    ConsentState,
    DataScope,
    DeclarationKind,
)
from apps.privacy.validators import (
    normalize_consent_scopes,
    normalize_subject_email,
)

SHA256_HEX = r"^[0-9a-f]{64}$"

CONSENT_EXPECTATION_FIELDS = {
    DataScope.PERSONNEL: "expect_personnel_consent",
    DataScope.PHONEBOOK: "expect_phonebook_consent",
    DataScope.REPORT_RECIPIENT: "expect_report_recipient_consent",
}


DEFAULT_CLOSED_EVIDENCE_RETENTION_YEARS = 3


class PrivacyPolicy(models.Model):
    department = models.OneToOneField(
        Department, on_delete=models.CASCADE, related_name="privacy_policy"
    )
    portal_enabled = models.BooleanField(default=False)
    # Historical settings only. Routing and recipient authorization never read these fields.
    portal_email_domains = ArrayField(models.CharField(max_length=253), default=list, blank=True)
    portal_url = models.URLField(max_length=2048, blank=True)
    closed_evidence_retention_years = models.PositiveSmallIntegerField(
        default=DEFAULT_CLOSED_EVIDENCE_RETENTION_YEARS
    )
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
                condition=models.Q(closed_evidence_retention_years__gte=1),
                name="privacy_closed_retention_positive",
            ),
        ]

    @property
    def expected_consent_scopes(self) -> tuple[DataScope, ...]:
        return tuple(
            scope for scope, field in CONSENT_EXPECTATION_FIELDS.items() if getattr(self, field)
        )


class InvitationState(models.TextChoices):
    UNSENT = "UNSENT", "Nicht versendet"
    SENDING = "SENDING", "Versand läuft"
    SENT = "SENT", "Versendet"
    FAILED = "FAILED", "Versand fehlgeschlagen"
    UNKNOWN = "UNKNOWN", "Versandstatus unklar"


class PrivacySubject(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="+")
    email = models.EmailField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True, editable=False)
    admitted_at = models.DateTimeField(null=True, blank=True)
    access_revoked_at = models.DateTimeField(null=True, blank=True)
    access_changed_at = models.DateTimeField(null=True, blank=True)
    access_email_digest = models.CharField(max_length=64, null=True, blank=True, editable=False)
    invitation_state = models.CharField(
        max_length=7, choices=InvitationState, default=InvitationState.UNSENT
    )
    invitation_attempted_at = models.DateTimeField(null=True, blank=True)
    invitation_sent_at = models.DateTimeField(null=True, blank=True)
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
    merged_into = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        db_constraint=False,
        related_name="retired_subjects",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(closed_at__isnull=True)
                | models.Q(
                    email__isnull=True,
                    access_email_digest__isnull=True,
                    station__isnull=True,
                    first_name="",
                    last_name="",
                ),
                name="privacy_closed_subject_reduced",
            ),
            models.CheckConstraint(
                condition=~models.Q(id=models.F("merged_into")),
                name="privacy_subject_no_self_merge",
            ),
            models.UniqueConstraint(fields=["id", "department"], name="privacy_subject_tenant_key"),
            models.UniqueConstraint(
                fields=["department", "email"], name="privacy_subject_email_uniq"
            ),
            models.CheckConstraint(
                condition=models.Q(email=Lower(Trim("email")), email__regex=r"^[ -~]+$"),
                name="privacy_subject_email_canonical",
            ),
            models.UniqueConstraint(
                fields=["department", "access_email_digest"], name="privacy_subject_access_email"
            ),
            models.CheckConstraint(
                condition=models.Q(invitation_state__in=InvitationState.values),
                name="privacy_subject_invitation_state",
            ),
            models.CheckConstraint(
                condition=models.Q(access_email_digest__isnull=True)
                | models.Q(
                    email__isnull=False,
                    admitted_at__isnull=False,
                    access_changed_at__isnull=False,
                    access_revoked_at__isnull=True,
                    merged_into__isnull=True,
                    access_email_digest__regex=SHA256_HEX,
                ),
                name="privacy_subject_access_binding",
            ),
        ]

    def clean_fields(self, exclude=None) -> None:
        if not exclude or "email" not in exclude:
            if self.email is None:
                if self._state.adding:
                    raise ValidationError(
                        {"email": "Geben Sie eine dienstliche E-Mail-Adresse ein."}
                    )
            else:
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
        if self.merged_into_id is not None and (
            self.merged_into_id == self.id
            or not PrivacySubject.objects.filter(
                pk=self.merged_into_id,
                department_id=self.department_id,
                merged_into__isnull=True,
                closed_at__isnull=True,
            ).exists()
        ):
            raise ValidationError(
                {"merged_into": "Select another active subject in this department."}
            )

    def save(self, *args, **kwargs) -> None:
        self.full_clean(validate_unique=False, validate_constraints=False)
        super().save(*args, **kwargs)


class ConsentDefinition(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["id", "department"], name="privacy_definition_tenant_key"
            )
        ]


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
        if (
            self.accept_label
            and self.decline_label
            and self.accept_label.strip() == self.decline_label.strip()
        ):
            raise ValidationError({"decline_label": "Consent answer labels must be distinct."})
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


class _ImmutableEvidence(models.Model):
    class Meta:
        abstract = True

    def save(
        self, *, force_insert=False, force_update=False, using=None, update_fields=None
    ) -> None:
        if not self._state.adding or force_update or update_fields is not None:
            raise ValidationError("Privacy evidence is immutable.")
        super().save(force_insert=True, using=using)


class PrivacyPortalVersion(_ImmutableEvidence):
    # Null identifies publications before automatic notifications.
    notification_plan = models.CharField(max_length=8, null=True, editable=False)
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="+")
    version_number = models.PositiveIntegerField()
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    published_at = models.DateTimeField()
    content_snapshot = models.JSONField()
    content_digest = models.CharField(max_length=64, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["department", "version_number"], name="privacy_portal_version_uniq"
            ),
            models.UniqueConstraint(fields=["id", "department"], name="privacy_portal_tenant_key"),
            models.CheckConstraint(
                condition=models.Q(version_number__gte=1), name="privacy_portal_version_positive"
            ),
            models.CheckConstraint(
                condition=models.Q(content_digest__regex=r"^[0-9a-f]{64}$"),
                name="privacy_portal_digest_format",
            ),
        ]


class PrivacyPortalDraft(models.Model):
    department = models.OneToOneField(
        Department, primary_key=True, on_delete=models.CASCADE, related_name="+"
    )
    base_version = models.ForeignKey(
        PrivacyPortalVersion,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        db_constraint=False,
        related_name="+",
    )
    document = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    def clean(self) -> None:
        if (
            self.base_version_id
            and not PrivacyPortalVersion.objects.filter(
                pk=self.base_version_id, department_id=self.department_id
            ).exists()
        ):
            raise ValidationError({"base_version": "Select a publication in this department."})


class PrivacyDeclaration(_ImmutableEvidence):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="+")
    # Composite foreign keys cover every link that carries tenant or subject scope.
    subject = models.ForeignKey(
        PrivacySubject, on_delete=models.PROTECT, db_constraint=False, related_name="+"
    )
    sequence = models.PositiveIntegerField()
    kind = models.CharField(max_length=10, choices=DeclarationKind.choices)
    portal_version = models.ForeignKey(
        PrivacyPortalVersion,
        null=True,
        on_delete=models.PROTECT,
        db_constraint=False,
        related_name="+",
    )
    previous = models.ForeignKey(
        "self", null=True, on_delete=models.PROTECT, db_constraint=False, related_name="+"
    )
    authentication_method = models.CharField(
        max_length=16, choices=ConsentAuthenticationMethod.choices
    )
    recorded_at = models.DateTimeField()
    evidence_snapshot = models.JSONField()
    evidence_digest = models.CharField(max_length=64, editable=False)
    idempotency_key = models.UUIDField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["subject", "sequence"], name="privacy_declaration_sequence_uniq"
            ),
            models.UniqueConstraint(
                fields=["subject", "idempotency_key"], name="privacy_declaration_replay_uniq"
            ),
            models.UniqueConstraint(
                fields=["id", "subject", "department"], name="privacy_declaration_subject_key"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(sequence=1, previous__isnull=True)
                    | models.Q(sequence__gt=1, previous__isnull=False)
                ),
                name="privacy_declaration_chain_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(kind=DeclarationKind.SUBMISSION, portal_version__isnull=False)
                    | models.Q(kind=DeclarationKind.WITHDRAWAL, portal_version__isnull=True)
                ),
                name="privacy_declaration_form_required",
            ),
            models.CheckConstraint(
                condition=models.Q(authentication_method__in=ConsentAuthenticationMethod.values),
                name="privacy_declaration_auth_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(evidence_digest__regex=SHA256_HEX),
                name="privacy_declaration_digest_format",
            ),
        ]


class DeclarationIdentity(_ImmutableEvidence):
    declaration = models.OneToOneField(
        PrivacyDeclaration, primary_key=True, on_delete=models.PROTECT, related_name="supplement"
    )
    snapshot = models.JSONField()
    digest = models.CharField(max_length=64, editable=False)
    request_digest = models.CharField(max_length=64, editable=False)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(digest__regex=SHA256_HEX, request_digest__regex=SHA256_HEX),
                name="privacy_declaration_identity_digests",
            ),
        ]


class ConsentEvent(_ImmutableEvidence):
    declaration = models.ForeignKey(
        PrivacyDeclaration, on_delete=models.PROTECT, db_constraint=False, related_name="events"
    )
    subject = models.ForeignKey(
        PrivacySubject, on_delete=models.PROTECT, db_constraint=False, related_name="+"
    )
    department = models.ForeignKey(
        Department, on_delete=models.PROTECT, db_constraint=False, related_name="+"
    )
    definition_version = models.ForeignKey(
        ConsentDefinitionVersion, on_delete=models.PROTECT, related_name="+"
    )
    definition = models.ForeignKey(
        ConsentDefinition, on_delete=models.PROTECT, db_constraint=False, related_name="+"
    )
    purpose_revision = models.PositiveIntegerField()
    position = models.PositiveIntegerField()
    kind = models.CharField(max_length=17, choices=ConsentEventKind.choices)
    scopes = ArrayField(models.CharField(max_length=16, choices=DataScope.choices), blank=True)

    @property
    def state(self) -> ConsentState:
        return (
            ConsentState.GRANTED
            if self.kind == ConsentEventKind.CONSENT_GRANTED
            else ConsentState.DECLINED
        )

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(
                fields=["declaration", "position"], name="privacy_event_position_uniq"
            ),
            models.UniqueConstraint(
                fields=["declaration", "definition", "purpose_revision"],
                name="privacy_event_purpose_uniq",
            ),
            models.UniqueConstraint(
                fields=["id", "subject", "definition", "purpose_revision"],
                name="privacy_event_purpose_key",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    scopes__in=_scope_sets, position__gte=1, purpose_revision__gte=1
                ),
                name="privacy_event_canonical",
            ),
            models.CheckConstraint(
                condition=models.Q(kind__in=ConsentEventKind.values),
                name="privacy_event_kind_valid",
            ),
        ]


class EffectiveConsent(models.Model):
    subject = models.ForeignKey(
        PrivacySubject, on_delete=models.PROTECT, db_constraint=False, related_name="+"
    )
    definition = models.ForeignKey(
        ConsentDefinition, on_delete=models.PROTECT, db_constraint=False, related_name="+"
    )
    purpose_revision = models.PositiveIntegerField()
    event = models.ForeignKey(
        ConsentEvent, on_delete=models.PROTECT, db_constraint=False, related_name="+"
    )

    @property
    def state(self) -> ConsentState:
        return self.event.state

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["subject", "definition", "purpose_revision"],
                name="privacy_effective_purpose_uniq",
            ),
        ]


class EffectiveScopeConsent(models.Model):
    subject = models.ForeignKey(
        PrivacySubject, on_delete=models.PROTECT, db_constraint=False, related_name="+"
    )
    scope = models.CharField(max_length=16, choices=DataScope.choices)
    event = models.ForeignKey(ConsentEvent, on_delete=models.PROTECT, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["subject", "scope"], name="privacy_effective_scope_uniq"
            ),
            models.CheckConstraint(
                condition=models.Q(scope__in=DataScope.values), name="privacy_effective_scope_valid"
            ),
        ]


class IdentityReconciliation(models.Model):
    """The current review state of one operational record and subject pair."""

    class Status(models.TextChoices):
        PROPOSED = "PROPOSED", "Proposed"
        CONFLICT = "CONFLICT", "Conflict"
        CONFIRMED = "CONFIRMED", "Confirmed"
        REJECTED = "REJECTED", "Rejected"

    class Basis(models.TextChoices):
        LINKED = "LINKED", "Existing link"
        EMAIL = "EMAIL", "Email match"
        NAME_STATION = "NAME_STATION", "Name and station match"
        NAME = "NAME", "Name match"
        SELECTED = "SELECTED", "Administrative selection"

    class Conflict(models.TextChoices):
        OTHER_SUBJECT = "OTHER_SUBJECT", "Record linked to another subject"
        ACTIVE_PERSON = "ACTIVE_PERSON", "Subject already linked to an active person"
        CONTRADICTORY = "CONTRADICTORY", "Contradictory identity evidence"
        AMBIGUOUS = "AMBIGUOUS", "Multiple plausible matches"
        IDENTITY_CHANGED = "IDENTITY_CHANGED", "Identity evidence changed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="+")
    subject = models.ForeignKey(
        PrivacySubject, on_delete=models.CASCADE, db_constraint=False, related_name="+"
    )
    person = models.ForeignKey(
        "personnel.Person",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        db_constraint=False,
        related_name="+",
    )
    phonebook_entry = models.ForeignKey(
        "reference_data.PhonebookEntry",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        db_constraint=False,
        related_name="+",
    )
    status = models.CharField(max_length=16, choices=Status.choices)
    basis = models.CharField(max_length=16, choices=Basis.choices)
    conflict = models.CharField(max_length=24, choices=Conflict.choices, blank=True)
    identity_fingerprint = models.CharField(max_length=64, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(person__isnull=False, phonebook_entry__isnull=True)
                    | models.Q(person__isnull=True, phonebook_entry__isnull=False)
                ),
                name="privacy_identity_one_target",
            ),
            models.UniqueConstraint(
                fields=("subject", "person"),
                condition=models.Q(person__isnull=False),
                name="privacy_identity_subject_person_unique",
            ),
            models.UniqueConstraint(
                fields=("subject", "phonebook_entry"),
                condition=models.Q(phonebook_entry__isnull=False),
                name="privacy_identity_subject_phonebook_unique",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["PROPOSED", "CONFLICT", "CONFIRMED", "REJECTED"],
                    basis__in=["LINKED", "EMAIL", "NAME_STATION", "NAME", "SELECTED"],
                    conflict__in=[
                        "",
                        "OTHER_SUBJECT",
                        "ACTIVE_PERSON",
                        "CONTRADICTORY",
                        "AMBIGUOUS",
                        "IDENTITY_CHANGED",
                    ],
                    identity_fingerprint__regex=r"^[0-9a-f]{64}$",
                )
                & (~models.Q(status="CONFLICT") | ~models.Q(conflict=""))
                & (~models.Q(status="PROPOSED") | models.Q(conflict="")),
                name="privacy_identity_review_valid",
            ),
        ]


class SubjectDuplicateReview(models.Model):
    """One bounded review of an unordered pair of department subjects."""

    class Status(models.TextChoices):
        PROPOSED = "PROPOSED", "Proposed"
        REJECTED = "REJECTED", "Rejected"
        CONSOLIDATED = "CONSOLIDATED", "Consolidated"
        SUPERSEDED = "SUPERSEDED", "Superseded"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="+")
    first = models.ForeignKey(
        PrivacySubject, on_delete=models.CASCADE, db_constraint=False, related_name="+"
    )
    second = models.ForeignKey(
        PrivacySubject, on_delete=models.CASCADE, db_constraint=False, related_name="+"
    )
    status = models.CharField(max_length=16, choices=Status.choices)
    identity_fingerprint = models.CharField(max_length=64, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("first", "second"), name="privacy_duplicate_pair_unique"
            ),
            models.CheckConstraint(
                condition=models.Q(first__lt=models.F("second")),
                name="privacy_duplicate_pair_order",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["PROPOSED", "REJECTED", "CONSOLIDATED", "SUPERSEDED"],
                    identity_fingerprint__regex=r"^[0-9a-f]{64}$",
                ),
                name="privacy_duplicate_review_valid",
            ),
        ]


class DeliveryState(models.TextChoices):
    PENDING = "PENDING", "Ausstehend"
    SENDING = "SENDING", "Versand läuft"
    SENT = "SENT", "Versendet"
    FAILED = "FAILED", "Versand fehlgeschlagen"
    UNKNOWN = "UNKNOWN", "Versandstatus unklar"


class PrivacyAccessRequest(models.Model):
    """Short-lived delivery work, with no mailbox, address history or bearer token."""

    department = models.ForeignKey(Department, on_delete=models.CASCADE)
    email_digest = models.CharField(max_length=64)
    requested_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=["department", "email_digest"], name="privacy_request_address")
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(email_digest__regex=SHA256_HEX),
                name="privacy_access_request_digest",
            ),
            models.CheckConstraint(
                condition=models.Q(expires_at__gt=models.F("requested_at")),
                name="privacy_request_expiry",
            ),
        ]


class PrivacyRateBucket(models.Model):
    key = models.CharField(primary_key=True, max_length=64)
    timestamps = ArrayField(models.DateTimeField())
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(key__regex=SHA256_HEX),
                name="privacy_rate_bucket_digest",
            ),
        ]


class PrivacyAccessGrant(models.Model):
    department = models.ForeignKey(Department, on_delete=models.PROTECT)
    subject = models.ForeignKey(PrivacySubject, on_delete=models.PROTECT, db_constraint=False)
    request_sequence = models.PositiveBigIntegerField(unique=True)
    token_digest = models.CharField(max_length=64, unique=True)
    email_digest = models.CharField(max_length=64)
    issued_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)
    consumed_at = models.DateTimeField(null=True)
    revoked_at = models.DateTimeField(null=True)
    delivery = models.CharField(max_length=7, choices=DeliveryState, default=DeliveryState.SENDING)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(email_digest__regex=SHA256_HEX),
                name="privacy_grant_email_digest",
            ),
            models.CheckConstraint(
                condition=models.Q(token_digest__regex=SHA256_HEX),
                name="privacy_grant_token_digest",
            ),
            models.UniqueConstraint(
                fields=["id", "department", "subject"], name="privacy_grant_tenant_key"
            ),
            models.CheckConstraint(
                condition=models.Q(delivery__in=DeliveryState.values)
                & ~models.Q(delivery=DeliveryState.PENDING)
                & models.Q(expires_at__gt=models.F("issued_at"))
                & (models.Q(consumed_at__isnull=True) | models.Q(delivery=DeliveryState.SENT)),
                name="privacy_grant_lifecycle",
            ),
        ]


class PrivacyPortalSession(models.Model):
    department = models.ForeignKey(Department, on_delete=models.PROTECT)
    subject = models.ForeignKey(PrivacySubject, on_delete=models.PROTECT, db_constraint=False)
    grant = models.OneToOneField(PrivacyAccessGrant, on_delete=models.PROTECT, db_constraint=False)
    session_digest = models.CharField(max_length=64, unique=True)
    last_seen_at = models.DateTimeField(db_index=True)
    revoked_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(session_digest__regex=SHA256_HEX),
                name="privacy_session_secret_digest",
            ),
        ]


class PrivacyInvitation(models.Model):
    department = models.ForeignKey(Department, on_delete=models.PROTECT)
    subject = models.ForeignKey(PrivacySubject, on_delete=models.PROTECT, db_constraint=False)
    requested_version = models.ForeignKey(
        PrivacyPortalVersion, on_delete=models.PROTECT, db_constraint=False
    )
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    batch_id = models.UUIDField()
    queued_at = models.DateTimeField(db_index=True)
    finished_at = models.DateTimeField(null=True)
    delivery = models.CharField(max_length=7, choices=DeliveryState, default=DeliveryState.PENDING)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["subject", "batch_id"], name="privacy_invitation_replay"
            ),
            models.UniqueConstraint(
                fields=["subject"],
                condition=models.Q(delivery__in=(DeliveryState.PENDING, DeliveryState.SENDING)),
                name="privacy_invitation_in_progress",
            ),
            models.CheckConstraint(
                condition=models.Q(delivery__in=DeliveryState.values)
                & (
                    models.Q(
                        delivery__in=(DeliveryState.PENDING, DeliveryState.SENDING),
                        finished_at__isnull=True,
                    )
                    | models.Q(
                        delivery__in=(
                            DeliveryState.SENT,
                            DeliveryState.FAILED,
                            DeliveryState.UNKNOWN,
                        ),
                        finished_at__isnull=False,
                    )
                ),
                name="privacy_invitation_lifecycle",
            ),
        ]


class PrivacyConfirmation(models.Model):
    """One bounded delivery attempt for an immutable member operation."""

    department = models.ForeignKey(Department, on_delete=models.PROTECT)
    subject = models.ForeignKey(PrivacySubject, on_delete=models.PROTECT, db_constraint=False)
    declaration = models.OneToOneField(
        PrivacyDeclaration, on_delete=models.PROTECT, db_constraint=False
    )
    grant = models.ForeignKey(PrivacyAccessGrant, on_delete=models.PROTECT, db_constraint=False)
    template_version = models.ForeignKey(
        PrivacyPortalVersion, on_delete=models.PROTECT, db_constraint=False
    )
    queued_at = models.DateTimeField()
    claimed_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    delivery = models.CharField(max_length=7, choices=DeliveryState, default=DeliveryState.PENDING)

    class Meta:
        indexes = [
            models.Index(fields=["subject", "queued_at"], name="privacy_confirmation_quota"),
            models.Index(fields=["subject", "claimed_at"], name="privacy_confirmation_claims"),
            models.Index(fields=["delivery", "id"], name="privacy_confirmation_work"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        delivery=DeliveryState.PENDING,
                        claimed_at__isnull=True,
                        finished_at__isnull=True,
                    )
                    | models.Q(
                        delivery=DeliveryState.SENDING,
                        claimed_at__isnull=False,
                        finished_at__isnull=True,
                    )
                    | models.Q(delivery=DeliveryState.FAILED, finished_at__isnull=False)
                    | models.Q(
                        delivery__in=(DeliveryState.SENT, DeliveryState.UNKNOWN),
                        claimed_at__isnull=False,
                        finished_at__isnull=False,
                    )
                )
                & (
                    models.Q(claimed_at__isnull=True)
                    | models.Q(claimed_at__gte=models.F("queued_at"))
                )
                & (
                    models.Q(finished_at__isnull=True)
                    | models.Q(finished_at__gte=models.F("queued_at"))
                ),
                name="privacy_confirmation_lifecycle",
            )
        ]


class NoOperationalNeed(models.Model):
    """Dismissal of prospective work for a specific current effective decision."""

    subject = models.ForeignKey(PrivacySubject, on_delete=models.CASCADE)
    scope = models.CharField(max_length=16, choices=DataScope.choices)
    # This marker is compared only to the same subject's effective event pointer.
    consent_event_marker = models.PositiveBigIntegerField()
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("subject", "scope"), name="privacy_no_need_scope_uniq"),
            models.CheckConstraint(
                condition=models.Q(scope__in=(DataScope.PERSONNEL, DataScope.PHONEBOOK)),
                name="privacy_no_need_transfer_scope",
            ),
        ]


class OperationalCleanup(models.Model):
    """A refusal obligation bound to one original operational UUID."""

    subject = models.ForeignKey(PrivacySubject, on_delete=models.PROTECT, related_name="cleanup")
    scope = models.CharField(max_length=16, choices=DataScope.choices)
    target_id = models.UUIDField(db_index=True)
    target_created_at = models.DateTimeField()
    retry_at = models.DateTimeField(db_index=True)
    status = models.CharField(
        max_length=12,
        choices=[
            ("PENDING", "Ausstehend"),
            ("CONFLICT", "Identitätsklärung erforderlich"),
            ("FAILED", "Fehlgeschlagen"),
        ],
        default="PENDING",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("subject", "scope", "target_id"), name="privacy_cleanup_target_unique"
            ),
            models.CheckConstraint(
                condition=models.Q(scope__in=DataScope.values),
                name="privacy_cleanup_scope_valid",
            ),
        ]


class OperationalSeparation(models.Model):
    """Negative evidence between two operational records without subject anchors."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="+")
    first = models.CharField(max_length=46)
    second = models.CharField(max_length=46)
    fingerprint = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("department", "first", "second"), name="privacy_separate_pair"
            ),
        ]


class PortalMigration(models.Model):
    id = models.UUIDField(primary_key=True)
    previous_origin = models.CharField(max_length=263)
    new_origin = models.CharField(max_length=263)
    scheduled_at = models.DateTimeField(auto_now_add=True)
    recipients = models.PositiveIntegerField(default=0)


class NotificationReason(models.TextChoices):
    DOMAIN = "DOMAIN", "Neue Portaladresse"
    INFORMATION = "INFORMATION", "Datenschutzinformationen"
    DECISION_REQUIRED = "DECISION_REQUIRED", "Erneute Entscheidung"
    COMBINED = "COMBINED", "Datenschutzinformationen und erneute Entscheidung"


class PrivacyChangeNotification(models.Model):
    department = models.ForeignKey(Department, on_delete=models.PROTECT)
    subject = models.ForeignKey(PrivacySubject, on_delete=models.CASCADE, db_constraint=False)
    publication = models.ForeignKey(
        PrivacyPortalVersion, on_delete=models.PROTECT, db_constraint=False, null=True
    )
    migration = models.ForeignKey(PortalMigration, null=True, on_delete=models.PROTECT)
    renewal_ids = ArrayField(models.UUIDField(), null=True)
    reason = models.CharField(max_length=17, choices=NotificationReason)
    access_epoch = models.DateTimeField()
    address_digest = models.CharField(max_length=64)
    attempt = models.PositiveIntegerField(default=1)
    queued_at = models.DateTimeField()
    claimed_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    delivery = models.CharField(
        max_length=8,
        choices=[*DeliveryState.choices, ("OBSOLETE", "Entfallen")],
        default=DeliveryState.PENDING,
    )

    class Meta:
        indexes = [
            models.Index(fields=["delivery", "id"], name="privacy_change_work"),
            models.Index(
                fields=["department", "id"],
                condition=models.Q(delivery="PENDING"),
                name="privacy_department_work",
            ),
            models.Index(
                fields=["claimed_at"],
                condition=models.Q(delivery="SENDING"),
                name="privacy_change_timeout",
            ),
        ]
        constraints = [
            models.UniqueConstraint(fields=["publication", "subject"], name="privacy_change_once"),
            models.UniqueConstraint(fields=["migration", "subject"], name="privacy_domain_once"),
            models.CheckConstraint(
                name="privacy_mail_source",
                condition=(
                    models.Q(
                        publication__isnull=True,
                        migration__isnull=False,
                        reason="DOMAIN",
                        renewal_ids__isnull=True,
                    )
                    | (
                        models.Q(publication__isnull=False, migration__isnull=True)
                        & ~models.Q(reason="DOMAIN")
                    )
                ),
            ),
            models.CheckConstraint(
                condition=models.Q(
                    reason__in=NotificationReason.values,
                    attempt__gt=0,
                    address_digest__regex=r"^[0-9a-f]{64}$",
                ),
                name="privacy_change_binding",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(delivery="PENDING", claimed_at__isnull=True, finished_at__isnull=True)
                    | models.Q(
                        delivery="SENDING", claimed_at__isnull=False, finished_at__isnull=True
                    )
                    | models.Q(delivery="OBSOLETE", finished_at__isnull=False)
                    | models.Q(
                        delivery__in=["FAILED", "SENT", "UNKNOWN"],
                        claimed_at__isnull=False,
                        finished_at__isnull=False,
                    )
                )
                & (
                    models.Q(claimed_at__isnull=True)
                    | models.Q(claimed_at__gte=models.F("queued_at"))
                )
                & (
                    models.Q(finished_at__isnull=True)
                    | models.Q(finished_at__gte=models.F("queued_at"))
                )
                & (
                    models.Q(claimed_at__isnull=True)
                    | models.Q(finished_at__isnull=True)
                    | models.Q(finished_at__gte=models.F("claimed_at"))
                ),
                name="privacy_change_lifecycle",
            ),
        ]
