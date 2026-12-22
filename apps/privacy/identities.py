# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from collections import defaultdict
from dataclasses import asdict, replace
from itertools import combinations
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.services import record_event
from apps.authorization.services import require_department_admin
from apps.organizations.models import Department
from apps.personnel.models import Person
from apps.privacy.decisions import _merge_family_projections
from apps.privacy.models import IdentityReconciliation, PrivacySubject, SubjectDuplicateReview
from apps.privacy.portal_versions import _digest
from apps.privacy.reconciliation import (
    Conflict,
    IdentityTarget,
    ReconciliationChanged,
    Status,
    _case_queryset,
    _Inventory,
    _lock_inventory_department,
    _refresh_identity_cases,
    _set_case,
    _target,
    _unchanged_rejection,
)
from apps.reference_data.models import PhonebookEntry

ReviewStatus = SubjectDuplicateReview.Status


def _pair(first_id: UUID, second_id: UUID) -> tuple[UUID, UUID]:
    if first_id == second_id:
        raise ValidationError("Select two distinct privacy subjects.")
    return min(first_id, second_id), max(first_id, second_id)


class _DuplicateEvidence:
    def __init__(self, inventory: _Inventory) -> None:
        self.inventory = inventory
        self.links: dict[UUID, list[IdentityTarget]] = defaultdict(list)
        self.shared: dict[tuple[UUID, UUID], list[IdentityTarget]] = defaultdict(list)
        self.names: dict[tuple[str, str], list[UUID]] = defaultdict(list)
        self.family_members: dict[UUID, list[str]] = defaultdict(list)
        for member, root in (
            PrivacySubject.objects.filter(
                department=inventory.department, merged_into__isnull=False
            )
            .order_by("pk")
            .values_list("pk", "merged_into_id")
        ):
            self.family_members[root].append(str(member))
        for subject_id, identity in inventory.subjects.items():
            if identity.name:
                self.names[identity.name].append(subject_id)
        for target in sorted(inventory.records, key=lambda record: (record.field, record.id)):
            identity = inventory.records[target]
            if identity.linked_subject:
                self.links[UUID(identity.linked_subject)].append(target)
            for pair in combinations(sorted(inventory.by_record[target]), 2):
                self.shared[pair].append(target)

    def candidates(self) -> set[tuple[UUID, UUID]]:
        return set(self.shared) | {
            pair for group in self.names.values() for pair in combinations(sorted(group), 2)
        }

    def fingerprint(self, pair: tuple[UUID, UUID]) -> str:
        inventory = self.inventory
        if not all(subject_id in inventory.subjects for subject_id in pair):
            raise PermissionDenied("Select active privacy subjects in this department.")
        evidence = set(self.shared.get(pair, ())).union(*(self.links[member] for member in pair))
        return _digest(
            {
                "format": "firedash-subject-duplicate-v1",
                "department_id": str(inventory.department.id),
                "subjects": [
                    {
                        "id": str(member),
                        "identity": asdict(inventory.subjects[member]),
                        "retired_ids": self.family_members[member],
                    }
                    for member in pair
                ],
                "records": [
                    {
                        "type": target.field,
                        "id": str(target.id),
                        "identity": asdict(inventory.records[target]),
                    }
                    for target in sorted(evidence, key=lambda record: (record.field, record.id))
                ],
            }
        )


def _duplicate_reviews(department: Department) -> QuerySet[SubjectDuplicateReview]:
    return SubjectDuplicateReview.objects.filter(department=department).order_by(
        "first_id", "second_id"
    )


def _open_duplicate_reviews(department: Department) -> QuerySet[SubjectDuplicateReview]:
    return _duplicate_reviews(department).filter(
        status=ReviewStatus.PROPOSED,
        first__merged_into__isnull=True,
        first__closed_at__isnull=True,
        second__merged_into__isnull=True,
        second__closed_at__isnull=True,
    )


def list_subject_duplicate_reviews(
    *, actor: User, department: Department
) -> tuple[SubjectDuplicateReview, ...]:
    require_department_admin(actor, department)
    return tuple(_open_duplicate_reviews(department))


@transaction.atomic
def reconcile_duplicate_subjects(
    *, actor: User, department: Department
) -> tuple[SubjectDuplicateReview, ...]:
    """Suggest exact-name or shared operational-evidence pairs for administrative review."""
    department = _lock_inventory_department(actor, department)
    evidence = _DuplicateEvidence(_Inventory(department))
    reviews = {
        (review.first_id, review.second_id): review
        for review in _duplicate_reviews(department)
        if review.first_id in evidence.inventory.subjects
        and review.second_id in evidence.inventory.subjects
    }
    pairs = evidence.candidates() | {
        pair for pair, review in reviews.items() if review.status == ReviewStatus.PROPOSED
    }
    for pair in sorted(pairs):
        fingerprint = evidence.fingerprint(pair)
        review = reviews.get(pair)
        if review is None:
            SubjectDuplicateReview.objects.create(
                department=department,
                first_id=pair[0],
                second_id=pair[1],
                status=ReviewStatus.PROPOSED,
                identity_fingerprint=fingerprint,
            )
        elif review.identity_fingerprint != fingerprint:
            review.status = ReviewStatus.PROPOSED
            review.identity_fingerprint = fingerprint
            review.save(update_fields=("status", "identity_fingerprint", "updated_at"))
    return list_subject_duplicate_reviews(actor=actor, department=department)


