# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import timedelta

# ruff: noqa: F811
from itertools import product

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from apps.assignments.services import create_temporary_assignment
from apps.audit.models import AuditEvent
from apps.ingestion.models import ImportBatch
from apps.ingestion.services import ImportError, apply_preview, create_preview, set_review_decision
from apps.organizations.models import Station
from apps.personnel.models import Person
from apps.personnel.services import PersonnelError, create_person, set_commander_eligibility
from apps.privacy.consent_policy import commander_consent_allowed
from apps.privacy.decisions import ConsentPurpose
from apps.privacy.models import IdentityReconciliation, PrivacyPolicy
from apps.privacy.operational_need import set_no_operational_need
from apps.privacy.overview import PrivacyOverview, RowKind
from apps.privacy.tests.portal_setup import activate
from apps.privacy.tests.test_consent_engine import (
    DECLINED,
    GRANTED,
    PERSONNEL,
    PHONEBOOK,
    REPORT,
    _publish,
    _submit,
    _version,
    _withdraw,
    tenant,  # noqa: F401
)
from apps.privacy.types import ConsentState
from apps.publications.models import DatasetScopeState
from apps.reference_data.models import PhonebookEntry
from apps.reference_data.services import create_phonebook_entry, update_phonebook_entry

pytestmark = pytest.mark.django_db


def _person(tenant, **overrides):
    actor, department, subject = tenant
    return create_person(
        **dict(
            actor=actor,
            department=department,
            home_station=subject.station,
            first_name=subject.first_name,
            last_name=subject.last_name,
            email=subject.email,
        )
        | overrides
    )


def _entry(tenant, **overrides):
    actor, department, subject = tenant
    return create_phonebook_entry(
        **dict(
            actor=actor,
            department=department,
            first_name=subject.first_name,
            last_name=subject.last_name,
            station=subject.station,
            personal_email=subject.email,
            phone_number="+4930123456",
            function="Office",
        )
        | overrides
    )


@pytest.mark.parametrize(("personnel", "report"), product(ConsentState, repeat=2))
def test_commander_matrix(personnel, report):
    assert commander_consent_allowed(personnel, report, requires_fresh_report_grant=False) == (
        DECLINED not in (personnel, report)
    )
    assert not commander_consent_allowed(personnel, report, requires_fresh_report_grant=True)


@pytest.mark.parametrize("decision", ConsentState)
def test_operational_identity_matching_with_disabled_portal(tenant, decision):
    _, _, subject = tenant
    block = _version(tenant, PERSONNEL, PHONEBOOK)
    portal = _publish(tenant, block)
    if decision != ConsentState.UNDECIDED:
        _submit(tenant, portal, {block.definition_id: decision})
    assert not IdentityReconciliation.objects.exists()
    if decision == DECLINED:
        with pytest.raises(PersonnelError, match="gesperrt"):
            _person(tenant, personnel_number="different", email="changed@example.test")
        with pytest.raises(ValidationError, match="gesperrt"):
            _entry(tenant, personal_email=None)
        return
    person, entry = _person(tenant), _entry(tenant)
    assert person.privacy_subject_id == entry.privacy_subject_id == subject.id
    assert not person.incident_commander_eligible
    assert AuditEvent.objects.filter(action="privacy.identity_match_auto_linked").count() == 2


