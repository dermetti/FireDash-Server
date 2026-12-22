# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from collections import ChainMap, defaultdict
from collections.abc import MutableMapping
from copy import copy
from dataclasses import asdict, dataclass, replace
from functools import cached_property
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from apps.accounts.models import User
from apps.assignments.models import PersonnelStationAssignment, effective_personnel_assignment_at
from apps.audit.services import record_event
from apps.authorization.services import require_department_admin
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department
from apps.personnel.models import Person
from apps.privacy.models import (
    EffectiveScopeConsent,
    IdentityReconciliation,
    OperationalSeparation,
    PrivacySubject,
)
from apps.privacy.portal_versions import _digest
from apps.privacy.services import _insert_subject_locked, _lock_department_admin
from apps.privacy.types import ConsentEventKind, DataScope
from apps.privacy.validators import normalize_identity_name, normalize_subject_email
from apps.reference_data.models import PhonebookEntry

Basis = IdentityReconciliation.Basis
Conflict = IdentityReconciliation.Conflict
Status = IdentityReconciliation.Status
_RANK = {Basis.LINKED: 0, Basis.EMAIL: 1, Basis.NAME_STATION: 2, Basis.NAME: 3}


class ReconciliationChanged(ValidationError):
    """The administrator must review current identity information again."""


@dataclass(frozen=True)
class IdentityTarget:
    """An existing operational UUID in one of the two supported models."""

    id: UUID
    model: type[Person] | type[PhonebookEntry]

    def __post_init__(self) -> None:
        if self.model not in (Person, PhonebookEntry):
            raise ValueError("Unsupported identity target model.")

    @property
    def ref(self) -> str:
        kind = "person" if self.model is Person else "phonebook"
        return f"{kind}:{self.id}"

    @property
    def field(self) -> str:
        return "person_id" if self.model is Person else "phonebook_entry_id"


@dataclass(frozen=True)
class _Identity:
    email: str
    first_name: str
    last_name: str
    station_ids: tuple[str, ...]
    linked_subject: str = ""
    lifecycle: str = ""
    eligible: bool = True

    @property
    def name(self) -> tuple[str, str] | None:
        return (self.first_name, self.last_name) if self.first_name and self.last_name else None


@dataclass(frozen=True)
class _Assessment:
    basis: Basis
    conflict: Conflict | str
    fingerprint: str
    unlinked_fingerprint: str

    @property
    def hard_conflict(self) -> bool:
        return self.conflict in {Conflict.OTHER_SUBJECT, Conflict.ACTIVE_PERSON}


def _email(value: str | None) -> str:
    if value:
        try:
            return normalize_subject_email(value)
        except ValidationError:
            pass  # An incompatible legacy address supplies no matching evidence.
    return ""


def _subject_identity(subject: PrivacySubject) -> _Identity:
    return _Identity(
        subject.email or "",
        normalize_identity_name(subject.first_name),
        normalize_identity_name(subject.last_name),
        (str(subject.station_id),) if subject.station_id else (),
    )


def _target(case: IdentityReconciliation) -> IdentityTarget:
    if case.person_id is not None:
        return IdentityTarget(case.person_id, Person)
    if case.phonebook_entry_id is None:
        raise ValueError("An identity review must have an operational target.")
    return IdentityTarget(case.phonebook_entry_id, PhonebookEntry)


def _basis(subject: _Identity, record: _Identity, subject_id: UUID) -> Basis | None:
    if record.linked_subject == str(subject_id):
        return Basis.LINKED
    if record.email and subject.email == record.email:
        return Basis.EMAIL
    if subject.name and subject.name == record.name:
        if len(record.station_ids) == 1 and subject.station_ids == record.station_ids:
            return Basis.NAME_STATION
        return Basis.NAME
    return None


def _contradicts(subject: _Identity, record: _Identity, basis: Basis) -> bool:
    return (
        len(record.station_ids) > 1
        or bool(subject.email and record.email and subject.email != record.email)
        or (
            basis in (Basis.LINKED, Basis.EMAIL)
            and any(
                left and right and left != right
                for left, right in (
                    (subject.first_name, record.first_name),
                    (subject.last_name, record.last_name),
                    (subject.station_ids, record.station_ids),
                )
            )
        )
    )


