# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import (
    BooleanField,
    Case,
    Exists,
    Expression,
    F,
    Func,
    IntegerField,
    JSONField,
    OuterRef,
    Q,
    Subquery,
    TextField,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce, Concat
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.services import record_event
from apps.authorization.services import require_department_admin
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department, Station
from apps.privacy.consent_policy import ConsentAction, ConsentEvaluation, evaluate_consent
from apps.privacy.evidence import family_declarations, verified_evidence, verified_identity
from apps.privacy.models import (
    ConsentEvent,
    DeclarationIdentity,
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
from apps.privacy.reconciliation import review_confirmed_identity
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
    answer_label: str | None = None

    def snapshot(self) -> dict[str, object]:
        data: dict[str, object] = {"block": self.block, "event_kind": self.kind}
        if self.answer_label is not None:
            data["answer_label"] = self.answer_label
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
    if subject is None or subject.closed_at is not None:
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
    if replay is not None and verified_identity(replay).request_digest != digest:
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
    identity_changed: bool = False,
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
        recorded_at=timezone.now(),
    )
    declaration.evidence_snapshot = {
        "format": "firedash-privacy-declaration-v2",
        "id": str(declaration.id),
        "department_id": str(subject.department_id),
        "subject_id": str(subject.id),
        "previous_id": str(previous.id) if previous else None,
        "sequence": declaration.sequence,
        "kind": kind,
        "authentication": authentication,
        "recorded_at": _utc_timestamp(declaration.recorded_at),
        "email": subject.email or "",
        "portal": {"digest": portal.content_digest, "snapshot": portal.content_snapshot}
        if portal
        else None,
        "decisions": [decision.snapshot() for decision in decisions],
    }
    declaration.evidence_digest = _digest(declaration.evidence_snapshot)
    declaration.save()
    identity = {
        "format": "firedash-privacy-declaration-identity-v1",
        "declaration_id": str(declaration.id),
        "first_name": first_name,
        "last_name": last_name,
        "station": (
            {"id": str(station.id), "name": station.name, "short_code": station.short_code}
            if station
            else None
        ),
    }
    DeclarationIdentity.objects.create(
        declaration=declaration,
        snapshot=identity,
        digest=_digest(identity),
        request_digest=request_digest,
    )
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
    if identity_changed:
        from apps.privacy.models import NoOperationalNeed

        NoOperationalNeed.objects.filter(subject=subject).delete()
        review_confirmed_identity(subject)
    scopes = {DataScope(scope) for event in events for scope in event.scopes}
    refusal = any(event.state == ConsentState.DECLINED and event.scopes for event in events)
    # A first grant and an undecided state publish the same ordinary data.
    # Previous personnel refusal may also affect a later report-only grant.
    prior_refusal_scopes = scopes | (
        {DataScope.PERSONNEL} if DataScope.REPORT_RECIPIENT in scopes else set()
    )
    if (
        identity_changed
        or refusal
        or (
            scopes
            and ConsentEvent.objects.filter(
                Q(subject=subject) | Q(subject__merged_into=subject),
                department_id=subject.department_id,
                scopes__overlap=list(prior_refusal_scopes),
            )
            .exclude(kind=ConsentEventKind.CONSENT_GRANTED)
            .exists()
        )
    ):
        from apps.privacy.cleanup import queue_refusal_cleanup

        queue_refusal_cleanup(
            subject.department,
            subject.id,
            DataScope if identity_changed else scopes,
            retry_pending=identity_changed or refusal,
        )
    return declaration


def purpose_window():
    # A submission records the published block. A standalone withdrawal
    # records the original grant block at the withdrawal event's position.
    # Only continuous publication preserves the same applicability start.
    return Func(
        F("event__declaration__evidence_snapshot"),
        Value("decisions"),
        Cast(F("event__position") - 1, TextField()),
        Value("block"),
        Value("applicable_since"),
        function="jsonb_extract_path",
        output_field=JSONField(),
    )