def test_withdrawal_removes_personnel_and_requires_fresh_report_grant(
    tenant, django_capture_on_commit_callbacks
):
    actor, department, subject = tenant
    person = _person(tenant, incident_commander_eligible=True)
    entry = _entry(tenant)
    station = Station.objects.create(department=department, name="Temporary", short_code="TMP")
    expired = Station.objects.create(department=department, name="Expired", short_code="EXP")
    create_temporary_assignment(
        person=person, station=station, actor=actor, valid_until=timezone.now() + timedelta(days=1)
    )
    scopes = DatasetScopeState.objects.filter(
        department=department, dataset_type_code="station_personnel"
    )
    before = dict(scopes.values_list("station_id", "source_revision"))
    personnel, report = _version(tenant, PERSONNEL), _version(tenant, REPORT)
    portal = _publish(tenant, personnel, report)
    _submit(tenant, portal, {personnel.definition_id: GRANTED, report.definition_id: GRANTED})
    with django_capture_on_commit_callbacks(execute=True):
        withdrawn = _withdraw(tenant, ConsentPurpose(personnel.definition_id, 1))
    assert not Person.objects.filter(pk=person.pk).exists()
    assert PhonebookEntry.objects.filter(pk=entry.pk, privacy_subject=subject).exists()
    after = dict(scopes.values_list("station_id", "source_revision"))
    for site_id in (subject.station_id, station.id):
        assert after[site_id] > before[site_id]
    assert after.get(expired.id) == before.get(expired.id)
    assert (
        AuditEvent.objects.filter(
            action="personnel.commander_eligibility_removed_for_privacy", target_uuid=person.pk
        ).count()
        == 1
    )
    personnel_only = _publish(tenant, personnel)
    renewed = _submit(
        tenant, personnel_only, {personnel.definition_id: GRANTED}, previous=withdrawn
    )
    replacement = _person(tenant)
    assert replacement.id != person.id and replacement.privacy_subject_id == subject.id
    with pytest.raises(PersonnelError, match="gesperrt"):
        set_commander_eligibility(actor=actor, person=replacement, eligible=True)
    portal = _publish(tenant, personnel, report)
    _submit(
        tenant,
        portal,
        {personnel.definition_id: GRANTED, report.definition_id: GRANTED},
        previous=renewed,
    )
    replacement.refresh_from_db()
    assert not replacement.incident_commander_eligible
    assert set_commander_eligibility(
        actor=actor, person=replacement, eligible=True
    ).incident_commander_eligible


def test_linked_phonebook_cannot_become_functional_to_evade_refusal(tenant):
    actor, _, _ = tenant
    entry = _entry(tenant)
    block = _version(tenant, PHONEBOOK)
    portal = _publish(tenant, block)
    _submit(tenant, portal, {block.definition_id: DECLINED})
    with pytest.raises(ValidationError, match="gesperrt|Dienstliche E-Mail-Adresse ändern"):
        update_phonebook_entry(
            actor=actor,
            entry=entry,
            first_name="",
            last_name="",
            personal_email=None,
            organization_unit="Dispatch",
        )
    entry.refresh_from_db()
    assert entry.privacy_subject_id


def test_portal_transfer_and_no_need_disposition(tenant, client):
    actor, department, subject = tenant
    PrivacyPolicy.objects.create(department=department, updated_by=actor)
    grant = _version(tenant, PERSONNEL, PHONEBOOK)
    portal = _publish(tenant, grant)
    client.force_login(actor)
    url = reverse("privacy-transfer", args=(department.id, "personnel"))
    assert client.get(url).status_code == 403
    with pytest.raises(PermissionDenied):
        _person(tenant, portal_subject_id=subject.id)
    activate(tenant)
    assert not client.get(url).context["page"].object_list
    _submit(tenant, portal, {grant.definition_id: GRANTED})
    assert [row.pk for row in client.get(url).context["page"]] == [subject.pk]
    assert client.get(reverse("personnel-list", args=(department.id,))).status_code == 200
    set_no_operational_need(
        actor=actor,
        department=department,
        subject_id=subject.id,
        scope=PERSONNEL,
        dismiss=True,
    )
    inventory = PrivacyOverview(actor=actor, department=department)
    row = inventory.branch(RowKind.SUBJECT).values().get(pk=subject.id)
    assert row["no_need_personnel"] and not row["no_need_phonebook"]
    assert row["state_PERSONNEL"] == GRANTED
    assert not list(inventory.queryset({"attention": "transfer_PERSONNEL"}))
    assert list(inventory.queryset({"presence": "transfer", "scope": PERSONNEL}))
    set_no_operational_need(
        actor=actor,
        department=department,
        subject_id=subject.id,
        scope=PERSONNEL,
        dismiss=False,
    )
    assert list(inventory.queryset({"attention": "transfer_PERSONNEL"}))
    detail = reverse("privacy-transfer-subject", args=(department.id, "personnel", subject.id))
    form = client.get(detail)
    values = {
        "presentation": form.context["presentation"],
        "first_name": subject.first_name,
        "last_name": subject.last_name,
        "home_station": subject.station_id,
    }
    assert client.post(detail, values).status_code == 302
    assert Person.objects.get(privacy_subject=subject).active
    assert client.post(detail, values).status_code == 404
    assert _entry(tenant, portal_subject_id=subject.id).privacy_subject_id == subject.id