class _Inventory:
    def __init__(
        self,
        department: Department,
        *,
        people: list[Person] | None = None,
        contacts: list[PhonebookEntry] | None = None,
        display: dict[UUID | IdentityTarget, PrivacySubject | Person | PhonebookEntry]
        | None = None,
    ) -> None:
        self.department = department
        self.subjects: MutableMapping[UUID, _Identity] = {}
        for subject in PrivacySubject.objects.filter(
            department=department, merged_into__isnull=True, closed_at__isnull=True
        ).only("id", "email", "first_name", "last_name", "station", "admitted_at", "updated_at"):
            self.subjects[subject.id] = _subject_identity(subject)
            if display is not None:
                display[subject.id] = subject
        self.records: dict[IdentityTarget, _Identity] = {}
        self.by_record: MutableMapping[IdentityTarget, dict[UUID, Basis]] = defaultdict(dict)
        self.by_subject: MutableMapping[UUID, dict[IdentityTarget, Basis]] = defaultdict(dict)
        self.by_address: dict[str, set[IdentityTarget]] = defaultdict(set)
        self.by_name: dict[tuple[str, str], set[IdentityTarget]] = defaultdict(set)
        self.active_links: dict[str, UUID] = {}
        targeted = people is not None or contacts is not None
        if targeted and not self.subjects:
            return

        now = timezone.now()
        homes: dict[UUID, list[str]] = defaultdict(list)
        assignments = PersonnelStationAssignment.objects.filter(
            effective_personnel_assignment_at(now),
            assignment_type=PersonnelStationAssignment.AssignmentType.HOME,
            person__department=department,
            station__department=department,
        )
        if targeted:
            assignments = assignments.filter(person_id__in=[person.pk for person in people or ()])
        for person_id, station_id in assignments.values_list("person_id", "station_id"):
            homes[person_id].append(str(station_id))

        personnel = (
            Person.objects.filter(department=department)
            .filter(
                ~Q(lifecycle_status=Person.LifecycleStatus.REMOVED)
                | Q(privacy_subject__isnull=False)
            )
            .only(
                "pk",
                "email",
                "first_name",
                "last_name",
                "lifecycle_status",
                "privacy_subject_id",
                "active",
                "display_name",
                "incident_commander_eligible",
            )
            if not targeted
            else people or ()
        )
        for person in personnel:
            if display is not None:
                display[IdentityTarget(person.id, Person)] = person
            eligible = person.lifecycle_status != Person.LifecycleStatus.REMOVED
            self.records[IdentityTarget(person.id, Person)] = _Identity(
                _email(person.email) if eligible else "",
                normalize_identity_name(person.first_name),
                normalize_identity_name(person.last_name),
                tuple(sorted(homes[person.id])),
                str(person.privacy_subject_id or ""),
                person.lifecycle_status,
                eligible,
            )
            if person.privacy_subject_id and person.active:
                self.active_links[str(person.privacy_subject_id)] = person.id

        entries = (
            PhonebookEntry.objects.filter(department=department)
            .select_related("station")
            .only(
                "pk",
                "first_name",
                "last_name",
                "station__department_id",
                "personal_email",
                "organization_unit",
                "function",
                "privacy_subject_id",
            )
            if not targeted
            else contacts or ()
        )
        for entry in entries:
            first_name, last_name = (
                normalize_identity_name(entry.first_name),
                normalize_identity_name(entry.last_name),
            )
            local_station = entry.station is None or entry.station.department_id == department.id
            eligible = local_station and (
                bool(first_name or last_name)
                or bool(entry.personal_email and not entry.organization_unit.strip())
            )
            if eligible or entry.privacy_subject_id:
                if display is not None:
                    display[IdentityTarget(entry.id, PhonebookEntry)] = entry
                self.records[IdentityTarget(entry.id, PhonebookEntry)] = _Identity(
                    _email(entry.personal_email) if eligible else "",
                    first_name,
                    last_name,
                    (str(entry.station_id),) if local_station and entry.station_id else (),
                    str(entry.privacy_subject_id or ""),
                    eligible=eligible,
                )

        self.emails = {
            identity.email: subject_id
            for subject_id, identity in self.subjects.items()
            if identity.email
        }
        # Retired, unreleased addresses still carry identity evidence. They are
        # reviewed against the canonical family without becoming login aliases.
        self.retired_emails = {
            email: (canonical_id, retired_id)
            for email, canonical_id, retired_id in PrivacySubject.objects.filter(
                department=department,
                merged_into__isnull=False,
                merged_into__department=department,
                email__isnull=False,
            ).values_list("email", "merged_into_id", "pk")
            if email and canonical_id in self.subjects
        }
        self.names: dict[tuple[str, str], set[UUID]] = defaultdict(set)
        for subject_id, identity in self.subjects.items():
            if identity.name:
                self.names[identity.name].add(subject_id)
        for target, record in self.records.items():
            self._index_record(target, record)
        if people is not None:
            candidates = self.by_subject.keys()
            self.active_links.update(
                (str(subject_id), person_id)
                for subject_id, person_id in Person.objects.filter(
                    department=department, active=True, privacy_subject_id__in=candidates
                ).values_list("privacy_subject_id", "pk")
            )

    @cached_property
    def separations(self) -> dict[tuple[str, str], OperationalSeparation]:
        targets = {target.ref: target for target in self.records}
        result = {}
        for row in OperationalSeparation.objects.filter(department=self.department):
            if row.first in targets and row.second in targets:
                pair = (row.first, row.second)
                if self.separation_stamp([targets[k] for k in pair]) == row.fingerprint:
                    result[pair] = row
        return result

    def separation_stamp(self, targets):
        return _digest(
            {
                "department": str(self.department.pk),
                "records": [
                    (t.ref, asdict(replace(self.records[t], linked_subject=""))) for t in targets
                ],
            }
        )

    @cached_property
    def separated_records(self) -> set[str]:
        return {ref for pair in self.separations for ref in pair}

    def include_created_subject(self, subject: PrivacySubject) -> None:
        """Extend the locked batch inventory after a new admission, before linking."""
        identity = _subject_identity(subject)
        self.subjects[subject.pk] = identity
        if identity.email:
            self.emails[identity.email] = subject.pk
        if identity.name:
            self.names[identity.name].add(subject.pk)
        for target in self.matching_records(identity):
            self._index_record(target, self.records[target])

    def matching_records(self, identity: _Identity) -> set[IdentityTarget]:
        targets = set(self.by_address.get(identity.email, ()))
        if identity.name:
            targets.update(self.by_name.get(identity.name, ()))
        return targets

    def prospective(self, subject: PrivacySubject) -> "_Inventory":
        """Overlay only the new subject's edges. Never mutate the shared indexes."""
        identity = _subject_identity(subject)
        # A batch of prospective admissions shares the same rejection snapshot.
        if self.by_address.get(identity.email):
            _ = self.separated_records
        view = copy(self)
        view.subjects = ChainMap({subject.pk: identity}, self.subjects)
        edges: dict[IdentityTarget, Basis] = {}
        records = {}
        for target in self.matching_records(identity):
            record = self.records[target]
            basis = _basis(identity, record, subject.pk)
            if record.eligible and basis:
                edges[target] = basis
                records[target] = {**self.by_record.get(target, {}), subject.pk: basis}
        view.by_record = ChainMap(records, self.by_record)
        view.by_subject = ChainMap({subject.pk: edges}, self.by_subject)
        return view

    def candidates(self, record: _Identity) -> set[UUID]:
        matching = (
            set(self.names.get(record.name, ())) if record.eligible and record.name else set()
        )
        if record.eligible and record.email in self.emails:
            matching.add(self.emails[record.email])
        if record.eligible and record.email in self.retired_emails:
            matching.add(self.retired_emails[record.email][0])
        if record.linked_subject and UUID(record.linked_subject) in self.subjects:
            matching.add(UUID(record.linked_subject))
        return matching

    def _index_record(self, target: IdentityTarget, record: _Identity) -> None:
        if record.email:
            self.by_address[record.email].add(target)
        if record.name:
            self.by_name[record.name].add(target)
        for subject_id in self.candidates(record):
            basis = _basis(self.subjects[subject_id], record, subject_id)
            historical = self.retired_emails.get(record.email)
            if historical and historical[0] == subject_id and basis != Basis.LINKED:
                basis = Basis.EMAIL
            if basis is None:
                raise ValueError("An identity candidate must have matching evidence.")
            self.by_record[target][subject_id] = basis
            self.by_subject[subject_id][target] = basis

    def remove_record(self, target: IdentityTarget) -> None:
        old = self.records.pop(target, None)
        if old and old.email:
            self.by_address[old.email].discard(target)
        if old and old.name:
            self.by_name[old.name].discard(target)
        if old and self.active_links.get(old.linked_subject) == target.id:
            self.active_links.pop(old.linked_subject)
        for subject_id in self.by_record.pop(target, {}):
            self.by_subject[subject_id].pop(target, None)

    def set_record(self, target: IdentityTarget, record: _Identity) -> None:
        self.remove_record(target)
        self.records[target] = record
        if record.linked_subject and record.lifecycle == Person.LifecycleStatus.ACTIVE:
            self.active_links[record.linked_subject] = target.id
        self._index_record(target, record)

    def assess(self, subject_id: UUID, target: IdentityTarget) -> _Assessment:
        subject = self.subjects[subject_id]
        record = self.records.get(target, _Identity("", "", "", (), eligible=False))
        basis = self.by_record.get(target, {}).get(subject_id, Basis.SELECTED)
        occupying_person = (
            self.active_links.get(str(subject_id))
            if record.lifecycle == Person.LifecycleStatus.ACTIVE
            else None
        )
        conflict: Conflict | str = ""
        historical = self.retired_emails.get(record.email) if record.eligible else None
        retired_id = historical[1] if historical and historical[0] == subject_id else None
        if record.linked_subject and record.linked_subject != str(subject_id):
            conflict = Conflict.OTHER_SUBJECT
        elif occupying_person and occupying_person != target.id:
            conflict = Conflict.ACTIVE_PERSON
        elif (
            (basis == Basis.LINKED and not record.eligible)
            or retired_id is not None
            or _contradicts(subject, record, basis)
            or (
                (basis == Basis.LINKED and Basis.EMAIL in self.by_record[target].values())
                or (
                    basis == Basis.EMAIL
                    and subject.name != record.name
                    and any(
                        alternative in (Basis.NAME, Basis.NAME_STATION)
                        for alternative in self.by_record[target].values()
                    )
                )
            )
        ):
            conflict = Conflict.CONTRADICTORY
        elif basis in (Basis.EMAIL, Basis.NAME_STATION, Basis.NAME):
            rank = _RANK[basis]
            if any(
                _RANK[other_basis] <= rank
                for other_id, other_basis in self.by_record[target].items()
                if other_id != subject_id
            ) or (
                record.lifecycle == Person.LifecycleStatus.ACTIVE
                and any(
                    other_basis != Basis.LINKED
                    for other, other_basis in self.by_subject[subject_id].items()
                    if other != target
                    and self.records[other].lifecycle == record.lifecycle
                    and not self.records[other].linked_subject
                )
            ):
                conflict = Conflict.AMBIGUOUS

        evidence = {
            "format": "firedash-identity-reconciliation-v1",
            "department_id": str(self.department.id),
            "subject_id": str(subject_id),
            "record_type": target.field,
            "record_id": str(target.id),
            "subject": asdict(subject),
            "record": asdict(record),
            "other_active_person_id": (
                str(occupying_person) if occupying_person and occupying_person != target.id else ""
            ),
        }
        if retired_id is not None:
            evidence["retired_address_subject_id"] = str(retired_id)
        fingerprint = _digest(evidence)
        unlinked_fingerprint = fingerprint
        if record.linked_subject or evidence["other_active_person_id"]:
            unlinked_fingerprint = _digest(
                evidence
                | {
                    "record": asdict(replace(record, linked_subject="")),
                    "other_active_person_id": "",
                }
            )
        return _Assessment(basis, conflict, fingerprint, unlinked_fingerprint)

    def mark_linked(self, subject_id: UUID, target: IdentityTarget) -> None:
        record = self.records[target]
        self.records[target] = replace(record, linked_subject=str(subject_id))
        self.by_record[target][subject_id] = Basis.LINKED
        self.by_subject[subject_id][target] = Basis.LINKED
        if record.lifecycle == Person.LifecycleStatus.ACTIVE:
            self.active_links[str(subject_id)] = target.id


