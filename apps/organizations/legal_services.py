# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Department-scoped services; HTTP adapters must add CSRF and no-store responses.

Locks: account, department, effective membership, decision, review. No network or
signature subprocess runs while holding database locks. Review evidence is compared
again under lock after its bounded retained-signature verification.
"""

import hmac
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, connection, transaction
from django.db.models import QuerySet
from django.http import HttpRequest
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from apps.accounts.models import User
from apps.accounts.reauth import require_recent_reauthentication
from apps.audit.services import record_event
from apps.authorization.scopes import effective_department_admin_memberships
from apps.authorization.services import require_department_admin
from apps.organizations.legal_evidence import decode_evidence, encode_evidence
from apps.organizations.models import (
    Department,
    DepartmentAcceptance,
    DepartmentAgreementReview,
    DepartmentLegalDecision,
)
from deploy.lib.eula import (
    AssembledAgreementSet,
    EULAError,
    assemble_agreement_set,
    read_release_inputs,
    require,
    sha256,
    verify_document_set,
    verify_retained_signatures,
)
from deploy.lib.eula_acceptance import annex_a_statement, validate_eligibility, validate_identity
from deploy.lib.safety_notice import supplementary_decision_identity

REVIEW_LIFETIME = timedelta(minutes=30)

if TYPE_CHECKING:
    from apps.organizations.legal import DepartmentLegalStatus


class StaleReview(EULAError):
    """Start a new explicit live verification; never silently refresh a review."""


class InvalidConsent(EULAError):
    """The explicit identity/consent submission is incomplete or invalid."""


@contextmanager
def _persistence() -> Iterator[None]:
    try:
        yield
    except DatabaseError:
        # PostgreSQL constraint diagnostics may contain confidential failing-row values.
        raise EULAError("Acceptance persistence failed; no acceptance was recorded") from None


def _legal_dir() -> Path:
    return Path(settings.BASE_DIR) / "legal"


def _now() -> datetime:
    value = timezone.now()
    require(
        value.tzinfo is not None and 2020 <= value.year <= 9998,
        "System clock unusable; check server date and time",
    )
    return value.astimezone(UTC)


def _actor(request: HttpRequest) -> User:
    if not isinstance(request.user, User):
        raise PermissionDenied("Active authenticated account required")
    return request.user


def _authorize(request: HttpRequest, department_id: UUID, *, lock: bool = False) -> Department:
    actor = _actor(request)
    if not getattr(actor, "is_authenticated", False):
        raise PermissionDenied("Active department administrator required")
    users = User.objects.select_for_update() if lock else User.objects.all()
    persisted_actor = users.filter(pk=actor.pk, is_active=True).first()
    departments = Department.objects.select_for_update() if lock else Department.objects.all()
    department = departments.filter(pk=department_id).first()
    if persisted_actor is None or department is None:
        raise PermissionDenied("Active department administrator required")
    require_department_admin(persisted_actor, department)
    if lock:
        membership = (
            effective_department_admin_memberships(department)
            .select_for_update()
            .filter(user=persisted_actor)
            .first()
        )
        if membership is None:
            raise PermissionDenied("Active department administrator required")
    return department


def _session_binding(request: HttpRequest) -> str:
    session = request.session
    session_key = session.session_key
    if session_key is None:
        raise EULAError("Authenticated session required")
    require(
        bool(session.session_key)
        and session.get("_auth_user_id") == str(_actor(request).pk)
        and session.get("_auth_user_hash")
        == User.objects.get(pk=_actor(request).pk).get_session_auth_hash(),
        "An authenticated server-side browser session is required",
    )
    return salted_hmac("department-eula-review", session_key, algorithm="sha256").hexdigest()


def _post(request: HttpRequest) -> None:
    require(request.method == "POST", "An explicit POST action is required")


def _trust(agreements: AssembledAgreementSet) -> None:
    try:
        manifest, raw, key, templates = read_release_inputs(_legal_dir())
    except EULAError:
        raise StaleReview(
            "Trusted release unavailable; restore it and start a new review"
        ) from None
    source = agreements.provenance
    if not (
        manifest == source.manifest
        and raw == source.manifest_bytes
        and key == source.public_key_bytes
        and all(templates[d.language] == d.template for d in source.documents)
    ):
        raise StaleReview("Trusted release inputs changed; start a new review")


def _decision(department: Department) -> DepartmentLegalDecision:
    # Caller holds the department lock, serializing even first-row creation.
    decision, _ = DepartmentLegalDecision.objects.get_or_create(department=department)
    return DepartmentLegalDecision.objects.select_for_update().get(pk=decision.pk)


def cleanup_reviews(*, limit: int = 100) -> int:
    """Bounded maintenance command/service, restricted to temporary reviews only."""
    require(type(limit) is int and 1 <= limit <= 500, "Invalid review cleanup limit")
    ids = list(
        DepartmentAgreementReview.objects.filter(expires_at__lte=_now())
        .order_by("expires_at")
        .values_list("id", flat=True)[:limit]
    )
    count, _ = DepartmentAgreementReview.objects.filter(id__in=ids, expires_at__lte=_now()).delete()
    return count


def start_review(*, request: HttpRequest, department_id: UUID) -> UUID:
    require(not connection.in_atomic_block, "Live review must start outside a database transaction")
    _post(request)
    _authorize(request, department_id)
    binding = _session_binding(request)
    cleanup_reviews()
    # Explicit live retrieval only; caller cannot inject documents, URLs or verification flags.
    agreements = assemble_agreement_set(verify_document_set(_legal_dir(), request_context=True))
    validate_eligibility(agreements, _now())
    for language in ("de", "en"):
        annex_a_statement(agreements, language)
    payload = encode_evidence(agreements)
    with transaction.atomic():
        department = _authorize(request, department_id, lock=True)
        require(binding == _session_binding(request), "Authenticated session changed")
        _trust(agreements)
        decision = _decision(department)
        DepartmentAgreementReview.objects.filter(
            actor_id=_actor(request).pk, department=department, state="ACTIVE"
        ).update(state="CANCELLED")
        DepartmentAgreementReview.objects.filter(
            actor_id=_actor(request).pk, department=department
        ).exclude(state="ACTIVE").delete()
        now = _now()
        review = DepartmentAgreementReview.objects.create(
            department=department,
            actor_id=_actor(request).pk,
            session_binding=binding,
            created_at=now,
            expires_at=now + REVIEW_LIFETIME,
            decision_generation=decision.generation,
            payload=payload,
            payload_sha256=sha256(payload),
        )
    return review.id


def _bound_review(
    request: HttpRequest, department_id: UUID, review_id: UUID, *, lock: bool = False
) -> DepartmentAgreementReview:
    query = (
        DepartmentAgreementReview.objects.select_for_update()
        if lock
        else DepartmentAgreementReview.objects.all()
    )
    review = query.filter(
        pk=review_id, actor_id=_actor(request).pk, department_id=department_id
    ).first()
    now = _now()
    if (
        review is None
        or review.state != "ACTIVE"
        or not review.created_at <= now < review.expires_at
        or not hmac.compare_digest(review.session_binding, _session_binding(request))
    ):
        raise StaleReview("Review unavailable or expired; explicitly start a new review")
    generation = (
        DepartmentLegalDecision.objects.filter(department_id=department_id)
        .values_list("generation", flat=True)
        .first()
    )
    if generation != review.decision_generation:
        raise StaleReview("Departmental decision changed; start a new review")
    return review


@dataclass(frozen=True)
class ReviewDocuments:
    review_id: UUID
    expires_at: datetime
    agreements: AssembledAgreementSet = field(repr=False)


def get_review(*, request: HttpRequest, department_id: UUID, review_id: UUID) -> ReviewDocuments:
    _authorize(request, department_id)
    review = _bound_review(request, department_id, review_id)
    require(sha256(bytes(review.payload)) == review.payload_sha256, "Review integrity failure")
    agreements = decode_evidence(bytes(review.payload))
    _trust(agreements)
    validate_eligibility(agreements, _now())
    return ReviewDocuments(review.id, review.expires_at, agreements)


def cancel_review(*, request: HttpRequest, department_id: UUID, review_id: UUID) -> None:
    _post(request)
    with transaction.atomic():
        _authorize(request, department_id, lock=True)
        review = _bound_review(request, department_id, review_id, lock=True)
        review.state = "CANCELLED"
        review.save(update_fields=("state",))


def _software_commit() -> str:
    # Only the existing root-owned, completed SHA-addressed installer release layout.
    base = Path(settings.BASE_DIR).resolve()
    if (
        os.name != "posix"
        or base.parent != Path("/srv/firedash/releases")
        or not re.fullmatch(r"[0-9a-f]{40}", base.name)
    ):
        return ""
    for path in (base, base.parent, base.parent.parent, base / ".firedash-release-complete"):
        try:
            info = path.stat()
        except OSError:
            return ""
        if info.st_uid != 0 or info.st_mode & 0o022 or path.is_symlink():
            return ""
    return base.name


def _complete_onboarding(decision: DepartmentLegalDecision, actor: User, now: datetime) -> None:
    if decision.onboarding_required and decision.onboarding_completed_at is None:
        decision.onboarding_completed_at = now
        record_event(
            action="legal.department_onboarding_completed",
            department=decision.department,
            actor_user=actor,
            target_type="department",
            target_uuid=decision.department_id,
        )


@sensitive_variables()
def accept_review(
    *,
    request: HttpRequest,
    department_id: UUID,
    review_id: UUID,
    organization_name: str,
    representative_name: str,
    representative_role: str,
    authority_confirmed: bool,
    annex_a_confirmed: bool,
    final_confirmed: bool,
    presentation_language: str,
    return_url: str,
) -> UUID:
    require(
        not connection.in_atomic_block,
        "Acceptance verification must start outside a database transaction",
    )
    _post(request)
    _authorize(request, department_id)
    require_recent_reauthentication(request, return_url=return_url)
    try:
        require(
            all(
                value is True for value in (authority_confirmed, annex_a_confirmed, final_confirmed)
            ),
            "Separate explicit authority, Annex A and final confirmations are required",
        )
        require(
            all(
                type(value) is str
                for value in (organization_name, representative_name, representative_role)
            ),
            "Identity fields must be text",
        )
        organization = validate_identity(organization_name)
        representative = validate_identity(representative_name, representative=True)
        role = validate_identity(representative_role)
        require(presentation_language in ("de", "en"), "Unsupported presentation language")
    except EULAError as error:
        raise InvalidConsent(str(error)) from None
    reviewed = get_review(request=request, department_id=department_id, review_id=review_id)
    agreements = reviewed.agreements
    annex_a_statement(agreements, presentation_language)
    verify_retained_signatures(
        agreements.provenance, agreements.provenance.public_key_bytes, request_context=True
    )
    payload = encode_evidence(agreements)
    with _persistence(), transaction.atomic():
        department = _authorize(request, department_id, lock=True)
        require_recent_reauthentication(request, return_url=return_url)
        decision = _decision(department)
        review = _bound_review(request, department_id, review_id, lock=True)
        require(
            bytes(review.payload) == payload and sha256(payload) == review.payload_sha256,
            "Review changed during verification; start a new review",
        )
        _trust(agreements)
        now = _now()
        validate_eligibility(agreements, now)
        acceptance = DepartmentAcceptance.objects.create(
            department=department,
            department_name=department.name,
            department_short_code=department.short_code,
            actor_id=_actor(request).pk,
            organization_name=organization,
            representative_name=representative,
            representative_role=role,
            authority_confirmed=True,
            annex_a_confirmed=True,
            final_confirmed=True,
            agreement_version=agreements.agreement_version,
            agreement_revision=agreements.agreement_revision,
            provider_revision=agreements.provider_revision,
            effective_date=agreements.effective_date,
            authoritative_language=agreements.authoritative_language,
            presentation_language=presentation_language,
            german_sha256=agreements.german.sha256,
            english_sha256=agreements.english.sha256,
            agreement_set_sha256=agreements.agreement_set_sha256,
            manifest_sha256=agreements.provenance.manifest_sha256,
            public_key_sha256=agreements.provenance.public_key_sha256,
            payload=payload,
            payload_sha256=sha256(payload),
            accepted_at=now,
            software_commit=_software_commit(),
            review_id=review.id,
        )
        decision.mode = DepartmentLegalDecision.Mode.SUPPLEMENTARY
        decision.decided_at, decision.actor_id = now, _actor(request).pk
        decision.decision_identity = sha256(
            agreements.provenance.manifest_bytes + agreements.provenance.public_key_bytes
        )
        decision.current_acceptance = acceptance
        decision.generation += 1
        _complete_onboarding(decision, _actor(request), now)
        decision.save()
        review.state = "CONSUMED"
        review.save(update_fields=("state",))
        record_event(
            action="legal.department_accepted",
            actor_user=request.user,
            department=department,
            target_type="department_acceptance",
            target_uuid=acceptance.id,
            metadata={
                "agreement_version": agreements.agreement_version,
                "agreement_revision": agreements.agreement_revision,
                "provider_revision": agreements.provider_revision,
                "agreement_set_sha256": agreements.agreement_set_sha256,
            },
        )
        return acceptance.id


def select_agpl_only(
    *,
    request: HttpRequest,
    department_id: UUID,
    return_url: str,
    expected_identity: str | None = None,
) -> None:
    _post(request)
    _authorize(request, department_id)
    if expected_identity is None:
        require_recent_reauthentication(request, return_url=return_url)
    with transaction.atomic():
        department = _authorize(request, department_id, lock=True)
        decision = _decision(department)
        identity = supplementary_decision_identity(_legal_dir()) or "unavailable"
        require(
            expected_identity is None or expected_identity == identity,
            "The agreement identity changed. Reload this page.",
        )
        now = _now()
        decision.mode, decision.decided_at, decision.actor_id = "AGPL_ONLY", now, _actor(request).pk
        decision.decision_identity = identity
        decision.generation += 1
        # Preserve current_acceptance: this decision does not terminate a contract.
        _complete_onboarding(decision, _actor(request), now)
        decision.save()
        DepartmentAgreementReview.objects.filter(department=department, state="ACTIVE").update(
            state="CANCELLED"
        )
        record_event(
            action="legal.department_agpl_only",
            actor_user=request.user,
            department=department,
            target_type="department",
            target_uuid=department.id,
            metadata={"agreement_identity": identity},
        )


def acceptance_history(
    *, request: HttpRequest, department_id: UUID
) -> QuerySet[DepartmentAcceptance]:
    _authorize(request, department_id)
    return (
        DepartmentAcceptance.objects.filter(department_id=department_id)
        .defer("payload", "organization_name", "representative_name", "representative_role")
        .order_by("-accepted_at", "-id")
    )


def historical_evidence(
    *, request: HttpRequest, department_id: UUID, acceptance_id: UUID, return_url: str
) -> ReviewDocuments:
    _authorize(request, department_id)
    require_recent_reauthentication(request, return_url=return_url)
    record = DepartmentAcceptance.objects.filter(
        pk=acceptance_id, department_id=department_id
    ).first()
    if record is None:
        raise EULAError("Departmental acceptance not found")
    require(record.accepted_at <= _now(), "Invalid evidence acceptance timestamp")
    require(sha256(bytes(record.payload)) == record.payload_sha256, "Evidence integrity failure")
    agreements = decode_evidence(bytes(record.payload))
    # Historical trust must still be independently supplied by the release. A changed
    # trust root is unavailable here, not silently trusted from the record itself.
    _, _, trusted_key, _ = read_release_inputs(_legal_dir())
    require(
        trusted_key == agreements.provenance.public_key_bytes,
        "Historical signing key unavailable in the trusted release",
    )
    validate_eligibility(agreements, record.accepted_at)
    require(record_metadata_matches(record, agreements), "Evidence metadata integrity failure")
    verify_retained_signatures(agreements.provenance, trusted_key, request_context=True)
    return ReviewDocuments(record.review_id, record.accepted_at, agreements)


def record_metadata_matches(
    record: DepartmentAcceptance, agreements: AssembledAgreementSet
) -> bool:
    return bool(
        record.agreement_version == agreements.agreement_version
        and record.agreement_revision == agreements.agreement_revision
        and record.provider_revision == agreements.provider_revision
        and str(record.effective_date) == agreements.effective_date
        and record.authoritative_language == agreements.authoritative_language
        and record.presentation_language in ("de", "en")
        and record.german_sha256 == agreements.german.sha256
        and record.english_sha256 == agreements.english.sha256
        and record.agreement_set_sha256 == agreements.agreement_set_sha256
        and record.manifest_sha256 == agreements.provenance.manifest_sha256
        and record.public_key_sha256 == agreements.provenance.public_key_sha256
        and record.method == "web"
        and record.evidence_schema == 1
        and record.authority_confirmed
        and record.annex_a_confirmed
        and record.final_confirmed
    )


def initial_selection_required(*, request: HttpRequest, department_id: UUID) -> bool:
    department = _authorize(request, department_id)
    decision = DepartmentLegalDecision.objects.filter(department=department).first()
    if (
        decision is None
        or not decision.onboarding_required
        or decision.onboarding_completed_at is not None
    ):
        return False
    from apps.organizations.legal import (
        _infrastructure_department_status,
        current_infrastructure_status,
        own_department_association,
    )

    status = _infrastructure_department_status(
        department, own_department_association(), current_infrastructure_status()
    )
    return not status.is_accepted


def complete_infrastructure_onboarding(*, request: HttpRequest, department_id: UUID) -> None:
    """Explicit mutation: applicable confirmed infrastructure coverage, never copied evidence."""
    _post(request)
    from apps.organizations.legal import (
        _infrastructure_department_status,
        current_infrastructure_status,
        own_department_association,
    )

    with transaction.atomic():
        department = _authorize(request, department_id, lock=True)
        status = _infrastructure_department_status(
            department, own_department_association(), current_infrastructure_status()
        )
        require(status.is_accepted, "Confirmed applicable infrastructure acceptance is required")
        decision = _decision(department)
        _complete_onboarding(decision, _actor(request), _now())
        decision.save(update_fields=("onboarding_completed_at",))


def get_department_status(*, request: HttpRequest, department_id: UUID) -> "DepartmentLegalStatus":
    """Minimal projection: global administration grants visibility, never acceptance authority."""
    from apps.authorization.scopes import is_system_admin
    from apps.authorization.services import require_system_admin
    from apps.organizations.legal import (
        current_infrastructure_status,
        department_legal_status,
        own_department_association,
    )

    actor = User.objects.filter(pk=_actor(request).pk, is_active=True).first()
    if actor is None:
        raise PermissionDenied("Active authenticated account required")
    if is_system_admin(actor):
        require_system_admin(actor)
        department = Department.objects.get(pk=department_id)
    else:
        department = _authorize(request, department_id)
    return department_legal_status(
        department, own_department_association(), current_infrastructure_status()
    )