def test_stale_import_preview_requires_repreview_then_allows_exclusion(tenant, settings, tmp_path):
    settings.INGESTION_STAGING_ROOT = tmp_path / "ingestion-staging"
    actor, department, subject = tenant
    block = _version(tenant, PERSONNEL)
    portal = _publish(tenant, block)
    payload = (
        "first_name,last_name,home_station,incident_commander_eligible,email\n"
        f"{subject.first_name},{subject.last_name},STA,false,{subject.email}\n"
        "Unrelated,Person,STA,false,\n"
    ).encode()

    def preview():
        return create_preview(
            actor=actor,
            department=department,
            domain=ImportBatch.Domain.PERSONNEL,
            import_format=ImportBatch.Format.CSV,
            import_mode=ImportBatch.Mode.UPSERT,
            filename="personnel.csv",
            payload=payload,
        )

    stale = preview()
    assert stale.status == ImportBatch.Status.PREVIEW_READY
    _submit(tenant, portal, {block.definition_id: DECLINED})
    with pytest.raises(ImportError, match="neue Vorschau"):
        apply_preview(actor=actor, batch_id=stale.pk)
    assert not Person.objects.exists()
    current = preview()
    assert current.normalized_intent["rows"][0]["privacy_status"] == "Verarbeitung gesperrt"
    set_review_decision(actor=actor, batch_id=current.pk, key="personnel:0", decision="skipped")
    assert apply_preview(actor=actor, batch_id=current.pk).status == ImportBatch.Status.APPLIED
    assert Person.objects.get().first_name == "Unrelated"


def test_rejected_review_does_not_ignore_existing_link(tenant):
    actor, department, subject = tenant
    entry = _entry(tenant)
    IdentityReconciliation.objects.filter(phonebook_entry=entry).update(status="REJECTED")
    block = _version(tenant, PHONEBOOK)
    portal = _publish(tenant, block)
    _submit(tenant, portal, {block.definition_id: DECLINED})
    with pytest.raises(ValidationError, match="gesperrt"):
        update_phonebook_entry(actor=actor, entry=entry, function="Changed")
    entry.refresh_from_db()
    assert entry.department_id == department.id and entry.privacy_subject_id == subject.id


def test_report_refusal_removes_commander_with_persisted_conflict(
    tenant, django_capture_on_commit_callbacks
):
    actor, department, subject = tenant
    person = _person(tenant, incident_commander_eligible=True, email="different@example.test")
    assert person.privacy_subject_id is None
    case = IdentityReconciliation.objects.get(subject=subject, person=person)
    assert case.status == IdentityReconciliation.Status.CONFLICT
    # Current evidence can disappear while the unresolved relationship persists.
    Person.objects.filter(pk=person.pk).update(first_name="Corrected")
    from apps.privacy.operations import OperationalConsent
    from apps.privacy.reconciliation import IdentityTarget

    gate = OperationalConsent(department, prepare_reviews=True)
    assert gate.inventory is not None
    assert IdentityTarget(person.pk, Person) not in gate.inventory.by_subject[subject.id]

    personnel, report = _version(tenant, PERSONNEL), _version(tenant, REPORT)
    portal = _publish(tenant, personnel, report)
    with django_capture_on_commit_callbacks(execute=True):
        _submit(tenant, portal, {personnel.definition_id: GRANTED, report.definition_id: DECLINED})
    person.refresh_from_db()
    assert not person.incident_commander_eligible
    assert person.email == "different@example.test"
    assert IdentityReconciliation.objects.filter(pk=case.pk, status="CONFLICT").exists()


