# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID, uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Subquery
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.services import record_event
from apps.authorization.services import require_department_admin
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department, Station
from apps.privacy.consent_policy import ConsentAction, ConsentEvaluation, evaluate_consent
from apps.privacy.models import (
    ConsentEvent,
    EffectiveConsent,
    EffectiveScopeConsent,
    PrivacyDeclaration,
    PrivacyPortalVersion,
    PrivacySubject,
)
from apps.privacy.portal_versions import (
    PortalBlock,
    _digest,
    _latest_portal_versions,
    _utc_timestamp,
    _verified_blocks,
)
from apps.privacy.services import _read_policy
from apps.privacy.types import (
    ConsentAuthenticationMethod,
    ConsentEventKind,
    ConsentState,
    DataScope,
    DeclarationKind,
)


@dataclass(frozen=True)
class ConsentPurpose:
    definition_id: UUID
    revision: int


@dataclass(frozen=True)
class _Decision:
    block: PortalBlock
    kind: ConsentEventKind
    original_event: ConsentEvent | None = None

    def snapshot(self) -> dict[str, object]:
        data: dict[str, object] = {"block": self.block, "event_kind": self.kind}
        if self.original_event is not None:
            declaration = self.original_event.declaration
            original_portal = declaration.evidence_snapshot["portal"]
            data["original_grant"] = {
                "event_id": self.original_event.id,
                "declaration_id": str(declaration.id),
                "evidence_digest": declaration.evidence_digest,
                "portal_version_id": str(declaration.portal_version_id),
                "portal_digest": original_portal["digest"],
                "withdrawal_text": original_portal["snapshot"]["content"]["withdrawal"],
            }
        return data


class ConsentConflict(ValidationError):
    """The request must be presented and confirmed again, or used a conflicting key."""


def _lock_subject(department_id: UUID, subject_id: UUID) -> PrivacySubject:
    lock_department_sources(department_id)
    # Withdrawals remain available to an authenticated subject independently of
    # the current form or portal setting. Department membership comes from the DB.
    if not Department.objects.select_for_update(no_key=True).filter(pk=department_id).exists():
        raise PermissionDenied("Privacy subject is unavailable in this department.")
    subject = (
        PrivacySubject.objects.select_for_update()
        .filter(pk=subject_id, department_id=department_id)
        .first()
    )
    if subject is None:
        raise PermissionDenied("Privacy subject is unavailable in this department.")
    return subject


def _request_digest(
    *,
    kind: DeclarationKind,
    authentication: ConsentAuthenticationMethod,
    payload: dict[str, object],
) -> str:
    if authentication not in ConsentAuthenticationMethod.values:
        raise ValidationError("Unsupported consent authentication method.")
    return _digest(
        {
            "format": "firedash-consent-request-v1",
            "kind": kind,
            "authentication": authentication,
            "payload": payload,
        }
    )


def _replay(subject: PrivacySubject, key: UUID, digest: str) -> PrivacyDeclaration | None:
    replay = PrivacyDeclaration.objects.filter(subject=subject, idempotency_key=key).first()
    if replay is not None and replay.request_digest != digest:
        raise ConsentConflict(
            "This idempotency key already belongs to a different consent request."
        )
    return replay


def _latest_declaration(subject: PrivacySubject) -> PrivacyDeclaration | None:
    return PrivacyDeclaration.objects.filter(subject=subject).order_by("-sequence").first()