def get_subject_consolidation_fingerprint(
    *, actor: User, department: Department, survivor_id: UUID, source_id: UUID
) -> str:
    """Read the identity attributes and linked records that an administrator will confirm."""
    return consolidation_evidence(
        actor=actor, department=department, first_id=survivor_id, second_id=source_id
    )[0]


def consolidation_evidence(
    *, actor: User, department: Department, first_id: UUID, second_id: UUID
) -> tuple[str, bool, int]:
    """Describe the exact evidence used for a proposed or manually chosen pair."""
    require_department_admin(actor, department)
    pair = _pair(first_id, second_id)
    inventory = _Inventory(department)
    evidence = _DuplicateEvidence(inventory)
    digest = evidence.fingerprint(pair)
    name = inventory.subjects[first_id].name
    return (
        digest,
        bool(name and name == inventory.subjects[second_id].name),
        len(evidence.shared.get(pair, ())),
    )


@transaction.atomic
def reject_subject_duplicate(
    *, actor: User, department: Department, review_id: UUID, expected_fingerprint: str
) -> SubjectDuplicateReview:
    department = _lock_inventory_department(actor, department)
    review = _duplicate_reviews(department).select_for_update().filter(pk=review_id).first()
    if review is None:
        raise PermissionDenied("Duplicate identity review is unavailable in this department.")
    pair = (review.first_id, review.second_id)
    current = _DuplicateEvidence(_Inventory(department)).fingerprint(pair)
    if review.identity_fingerprint != expected_fingerprint or current != expected_fingerprint:
        raise ReconciliationChanged("Duplicate identity evidence changed. Review it again.")
    if review.status == ReviewStatus.REJECTED:
        return review
    if review.status != ReviewStatus.PROPOSED:
        raise ReconciliationChanged("This duplicate identity review has already been resolved.")
    return _reject_duplicate_locked(actor, department, review, current)


def _reject_duplicate_locked(
    actor: User, department: Department, review: SubjectDuplicateReview, fingerprint: str
) -> SubjectDuplicateReview:
    """Persist the fingerprint of the final links under the locked review."""
    if review.status == ReviewStatus.REJECTED and review.identity_fingerprint == fingerprint:
        return review
    review.identity_fingerprint = fingerprint
    review.status = ReviewStatus.REJECTED
    review.save()
    record_event(
        action="privacy.subject_duplicate_rejected",
        actor_user=actor,
        department=department,
        target_type="subject_duplicate_review",
        target_uuid=review.id,
    )
    return review


def _carry_open_cases(
    *, department: Department, survivor: PrivacySubject, source: PrivacySubject, before: _Inventory
) -> None:
    source_cases = {_target(case): case for case in _case_queryset(department, source.id, None)}
    pending = {
        target
        for target, case in source_cases.items()
        if case.status in (Status.PROPOSED, Status.CONFLICT)
    }
    for target, basis in before.by_subject[source.id].items():
        if basis != IdentityReconciliation.Basis.LINKED and not _unchanged_rejection(
            source_cases.get(target), before.assess(source.id, target)
        ):
            pending.add(target)
    if not pending:
        return
    inventory = _Inventory(department)
    survivor_cases = {_target(case): case for case in _case_queryset(department, survivor.id, None)}
    for target in sorted(pending, key=lambda record: (record.field, record.id)):
        assessment = inventory.assess(survivor.id, target)
        case = survivor_cases.get(target)
        if assessment.basis == IdentityReconciliation.Basis.LINKED or _unchanged_rejection(
            case, assessment
        ):
            continue
        if case is None:
            case = IdentityReconciliation(
                department=department, subject=survivor, **{target.field: target.id}
            )
        if not assessment.conflict:
            assessment = replace(assessment, conflict=Conflict.IDENTITY_CHANGED)
        _set_case(case, assessment, Status.CONFLICT)
        case.save()


