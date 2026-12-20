# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from collections.abc import Iterable
from datetime import timedelta
from time import monotonic
from uuid import UUID

from django.db import DatabaseError, transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.audit.services import record_event
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department
from apps.personnel.models import Person
from apps.personnel.services import (
    _remove_commander_eligibility_for_privacy,
    _remove_operational_person,
)
from apps.privacy.models import (
    EffectiveScopeConsent,
    IdentityReconciliation,
    OperationalCleanup,
    PrivacySubject,
)
from apps.privacy.operations import OperationalConsent, Record, invalidate_publication_targets
from apps.privacy.reconciliation import (
    IdentityTarget,
    _Inventory,
    _open_identity_cases,
    _target,
    _unchanged_rejection,
)
from apps.privacy.types import ConsentEventKind, ConsentState, DataScope
from apps.reference_data.models import PhonebookEntry
from apps.reference_data.services import _mark_phonebook_scope_dirty

RETRY_DELAY = timedelta(minutes=5)


def remove_operational_record(record: Record, *, actor=None) -> None:
    if isinstance(record, Person):
        _remove_operational_person(record, actor=actor)
    else:
        department, station = record.department, record.station
        record.delete()
        _mark_phonebook_scope_dirty(department=department, station=station, actor=actor)


def confirmed_owner(gate: OperationalConsent, record: Record, subject_id: UUID) -> bool:
    target = IdentityTarget(record.pk, type(record))
    inventory = gate.inventory
    if (
        inventory is None
        or record.privacy_subject_id != subject_id
        or gate.candidates(record, proposed=False) != {subject_id}
    ):
        return False
    case = gate.cases.get(target, {}).get(subject_id)
    if case and case.status in (
        IdentityReconciliation.Status.PROPOSED,
        IdentityReconciliation.Status.CONFLICT,
    ):
        return False
    assessment = inventory.assess(subject_id, target)
    # A deliberate administrative confirmation can resolve contradictory
    # attributes for the exact reviewed pair. A subsequent change voids it.
    return not assessment.conflict or (
        not assessment.hard_conflict
        and IdentityReconciliation.objects.filter(
            department=gate.department,
            subject_id=subject_id,
            status=IdentityReconciliation.Status.CONFIRMED,
            identity_fingerprint=assessment.fingerprint,
            **{target.field: target.id},
        ).exists()
    )


def queue_refusal_cleanup(
    department: Department,
    subject_id: UUID,
    scopes: Iterable[DataScope] = DataScope,
    *,
    retry_pending: bool = True,
) -> None:
    """Persist exact UUIDs in the declaration or identity-resolution transaction."""
    _queue_refusal_cleanup(department, subject_id, scopes, retry_pending=retry_pending)


def _queue_refusal_cleanup(
    department: Department,
    subject_id: UUID,
    scopes: Iterable[DataScope] = DataScope,
    *,
    retry_pending: bool = True,
    linked_inventory: _Inventory | None = None,
) -> None:
    from apps.report_transfer.models import ReportTransfer
    from apps.report_transfer.transfers import revoke_transfers

    scopes = set(scopes)
    if not scopes:
        return
    report_scopes = {DataScope.PERSONNEL, DataScope.REPORT_RECIPIENT}
    refused = set(
        EffectiveScopeConsent.objects.filter(subject_id=subject_id, scope__in=scopes)
        .exclude(event__kind=ConsentEventKind.CONSENT_GRANTED)
        .values_list("scope", flat=True)
    )
    report_check = bool(scopes & report_scopes) and (
        bool(refused & report_scopes)
        or ReportTransfer.objects.filter(
            installation__tablet__department=department, revoked_at__isnull=True
        ).exists()
    )
    if linked_inventory is not None and not refused and not report_check:
        # Only publication targets are needed. Include unresolved cases whose
        # evidence disappeared, just as OperationalConsent.related_targets does.
        cases = _open_identity_cases(
            IdentityReconciliation.objects.filter(department=department, subject_id=subject_id)
        )
        targets = set(linked_inventory.by_subject[subject_id]) | {_target(case) for case in cases}
    else:
        gate = OperationalConsent(department, prepare_reviews=True)
        targets = gate.related_targets(subject_id)
    if refused or report_check:
        work: list[OperationalCleanup] = []
        report_targets: list[UUID] = []
        for model in (Person, PhonebookEntry):
            applicable = refused & (report_scopes if model is Person else {DataScope.PHONEBOOK})
            if not applicable and not (model is Person and report_check):
                continue
            if DataScope.PERSONNEL in applicable:
                # This same record's personnel cleanup also ends commander eligibility.
                applicable.discard(DataScope.REPORT_RECIPIENT)
            for record in model.objects.filter(
                department=department,
                pk__in=[target.id for target in targets if target.model is model],
            ):
                if subject_id not in gate.candidates(record, proposed=False):
                    continue
                if (
                    report_check
                    and isinstance(record, Person)
                    and not gate.commander_allowed(record)
                ):
                    report_targets.append(record.pk)
                work.extend(
                    OperationalCleanup(
                        subject_id=subject_id,
                        scope=scope,
                        target_id=record.pk,
                        target_created_at=record.created_at,
                        retry_at=timezone.now(),
                    )
                    for scope in applicable
                    if gate.state(subject_id, DataScope(scope)) == ConsentState.DECLINED
                    and (
                        scope != DataScope.REPORT_RECIPIENT
                        or isinstance(record, Person)
                        and record.incident_commander_eligible
                    )
                )
        if report_targets:
            revoke_transfers(
                recipient_id__in=report_targets, installation__tablet__department=department
            )
        OperationalCleanup.objects.bulk_create(work, ignore_conflicts=True)
    invalidate_publication_targets(department, targets, scopes=scopes, existing_only=not refused)
    if not retry_pending:
        return
    # Reconciliation may unblock an existing obligation even after a later grant.
    pending = tuple(
        OperationalCleanup.objects.filter(subject_id=subject_id)
        .order_by("retry_at", "pk")
        .values_list("pk", flat=True)[:50]
    )
    if pending:
        transaction.on_commit(lambda: _attempt_targets(department.pk, pending), robust=True)