def _lock_inventory_department(actor: User, department: Department) -> Department:
    require_department_admin(actor, department)
    lock_department_sources(department.id)
    return _lock_department_admin(actor, department)


def _case_queryset(
    department: Department, subject_id: UUID | None, target: IdentityTarget | None
) -> QuerySet[IdentityReconciliation]:
    cases = IdentityReconciliation.objects.filter(department=department)
    if subject_id is not None:
        cases = cases.filter(subject_id=subject_id)
    if target is not None:
        cases = cases.filter(**{target.field: target.id})
    return cases.order_by("subject_id", "person_id", "phonebook_entry_id")


def _ordered_cases(cases: QuerySet[IdentityReconciliation]) -> tuple[IdentityReconciliation, ...]:
    return tuple(sorted(cases, key=lambda case: _RANK.get(Basis(case.basis), len(_RANK))))


def _require_subject(
    department: Department, subject_id: UUID, *, lock: bool = False, active: bool = True
) -> None:
    subjects = PrivacySubject.objects.filter(department=department, pk=subject_id)
    if active:
        subjects = subjects.filter(merged_into__isnull=True, closed_at__isnull=True)
    if lock:
        subjects = subjects.select_for_update()
    if not subjects.exists():
        raise PermissionDenied("Privacy subject is unavailable in this department.")