@pytest.mark.django_db(transaction=True)
def test_cleanup_failure_keeps_refusal_and_retries_after_regrant(tenant, client):
    from unittest.mock import patch

    from apps.privacy.cleanup import retry_cleanup_batch
    from apps.privacy.decisions import _scope_state
    from apps.privacy.models import OperationalCleanup

    actor, department, subject = tenant
    person = _person(tenant, incident_commander_eligible=True)
    purpose = _version(tenant, PERSONNEL)
    portal = _publish(tenant, purpose)
    _submit(tenant, portal, {purpose.definition_id: GRANTED})
    with patch(
        "apps.privacy.cleanup.remove_operational_record", side_effect=RuntimeError("test rollback")
    ):
        withdrawal = _withdraw(tenant, ConsentPurpose(purpose.definition_id, 1))
    assert _scope_state(subject, PERSONNEL) == DECLINED
    assert OperationalCleanup.objects.get().status == "FAILED"
    assert Person.objects.get(pk=person.id).incident_commander_eligible
    client.force_login(actor)
    assert (
        "Datenbereinigung nicht abgeschlossen"
        in client.get(reverse("privacy-compliance", args=(department.id,))).content.decode()
    )
    _submit(tenant, portal, {purpose.definition_id: GRANTED}, previous=withdrawal)
    with pytest.raises(PersonnelError, match="gesperrt"):
        _person(tenant)
    OperationalCleanup.objects.update(retry_at=timezone.now())
    retry_cleanup_batch(50)
    retry_cleanup_batch(50)
    assert not Person.objects.filter(pk=person.pk).exists()
    assert not OperationalCleanup.objects.exists()
    assert (
        "Datenbereinigung nicht abgeschlossen"
        not in client.get(reverse("privacy-compliance", args=(department.id,))).content.decode()
    )
    assert _person(tenant).pk != person.pk


@pytest.mark.django_db(transaction=True)
def test_operational_write_waits_for_current_consent(tenant):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import close_old_connections, transaction

    ready = Event()
    purpose = _version(tenant, PERSONNEL)
    portal = _publish(tenant, purpose)

    def try_create():
        close_old_connections()
        try:
            ready.set()
            with pytest.raises(PersonnelError, match="gesperrt"):
                _person(tenant)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            _submit(tenant, portal, {purpose.definition_id: DECLINED})
            future = pool.submit(try_create)
            assert ready.wait(5)
            assert not future.done()
        future.result(timeout=10)
    assert not Person.objects.exists()


def test_reviewed_different_person_does_not_inherit_refusal(
    tenant, django_capture_on_commit_callbacks
):
    from apps.privacy.reconciliation import reconcile_identities, resolve_identity_reconciliation

    actor, department, subject = tenant
    entry = _entry(tenant, personal_email="different@example.test")
    case = reconcile_identities(actor=actor, department=department, subject_id=subject.id)[0]
    assert entry.privacy_subject_id is None and case.phonebook_entry_id == entry.id
    purpose = _version(tenant, PHONEBOOK)
    portal = _publish(tenant, purpose)
    _submit(tenant, portal, {purpose.definition_id: DECLINED})
    with pytest.raises(ValidationError, match="gesperrt"):
        update_phonebook_entry(actor=actor, entry=entry, function="First attempt")
    with django_capture_on_commit_callbacks(execute=True):
        resolve_identity_reconciliation(
            actor=actor,
            department=department,
            case_id=case.id,
            expected_fingerprint=case.identity_fingerprint,
            expected_conflict=case.conflict,
            accept=False,
        )
    updated = update_phonebook_entry(actor=actor, entry=entry, function="Permitted")
    assert updated.function == "Permitted" and updated.privacy_subject_id is None


def test_new_report_only_form_rejected(tenant):
    with pytest.raises(ValidationError, match="Personaldatenverarbeitung"):
        _publish(tenant, _version(tenant, REPORT))