def _record_decisions(
    *,
    subject: PrivacySubject,
    previous: PrivacyDeclaration | None,
    portal: PrivacyPortalVersion | None,
    kind: DeclarationKind,
    decisions: list[_Decision],
    authentication: ConsentAuthenticationMethod,
    idempotency_key: UUID,
    request_digest: str,
    first_name: str,
    last_name: str,
) -> PrivacyDeclaration:
    station = (
        Station.objects.filter(pk=subject.station_id, department_id=subject.department_id).first()
        if subject.station_id
        else None
    )
    declaration = PrivacyDeclaration(
        id=uuid4(),
        department_id=subject.department_id,
        subject=subject,
        previous=previous,
        sequence=previous.sequence + 1 if previous else 1,
        portal_version=portal,
        kind=kind,
        authentication_method=authentication,
        idempotency_key=idempotency_key,
        request_digest=request_digest,
        recorded_at=timezone.now(),
    )
    declaration.evidence_snapshot = {
        "format": "firedash-privacy-declaration-v1",
        "id": str(declaration.id),
        "department_id": str(subject.department_id),
        "subject_id": str(subject.id),
        "previous_id": str(previous.id) if previous else None,
        "sequence": declaration.sequence,
        "kind": kind,
        "request_digest": request_digest,
        "authentication": authentication,
        "recorded_at": _utc_timestamp(declaration.recorded_at),
        "identity": {"first_name": first_name, "last_name": last_name, "email": subject.email},
        "station": (
            {"id": str(station.id), "name": station.name, "short_code": station.short_code}
            if station
            else None
        ),
        "portal": {"digest": portal.content_digest, "snapshot": portal.content_snapshot}
        if portal
        else None,
        "decisions": [decision.snapshot() for decision in decisions],
    }
    declaration.evidence_digest = _digest(declaration.evidence_snapshot)
    declaration.save()
    events = ConsentEvent.objects.bulk_create(
        [
            ConsentEvent(
                declaration=declaration,
                subject=subject,
                department_id=subject.department_id,
                definition_id=decision.block["definition_id"],
                definition_version_id=decision.block["definition_version_id"],
                purpose_revision=decision.block["purpose_revision"],
                position=position,
                kind=decision.kind,
                scopes=decision.block["scopes"],
            )
            for position, decision in enumerate(decisions, start=1)
        ]
    )
    for event in events:
        EffectiveConsent.objects.update_or_create(
            subject=subject,
            definition_id=event.definition_id,
            purpose_revision=event.purpose_revision,
            defaults={"event": event},
        )
        for scope in event.scopes:
            EffectiveScopeConsent.objects.update_or_create(
                subject=subject, scope=scope, defaults={"event": event}
            )
    # Multiple historical grants can overlap on withdrawal. Their deterministic
    # order gives the last such event the scope pointer; all evidence is retained.
    record_event(
        action="privacy.declaration_recorded",
        department=subject.department,
        target_type="privacy_declaration",
        target_uuid=declaration.id,
        metadata={
            "kind": kind,
            "granted": sum(
                decision.kind == ConsentEventKind.CONSENT_GRANTED for decision in decisions
            ),
            "declined": sum(
                decision.kind == ConsentEventKind.CONSENT_DECLINED for decision in decisions
            ),
            "withdrawn": sum(
                decision.kind == ConsentEventKind.CONSENT_WITHDRAWN for decision in decisions
            ),
        },
    )
    return declaration


@transaction.atomic
def _submit_consent(
    *,
    department_id: UUID,
    subject_id: UUID,
    portal_version_id: UUID,
    expected_latest_declaration_id: UUID | None,
    idempotency_key: UUID,
    authentication: ConsentAuthenticationMethod,
    answers: Mapping[UUID, ConsentState],
    first_name: str,
    last_name: str,
) -> PrivacyDeclaration:
    """Private write primitive. Caller must authenticate the exact subject and confirm the form."""
    submitted_answers = {str(definition_id): state for definition_id, state in answers.items()}
    if len(submitted_answers) != len(answers):
        raise ValidationError("Duplicate answers are invalid.")
    digest = _request_digest(
        kind=DeclarationKind.SUBMISSION,
        authentication=authentication,
        payload={
            "portal_version_id": str(portal_version_id),
            "expected_latest_declaration_id": str(expected_latest_declaration_id)
            if expected_latest_declaration_id
            else None,
            "answers": submitted_answers,
            "first_name": first_name,
            "last_name": last_name,
        },
    )
    subject = _lock_subject(department_id, subject_id)
    replay = _replay(subject, idempotency_key, digest)
    if replay is not None:
        return replay
    if any(not name.strip() or len(name) > 150 for name in (first_name, last_name)):
        raise ValidationError("Confirmed first and last names are required.")
    if any(
        state not in (ConsentState.GRANTED, ConsentState.DECLINED) for state in answers.values()
    ):
        raise ValidationError("Each answer must explicitly grant or decline consent.")

    portal = _latest_portal_versions(department_id).first()
    previous = _latest_declaration(subject)
    if (
        portal is None
        or portal.id != portal_version_id
        or (expected_latest_declaration_id != (previous.id if previous else None))
    ):
        raise ConsentConflict(
            "The form or latest declaration changed. Present the form for fresh confirmation."
        )
    blocks = _verified_blocks(portal)
    if submitted_answers.keys() != {block["definition_id"] for block in blocks}:
        raise ValidationError("Exactly one explicit answer is required for every displayed block.")
    decisions = [
        _Decision(
            block,
            ConsentEventKind.CONSENT_GRANTED
            if submitted_answers[block["definition_id"]] == ConsentState.GRANTED
            else ConsentEventKind.CONSENT_DECLINED,
        )
        for block in blocks
    ]
    return _record_decisions(
        subject=subject,
        previous=previous,
        portal=portal,
        kind=DeclarationKind.SUBMISSION,
        decisions=decisions,
        authentication=authentication,
        idempotency_key=idempotency_key,
        request_digest=digest,
        first_name=first_name,
        last_name=last_name,
    )


