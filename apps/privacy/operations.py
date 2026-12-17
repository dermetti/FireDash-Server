# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Operational identity and consent checks under the department source lock."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, replace
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from apps.organizations.models import Department
from apps.personnel.models import Person
from apps.privacy.consent_policy import ConsentAction, ConsentEligibility, evaluate_consent
from apps.privacy.models import (
    EffectiveScopeConsent,
    IdentityReconciliation,
    OperationalCleanup,
    PrivacySubject,
)
from apps.privacy.reconciliation import (
    IdentityTarget,
    _email,
    _Identity,
    _Inventory,
    _refresh_identity_cases,
    _target,
    _unchanged_rejection,
)
from apps.privacy.types import ConsentState, DataScope
from apps.privacy.validators import normalize_identity_name
from apps.reference_data.models import PhonebookEntry

Record = Person | PhonebookEntry
BLOCKED = "Die Verarbeitung ist gesperrt. Klären Sie bei Bedarf die Identitätszuordnung."


class OperationalConsentError(ValidationError):
    pass


class OperationalConsent:
    def __init__(
        self,
        department: Department,
        *,
        prepare_reviews: bool = False,
        report_people: list[Person] | None = None,
        phonebook_entries: list[PhonebookEntry] | None = None,
    ) -> None:
        from apps.privacy.decisions import _applicable_scope_state, _report_reauthorization_required
        from apps.privacy.portal_versions import _latest_scope_metadata

        self.department = department
        targeted = report_people is not None or phonebook_entries is not None
        self.prepare_reviews = prepare_reviews or targeted
        self.targets: set[IdentityTarget] = set()
        self.inventory: _Inventory | None = None
        self.cases: dict[IdentityTarget, dict[UUID, IdentityReconciliation]] = {}
        self.events: dict[tuple[UUID, DataScope], int] = {}
        self.states: dict[tuple[UUID, DataScope], ConsentState] = {}
        self.report_reapproval: set[UUID] = set()
        self.pending_scopes: set[tuple[UUID, DataScope]] = set()
        self.pending_targets: set[tuple[UUID, DataScope]] = set()
        if targeted and not (report_people or phonebook_entries):
            return
        if (
            not targeted
            and not PrivacySubject.objects.filter(
                department=department, merged_into__isnull=True, closed_at__isnull=True
            ).exists()
        ):
            return
        inventory = _Inventory(department, people=report_people, contacts=phonebook_entries)
        if targeted and not inventory.subjects:
            return
        self.inventory = inventory
        subject_ids = None
        target_ids = [record.pk for record in report_people or phonebook_entries or ()]
        scopes: tuple[DataScope, ...] = (DataScope.PERSONNEL, DataScope.REPORT_RECIPIENT)
        if phonebook_entries is not None:
            scopes = (DataScope.PHONEBOOK,)
        if self.prepare_reviews:
            cases = IdentityReconciliation.objects.filter(
                department=department,
                subject__merged_into__isnull=True,
                subject__closed_at__isnull=True,
            ).exclude(status=IdentityReconciliation.Status.CONFIRMED)
            if targeted:
                cases = (
                    cases.filter(phonebook_entry_id__in=target_ids)
                    if phonebook_entries is not None
                    else cases.filter(person_id__in=target_ids)
                )
                subject_ids = set(self.inventory.by_subject)
            for case in cases:
                self.cases.setdefault(_target(case), {})[case.subject_id] = case
                if subject_ids is not None:
                    subject_ids.add(case.subject_id)
        pending = OperationalCleanup.objects.filter(subject__department=department)
        if subject_ids is not None:
            pending = pending.filter(
                Q(subject_id__in=subject_ids) | Q(target_id__in=target_ids),
                scope__in=scopes,
            )
        for subject_id, pending_scope, target_id in pending.values_list(
            "subject_id", "scope", "target_id"
        ):
            self.pending_scopes.add((subject_id, DataScope(pending_scope)))
            self.pending_targets.add((target_id, DataScope(pending_scope)))
        if subject_ids is not None and not subject_ids:
            return
        portal = _latest_scope_metadata(department.pk)
        blocks = portal.overview_blocks if portal else ()
        projections = (
            EffectiveScopeConsent.objects.filter(
                subject__department=department,
                subject__merged_into__isnull=True,
                subject__closed_at__isnull=True,
            )
            .select_related("event__declaration__portal_version")
            .only(
                "subject_id",
                "scope",
                "event__kind",
                "event__definition_id",
                "event__purpose_revision",
                "event__declaration__portal_version__version_number",
            )
        )
        if subject_ids is not None:
            projections = projections.filter(
                subject_id__in=subject_ids,
                scope__in=scopes,
            )
        for projection in projections:
            scope = DataScope(projection.scope)
            self.events[projection.subject_id, scope] = projection.event_id
            self.states[projection.subject_id, scope] = _applicable_scope_state(
                projection.event, scope, blocks
            )
        if phonebook_entries is None:
            self.report_reapproval = _report_reauthorization_required(
                department.pk, blocks, subject_ids=subject_ids
            )

    def _identity(self, record: Record, station_id: UUID | None) -> _Identity:
        name = (
            normalize_identity_name(record.first_name),
            normalize_identity_name(record.last_name),
        )
        if isinstance(record, Person):
            address = record.email
            lifecycle = record.lifecycle_status
            eligible = lifecycle != Person.LifecycleStatus.REMOVED
        else:
            address = record.personal_email
            lifecycle = ""
            eligible = bool(any(name) or address)
        return _Identity(
            _email(address),
            *name,
            (str(station_id),) if station_id else (),
            str(record.privacy_subject_id or ""),
            lifecycle,
            eligible,
        )

    def candidates(
        self,
        record: Record,
        *,
        station_id: UUID | None = None,
        proposed: bool = True,
    ) -> set[UUID]:
        if record.department_id != self.department.pk:
            raise OperationalConsentError(BLOCKED)
        inventory = self.inventory
        if inventory is None:
            return set()
        target = IdentityTarget(record.pk, type(record))
        current = inventory.records.get(target)
        if not self.prepare_reviews and current is not None and target not in self.cases:
            self.cases[target] = {
                case.subject_id: case
                for case in IdentityReconciliation.objects.filter(
                    department=self.department,
                    subject__merged_into__isnull=True,
                    subject__closed_at__isnull=True,
                    **{target.field: target.id},
                ).exclude(status=IdentityReconciliation.Status.CONFIRMED)
            }
        cases = self.cases.get(target, {})

        def plausible(subject_id: UUID) -> bool:
            case = cases.get(subject_id)
            return (
                case is None
                or case.status != IdentityReconciliation.Status.REJECTED
                or inventory.records[target].linked_subject == str(subject_id)
                or not _unchanged_rejection(case, inventory.assess(subject_id, target))
            )

        possible = {
            candidate for candidate in inventory.by_record.get(target, {}) if plausible(candidate)
        }
        possible.update(
            subject_id
            for subject_id, case in cases.items()
            if case.status
            in (IdentityReconciliation.Status.PROPOSED, IdentityReconciliation.Status.CONFLICT)
        )
        if not proposed:
            return possible
        identity = self._identity(record, station_id)
        if isinstance(record, Person) and station_id is None and current is not None:
            identity = replace(identity, station_ids=current.station_ids)
        if identity != current:
            inventory.set_record(target, identity)
            try:
                possible.update(
                    subject_id
                    for subject_id in inventory.by_record[target]
                    if plausible(subject_id)
                )
            finally:
                if current is None:
                    inventory.remove_record(target)
                else:
                    inventory.set_record(target, current)
        return possible

    def state(self, subject_id: UUID, scope: DataScope) -> ConsentState:
        return self.states.get((subject_id, scope), ConsentState.UNDECIDED)

    def related_targets(self, subject_id: UUID) -> set[IdentityTarget]:
        """Include persisted reviews even when their original evidence has disappeared."""
        if self.inventory is None:
            return set()
        return set(self.inventory.by_subject[subject_id]) | {
            target
            for target, cases in self.cases.items()
            if subject_id in cases
            and cases[subject_id].status
            in (IdentityReconciliation.Status.PROPOSED, IdentityReconciliation.Status.CONFLICT)
        }

    def import_status(
        self,
        record: Record,
        *,
        station_id: UUID | None = None,
        commander: bool = False,
    ) -> tuple[str, str]:
        from apps.privacy.portal_versions import _digest

        candidates = self.candidates(record, station_id=station_id)
        scope = DataScope.PERSONNEL if isinstance(record, Person) else DataScope.PHONEBOOK
        scopes = (scope, DataScope.REPORT_RECIPIENT) if commander else (scope,)
        inventory = self.inventory
        evidence = []
        states = set()
        for subject_id in sorted(candidates) if inventory is not None else ():
            states.add(self.state(subject_id, scope))
            evidence.append(
                [
                    str(subject_id),
                    asdict(inventory.subjects[subject_id]) if inventory else {},
                    [
                        [key, self.state(subject_id, key), self.events.get((subject_id, key))]
                        for key in scopes
                    ],
                    commander and subject_id in self.report_reapproval,
                ]
            )
        if self.target_pending(record, scope, commander=commander) or self._blocked(
            candidates, scope, commander=commander, action=ConsentAction.REGULAR_IMPORT
        ):
            label = "Verarbeitung gesperrt"
        else:
            label = (
                "Identitätsprüfung erforderlich"
                if len(candidates) > 1
                else "Einwilligung vorhanden"
                if ConsentState.GRANTED in states
                else "Keine Entscheidung"
                if candidates
                else "Importierbar"
            )
        return _digest(evidence), label

    def _blocked(
        self,
        candidates: set[UUID],
        scope: DataScope,
        *,
        commander: bool,
        action: ConsentAction = ConsentAction.MANUAL_WRITE,
    ) -> bool:
        from apps.privacy.consent_policy import commander_consent_allowed

        return any(
            (subject_id, scope) in self.pending_scopes
            or (commander and (subject_id, DataScope.REPORT_RECIPIENT) in self.pending_scopes)
            or (
                not commander_consent_allowed(
                    self.state(subject_id, scope),
                    self.state(subject_id, DataScope.REPORT_RECIPIENT),
                    requires_fresh_report_grant=subject_id in self.report_reapproval,
                )
                if commander
                else evaluate_consent(
                    action=action, scope=scope, state=self.state(subject_id, scope), expected=False
                ).eligibility
                != ConsentEligibility.ELIGIBLE
            )
            for subject_id in candidates
        )

    def target_pending(self, record: Record, scope: DataScope, *, commander: bool) -> bool:
        return (record.pk, scope) in self.pending_targets or (
            commander and (record.pk, DataScope.REPORT_RECIPIENT) in self.pending_targets
        )

    def commander_allowed(self, person: Person, *, station_id: UUID | None = None) -> bool:
        return not self.target_pending(
            person, DataScope.PERSONNEL, commander=True
        ) and not self._blocked(
            self.candidates(person, station_id=station_id), DataScope.PERSONNEL, commander=True
        )

    def publication_permissions(self, record: Record) -> tuple[bool, bool]:
        """Evaluate the persisted record once for its data and commander fields."""
        scope = DataScope.PERSONNEL if isinstance(record, Person) else DataScope.PHONEBOOK
        candidates = self.candidates(record, proposed=False)
        allowed = not self.target_pending(record, scope, commander=False) and not self._blocked(
            candidates, scope, commander=False
        )
        commander = (
            allowed
            and isinstance(record, Person)
            and record.incident_commander_eligible
            and not self.target_pending(record, scope, commander=True)
            and not self._blocked(candidates, scope, commander=True)
        )
        return allowed, commander

    def check(
        self,
        record: Record,
        *,
        station_id: UUID | None = None,
        commander: bool = False,
        portal_subject_id: UUID | None = None,
    ) -> None:
        scope = DataScope.PERSONNEL if isinstance(record, Person) else DataScope.PHONEBOOK
        candidates = self.candidates(record, station_id=station_id)
        if self.target_pending(record, scope, commander=commander) or self._blocked(
            candidates, scope, commander=commander
        ):
            raise OperationalConsentError(BLOCKED)
        if portal_subject_id is not None:
            if (
                record.privacy_subject_id != portal_subject_id
                or self.inventory is None
                or portal_subject_id not in self.inventory.subjects
                or candidates - {portal_subject_id}
                or evaluate_consent(
                    action=ConsentAction.PORTAL_TRANSFER,
                    scope=scope,
                    state=self.state(portal_subject_id, scope),
                    expected=False,
                ).eligibility
                != ConsentEligibility.ELIGIBLE
            ):
                raise OperationalConsentError("Diese Person kann derzeit nicht übernommen werden.")
            identities = self.inventory.by_subject[portal_subject_id]
            if isinstance(record, Person):
                for target in identities:
                    if (
                        target.model is Person
                        and self.inventory.records[target].lifecycle
                        == Person.LifecycleStatus.ACTIVE
                        and portal_subject_id
                        in self.candidates(
                            Person(id=target.id, department=self.department), proposed=False
                        )
                    ):
                        raise OperationalConsentError(
                            "Klären Sie zuerst die vorhandene Personalzuordnung."
                        )
            subject = self.inventory.subjects[portal_subject_id]
            if self._identity(record, station_id).email != subject.email:
                raise OperationalConsentError("Die dienstliche E-Mail-Adresse hat sich geändert.")

    def changed(self, record: Record, *, actor, station_id: UUID | None = None) -> None:
        if self.inventory is None:
            return
        target = IdentityTarget(record.pk, type(record))
        current = self.inventory.records.get(target)
        updated = self._identity(record, station_id)
        if isinstance(record, Person) and station_id is None and current is not None:
            updated = replace(updated, station_ids=current.station_ids)
        if updated == current:
            return
        self.inventory.set_record(target, updated)
        if updated.linked_subject:
            from apps.privacy.models import NoOperationalNeed

            NoOperationalNeed.objects.filter(
                subject_id=UUID(updated.linked_subject),
                scope=DataScope.PERSONNEL if isinstance(record, Person) else DataScope.PHONEBOOK,
            ).delete()
        if _batch.get() is self:
            self.targets.add(target)
        else:
            _refresh_identity_cases(
                actor=actor, department=self.department, target=target, allow_automatic=True
            )
            record.refresh_from_db(fields=("privacy_subject",))