def test_unreleased_retired_address_cannot_bypass_family_refusal(tenant):
    from apps.privacy.identities import (
        consolidate_privacy_subjects,
        get_subject_consolidation_fingerprint,
    )
    from apps.privacy.models import PrivacySubject

    actor, department, subject = tenant
    other = PrivacySubject.objects.create(
        department=department,
        email="retired@example.test",
        first_name="Old",
        last_name="Name",
    )
    purpose = _version(tenant, PERSONNEL)
    portal = _publish(tenant, purpose)
    _submit(tenant, portal, {purpose.definition_id: DECLINED})
    fingerprint = get_subject_consolidation_fingerprint(
        actor=actor,
        department=department,
        survivor_id=subject.id,
        source_id=other.id,
    )
    consolidate_privacy_subjects(
        actor=actor,
        department=department,
        survivor_id=subject.id,
        source_id=other.id,
        expected_fingerprint=fingerprint,
        confirm=True,
    )
    with pytest.raises(PersonnelError, match="gesperrt"):
        _person(tenant, first_name="Old", email=other.email)


def test_phonebook_import_allows_skipping_refused_row(tenant, settings, tmp_path, client):
    from apps.ingestion.services import set_phonebook_reconciliation

    settings.INGESTION_STAGING_ROOT = tmp_path / "ingestion-staging"
    actor, department, subject = tenant
    purpose = _version(tenant, PHONEBOOK)
    portal = _publish(tenant, purpose)
    _submit(tenant, portal, {purpose.definition_id: DECLINED})
    payload = (
        "first_name,last_name,organization_unit,function,phone_number,scope,personal_email\n"
        f"{subject.first_name},{subject.last_name},,Office,+4930123456,department,{subject.email}\n"
        "Unrelated,Contact,,Office,+4930987654,department,\n"
    ).encode()
    batch = create_preview(
        actor=actor,
        department=department,
        domain=ImportBatch.Domain.PHONEBOOK,
        import_format=ImportBatch.Format.CSV,
        import_mode=ImportBatch.Mode.UPSERT,
        filename="phonebook.csv",
        payload=payload,
    )
    assert batch.status == ImportBatch.Status.PREVIEW_READY
    client.force_login(actor)
    response = client.get(reverse("ingestion-preview", args=(department.id, batch.id)))
    assert "Verarbeitung gesperrt" in response.content.decode()
    assert "Datenschutzprüfung der Importzeilen" not in response.content.decode()
    with pytest.raises(ImportError, match="Identität"):
        set_phonebook_reconciliation(actor=actor, batch_id=batch.id, row_index=0, action="create")
    set_phonebook_reconciliation(actor=actor, batch_id=batch.id, row_index=0, action="skip")
    apply_preview(actor=actor, batch_id=batch.id)
    assert PhonebookEntry.objects.get().first_name == "Unrelated"


@pytest.mark.django_db(transaction=True)
def test_concurrent_personnel_transfer_creates_one_link(tenant):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    actor, department, subject = tenant
    purpose = _version(tenant, PERSONNEL)
    portal = _publish(tenant, purpose)
    _submit(tenant, portal, {purpose.definition_id: GRANTED})
    workers = Barrier(2)

    def transfer():
        close_old_connections()
        try:
            workers.wait(timeout=5)
            try:
                return _person(tenant, portal_subject_id=subject.id).pk
            except ValidationError:
                return None
        finally:
            close_old_connections()

    activate(tenant)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: transfer(), range(2)))
    assert [outcome for outcome in outcomes if outcome] == [
        Person.objects.get(privacy_subject=subject).pk
    ]