def _lock_consolidation_family(
    department: Department, pair: tuple[UUID, UUID]
) -> tuple[
    tuple[PrivacySubject, ...],
    dict[UUID, PrivacySubject],
    tuple[tuple[UUID, UUID, bool], ...],
    tuple[tuple[UUID, UUID], ...],
]:
    family = tuple(
        PrivacySubject.objects.select_for_update()
        .filter(department=department)
        .filter(Q(pk__in=pair) | Q(merged_into_id__in=pair))
        .order_by("pk")
    )
    roots = {subject.id: subject for subject in family if subject.merged_into_id is None}
    if roots.keys() != set(pair) or any(subject.closed_at is not None for subject in family):
        raise PermissionDenied("Select active privacy subjects in this department.")
    family_ids = [subject.id for subject in family]
    people = tuple(
        Person.objects.select_for_update()
        .filter(department=department, privacy_subject_id__in=family_ids)
        .order_by("pk")
        .values_list("id", "privacy_subject_id", "active")
    )
    entries = tuple(
        PhonebookEntry.objects.select_for_update()
        .filter(department=department, privacy_subject_id__in=family_ids)
        .order_by("pk")
        .values_list("id", "privacy_subject_id")
    )
    return family, roots, people, entries


@transaction.atomic
def consolidate_privacy_subjects(
    *,
    actor: User,
    department: Department,
    survivor_id: UUID,
    source_id: UUID,
    expected_fingerprint: str,
    confirm: bool,
) -> PrivacySubject:
    """Continue one identity and transfer the other family without rewriting evidence."""
    department = _lock_inventory_department(actor, department)
    pair = _pair(survivor_id, source_id)
    if confirm is not True:
        raise ValidationError("Confirm the survivor and source privacy subjects.")
    family, roots, people, entries = _lock_consolidation_family(department, pair)
    survivor, source = roots[survivor_id], roots[source_id]
    family_ids = [subject.id for subject in family]
    before = _Inventory(department)
    if _DuplicateEvidence(before).fingerprint(pair) != expected_fingerprint:
        raise ReconciliationChanged("Duplicate identity evidence changed. Review it again.")
    if sum(active for _, _, active in people) > 1:
        raise ValidationError("Consolidation would link two active Person records.")

    source_ids = {source_id} | {
        subject.id for subject in family if subject.merged_into_id == source_id
    }
    from apps.privacy.access import touch_family_access

    touch_family_access(department, family_ids)
    now = timezone.now()
    PrivacySubject.objects.filter(department=department, id__in=source_ids).update(
        merged_into=survivor, updated_at=now
    )
    person_ids = {key for key, owner, _ in people if owner in source_ids}
    phonebook_ids = {key for key, owner in entries if owner in source_ids}
    Person.objects.filter(department=department, id__in=person_ids).update(privacy_subject=survivor)
    PhonebookEntry.objects.filter(department=department, id__in=phonebook_ids).update(
        privacy_subject=survivor
    )
    _merge_family_projections(survivor=survivor, source=source)
    _carry_open_cases(department=department, survivor=survivor, source=source, before=before)
    _refresh_identity_cases(
        actor=actor,
        department=department,
        subject_id=survivor.id,
        changed_targets=frozenset(
            [IdentityTarget(key, Person) for key in person_ids]
            + [IdentityTarget(key, PhonebookEntry) for key in phonebook_ids]
        ),
    )
    from apps.privacy.cleanup import queue_refusal_cleanup
    from apps.privacy.models import NoOperationalNeed, OperationalCleanup
    from apps.privacy.operations import (
        invalidate_publication_targets,
        remove_invalid_commander_eligibility,
    )

    for job in OperationalCleanup.objects.filter(subject_id__in=source_ids):
        OperationalCleanup.objects.get_or_create(
            subject=survivor,
            target_id=job.target_id,
            scope=job.scope,
            defaults={
                "status": job.status,
                "retry_at": job.retry_at,
                "target_created_at": job.target_created_at,
            },
        )
        job.delete()
    NoOperationalNeed.objects.filter(subject_id__in=source_ids | {survivor.id}).delete()
    queue_refusal_cleanup(department, survivor.id)
    invalidate_publication_targets(department, before.by_subject[source.id], actor=actor)
    remove_invalid_commander_eligibility(department, subject_id=survivor.id)
    _duplicate_reviews(department).filter(
        Q(first_id__in=source_ids) | Q(second_id__in=source_ids), status=ReviewStatus.PROPOSED
    ).update(status=ReviewStatus.SUPERSEDED, updated_at=now)
    SubjectDuplicateReview.objects.update_or_create(
        department=department,
        first_id=pair[0],
        second_id=pair[1],
        defaults={
            "status": ReviewStatus.CONSOLIDATED,
            "identity_fingerprint": expected_fingerprint,
        },
    )
    record_event(
        action="privacy.subjects_consolidated",
        actor_user=actor,
        department=department,
        target_type="privacy_subject",
        target_uuid=survivor.id,
        metadata={
            "source_subject_id": str(source.id),
            "retired_count": len(source_ids),
            "person_links_transferred": len(person_ids),
            "phonebook_links_transferred": len(phonebook_ids),
        },
    )
    return survivor