_batch: ContextVar[OperationalConsent | None] = ContextVar(
    "operational_consent_batch", default=None
)


def operational_consent(department: Department) -> OperationalConsent:
    batch = _batch.get()
    if batch is not None and batch.department.pk == department.pk:
        return batch
    return OperationalConsent(department)


@contextmanager
def operational_import(department: Department, *, actor) -> Iterator[OperationalConsent]:
    """Reuse one matching index and refresh affected cases once per locked batch."""
    batch = OperationalConsent(department, prepare_reviews=True)
    token = _batch.set(batch)
    try:
        yield batch
        if batch.targets:
            _refresh_identity_cases(
                actor=actor,
                department=department,
                allow_automatic=True,
                changed_targets=frozenset(batch.targets),
                only_changed_targets=True,
            )
    finally:
        _batch.reset(token)


def invalidate_publication_targets(
    department: Department,
    targets: Iterable[IdentityTarget],
    *,
    scopes: Iterable[DataScope] = DataScope,
    actor=None,
    existing_only: bool = False,
) -> None:
    """Map consent-affected records to the existing publication scopes once."""
    from apps.assignments.models import (
        PersonnelStationAssignment,
        effective_personnel_assignment_at,
    )
    from apps.organizations.models import Station
    from apps.publications.services import mark_dirty

    scopes = set(scopes)
    targets = set(targets)
    people = [target.id for target in targets if target.model is Person]
    contacts = [target.id for target in targets if target.model is PhonebookEntry]
    if people and scopes & {DataScope.PERSONNEL, DataScope.REPORT_RECIPIENT}:
        stations = Station.objects.filter(
            active=True,
            department=department,
            pk__in=PersonnelStationAssignment.objects.filter(
                effective_personnel_assignment_at(timezone.now()),
                person_id__in=people,
                person__department=department,
                person__active=True,
            ).values("station_id"),
        ).order_by("pk")
        if existing_only:
            stations = stations.filter(dataset_scopes__dataset_type_code="station_personnel")
        for station in stations:
            mark_dirty(
                department=department,
                station=station,
                dataset_type_code="station_personnel",
                actor=actor,
                only_if_changed=True,
            )
    if contacts and DataScope.PHONEBOOK in scopes:
        station_ids = set(
            PhonebookEntry.objects.filter(
                department=department,
                pk__in=contacts,
            ).values_list("station_id", flat=True)
        )
        if None in station_ids and (
            not existing_only
            or department.dataset_scopes.filter(dataset_type_code="department_phonebook").exists()
        ):
            mark_dirty(
                department=department,
                dataset_type_code="department_phonebook",
                actor=actor,
                only_if_changed=True,
            )
        stations = Station.objects.filter(
            active=True, department=department, pk__in=station_ids
        ).order_by("pk")
        if existing_only:
            stations = stations.filter(dataset_scopes__dataset_type_code="station_phonebook")
        for station in stations:
            mark_dirty(
                department=department,
                station=station,
                dataset_type_code="station_phonebook",
                actor=actor,
                only_if_changed=True,
            )