def current_individual_decisions(blocks):
    """Set-based scope-free part of _applicable_purpose_decisions.

    One lookup map per publication. Only standalone withdrawals need the
    original block's scalar window, never return evidence to the inventory.
    """
    starts = {
        f"{block['definition_id']}:{block['purpose_revision']}": block["applicable_since"]
        for block in blocks
        if not block["scopes"]
    }
    key = Concat(
        Cast("definition_id", TextField()),
        Value(":", output_field=TextField()),
        Cast("purpose_revision", TextField()),
    )
    start = Func(
        Value(starts, output_field=JSONField()),
        key,
        function="jsonb_extract_path",
        output_field=JSONField(),
    )
    return (
        EffectiveConsent.objects.filter(event__scopes=[])
        .alias(required_start=start)
        .filter(
            Case(
                When(
                    event__declaration__portal_version__isnull=True,
                    then=Q(
                        event__kind=ConsentEventKind.CONSENT_WITHDRAWN,
                        required_start=purpose_window(),
                    ),
                ),
                output_field=BooleanField(),
                default=Q(
                    event__declaration__portal_version__version_number__gte=Cast(
                        "required_start", IntegerField()
                    )
                ),
            )
        )
    )


def _purpose_decisions(subject: PrivacySubject) -> dict[ConsentPurpose, ConsentEvent]:
    return {
        ConsentPurpose(row.definition_id, row.purpose_revision): row.event
        for row in EffectiveConsent.objects.filter(subject=subject).select_related(
            "event__declaration__portal_version", "event__subject"
        )
    }


def _applicable_purpose_decisions(
    subject: PrivacySubject,
    blocks: Sequence[PortalBlock],
    *,
    purposes: dict[ConsentPurpose, ConsentEvent] | None = None,
) -> dict[str, ConsentEvent]:
    if purposes is None:
        purposes = _purpose_decisions(subject)
    scopes = {
        row.scope: row.event
        for row in EffectiveScopeConsent.objects.filter(subject=subject).select_related(
            "event__declaration__portal_version"
        )
    }
    applicable = {}
    historical_forms: dict[UUID, dict[int, PortalBlock]] = {}
    events = [
        purposes.get(ConsentPurpose(UUID(block["definition_id"]), block["purpose_revision"]))
        for block in blocks
    ]
    references = {
        event.id: _original_grant_id(event)
        for event in events
        if event is not None
        and event.kind == ConsentEventKind.CONSENT_WITHDRAWN
        and event.declaration.portal_version is None
    }
    originals = (
        ConsentEvent.objects.filter(
            department_id=subject.department_id,
            declaration__in=family_declarations(subject),
            declaration__kind=DeclarationKind.SUBMISSION,
            kind=ConsentEventKind.CONSENT_GRANTED,
        )
        .select_related("declaration__portal_version")
        .in_bulk(references.values())
        if references
        else {}
    )
    for block, event in zip(blocks, events, strict=True):
        if event is None:
            continue
        source = event.declaration.portal_version
        if event.kind == ConsentEventKind.CONSENT_WITHDRAWN and source is None:
            source, original_block = _standalone_withdrawal_context(
                subject, event, originals.get(references[event.id]), historical_forms
            )
            if original_block["applicable_since"] != block["applicable_since"]:
                continue
        if (
            source is None
            or source.version_number < block["applicable_since"]
            or event.scopes != block["scopes"]
        ):
            continue
        if event.state == ConsentState.GRANTED and any(
            scope not in scopes
            or _applicable_scope_state(scopes[scope], DataScope(scope), blocks)
            != ConsentState.GRANTED
            for scope in block["scopes"]
        ):
            continue
        applicable[block["definition_id"]] = event
    return applicable


def _historical_grant_block(
    event: ConsentEvent, forms: dict[UUID, dict[int, PortalBlock]]
) -> PortalBlock:
    source = event.declaration
    portal = source.portal_version
    if portal is None or _digest(source.evidence_snapshot) != source.evidence_digest:
        raise ValidationError("Historical grant evidence is invalid.")
    if portal.id not in forms:
        forms[portal.id] = {
            block["definition_version_id"]: block for block in _verified_blocks(portal)
        }
    block = forms[portal.id].get(event.definition_version_id)
    if block is None or block["scopes"] != event.scopes:
        raise ValidationError("Historical grant scopes are invalid.")
    return block