def _attempt_targets(department_id: UUID, targets: tuple[int, ...]) -> None:
    for target_id in targets:
        attempt_cleanup(department_id, target_id)


@transaction.atomic
def _process_cleanup(department_id: UUID, job_id: int) -> None:
    lock_department_sources(department_id)
    job = (
        OperationalCleanup.objects.select_for_update(of=("self",))
        .filter(
            pk=job_id,
            subject__department_id=department_id,
        )
        .first()
    )
    if job is None:
        return
    subject = PrivacySubject.objects.select_for_update().get(pk=job.subject_id)
    canonical_id = subject.merged_into_id or subject.pk
    model = PhonebookEntry if job.scope == DataScope.PHONEBOOK else Person
    gate = OperationalConsent(subject.department, prepare_reviews=True)
    target = IdentityTarget(job.target_id, model)

    def complete():
        job.delete()
        invalidate_publication_targets(
            subject.department,
            gate.related_targets(canonical_id) | {target},
            scopes=(DataScope(job.scope),),
        )

    record = (
        model.objects.select_for_update()
        .filter(pk=job.target_id, department_id=department_id)
        .first()
    )
    if (
        record is None
        or record.created_at != job.target_created_at
        or (isinstance(record, Person) and not record.active)
    ):
        complete()
        return
    candidates = gate.candidates(record, proposed=False)
    owner_confirmed = job.scope != DataScope.REPORT_RECIPIENT and confirmed_owner(
        gate, record, canonical_id
    )
    if (
        isinstance(record, Person)
        and record.incident_commander_eligible
        and (canonical_id in candidates or record.privacy_subject_id == canonical_id)
        and not owner_confirmed
    ):
        _remove_commander_eligibility_for_privacy(record)
    if job.scope == DataScope.REPORT_RECIPIENT:
        complete()
        return
    if not owner_confirmed:
        # Only a current, explicit distinct-person resolution discharges an
        # extant target that was previously plausibly owned by this family.
        if (
            canonical_id not in candidates
            and (case := gate.cases.get(target, {}).get(canonical_id))
            and case.status == IdentityReconciliation.Status.REJECTED
            and gate.inventory is not None
        ):
            if _unchanged_rejection(case, gate.inventory.assess(canonical_id, target)):
                complete()
                return
        job.status = "CONFLICT"
        job.retry_at = timezone.now() + RETRY_DELAY
        job.save(update_fields=("status", "retry_at"))
        return
    record_event(
        action="privacy.operational_cleanup_completed",
        department=subject.department,
        target_type="privacy_subject",
        target_uuid=canonical_id,
        metadata={"scope": job.scope},
    )
    job_scope = DataScope(job.scope)
    job.delete()
    remove_operational_record(record)
    invalidate_publication_targets(
        subject.department,
        gate.related_targets(canonical_id) - {target},
        scopes=(job_scope,),
    )


@sensitive_variables()
def attempt_cleanup(department_id: UUID, job_id: int) -> None:
    try:
        _process_cleanup(department_id, job_id)
    except Exception:
        # Cleanup failure must leave the consent transaction and its obligation
        # intact. Never retain provider, data or database error details.
        try:
            with transaction.atomic():
                lock_department_sources(department_id)
                OperationalCleanup.objects.filter(
                    pk=job_id, subject__department_id=department_id
                ).update(status="FAILED", retry_at=timezone.now() + RETRY_DELAY)
        except DatabaseError:
            # The durable intent remains due if the database is unavailable.
            return


def retry_cleanup_batch(limit: int, *, deadline: float | None = None) -> None:
    due = list(
        OperationalCleanup.objects.filter(retry_at__lte=timezone.now())
        .order_by("retry_at", "pk")
        .values_list("subject__department_id", "pk")[:limit]
    )
    for department_id, job_id in due:
        if deadline is not None and monotonic() >= deadline:
            return
        attempt_cleanup(department_id, job_id)