def _require_target(department: Department, target: IdentityTarget, *, lock: bool = False) -> None:
    records = target.model.objects.filter(department=department, pk=target.id)
    if lock:
        records = records.select_for_update()
    if not records.exists():
        raise PermissionDenied("Operational record is unavailable in this department.")


def _open_identity_cases(
    cases: QuerySet[IdentityReconciliation],
) -> QuerySet[IdentityReconciliation]:
    return cases.filter(
        status__in=(Status.PROPOSED, Status.CONFLICT),
        subject__merged_into__isnull=True,
        subject__closed_at__isnull=True,
    )


def list_identity_reconciliations(
    *,
    actor: User,
    department: Department,
    subject_id: UUID | None = None,
    target: IdentityTarget | None = None,
    open_only: bool = True,
) -> tuple[IdentityReconciliation, ...]:
    """Read persisted review cases without refreshing or modifying them."""
    require_department_admin(actor, department)
    if subject_id is not None:
        _require_subject(department, subject_id, active=False)
    if target is not None:
        _require_target(department, target)
    cases = _case_queryset(department, subject_id, target)
    if open_only:
        cases = _open_identity_cases(cases)
    return _ordered_cases(cases)


def list_unresolved_identity_refusals(
    *, actor: User, department: Department, target: IdentityTarget, scope: DataScope
) -> tuple[IdentityReconciliation, ...]:
    """Return open, persisted candidates with a canonical refusal for this scope."""
    require_department_admin(actor, department)
    _require_target(department, target)
    refusals = EffectiveScopeConsent.objects.filter(
        subject__department=department,
        scope=DataScope(scope),
        event__kind__in=(ConsentEventKind.CONSENT_DECLINED, ConsentEventKind.CONSENT_WITHDRAWN),
    ).values("subject_id")
    return _ordered_cases(
        _case_queryset(department, None, target).filter(
            subject_id__in=refusals,
            status__in=(Status.PROPOSED, Status.CONFLICT),
        )
    )