def _recorded_decision(event: ConsentEvent) -> dict[str, object]:
    evidence = verified_evidence(event.declaration)
    decisions = evidence.get("decisions")
    if (
        evidence.get("recorded_at") == _utc_timestamp(event.declaration.recorded_at)
        and isinstance(decisions, list)
        and 1 <= event.position <= len(decisions)
    ):
        decision = decisions[event.position - 1]
        if isinstance(decision, dict) and decision.get("event_kind") == event.kind:
            return decision
    raise ValidationError("Historical decision evidence is invalid.")


def _original_grant_id(event: ConsentEvent) -> int:
    reference = _recorded_decision(event).get("original_grant")
    if not isinstance(reference, dict) or type(reference.get("event_id")) is not int:
        raise ValidationError("Historical withdrawal evidence is invalid.")
    return int(reference["event_id"])


def _standalone_withdrawal_context(
    subject: PrivacySubject,
    event: ConsentEvent,
    original: ConsentEvent | None,
    forms: dict[UUID, dict[int, PortalBlock]],
) -> tuple[PrivacyPortalVersion, PortalBlock]:
    invalid = ValidationError("Historical withdrawal evidence is invalid.")
    if (
        event.declaration.kind != DeclarationKind.WITHDRAWAL
        or event.department_id != subject.department_id
        or (event.subject.merged_into_id or event.subject_id) != subject.id
    ):
        raise invalid
    if (
        original is None
        or original.id >= event.id
        or original.definition_id != event.definition_id
        or original.definition_version_id != event.definition_version_id
        or original.purpose_revision != event.purpose_revision
        or original.scopes != event.scopes
    ):
        raise invalid
    recorded = _recorded_decision(event)
    source = original.declaration.portal_version
    if source is None or source.department_id != subject.department_id:
        raise invalid
    block = _historical_grant_block(original, forms)
    if (
        _recorded_decision(original)
        != _Decision(block, ConsentEventKind.CONSENT_GRANTED).snapshot()
        or recorded != _Decision(block, ConsentEventKind.CONSENT_WITHDRAWN, original).snapshot()
    ):
        raise invalid
    return source, block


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
    station_id: UUID | None = None,
    presentation_digest: str | None = None,
    validate_presentation: Callable[[], None] | None = None,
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
            **(
                {
                    "station_id": str(station_id) if station_id else None,
                    "presentation": presentation_digest,
                }
                if presentation_digest
                else {}
            ),
        },
    )
    subject = _lock_subject(department_id, subject_id)
    replay = _replay(subject, idempotency_key, digest)
    if replay is not None:
        return replay
    if subject.merged_into_id is not None:
        raise PermissionDenied("Privacy subject is unavailable for new declarations.")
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
    validate_report_answers(
        blocks,
        submitted_answers,
        personnel_refused=(
            current_scope_block(DataScope.PERSONNEL, blocks) is None
            and current_scope_block(DataScope.REPORT_RECIPIENT, blocks) is not None
            and _scope_state(subject, DataScope.PERSONNEL) == ConsentState.DECLINED
        ),
    )
    if validate_presentation is not None:
        validate_presentation()
    identity_changed = False
    previous_targets = set()
    if presentation_digest is not None and (
        subject.first_name,
        subject.last_name,
        subject.station_id,
    ) != (first_name, last_name, station_id):
        if (
            station_id
            and not Station.objects.filter(
                pk=station_id, department_id=department_id, active=True
            ).exists()
        ):
            raise ConsentConflict("Station selection changed.")
        from apps.privacy.operations import OperationalConsent, invalidate_publication_targets

        previous_targets = OperationalConsent(
            subject.department, prepare_reviews=True
        ).related_targets(subject.id)
        subject.first_name, subject.last_name, subject.station_id = (
            first_name,
            last_name,
            station_id,
        )
        subject.save(update_fields=("first_name", "last_name", "station", "updated_at"))
        identity_changed = True

    applicable = _applicable_purpose_decisions(subject, blocks)
    decisions = []
    historical_forms: dict[UUID, dict[int, PortalBlock]] = {}
    for block in blocks:
        definition = block["definition_id"]
        old = applicable.get(definition)
        if submitted_answers[definition] == ConsentState.GRANTED:
            decisions.append(_Decision(block, ConsentEventKind.CONSENT_GRANTED))
        elif old is not None and old.kind == ConsentEventKind.CONSENT_GRANTED:
            _historical_grant_block(old, historical_forms)
            decisions.append(
                _Decision(block, ConsentEventKind.CONSENT_WITHDRAWN, old, block["decline_label"])
            )
        else:
            decisions.append(_Decision(block, ConsentEventKind.CONSENT_DECLINED))
    declaration = _record_decisions(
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
        identity_changed=identity_changed,
    )
    if identity_changed:
        invalidate_publication_targets(subject.department, previous_targets, existing_only=True)
    return declaration