@pytest.mark.parametrize("record_email", [None, "different@example.test"])
def test_initial_phonebook_refusal_waits_for_confirmed_ownership(
    tenant,
    django_capture_on_commit_callbacks,
    record_email,
):
    from apps.privacy.models import OperationalCleanup
    from apps.privacy.reconciliation import resolve_identity_reconciliation

    actor, department, subject = tenant
    person = _person(tenant, incident_commander_eligible=True)
    entry = _entry(tenant, personal_email=record_email)
    assert entry.privacy_subject_id is None
    review = IdentityReconciliation.objects.get(phonebook_entry=entry)
    purpose = _version(tenant, PHONEBOOK)
    portal = _publish(tenant, purpose)
    with django_capture_on_commit_callbacks(execute=True):
        _submit(tenant, portal, {purpose.definition_id: DECLINED})
    assert OperationalCleanup.objects.get().status == "CONFLICT"
    assert PhonebookEntry.objects.filter(pk=entry.pk).exists()

    with django_capture_on_commit_callbacks(execute=True):
        resolve_identity_reconciliation(
            actor=actor,
            department=department,
            case_id=review.id,
            expected_fingerprint=review.identity_fingerprint,
            expected_conflict=review.conflict,
            accept=True,
        )
    assert not PhonebookEntry.objects.filter(pk=entry.pk).exists()
    assert not OperationalCleanup.objects.exists()
    person.refresh_from_db()
    assert person.active and person.incident_commander_eligible and person.email == subject.email


def test_scope_free_refusal_leaves_operational_records_and_eligibility(
    tenant, django_capture_on_commit_callbacks
):
    from apps.privacy.models import OperationalCleanup

    person, entry = _person(tenant, incident_commander_eligible=True), _entry(tenant)
    purpose = _version(tenant)
    with django_capture_on_commit_callbacks(execute=True):
        _submit(tenant, _publish(tenant, purpose), {purpose.definition_id: DECLINED})
    assert not OperationalCleanup.objects.exists()
    assert Person.objects.get(pk=person.pk).incident_commander_eligible
    assert PhonebookEntry.objects.filter(pk=entry.pk).exists()


def test_cleanup_targets_original_record_incarnation(tenant):
    from apps.privacy.cleanup import retry_cleanup_batch
    from apps.privacy.models import OperationalCleanup

    _, department, subject = tenant
    entry = _entry(tenant)
    purpose = _version(tenant, PHONEBOOK)
    _submit(tenant, _publish(tenant, purpose), {purpose.definition_id: DECLINED})
    original_id = entry.id
    entry.delete()
    replacement = PhonebookEntry.objects.create(
        id=original_id,
        department=department,
        privacy_subject=subject,
        first_name=subject.first_name,
        last_name=subject.last_name,
        phone_number="+4930123456",
    )
    retry_cleanup_batch(50)
    assert PhonebookEntry.objects.filter(pk=replacement.pk).exists()
    assert not OperationalCleanup.objects.exists()


@pytest.mark.parametrize("scope", (PERSONNEL, PHONEBOOK, REPORT))
@pytest.mark.parametrize("standalone", (False, True))
def test_effective_refusal_cleans_only_affected_scope(
    tenant,
    django_capture_on_commit_callbacks,
    scope,
    standalone,
):
    _, _, subject = tenant
    person = _person(tenant, incident_commander_eligible=True)
    entry = _entry(tenant)
    definitions = {current: _version(tenant, current) for current in (PERSONNEL, PHONEBOOK, REPORT)}
    portal = _publish(tenant, *definitions.values())
    answers = {version.definition_id: GRANTED for version in definitions.values()}
    if standalone:
        _submit(tenant, portal, answers)
        with django_capture_on_commit_callbacks(execute=True):
            _withdraw(tenant, ConsentPurpose(definitions[scope].definition_id, 1))
    else:
        answers[definitions[scope].definition_id] = DECLINED
        if scope == PERSONNEL:
            answers[definitions[REPORT].definition_id] = DECLINED
        with django_capture_on_commit_callbacks(execute=True):
            _submit(tenant, portal, answers)

    current_person = Person.objects.filter(pk=person.pk).first()
    if scope == PERSONNEL:
        assert current_person is None
    else:
        assert current_person and current_person.email == subject.email
        assert current_person.incident_commander_eligible == (scope == PHONEBOOK)
    assert PhonebookEntry.objects.filter(pk=entry.pk).exists() == (scope != PHONEBOOK)
    subject.refresh_from_db()
    assert subject.closed_at is None and subject.email