def _set_case(case: IdentityReconciliation, assessment: _Assessment, status: Status) -> None:
    case.status = status
    case.basis = assessment.basis
    case.conflict = assessment.conflict
    case.identity_fingerprint = assessment.fingerprint


def _unchanged_rejection(case: IdentityReconciliation | None, assessment: _Assessment) -> bool:
    return (
        case is not None
        and case.status == Status.REJECTED
        and case.identity_fingerprint
        in (
            assessment.fingerprint,
            assessment.unlinked_fingerprint,
        )
    )


def _review_assessment(assessment: _Assessment, case: IdentityReconciliation | None) -> _Assessment:
    if not assessment.conflict and (
        assessment.basis == Basis.SELECTED or (case is not None and case.status == Status.CONFLICT)
    ):
        return replace(assessment, conflict=Conflict.IDENTITY_CHANGED)
    return assessment


@transaction.atomic
def reconcile_identities(
    *,
    actor: User,
    department: Department,
    subject_id: UUID | None = None,
    target: IdentityTarget | None = None,
) -> tuple[IdentityReconciliation, ...]:
    """Refresh cases for a department, a subject, a record, or a single pair."""
    department = _lock_inventory_department(actor, department)
    if subject_id is not None:
        _require_subject(department, subject_id)
    if target is not None:
        _require_target(department, target)
    cases = _refresh_identity_cases(
        actor=actor,
        department=department,
        subject_id=subject_id,
        target=target,
        allow_automatic=True,
        direct_pairs=subject_id is None and target is None,
    )
    from apps.privacy.operations import remove_invalid_commander_eligibility

    if target is None or target.model is Person:
        remove_invalid_commander_eligibility(
            department,
            subject_id=subject_id,
            person_id=target.id if target else None,
        )
    return cases


def review_confirmed_identity(subject: PrivacySubject) -> None:
    """Reconcile a member-confirmed identity under the decision transaction lock."""
    _refresh_identity_cases(
        actor=None, department=subject.department, subject_id=subject.id, allow_automatic=True
    )


def _can_auto_link(
    inventory: _Inventory,
    candidate_id: UUID,
    record: IdentityTarget,
    assessment: _Assessment,
    contested: bool,
) -> bool:
    return (
        assessment.basis == Basis.EMAIL
        and not assessment.conflict
        and not contested
        and record.ref not in inventory.separated_records
        and inventory.subjects[candidate_id].name is not None
        and inventory.subjects[candidate_id].name == inventory.records[record].name
        and not any(
            inventory.assess(other_id, record).conflict
            for other_id in inventory.by_record[record]
            if other_id != candidate_id
        )
    )


def _prepare_direct_pairs(actor, inventory, reviewed):
    """Only explicit full reconciliation can introduce an operational anchor.

    Require a unique personnel/contact pair in both indexes. The normal
    assessment and auto-link path below still decides each target.
    """
    for email, targets in inventory.by_address.items():
        if len(targets) != 2 or email in inventory.emails or email in inventory.retired_emails:
            continue
        if {t.model for t in targets} != {Person, PhonebookEntry}:
            continue
        if any(
            t in reviewed
            or inventory.by_record.get(t)
            or inventory.records[t].linked_subject
            or t.ref in inventory.separated_records
            for t in targets
        ):
            continue
        person = next(t for t in targets if t.model is Person)
        name = inventory.records[person].name
        if (
            not name
            or inventory.by_name[name] != targets
            or len({s for t in targets for s in inventory.records[t].station_ids}) > 1
        ):
            continue
        source = Person.objects.select_for_update().get(
            department=inventory.department, pk=person.id
        )
        subject = _insert_subject_locked(
            actor=actor,
            department=inventory.department,
            email=email,
            first_name=source.first_name or "",
            last_name=source.last_name or "",
            station=None,
        )
        inventory.include_created_subject(subject)