@transaction.atomic
def _withdraw_consent(
    *,
    department_id: UUID,
    subject_id: UUID,
    idempotency_key: UUID,
    authentication: ConsentAuthenticationMethod,
    purpose: ConsentPurpose | None = None,
) -> PrivacyDeclaration:
    """Withdraw one granted purpose or every granted purpose after member authentication."""
    digest = _request_digest(
        kind=DeclarationKind.WITHDRAWAL,
        authentication=authentication,
        payload={
            "purpose": {"definition_id": str(purpose.definition_id), "revision": purpose.revision}
            if purpose
            else None,
        },
    )
    subject = _lock_subject(department_id, subject_id)
    replay = _replay(subject, idempotency_key, digest)
    if replay is not None:
        return replay

    granted = EffectiveConsent.objects.filter(
        subject=subject, event__kind=ConsentEventKind.CONSENT_GRANTED
    )
    if purpose is not None:
        granted = granted.filter(
            definition_id=purpose.definition_id, purpose_revision=purpose.revision
        )
    grants = granted.select_related("event__declaration__portal_version").order_by(
        "definition_id", "purpose_revision"
    )
    historical_forms: dict[UUID, dict[int, PortalBlock]] = {}
    decisions = []
    for grant in grants:
        source = grant.event.declaration
        portal = source.portal_version
        if portal is None or _digest(source.evidence_snapshot) != source.evidence_digest:
            raise ValidationError("Historical grant evidence is invalid.")
        if portal.id not in historical_forms:
            historical_forms[portal.id] = {
                block["definition_version_id"]: block for block in _verified_blocks(portal)
            }
        block = historical_forms[portal.id].get(grant.event.definition_version_id)
        if block is None or block["scopes"] != grant.event.scopes:
            raise ValidationError("Historical grant scopes are invalid.")
        decisions.append(_Decision(block, ConsentEventKind.CONSENT_WITHDRAWN, grant.event))
    previous = _latest_declaration(subject)
    if not decisions or previous is None:
        raise ValidationError("There is no matching granted consent to withdraw.")
    # A subject may have been invited with no names. Use their most recent
    # recorded confirmation for any name still unset on the subject.
    identity = previous.evidence_snapshot["identity"]
    return _record_decisions(
        subject=subject,
        previous=previous,
        portal=None,
        kind=DeclarationKind.WITHDRAWAL,
        decisions=decisions,
        authentication=authentication,
        idempotency_key=idempotency_key,
        request_digest=digest,
        first_name=subject.first_name or identity["first_name"],
        last_name=subject.last_name or identity["last_name"],
    )


def _read_subject(*, actor: User, department: Department, subject_id: UUID) -> PrivacySubject:
    require_department_admin(actor, department)
    subject = PrivacySubject.objects.filter(pk=subject_id, department=department).first()
    if subject is None:
        raise PermissionDenied("Privacy subject is unavailable in this department.")
    return subject


def get_purpose_consent(
    *, actor: User, department: Department, subject_id: UUID, purpose: ConsentPurpose
) -> ConsentState:
    subject = _read_subject(actor=actor, department=department, subject_id=subject_id)
    decision = (
        EffectiveConsent.objects.select_related("event")
        .filter(
            subject=subject,
            definition_id=purpose.definition_id,
            purpose_revision=purpose.revision,
        )
        .first()
    )
    return decision.state if decision else ConsentState.UNDECIDED


def _scope_state(subject: PrivacySubject, scope: DataScope) -> ConsentState:
    # Read the projection and authoritative publication using the same SQL snapshot.
    decision = (
        EffectiveScopeConsent.objects.filter(subject=subject, scope=scope)
        .select_related("event__declaration__portal_version")
        .annotate(
            current_form=Subquery(
                _latest_portal_versions(subject.department_id).values("content_snapshot")[:1]
            )
        )
        .first()
    )
    if decision is None:
        return ConsentState.UNDECIDED
    event = decision.event
    if event.state == ConsentState.DECLINED:
        return ConsentState.DECLINED
    source_form = event.declaration.portal_version
    if source_form is not None and decision.current_form is not None:
        for block in decision.current_form["blocks"]:
            if (
                block["definition_id"] == str(event.definition_id)
                and block["purpose_revision"] == event.purpose_revision
                and scope in block["scopes"]
                and block["applicable_since"] <= source_form.version_number
            ):
                return ConsentState.GRANTED
    return ConsentState.UNDECIDED


def get_scope_consent(
    *, actor: User, department: Department, subject_id: UUID, scope: DataScope
) -> ConsentState:
    subject = _read_subject(actor=actor, department=department, subject_id=subject_id)
    return _scope_state(subject, DataScope(scope))


def evaluate_subject_consent(
    *,
    actor: User,
    department: Department,
    subject_id: UUID,
    scope: DataScope,
    action: ConsentAction,
) -> ConsentEvaluation:
    subject = _read_subject(actor=actor, department=department, subject_id=subject_id)
    scope = DataScope(scope)
    return evaluate_consent(
        action=action,
        scope=scope,
        state=_scope_state(subject, scope),
        expected=scope in _read_policy(department).expected_consent_scopes,
    )