@transaction.atomic
def _withdraw_consent(
    *,
    department_id: UUID,
    subject_id: UUID,
    idempotency_key: UUID,
    authentication: ConsentAuthenticationMethod,
    purpose: ConsentPurpose | None = None,
    presentation_digest: str | None = None,
    validate_presentation: Callable[[], None] | None = None,
) -> PrivacyDeclaration:
    """Withdraw one granted purpose or every granted purpose after member authentication."""
    digest = _request_digest(
        kind=DeclarationKind.WITHDRAWAL,
        authentication=authentication,
        payload={
            "purpose": {"definition_id": str(purpose.definition_id), "revision": purpose.revision}
            if purpose
            else None,
            **({"presentation": presentation_digest} if presentation_digest else {}),
        },
    )
    subject = _lock_subject(department_id, subject_id)
    replay = _replay(subject, idempotency_key, digest)
    if replay is not None:
        return replay
    if subject.merged_into_id is not None:
        raise PermissionDenied("Privacy subject is unavailable for new declarations.")

    if validate_presentation is not None:
        validate_presentation()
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
        block = _historical_grant_block(grant.event, historical_forms)
        decisions.append(_Decision(block, ConsentEventKind.CONSENT_WITHDRAWN, grant.event))
    previous = _latest_declaration(subject)
    if not decisions:
        raise ValidationError("There is no matching granted consent to withdraw.")
    # A subject may have been invited with no names. Use their most recent
    # recorded confirmation for any name still unset on the subject.
    identity = verified_identity(previous).snapshot if previous else {}
    return _record_decisions(
        subject=subject,
        previous=previous,
        portal=None,
        kind=DeclarationKind.WITHDRAWAL,
        decisions=decisions,
        authentication=authentication,
        idempotency_key=idempotency_key,
        request_digest=digest,
        first_name=subject.first_name or identity.get("first_name", ""),
        last_name=subject.last_name or identity.get("last_name", ""),
    )


def _read_subject(*, actor: User, department: Department, subject_id: UUID) -> PrivacySubject:
    require_department_admin(actor, department)
    subject = PrivacySubject.objects.filter(pk=subject_id, department=department).first()
    if subject is None:
        raise PermissionDenied("Privacy subject is unavailable in this department.")
    return subject


def list_subject_declarations(
    *, actor: User, department: Department, subject_id: UUID
) -> tuple[PrivacyDeclaration, ...]:
    """Read the exact subject's original evidence in declaration order, even after retirement."""
    subject = _read_subject(actor=actor, department=department, subject_id=subject_id)
    return tuple(PrivacyDeclaration.objects.filter(subject=subject).order_by("sequence"))


def get_purpose_consent(
    *, actor: User, department: Department, subject_id: UUID, purpose: ConsentPurpose
) -> ConsentState:
    subject = _read_subject(actor=actor, department=department, subject_id=subject_id)
    decision = (
        EffectiveConsent.objects.select_related("event")
        .filter(
            subject_id=_canonical_id(subject),
            definition_id=purpose.definition_id,
            purpose_revision=purpose.revision,
        )
        .first()
    )
    return decision.state if decision else ConsentState.UNDECIDED


def _canonical_id(subject: PrivacySubject) -> Subquery:
    return Subquery(
        PrivacySubject.objects.filter(pk=subject.id, department_id=subject.department_id)
        .annotate(canonical_id=Coalesce("merged_into_id", "id"))
        .values("canonical_id")
    )


def current_scope_block(scope: DataScope, blocks: Sequence[PortalBlock]) -> PortalBlock | None:
    """The unique published grant requirement for a technical scope."""
    return next((block for block in blocks if scope in block["scopes"]), None)