def _refresh_identity_cases(
    *,
    actor: User | None,
    department: Department,
    subject_id: UUID | None = None,
    target: IdentityTarget | None = None,
    allow_automatic: bool = False,
    direct_pairs: bool = False,
    changed_targets: frozenset[IdentityTarget] = frozenset(),
    only_changed_targets: bool = False,
    affected_subject_ids: set[UUID] | None = None,
) -> tuple[IdentityReconciliation, ...]:
    inventory = _Inventory(department)
    active_cases = IdentityReconciliation.objects.filter(
        department=department, subject__merged_into__isnull=True, subject__closed_at__isnull=True
    )
    conflicts_by_record = (
        {_target(case) for case in active_cases.filter(status=Status.CONFLICT)}
        if allow_automatic
        else set()
    )
    if changed_targets:
        cases = _case_queryset(department, None, None).filter(
            (Q(subject_id=subject_id) if subject_id is not None else Q(pk__in=[]))
            | Q(person_id__in=[record.id for record in changed_targets if record.model is Person])
            | Q(
                phonebook_entry_id__in=[
                    record.id for record in changed_targets if record.model is PhonebookEntry
                ]
            )
        )
    else:
        cases = _case_queryset(department, subject_id, target)
    cases = cases.filter(subject__merged_into__isnull=True, subject__closed_at__isnull=True)
    if affected_subject_ids is not None:
        cases = cases.filter(subject_id__in=affected_subject_ids)
    existing = {(case.subject_id, _target(case)): case for case in cases}
    if direct_pairs and allow_automatic and actor is not None:
        _prepare_direct_pairs(actor, inventory, {record for _, record in existing})
    pairs = {
        (candidate_id, record)
        for candidate_id, candidates in inventory.by_subject.items()
        for record in candidates
        if affected_subject_ids is None or candidate_id in affected_subject_ids
        if subject_id is None or subject_id == candidate_id or record in changed_targets
        if target is None or target == record
        if not only_changed_targets or record in changed_targets
    }
    # Keep unresolved cases visible when the evidence that produced them goes away.
    pairs.update(
        pair for pair, case in existing.items() if case.status in (Status.PROPOSED, Status.CONFLICT)
    )
    created = []
    updated = []
    now = timezone.now()
    for candidate_id, record in sorted(
        pairs, key=lambda pair: (pair[0], pair[1].field, pair[1].id)
    ):
        case = existing.get((candidate_id, record))
        assessment = _review_assessment(inventory.assess(candidate_id, record), case)
        if _unchanged_rejection(case, assessment):
            continue
        if allow_automatic and _can_auto_link(
            inventory, candidate_id, record, assessment, record in conflicts_by_record
        ):
            _require_subject(department, candidate_id, lock=True)
            _require_target(department, record, lock=True)
            _resolve(
                actor=actor,
                department=department,
                inventory=inventory,
                case=case
                or IdentityReconciliation(
                    department=department, subject_id=candidate_id, **{record.field: record.id}
                ),
                assessment=assessment,
                automatic=True,
            )
            continue
        if case is None:
            case = IdentityReconciliation(
                department=department, subject_id=candidate_id, **{record.field: record.id}
            )
            created.append(case)
        elif case.identity_fingerprint == assessment.fingerprint and (
            case.basis == assessment.basis and case.conflict == assessment.conflict
        ):
            continue
        else:
            case.updated_at = now
            updated.append(case)
        status = Status.PROPOSED
        if assessment.conflict:
            status = Status.CONFLICT
            conflicts_by_record.add(record)
        elif assessment.basis == Basis.LINKED:
            status = Status.CONFIRMED
        _set_case(case, assessment, status)

    IdentityReconciliation.objects.bulk_create(created)
    IdentityReconciliation.objects.bulk_update(
        updated, ("status", "basis", "conflict", "identity_fingerprint", "updated_at")
    )
    if created or updated:
        from apps.privacy.models import EffectiveScopeConsent, OperationalCleanup
        from apps.privacy.operations import invalidate_publication_targets

        touched_subjects = {case.subject_id for case in (*created, *updated)}
        relevant = set(
            EffectiveScopeConsent.objects.filter(subject_id__in=touched_subjects).values_list(
                "subject_id", flat=True
            )
        )
        relevant.update(
            OperationalCleanup.objects.filter(subject_id__in=touched_subjects).values_list(
                "subject_id", flat=True
            )
        )
        invalidate_publication_targets(
            department,
            (_target(case) for case in (*created, *updated) if case.subject_id in relevant),
            actor=actor,
        )
    return _ordered_cases(cases.filter(status__in=(Status.PROPOSED, Status.CONFLICT)))


def _resolution_context(
    actor: User, department: Department, subject_id: UUID, target: IdentityTarget
) -> tuple[Department, _Inventory, IdentityReconciliation]:
    department = _lock_inventory_department(actor, department)
    _require_subject(department, subject_id, lock=True)
    _require_target(department, target, lock=True)
    case = _case_queryset(department, subject_id, target).select_for_update().first()
    if case is None:
        case = IdentityReconciliation(
            department=department, subject_id=subject_id, **{target.field: target.id}
        )
    return department, _Inventory(department), case