def remove_invalid_commander_eligibility(
    department: Department,
    *,
    subject_id: UUID | None = None,
    person_id: UUID | None = None,
    gate: OperationalConsent | None = None,
) -> None:
    """Remove invalid eligibility while the source lock is held, with audit and dirtying."""
    from apps.personnel.services import _remove_commander_eligibility_for_privacy

    gate = gate or OperationalConsent(department, prepare_reviews=True)
    if gate.inventory is None:
        return
    people = Person.objects.filter(
        department=department,
        active=True,
        incident_commander_eligible=True,
    )
    if person_id is not None:
        people = people.filter(pk=person_id)
    if subject_id is not None:
        if subject_id not in gate.inventory.subjects:
            subject_id = (
                PrivacySubject.objects.filter(
                    department=department, pk=subject_id, closed_at__isnull=True
                )
                .values_list("merged_into_id", flat=True)
                .first()
            )
        if subject_id is None:
            return
        people = people.filter(
            pk__in=[
                target.id for target in gate.related_targets(subject_id) if target.model is Person
            ]
        )
    for person in people.select_for_update().order_by("pk"):
        try:
            gate.check(person, commander=True)
        except OperationalConsentError:
            _remove_commander_eligibility_for_privacy(person)


def reconcile_after_removal(*, actor, record: Record, candidates: set[UUID]) -> None:
    if not candidates:
        return
    _refresh_identity_cases(
        actor=actor,
        department=record.department,
        affected_subject_ids=candidates,
        allow_automatic=True,
    )