@pytest.mark.django_db(transaction=True)
def test_regrant_serializes_with_cleanup_of_original_person(tenant):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from unittest.mock import patch

    from django.db import close_old_connections, transaction

    from apps.privacy.cleanup import attempt_cleanup
    from apps.privacy.models import OperationalCleanup

    _, department, _ = tenant
    person = _person(tenant)
    purpose = _version(tenant, PERSONNEL)
    portal = _publish(tenant, purpose)
    _submit(tenant, portal, {purpose.definition_id: GRANTED})
    with patch("apps.privacy.cleanup.remove_operational_record", side_effect=RuntimeError("test")):
        withdrawal = _withdraw(tenant, ConsentPurpose(purpose.definition_id, 1))
    target = OperationalCleanup.objects.get()
    ready = Event()

    def regrant():
        close_old_connections()
        try:
            ready.set()
            _submit(tenant, portal, {purpose.definition_id: GRANTED}, previous=withdrawal)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            attempt_cleanup(department.pk, target.pk)
            result = pool.submit(regrant)
            assert ready.wait(5)
            assert not result.done()
        result.result(timeout=10)
    assert not Person.objects.filter(pk=person.pk).exists()
    assert not OperationalCleanup.objects.exists()
    assert _person(tenant).pk != person.pk


@pytest.mark.django_db(transaction=True)
def test_cleanup_and_identity_review_serialize_before_deletion(tenant):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import close_old_connections, transaction

    from apps.privacy.cleanup import attempt_cleanup
    from apps.privacy.models import OperationalCleanup
    from apps.privacy.reconciliation import resolve_identity_reconciliation

    actor, department, _ = tenant
    entry = _entry(tenant, personal_email=None)
    review = IdentityReconciliation.objects.get(phonebook_entry=entry)
    purpose = _version(tenant, PHONEBOOK)
    _submit(tenant, _publish(tenant, purpose), {purpose.definition_id: DECLINED})
    target = OperationalCleanup.objects.get(status="CONFLICT")
    ready = Event()

    def confirm():
        close_old_connections()
        try:
            ready.set()
            resolve_identity_reconciliation(
                actor=actor,
                department=department,
                case_id=review.pk,
                expected_fingerprint=review.identity_fingerprint,
                expected_conflict=review.conflict,
                accept=True,
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            attempt_cleanup(department.pk, target.pk)
            result = pool.submit(confirm)
            assert ready.wait(5)
            assert not result.done()
            assert PhonebookEntry.objects.filter(pk=entry.pk).exists()
        result.result(timeout=10)
    assert not PhonebookEntry.objects.filter(pk=entry.pk).exists()
    assert not OperationalCleanup.objects.exists()


def test_information_edits_keep_operational_assignments(tenant):
    from dataclasses import replace

    from apps.privacy.portal_versions import publish_privacy_portal_version
    from apps.privacy.tests.test_consent_engine import CONTENT

    actor, department, subject = tenant
    person = _person(tenant, incident_commander_eligible=True)
    entry = _entry(tenant)
    station = Station.objects.create(department=department, name="Other", short_code="OTH")
    assignment = create_temporary_assignment(
        person=person, station=station, actor=actor, valid_until=timezone.now() + timedelta(days=1)
    )
    personnel, report = _version(tenant, PERSONNEL), _version(tenant, REPORT)
    portal = _publish(tenant, personnel, report)
    _submit(tenant, portal, {personnel.definition_id: GRANTED, report.definition_id: GRANTED})
    for change in ("EDITORIAL", "SEMANTIC"):
        publish_privacy_portal_version(
            actor=actor,
            department=department,
            content=replace(CONTENT, privacy_information_content=f"Information {change}"),
            definition_version_ids=(personnel.id, report.id),
            information_change=change,
        )
        assignment.refresh_from_db()
        person.refresh_from_db()
        entry.refresh_from_db()
        assert person.incident_commander_eligible
        assert person.privacy_subject_id == entry.privacy_subject_id == subject.id