def _resolve(
    *,
    actor: User | None,
    department: Department,
    inventory: _Inventory,
    case: IdentityReconciliation,
    assessment: _Assessment,
    reject: bool = False,
    automatic: bool = False,
) -> IdentityReconciliation:
    target = _target(case)
    subject_id = case.subject_id
    if reject:
        status = Status.REJECTED
    elif target not in inventory.records or not inventory.records[target].eligible:
        raise ValidationError("This operational record is ineligible for identity linking.")
    elif assessment.hard_conflict:
        status = Status.CONFLICT
    else:
        status = Status.CONFIRMED

    if (
        not case._state.adding
        and case.status == status
        and case.identity_fingerprint == assessment.fingerprint
        and case.conflict == assessment.conflict
    ):
        return case

    linked = status == Status.CONFIRMED and assessment.basis != Basis.LINKED
    if linked:
        target.model.objects.filter(pk=target.id, department=department).update(
            privacy_subject_id=subject_id
        )
        inventory.mark_linked(subject_id, target)
        from apps.privacy.models import NoOperationalNeed

        NoOperationalNeed.objects.filter(
            subject_id=subject_id,
            scope=DataScope.PERSONNEL if target.model is Person else DataScope.PHONEBOOK,
        ).delete()
        assessment = inventory.assess(subject_id, target)

    _set_case(case, assessment, status)
    case.save()
    if linked or reject:
        from apps.privacy.cleanup import _queue_refusal_cleanup
        from apps.privacy.operations import invalidate_publication_targets

        _queue_refusal_cleanup(
            department, subject_id, linked_inventory=inventory if linked else None
        )
        if reject:
            invalidate_publication_targets(department, (target,), actor=actor, existing_only=True)
    if status != Status.CONFLICT:
        record_event(
            action="privacy.identity_match_auto_linked"
            if automatic
            else (
                "privacy.identity_match_rejected" if reject else "privacy.identity_match_confirmed"
            ),
            actor_user=actor,
            department=department,
            target_type="identity_reconciliation",
            target_uuid=case.id,
            metadata={"record_type": target.model._meta.model_name, "link_created": linked},
        )
    return case


@transaction.atomic
def resolve_identity_reconciliation(
    *,
    actor: User,
    department: Department,
    case_id: UUID,
    expected_fingerprint: str,
    expected_conflict: str,
    accept: bool,
) -> IdentityReconciliation:
    """Confirm or reject the exact candidate displayed to the administrator."""
    department = _lock_inventory_department(actor, department)
    if not isinstance(accept, bool):
        raise ValidationError("Choose whether to confirm or reject this identity match.")
    displayed = _case_queryset(department, None, None).filter(pk=case_id).first()
    if displayed is None:
        raise PermissionDenied("Identity review is unavailable in this department.")
    target = _target(displayed)
    _require_subject(department, displayed.subject_id, lock=True)
    _require_target(department, target, lock=True)
    case = (
        _case_queryset(department, displayed.subject_id, target)
        .select_for_update()
        .filter(pk=displayed.id)
        .first()
    )
    if case is None:
        raise ReconciliationChanged("Identity evidence changed. Review the refreshed case.")
    inventory = _Inventory(department)
    assessment = _review_assessment(inventory.assess(case.subject_id, target), case)
    if (
        case.identity_fingerprint != expected_fingerprint
        or assessment.fingerprint != expected_fingerprint
        or (
            case.status in (Status.PROPOSED, Status.CONFLICT)
            and (
                case.basis != assessment.basis
                or case.conflict != assessment.conflict
                or case.conflict != expected_conflict
            )
        )
    ):
        raise ReconciliationChanged("Identity evidence changed. Review the refreshed case.")
    if case.status in (Status.CONFIRMED, Status.REJECTED):
        if case.status == (Status.CONFIRMED if accept else Status.REJECTED):
            return case
        raise ReconciliationChanged("This identity review has already been resolved.")
    return _resolve(
        actor=actor,
        department=department,
        inventory=inventory,
        case=case,
        assessment=assessment,
        reject=not accept,
    )


def get_identity_selection_fingerprint(
    *, actor: User, department: Department, subject_id: UUID, target: IdentityTarget
) -> str:
    require_department_admin(actor, department)
    _require_subject(department, subject_id)
    _require_target(department, target)
    inventory = _Inventory(department)
    if target not in inventory.records or not inventory.records[target].eligible:
        raise ValidationError("This operational record is ineligible for identity linking.")
    return inventory.assess(subject_id, target).fingerprint