def operational_scope_expression(department: Department, scope: DataScope) -> Expression:
    portal = _latest_portal_versions(department.pk).first()
    subjects = PrivacySubject.objects.filter(
        department=department,
        pk=OuterRef("privacy_subject_id"),
        merged_into__isnull=True,
        closed_at__isnull=True,
    ).annotate(
        scope_state=scope_state_expression(scope, _verified_blocks(portal) if portal else ())
    )
    return Coalesce(Subquery(subjects.values("scope_state")[:1]), Value("UNDECIDED"))


def _applicable_scope_state(
    event: ConsentEvent, scope: DataScope, blocks: Sequence[PortalBlock]
) -> ConsentState:
    if event.state == ConsentState.DECLINED:
        return ConsentState.DECLINED
    source_form = event.declaration.portal_version
    block = current_scope_block(scope, blocks)
    if (
        source_form is not None
        and block is not None
        and block["definition_id"] == str(event.definition_id)
        and block["purpose_revision"] == event.purpose_revision
        and block["applicable_since"] <= source_form.version_number
    ):
        return ConsentState.GRANTED
    return ConsentState.UNDECIDED


def scope_state_expression(scope: DataScope, blocks: Sequence[PortalBlock]) -> Expression:
    """Set-based equivalent of scope applicability, for canonical identity queries."""
    block = current_scope_block(scope, blocks)
    cases = [When(~Q(event__kind=ConsentEventKind.CONSENT_GRANTED), then=Value("DECLINED"))]
    if block is not None:
        cases.append(
            When(
                event__definition_id=block["definition_id"],
                event__purpose_revision=block["purpose_revision"],
                event__declaration__portal_version__version_number__gte=block["applicable_since"],
                then=Value("GRANTED"),
            )
        )
    projection = EffectiveScopeConsent.objects.filter(
        subject_id=OuterRef("pk"), scope=scope
    ).annotate(applicable_state=Case(*cases, default=Value("UNDECIDED")))
    return Coalesce(Subquery(projection.values("applicable_state")[:1]), Value("UNDECIDED"))


def _historical_personnel_refusal_after_report_grant(blocks: Sequence[PortalBlock]) -> Exists:
    report = current_scope_block(DataScope.REPORT_RECIPIENT, blocks)
    refusals = ConsentEvent.objects.filter(
        department_id=OuterRef("department_id"),
        scopes__contains=[DataScope.PERSONNEL],
        kind__in=(ConsentEventKind.CONSENT_DECLINED, ConsentEventKind.CONSENT_WITHDRAWN),
    ).filter(Q(subject_id=OuterRef("pk")) | Q(subject__merged_into_id=OuterRef("pk")))
    if report:
        valid_report = EffectiveScopeConsent.objects.filter(
            subject_id=OuterRef(OuterRef("pk")),
            scope=DataScope.REPORT_RECIPIENT,
            event__kind=ConsentEventKind.CONSENT_GRANTED,
            event__definition_id=UUID(report["definition_id"]),
            event__purpose_revision=report["purpose_revision"],
            event__declaration__portal_version__version_number__gte=report["applicable_since"],
        ).values("event__declaration__recorded_at")[:1]
        refusals = refusals.filter(
            declaration__recorded_at__gte=Coalesce(
                Subquery(valid_report), Value(datetime(1970, 1, 1, tzinfo=UTC))
            )
        )
    return Exists(refusals)


def _report_reauthorization_required(
    department_id: UUID,
    blocks: Sequence[PortalBlock],
    subject_id: UUID | None = None,
    *,
    subject_ids: set[UUID] | None = None,
) -> set[UUID]:
    """History of a personnel refusal makes an applicable, later report grant necessary."""
    subjects = PrivacySubject.objects.filter(
        _historical_personnel_refusal_after_report_grant(blocks),
        department_id=department_id,
        merged_into__isnull=True,
        closed_at__isnull=True,
    )
    if subject_id is not None:
        subjects = subjects.filter(pk=subject_id)
    if subject_ids is not None:
        subjects = subjects.filter(pk__in=subject_ids)
    return set(subjects.values_list("pk", flat=True))


