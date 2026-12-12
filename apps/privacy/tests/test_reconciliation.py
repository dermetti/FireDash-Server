# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import cast
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connections, transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.assignments.models import PersonnelStationAssignment
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.organizations.models import Department, Station
from apps.personnel.models import Person
from apps.privacy.models import (
    ConsentEvent,
    EffectiveScopeConsent,
    IdentityReconciliation,
    PrivacySubject,
)
from apps.privacy.reconciliation import (
    IdentityTarget,
    ReconciliationChanged,
    correct_identity_link,
    get_identity_link_fingerprint,
    list_identity_reconciliations,
    reconcile_identities,
    resolve_identity_reconciliation,
    select_identity_record,
)
from apps.publications.builders import build_source_payload
from apps.publications.models import DatasetScopeState
from apps.publications.registry import get_dataset_definition
from apps.reference_data.forms import PhonebookEntryForm
from apps.reference_data.models import PhonebookEntry
from apps.reference_data.services import create_phonebook_entry

pytestmark = pytest.mark.django_db

Status = IdentityReconciliation.Status
Basis = IdentityReconciliation.Basis
Conflict = IdentityReconciliation.Conflict


@pytest.fixture
def scope():
    actor = User.objects.create_user("identity-admin@example.test", "Identity administrator")
    department = Department.objects.create(name="First", short_code="FIRST", created_by=actor)
    other = Department.objects.create(name="Second", short_code="SECOND", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    return actor, department, other


def _subject(department, **fields):
    return PrivacySubject.objects.create(
        department=department,
        **({"email": "person@example.test", "first_name": "Ada", "last_name": "Lovelace"} | fields),
    )


def _phonebook(department, **fields):
    return PhonebookEntry.objects.create(
        department=department,
        **({"first_name": "Ada", "last_name": "Lovelace", "phone_number": "123"} | fields),
    )


def _resolve(actor, department, case, *, accept=True):
    return resolve_identity_reconciliation(
        actor=actor,
        department=department,
        case_id=case.id,
        expected_fingerprint=case.identity_fingerprint,
        expected_conflict=case.conflict,
        accept=accept,
    )


def test_link_constraints_and_optional_email(scope):
    actor, department, other = scope
    subject = _subject(department)
    person = Person.objects.create(department=department)
    entry = _phonebook(department)
    assert person.privacy_subject_id is entry.privacy_subject_id is entry.personal_email is None
    entry.personal_email = " Ada@BÜCHER.Example.Test "
    entry.full_clean()
    entry.save(update_fields=("personal_email",))
    entry.refresh_from_db()
    assert entry.personal_email == "ada@xn--bcher-kva.example.test"
    entry.personal_email = "invalid"
    with pytest.raises(ValidationError, match="personal_email"):
        entry.save()
    entry.personal_email = "  "
    entry.save()
    assert entry.personal_email is None
    assert "personal_email" not in PhonebookEntryForm.Meta.fields
    assert "privacy_subject" not in PhonebookEntryForm.Meta.fields

    person.privacy_subject = subject
    person.save(update_fields=("privacy_subject",))
    with (
        pytest.raises(IntegrityError, match="person_one_active_per_privacy_subject"),
        transaction.atomic(),
    ):
        Person.objects.create(department=department, privacy_subject=subject)
    for _ in range(2):
        Person.objects.create(
            department=department,
            privacy_subject=subject,
            active=False,
            lifecycle_status=Person.LifecycleStatus.DEPARTED,
            departed_at=timezone.now(),
        )
        _phonebook(department, privacy_subject=subject)
    assert subject.person_records.count() == 3
    assert subject.phonebook_records.count() == 2

    for model, record in ((Person, person), (PhonebookEntry, entry)):
        foreign = _subject(other, email=f"{model._meta.model_name}@example.test")
        record.privacy_subject = foreign
        with pytest.raises(ValidationError, match="privacy_subject"):
            record.full_clean()
        with pytest.raises(IntegrityError, match="privacy_subject_tenant_fk"), transaction.atomic():
            model.objects.filter(pk=record.id).update(privacy_subject=foreign)
    with (
        pytest.raises(IntegrityError, match="person_privacy_subject_tenant_fk"),
        transaction.atomic(),
    ):
        Person.objects.filter(pk=person.id).update(department=other)

    with pytest.raises(ValidationError, match="identity reconciliation"):
        create_phonebook_entry(
            actor=actor,
            department=department,
            first_name="Ada",
            last_name="Lovelace",
            privacy_subject=subject,
            phone_number="123",
        )


def test_phonebook_privacy_metadata_does_not_change_tablet_projection(scope):
    actor, department, _ = scope
    subject = _subject(department)
    entry = _phonebook(department)
    definition = get_dataset_definition("department_phonebook")
    before = build_source_payload(definition=definition, department=department, station=None)
    entry.personal_email = subject.email
    entry.save(update_fields=("personal_email",))
    select_identity_record(
        actor=actor,
        department=department,
        subject_id=subject.id,
        target=IdentityTarget(entry.id, PhonebookEntry),
    )
    after = build_source_payload(definition=definition, department=department, station=None)
    assert after == before
    assert not DatasetScopeState.objects.filter(department=department).exists()


def test_reconciliation_database_target_and_tenant_guards(scope):
    _, department, other = scope
    subject = _subject(department)
    person = Person.objects.create(department=department)
    foreign_person = Person.objects.create(department=other)
    foreign_phone = _phonebook(other)
    foreign_subject = _subject(other)
    entry = _phonebook(department)
    fields = {
        "department": department,
        "subject": subject,
        "status": Status.PROPOSED,
        "basis": Basis.NAME,
        "identity_fingerprint": "a" * 64,
    }
    for changes, constraint in (
        ({}, "privacy_identity_one_target"),
        ({"person": person, "phonebook_entry": entry}, "privacy_identity_one_target"),
        ({"person": foreign_person}, "privacy_identity_person_tenant_fk"),
        ({"phonebook_entry": foreign_phone}, "privacy_identity_phonebook_tenant_fk"),
        ({"person": person, "subject": foreign_subject}, "privacy_identity_subject_tenant_fk"),
        ({"person": person, "status": Status.CONFLICT}, "privacy_identity_review_valid"),
    ):
        with pytest.raises(IntegrityError, match=constraint), transaction.atomic():
            IdentityReconciliation.objects.create(**(fields | changes))
    cases = IdentityReconciliation.objects
    cases.create(**fields, person=person)
    with (
        pytest.raises(IntegrityError, match="privacy_identity_subject_person_unique"),
        transaction.atomic(),
    ):
        cases.create(**fields, person=person)
    cases.create(**fields, phonebook_entry=entry)
    with (
        pytest.raises(IntegrityError, match="privacy_identity_subject_phonebook_unique"),
        transaction.atomic(),
    ):
        cases.create(**fields, phonebook_entry=entry)
    entry.delete()
    assert not cases.filter(phonebook_entry__isnull=False).exists()


def test_bidirectional_normalized_names_only_use_effective_home(scope):
    actor, department, _ = scope
    home = Station.objects.create(department=department, name="Home", short_code="HOME")
    other = Station.objects.create(department=department, name="Other", short_code="OTHER")
    subject = _subject(department, first_name="  Éva  MARIA ", last_name="Straße", station=home)
    person = Person.objects.create(
        department=department,
        first_name="E\u0301va\tMaria",
        last_name="STRASSE",
        incident_commander_eligible=True,
    )
    now = timezone.now()
    for station, kind in ((home, "HOME"), (other, "TEMPORARY")):
        PersonnelStationAssignment.objects.create(
            person=person,
            station=station,
            assignment_type=kind,
            valid_from=now,
            created_by=actor,
        )
    target = IdentityTarget(person.id, Person)
    (case,) = reconcile_identities(actor=actor, department=department, target=target)
    assert (case.subject_id, case.basis, case.status) == (
        subject.id,
        Basis.NAME_STATION,
        Status.PROPOSED,
    )
    (again,) = reconcile_identities(actor=actor, department=department, subject_id=subject.id)
    assert (again.id, again.updated_at) == (case.id, case.updated_at)
    assert reconcile_identities(actor=actor, department=department)[0].id == case.id
    assert (
        list_identity_reconciliations(actor=actor, department=department, target=target)[0].id
        == case.id
    )
    assert IdentityReconciliation.objects.count() == 1
    assert Person.objects.get(pk=person.id).privacy_subject_id is None
    assert not AuditEvent.objects.exists()

    subject.station = other
    subject.save()
    (weaker,) = reconcile_identities(actor=actor, department=department, target=target)
    assert weaker.basis == Basis.NAME
    assert weaker.identity_fingerprint != case.identity_fingerprint

    final = _resolve(actor, department, weaker)
    person.refresh_from_db()
    assert final.status == Status.CONFIRMED
    assert person.privacy_subject_id == subject.id
    assert person.first_name == "E\u0301va\tMaria"
    assert person.incident_commander_eligible
    assert person.station_assignments.count() == 2
    assert not ConsentEvent.objects.exists()
    assert not EffectiveScopeConsent.objects.exists()
    assert not DatasetScopeState.objects.filter(department=department).exists()
    audit = AuditEvent.objects.get(action="privacy.identity_match_confirmed")
    assert audit.metadata == {"record_type": "person", "link_created": True}
    assert audit.target_uuid == final.id
    _resolve(actor, department, final)
    assert AuditEvent.objects.count() == 1


def test_missing_names_and_previous_conflicts_require_review(scope):
    actor, department, _ = scope
    subject = _subject(department)
    person = Person.objects.create(
        department=department, incident_commander_email="PERSON@Example.Test"
    )
    target = IdentityTarget(person.id, Person)
    (case,) = reconcile_identities(actor=actor, department=department, target=target)
    assert (case.status, case.basis) == (Status.PROPOSED, Basis.EMAIL)
    assert not Person.objects.get(pk=person.id).privacy_subject_id
    _resolve(actor, department, case, accept=False)
    assert reconcile_identities(actor=actor, department=department, target=target) == ()

    Person.objects.filter(pk=person.id).update(first_name="Another")
    (case,) = reconcile_identities(actor=actor, department=department, target=target)
    assert case.status == Status.CONFLICT
    assert case.conflict == Conflict.CONTRADICTORY
    Person.objects.filter(pk=person.id).update(first_name="Ada", last_name="Lovelace")
    (unchanged_review,) = reconcile_identities(actor=actor, department=department, target=target)
    assert unchanged_review.conflict == Conflict.IDENTITY_CHANGED
    assert _resolve(actor, department, unchanged_review).status == Status.CONFIRMED
    assert Person.objects.get(pk=person.id).privacy_subject_id == subject.id


def test_link_precedence_preserves_conflicts_and_no_reassignment(scope):
    actor, department, _ = scope
    linked = _subject(department)
    rival = _subject(department, email="different@example.test")
    person = Person.objects.create(
        department=department,
        first_name="Ada",
        last_name="Lovelace",
        incident_commander_email=rival.email,
        privacy_subject=linked,
    )
    target = IdentityTarget(person.id, Person)
    results = {
        case.subject_id: case
        for case in reconcile_identities(actor=actor, department=department, target=target)
    }
    assert results[linked.id].basis == Basis.LINKED
    assert results[linked.id].conflict == Conflict.CONTRADICTORY
    assert results[rival.id].conflict == Conflict.OTHER_SUBJECT
    assert _resolve(actor, department, results[rival.id]).status == Status.CONFLICT
    assert _resolve(actor, department, results[linked.id]).status == Status.CONFIRMED
    assert reconcile_identities(actor=actor, department=department, subject_id=linked.id) == ()
    person.refresh_from_db()
    assert person.privacy_subject_id == linked.id


def test_equal_rank_candidates_manual_selection_and_historical_links(scope):
    actor, department, _ = scope
    subject = _subject(department)
    named = {"department": department, "first_name": "Ada", "last_name": "Lovelace"}
    first = Person.objects.create(**named)
    second = Person.objects.create(**named)
    cases = reconcile_identities(actor=actor, department=department, subject_id=subject.id)
    assert len(cases) == 2
    assert {case.conflict for case in cases} == {Conflict.AMBIGUOUS}
    result = select_identity_record(
        actor=actor,
        department=department,
        subject_id=subject.id,
        target=IdentityTarget(second.id, Person),
    )
    assert result.person_id == second.id and result.status == Status.CONFIRMED
    blocked = select_identity_record(
        actor=actor,
        department=department,
        subject_id=subject.id,
        target=IdentityTarget(first.id, Person),
    )
    assert blocked.conflict == Conflict.ACTIVE_PERSON and blocked.status == Status.CONFLICT
    historical = Person.objects.create(
        department=department,
        first_name="Different",
        active=False,
        lifecycle_status=Person.LifecycleStatus.DEPARTED,
        departed_at=timezone.now(),
    )
    assert (
        select_identity_record(
            actor=actor,
            department=department,
            subject_id=subject.id,
            target=IdentityTarget(historical.id, Person),
        ).status
        == Status.CONFIRMED
    )
    assert subject.person_records.count() == 2


def test_no_match_no_records_and_excluded_contacts(scope):
    actor, department, other = scope
    subject = _subject(department)
    functional = _phonebook(
        department,
        first_name="",
        last_name="",
        organization_unit="Office",
        personal_email=subject.email,
    )
    anonymized = Person.objects.create(
        department=department,
        first_name="Ada",
        last_name="Lovelace",
        incident_commander_email=subject.email,
        active=False,
        lifecycle_status=Person.LifecycleStatus.ANONYMIZED,
        anonymized_at=timezone.now(),
    )
    _phonebook(other, personal_email=subject.email)
    unmatched = Person.objects.create(department=department, first_name="Unrelated")
    assert reconcile_identities(actor=actor, department=department) == ()
    for record in (functional, anonymized):
        with pytest.raises(ValidationError, match="ineligible"):
            select_identity_record(
                actor=actor,
                department=department,
                subject_id=subject.id,
                target=IdentityTarget(record.id, type(record)),
            )
    assert (
        PrivacySubject.objects.count(),
        Person.objects.count(),
        PhonebookEntry.objects.count(),
    ) == (1, 2, 2)
    assert unmatched.privacy_subject_id is None
    assert not IdentityReconciliation.objects.exists()
    assert not AuditEvent.objects.exists()


def test_linked_phonebook_entry_changed_to_functional_contact_is_flagged(scope):
    actor, department, _ = scope
    subject = _subject(department)
    entry = _phonebook(department)
    target = IdentityTarget(entry.id, PhonebookEntry)
    assert (
        select_identity_record(
            actor=actor,
            department=department,
            subject_id=subject.id,
            target=target,
        ).status
        == Status.CONFIRMED
    )
    entry.first_name, entry.last_name, entry.organization_unit = "", "", "Dispatch"
    entry.save(update_fields=("first_name", "last_name", "organization_unit"))
    (case,) = reconcile_identities(actor=actor, department=department, target=target)
    assert (case.basis, case.conflict) == (Basis.LINKED, Conflict.CONTRADICTORY)
    with pytest.raises(ValidationError, match="ineligible"):
        _resolve(actor, department, case)
    assert _resolve(actor, department, case, accept=False).status == Status.REJECTED
    entry.refresh_from_db()
    assert entry.privacy_subject_id == subject.id


def test_rejection_stale_confirmation_and_identity_changed_case(scope):
    actor, department, _ = scope
    subject = _subject(department)
    entry = _phonebook(department)
    target = IdentityTarget(entry.id, PhonebookEntry)
    (case,) = reconcile_identities(actor=actor, department=department, target=target)
    rejected = _resolve(actor, department, case, accept=False)
    assert rejected.status == Status.REJECTED
    assert _resolve(actor, department, case, accept=False).id == rejected.id
    with pytest.raises(ReconciliationChanged, match="already been resolved"):
        _resolve(actor, department, case)
    assert reconcile_identities(actor=actor, department=department) == ()
    entry.phone_number = "456"
    entry.save()
    assert reconcile_identities(actor=actor, department=department) == ()
    assert (
        list_identity_reconciliations(actor=actor, department=department, open_only=False)[
            0
        ].identity_fingerprint
        == rejected.identity_fingerprint
    )
    entry.personal_email = subject.email
    entry.last_name = "Different"
    entry.save()
    with pytest.raises(ReconciliationChanged):
        _resolve(actor, department, rejected)
    (renewed,) = reconcile_identities(actor=actor, department=department)
    assert renewed.id == case.id and renewed.basis == Basis.EMAIL
    assert renewed.identity_fingerprint != rejected.identity_fingerprint
    entry.first_name, entry.personal_email = "Augusta", None
    entry.save()
    with pytest.raises(ReconciliationChanged):
        _resolve(actor, department, renewed)
    (conflict,) = reconcile_identities(actor=actor, department=department)
    assert conflict.conflict == Conflict.IDENTITY_CHANGED
    assert _resolve(actor, department, conflict, accept=False).status == Status.REJECTED
    assert not PhonebookEntry.objects.get(pk=entry.id).privacy_subject_id
    assert AuditEvent.objects.filter(action="privacy.identity_match_rejected").count() == 2


def test_refresh_does_not_authorize_confirmation_of_earlier_conflict_context(scope):
    actor, department, _ = scope
    subject = _subject(department)
    fields = {"department": department, "first_name": "Ada", "last_name": "Lovelace"}
    entry = Person.objects.create(**fields)
    target = IdentityTarget(entry.id, Person)
    (preview,) = reconcile_identities(actor=actor, department=department, target=target)
    Person.objects.create(**fields)
    (refreshed,) = reconcile_identities(actor=actor, department=department, target=target)
    assert (refreshed.subject_id, refreshed.conflict) == (subject.id, Conflict.AMBIGUOUS)
    assert refreshed.identity_fingerprint == preview.identity_fingerprint
    with pytest.raises(ReconciliationChanged):
        _resolve(actor, department, preview)
    assert _resolve(actor, department, refreshed).status == Status.CONFIRMED


def test_authorization_and_cross_tenant_services(scope):
    actor, department, other = scope
    subject = _subject(department)
    foreign = _subject(other)
    entry = _phonebook(department)
    foreign_entry = _phonebook(other)
    station = Station.objects.create(department=department, name="Station", short_code="STN")
    station_actor = User.objects.create_user("station@example.test", "Station")
    system_actor = User.objects.create_user("system@example.test", "System")
    inactive_actor = User.objects.create_user("inactive@example.test", "Inactive")
    StationAdminAssignment.objects.create(user=station_actor, station=station, created_by=actor)
    SystemRole.objects.create(user=system_actor, created_by=actor)
    DepartmentMembership.objects.create(
        user=inactive_actor, department=department, created_by=actor
    )
    User.objects.filter(pk=inactive_actor.id).update(is_active=False)
    assert inactive_actor.is_active  # The passed object still carries an active flag.
    local_target = IdentityTarget(entry.id, PhonebookEntry)
    foreign_target = IdentityTarget(foreign_entry.id, PhonebookEntry)
    (case,) = reconcile_identities(actor=actor, department=department, target=local_target)
    for read_or_scan in (list_identity_reconciliations, reconcile_identities):
        for unauthorized in (AnonymousUser(), station_actor, system_actor, inactive_actor):
            with pytest.raises(PermissionDenied):
                read_or_scan(actor=cast(User, unauthorized), department=department)
        with pytest.raises(PermissionDenied):
            read_or_scan(actor=actor, department=department, subject_id=foreign.id)
        with pytest.raises(PermissionDenied):
            read_or_scan(actor=actor, department=department, target=foreign_target)
    for unauthorized in (AnonymousUser(), station_actor, system_actor, inactive_actor):
        with pytest.raises(PermissionDenied):
            _resolve(unauthorized, department, case)
        with pytest.raises(PermissionDenied):
            select_identity_record(
                actor=cast(User, unauthorized),
                department=department,
                subject_id=subject.id,
                target=local_target,
            )
    for subject_id, target in ((foreign.id, local_target), (subject.id, foreign_target)):
        with pytest.raises(PermissionDenied):
            select_identity_record(
                actor=actor,
                department=department,
                subject_id=subject_id,
                target=target,
            )
    with pytest.raises(PermissionDenied):
        resolve_identity_reconciliation(
            actor=actor,
            department=department,
            case_id=uuid4(),
            expected_fingerprint="a" * 64,
            expected_conflict="",
            accept=False,
        )
    other_actor = User.objects.create_user("other@example.test", "Other")
    DepartmentMembership.objects.create(user=other_actor, department=other, created_by=actor)
    with pytest.raises(PermissionDenied):
        _resolve(other_actor, other, case)
    assert not AuditEvent.objects.exists()


def test_resolution_and_audit_are_atomic(scope):
    actor, department, _ = scope
    entry = _phonebook(department)
    subject = _subject(department)
    (case,) = reconcile_identities(actor=actor, department=department)
    for accept in (True, False):
        with (
            patch(
                "apps.privacy.reconciliation.record_event",
                side_effect=RuntimeError("audit failure"),
            ),
            pytest.raises(RuntimeError, match="audit failure"),
        ):
            _resolve(actor, department, case, accept=accept)
        entry.refresh_from_db()
        case.refresh_from_db()
        assert entry.privacy_subject_id is None
        assert case.status == Status.PROPOSED
        assert case.subject_id == subject.id
    assert not AuditEvent.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("same_subject", [True, False])
def test_concurrent_identity_link_attempts_are_serialized(scope, same_subject):
    actor, department, _ = scope
    subject = _subject(department)
    person = Person.objects.create(department=department)
    if same_subject:
        competing_subject = subject
        competing_person = Person.objects.create(department=department)
        expected = Conflict.ACTIVE_PERSON
    else:
        competing_subject = _subject(department, email="other@example.test")
        competing_person = person
        expected = Conflict.OTHER_SUBJECT
    barrier = Barrier(2)

    def try_link(subject_id, person_id):
        try:
            barrier.wait(timeout=10)
            case = select_identity_record(
                actor=actor,
                department=department,
                subject_id=subject_id,
                target=IdentityTarget(person_id, Person),
            )
            return case.status, case.conflict
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(try_link, subject.id, person.id)
        second = pool.submit(try_link, competing_subject.id, competing_person.id)
        assert {first.result(timeout=15), second.result(timeout=15)} == {
            (Status.CONFIRMED, ""),
            (Status.CONFLICT, expected),
        }
    assert Person.objects.filter(privacy_subject__isnull=False).count() == 1
    assert AuditEvent.objects.filter(action="privacy.identity_match_confirmed").count() == 1


def test_automatic_link_in_both_directions_permits_independent_phonebook_rows(scope):
    actor, department, other = scope
    subject = _subject(department, first_name=" ＡDA ", last_name="Straße")
    person = Person.objects.create(
        department=department,
        first_name="ada",
        last_name="STRASSE",
        incident_commander_email="PERSON@EXAMPLE.TEST",
    )
    choices = {"first_name": "Ada", "last_name": "Strasse", "personal_email": subject.email}
    first = _phonebook(department, **choices)
    second = _phonebook(department, **choices)
    missing = _phonebook(department, **(choices | {"last_name": ""}))
    other_entry = _phonebook(other, **choices)
    assert (
        reconcile_identities(
            actor=actor, department=department, target=IdentityTarget(person.id, Person)
        )
        == ()
    )
    (proposal,) = reconcile_identities(actor=actor, department=department, subject_id=subject.id)
    assert (proposal.phonebook_entry_id, proposal.status) == (missing.id, Status.PROPOSED)
    for record in (person, first, second):
        record.refresh_from_db()
        assert record.privacy_subject_id == subject.id
    for entry in (missing, other_entry):
        entry.refresh_from_db()
        assert entry.privacy_subject_id is None
    reconcile_identities(actor=actor, department=department)
    assert AuditEvent.objects.filter(action="privacy.identity_match_auto_linked").count() == 3
    assert not ConsentEvent.objects.exists()


def test_competing_active_persons_block_automatic_link_even_during_targeted_scan(scope):
    actor, department, _ = scope
    subject = _subject(department)
    exact = Person.objects.create(
        department=department,
        first_name="Ada",
        last_name="Lovelace",
        incident_commander_email=subject.email,
    )
    competing = Person.objects.create(department=department, first_name="Ada", last_name="Lovelace")
    (case,) = reconcile_identities(
        actor=actor, department=department, target=IdentityTarget(exact.id, Person)
    )
    assert case.conflict == Conflict.AMBIGUOUS
    assert set(
        Person.objects.filter(pk__in=[exact.id, competing.id]).values_list(
            "privacy_subject_id", flat=True
        )
    ) == {None}
    assert not AuditEvent.objects.filter(action="privacy.identity_match_auto_linked").exists()


def test_explicit_correction_rechecks_replacement_and_suppresses_unchanged_wrong_match(scope):
    actor, department, other = scope
    wrong = _subject(department)
    right = _subject(department, email="right@example.test", first_name="Augusta")
    foreign = _subject(other)
    entry = _phonebook(department, personal_email=wrong.email, privacy_subject=wrong)
    target = IdentityTarget(entry.id, PhonebookEntry)
    args = {
        "actor": actor,
        "department": department,
        "target": target,
        "current_subject_id": wrong.id,
    }
    with pytest.raises(PermissionDenied):
        get_identity_link_fingerprint(**args, replacement_subject_id=foreign.id)
    original = get_identity_link_fingerprint(**args, replacement_subject_id=right.id)
    PrivacySubject.objects.filter(pk=right.id).update(first_name="Ada")
    with pytest.raises(ReconciliationChanged):
        correct_identity_link(
            **args, replacement_subject_id=right.id, confirm=True, expected_fingerprint=original
        )
    fingerprint = get_identity_link_fingerprint(**args, replacement_subject_id=right.id)
    with pytest.raises(ValidationError, match="Confirm"):
        correct_identity_link(
            **args, replacement_subject_id=right.id, confirm=False, expected_fingerprint=fingerprint
        )
    with patch("apps.privacy.reconciliation.record_event", side_effect=RuntimeError("audit")):
        with pytest.raises(RuntimeError, match="audit"):
            correct_identity_link(
                **args,
                replacement_subject_id=right.id,
                confirm=True,
                expected_fingerprint=fingerprint,
            )
    entry.refresh_from_db()
    assert entry.privacy_subject_id == wrong.id
    assert not IdentityReconciliation.objects.exists()
    correct_identity_link(
        **args, replacement_subject_id=right.id, confirm=True, expected_fingerprint=fingerprint
    )
    entry.refresh_from_db()
    assert (entry.privacy_subject_id, entry.first_name, entry.personal_email) == (
        right.id,
        "Ada",
        wrong.email,
    )
    assert IdentityReconciliation.objects.get(subject=wrong, phonebook_entry=entry).status == (
        Status.REJECTED
    )
    detached = args | {"current_subject_id": right.id}
    correct_identity_link(
        **detached, confirm=True, expected_fingerprint=get_identity_link_fingerprint(**detached)
    )
    entry.refresh_from_db()
    assert entry.privacy_subject_id is None
    assert reconcile_identities(actor=actor, department=department, target=target) == ()
    entry.refresh_from_db()
    assert entry.privacy_subject_id is None
    assert AuditEvent.objects.filter(action="privacy.identity_link_corrected").count() == 2


def test_detaching_exact_match_does_not_silently_relink_or_remove_cases(scope):
    actor, department, _ = scope
    wrong = _subject(department)
    entry = _phonebook(department, personal_email=wrong.email, privacy_subject=wrong)
    args = {
        "actor": actor,
        "department": department,
        "target": IdentityTarget(entry.id, PhonebookEntry),
    }
    correction = args | {"current_subject_id": wrong.id}
    fingerprint = get_identity_link_fingerprint(**correction)
    assert correct_identity_link(**correction, confirm=True, expected_fingerprint=fingerprint) == ()
    assert reconcile_identities(**args) == ()
    entry.refresh_from_db()
    assert entry.privacy_subject_id is None
    rejection = IdentityReconciliation.objects.get(phonebook_entry=entry, subject=wrong)
    assert rejection.status == Status.REJECTED
    assert not AuditEvent.objects.filter(action="privacy.identity_match_auto_linked").exists()
    entry.last_name = "Different"
    entry.save(update_fields=("last_name",))
    (case,) = reconcile_identities(**args)
    assert case.id == rejection.id and case.conflict == Conflict.CONTRADICTORY


def test_automatic_link_is_atomic_with_audit(scope):
    actor, department, _ = scope
    subject = _subject(department)
    entry = _phonebook(department, personal_email=subject.email)
    with patch("apps.privacy.reconciliation.record_event", side_effect=RuntimeError("audit")):
        with pytest.raises(RuntimeError, match="audit"):
            reconcile_identities(actor=actor, department=department)
    entry.refresh_from_db()
    assert entry.privacy_subject_id is None
    assert not IdentityReconciliation.objects.exists()