@transaction.atomic
def select_identity_record(
    *,
    actor: User,
    department: Department,
    subject_id: UUID,
    target: IdentityTarget,
    expected_fingerprint: str | None = None,
) -> IdentityReconciliation:
    """Explicitly select an existing record, including one without matching attributes."""
    department, inventory, case = _resolution_context(actor, department, subject_id, target)
    assessment = inventory.assess(subject_id, target)
    if expected_fingerprint is not None and assessment.fingerprint != expected_fingerprint:
        raise ReconciliationChanged("Identity evidence changed. Review the selected record again.")
    return _resolve(
        actor=actor, department=department, inventory=inventory, case=case, assessment=assessment
    )


def get_identity_link_fingerprint(
    *,
    actor: User,
    department: Department,
    target: IdentityTarget,
    current_subject_id: UUID,
    replacement_subject_id: UUID | None = None,
) -> str:
    """Read current identity evidence for an explicit link correction."""
    require_department_admin(actor, department)
    _require_subject(department, current_subject_id)
    _require_target(department, target)
    inventory = _Inventory(department)
    return _correction_fingerprint(inventory, target, current_subject_id, replacement_subject_id)


def _correction_fingerprint(
    inventory: _Inventory,
    target: IdentityTarget,
    current_subject_id: UUID,
    replacement_subject_id: UUID | None,
) -> str:
    record = inventory.records.get(target)
    if (
        record is None
        or record.linked_subject != str(current_subject_id)
        or current_subject_id not in inventory.subjects
    ):
        raise ReconciliationChanged("The operational identity link changed. Review it again.")
    if replacement_subject_id is not None and replacement_subject_id not in inventory.subjects:
        raise PermissionDenied("Select an active replacement subject in this department.")
    return _digest(
        {
            "format": "firedash-identity-link-correction-v1",
            "current": inventory.assess(current_subject_id, target).fingerprint,
            "replacement": inventory.assess(replacement_subject_id, target).fingerprint
            if replacement_subject_id is not None
            else None,
        }
    )


@transaction.atomic
def correct_identity_link(
    *,
    actor: User,
    department: Department,
    target: IdentityTarget,
    current_subject_id: UUID,
    expected_fingerprint: str,
    confirm: bool,
    replacement_subject_id: UUID | None = None,
) -> tuple[IdentityReconciliation, ...]:
    """Detach or replace a reviewed link without applying operational or consent changes."""
    department = _lock_inventory_department(actor, department)
    if confirm is not True or replacement_subject_id == current_subject_id:
        raise ValidationError("Confirm a correction of the existing identity link.")
    subjects = {current_subject_id}
    if replacement_subject_id is not None:
        subjects.add(replacement_subject_id)
    for subject_id in sorted(subjects):
        _require_subject(department, subject_id, lock=True)
    _require_target(department, target, lock=True)
    inventory = _Inventory(department)
    if (
        _correction_fingerprint(inventory, target, current_subject_id, replacement_subject_id)
        != expected_fingerprint
    ):
        raise ReconciliationChanged("Identity evidence changed. Review the current link.")
    record = inventory.records[target]
    if replacement_subject_id is not None:
        occupying = inventory.active_links.get(str(replacement_subject_id))
        if not record.eligible or (record.lifecycle == Person.LifecycleStatus.ACTIVE and occupying):
            raise ValidationError("The replacement identity cannot accept this operational link.")

    target.model.objects.filter(pk=target.id, department=department).update(
        privacy_subject_id=replacement_subject_id
    )
    inventory = _Inventory(department)
    for candidate_id, status in (
        (current_subject_id, Status.REJECTED),
        (replacement_subject_id, Status.CONFIRMED),
    ):
        if candidate_id is None:
            continue
        case = _case_queryset(department, candidate_id, target).select_for_update().first()
        if case is None:
            case = IdentityReconciliation(
                department=department, subject_id=candidate_id, **{target.field: target.id}
            )
        assessment = inventory.assess(candidate_id, target)
        _set_case(case, assessment, status)
        if status == Status.REJECTED:
            case.identity_fingerprint = assessment.unlinked_fingerprint
        case.save()
    record_event(
        action="privacy.identity_link_corrected",
        actor_user=actor,
        department=department,
        target_type="person" if target.model is Person else "phonebook_entry",
        target_uuid=target.id,
        metadata={
            "previous_subject_id": str(current_subject_id),
            "replacement_subject_id": str(replacement_subject_id)
            if replacement_subject_id
            else None,
        },
    )
    cases = _refresh_identity_cases(
        actor=actor, department=department, target=target, allow_automatic=True
    )
    from apps.privacy.cleanup import queue_refusal_cleanup
    from apps.privacy.operations import (
        invalidate_publication_targets,
        remove_invalid_commander_eligibility,
    )

    for candidate_id in sorted(subjects):
        queue_refusal_cleanup(department, candidate_id)
    invalidate_publication_targets(department, (target,), actor=actor, existing_only=True)
    if target.model is Person:
        remove_invalid_commander_eligibility(department, person_id=target.id)
    return cases