def validate_report_answers(
    blocks: Sequence[PortalBlock],
    answers: Mapping[str, ConsentState],
    *,
    personnel_refused: bool = False,
) -> None:
    report = current_scope_block(DataScope.REPORT_RECIPIENT, blocks)
    if report is None or answers.get(report["definition_id"]) != ConsentState.GRANTED:
        return
    personnel = current_scope_block(DataScope.PERSONNEL, blocks)
    if personnel_refused or (
        personnel is not None and answers.get(personnel["definition_id"]) != ConsentState.GRANTED
    ):
        raise ValidationError(
            "Der Berichtsfunktion können Sie nur zusammen mit "
            "der Personaldatenverarbeitung zustimmen."
        )


def _scope_state(subject: PrivacySubject, scope: DataScope) -> ConsentState:
    # Read the projection and authoritative publication using the same SQL snapshot.
    decision = (
        EffectiveScopeConsent.objects.filter(subject_id=_canonical_id(subject), scope=scope)
        .select_related("event__declaration__portal_version")
        .annotate(
            current_form=Subquery(
                _latest_portal_versions(subject.department_id).values("content_snapshot")[:1]
            )
        )
        .first()
    )
    return (
        _applicable_scope_state(
            decision.event, scope, decision.current_form["blocks"] if decision.current_form else ()
        )
        if decision
        else ConsentState.UNDECIDED
    )


def _family_projection_events(roots, blocks):
    """Select the same event winners for consequence review and consolidation."""
    priority = {ConsentState.UNDECIDED: 0, ConsentState.GRANTED: 1, ConsentState.DECLINED: 2}

    def rank(event: ConsentEvent, state: ConsentState) -> tuple[int, datetime, int]:
        return priority[state], event.declaration.recorded_at, event.id

    purposes: dict[tuple[UUID, int], ConsentEvent] = {}
    for row in (
        EffectiveConsent.objects.filter(subject_id__in=roots)
        .select_related("event__declaration")
        .defer("event__declaration__evidence_snapshot")
    ):
        key = (row.definition_id, row.purpose_revision)
        old = purposes.get(key)
        if old is None or rank(row.event, row.state) > rank(old, old.state):
            purposes[key] = row.event

    scopes: dict[DataScope, ConsentEvent] = {}
    for scope_row in (
        EffectiveScopeConsent.objects.filter(subject_id__in=roots)
        .select_related("event__declaration__portal_version")
        .defer(
            "event__declaration__evidence_snapshot",
            "event__declaration__portal_version__content_snapshot",
        )
    ):
        scope = DataScope(scope_row.scope)
        old = scopes.get(scope)
        event = scope_row.event
        if old is None or rank(event, _applicable_scope_state(event, scope, blocks)) > rank(
            old, _applicable_scope_state(old, scope, blocks)
        ):
            scopes[scope] = event

    return purposes, scopes


def _merge_family_projections(*, survivor: PrivacySubject, source: PrivacySubject) -> None:
    """Combine the two current projections while the caller holds the department lock."""
    portal = _latest_portal_versions(survivor.department_id).first()
    blocks = portal.content_snapshot["blocks"] if portal else ()
    purposes, scopes = _family_projection_events((survivor.id, source.id), blocks)
    EffectiveConsent.objects.filter(subject=source).delete()
    EffectiveScopeConsent.objects.filter(subject=source).delete()
    for (definition_id, purpose_revision), event in purposes.items():
        EffectiveConsent.objects.update_or_create(
            subject=survivor,
            definition_id=definition_id,
            purpose_revision=purpose_revision,
            defaults={"event": event},
        )
    for scope, event in scopes.items():
        EffectiveScopeConsent.objects.update_or_create(
            subject=survivor,
            scope=scope,
            defaults={"event": event},
        )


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
    state = _scope_state(subject, scope)
    if scope == DataScope.REPORT_RECIPIENT and action == ConsentAction.REPORT_RECEIPT:
        from apps.privacy.consent_policy import ConsentEligibility, commander_consent_allowed

        portal = _latest_portal_versions(department.pk).first()
        if not commander_consent_allowed(
            _scope_state(subject, DataScope.PERSONNEL),
            state,
            requires_fresh_report_grant=bool(
                _report_reauthorization_required(
                    department.pk,
                    _verified_blocks(portal) if portal else (),
                    subject.merged_into_id or subject.pk,
                )
            ),
        ):
            return ConsentEvaluation(ConsentEligibility.BLOCKED, False)
    return evaluate_consent(
        action=action,
        scope=scope,
        state=state,
        expected=scope in _read_policy(department).expected_consent_scopes,
    )
