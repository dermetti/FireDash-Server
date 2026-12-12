# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event
from typing import cast
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, IntegrityError, connection, connections, transaction

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department, Station
from apps.personnel.models import Person
from apps.privacy.consent_policy import ConsentAction, ConsentEligibility
from apps.privacy.decisions import (
    ConsentConflict,
    ConsentPurpose,
    _submit_consent,
    _withdraw_consent,
    evaluate_subject_consent,
    get_purpose_consent,
    get_scope_consent,
)
from apps.privacy.models import (
    ConsentDefinition,
    ConsentDefinitionVersion,
    ConsentEvent,
    EffectiveConsent,
    EffectiveScopeConsent,
    PrivacyDeclaration,
    PrivacyPolicy,
    PrivacyPortalVersion,
    PrivacySubject,
)
from apps.privacy.portal_versions import (
    PortalContent,
    PortalEmailTemplate,
    get_latest_privacy_portal_version,
    publish_privacy_portal_version,
)
from apps.privacy.services import append_consent_definition_version, update_privacy_policy
from apps.privacy.types import (
    ConsentAuthenticationMethod,
    ConsentEventKind,
    ConsentState,
    ConsentVersionChange,
    DataScope,
)
from apps.reference_data.models import PhonebookEntry

pytestmark = pytest.mark.django_db

PERSONNEL = DataScope.PERSONNEL
PHONEBOOK = DataScope.PHONEBOOK
REPORT = DataScope.REPORT_RECIPIENT
GRANTED = ConsentState.GRANTED
DECLINED = ConsentState.DECLINED
UNDECIDED = ConsentState.UNDECIDED
AUTH = ConsentAuthenticationMethod.MAGIC_LINK
CONTENT = PortalContent(
    title="Membership privacy",
    preamble="  **Welcome**\r\n",
    controller="Responsible department",
    privacy_contact="privacy@example.test",
    privacy_information_version="2026-01",
    privacy_information_content="  **Exact information**\r\nGrüße\n",
    confirmation="Confirm choices",
    withdrawal="Withdraw at any time.",
    invitation_email=PortalEmailTemplate("Invitation", "Exact invitation"),
    confirmation_email=PortalEmailTemplate("Confirmation", "Exact confirmation"),
)


@pytest.fixture
def tenant(db):
    actor = User.objects.create_user("consent-engine@example.test", "Consent Administrator")
    department = Department.objects.create(name="Privacy", short_code="PRIV", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    station = Station.objects.create(
        department=department, name="Initial station", short_code="STA"
    )
    subject = PrivacySubject.objects.create(
        department=department,
        email="member@example.test",
        first_name="Initial",
        last_name="Name",
        station=station,
    )
    return actor, department, subject


def _version(tenant, *scopes, previous=None, editorial=False, **content):
    actor, department, _ = tenant
    defaults = {
        "title": "Contact data",
        "markdown_body": "  **Purpose**\r\n\nGrüße\n",
        "accept_label": "I agree",
        "decline_label": "I decline",
    }
    return append_consent_definition_version(
        actor=actor,
        department=department,
        scopes=scopes,
        definition_id=previous.definition_id if previous else None,
        change=ConsentVersionChange.EDITORIAL if editorial else ConsentVersionChange.SEMANTIC,
        **(defaults | content),
    )


def _publish(tenant, *versions, content=CONTENT):
    actor, department, _ = tenant
    return publish_privacy_portal_version(
        actor=actor,
        department=department,
        content=content,
        definition_version_ids=tuple(version.id for version in versions),
    )


def _submit(tenant, portal, answers, *, previous=None, key=None, **changes):
    _, department, subject = tenant
    params = {
        "department_id": department.id,
        "subject_id": subject.id,
        "portal_version_id": portal.id,
        "authentication": AUTH,
        "expected_latest_declaration_id": previous.id if previous else None,
        "idempotency_key": key or uuid4(),
        "answers": answers,
        "first_name": "Confirmed",
        "last_name": "Name",
    }
    return _submit_consent(**(params | changes))


def _withdraw(tenant, purpose=None, *, key=None):
    _, department, subject = tenant
    return _withdraw_consent(
        department_id=department.id,
        subject_id=subject.id,
        authentication=AUTH,
        idempotency_key=key or uuid4(),
        purpose=purpose,
    )


def _state(tenant, scope):
    actor, department, subject = tenant
    return get_scope_consent(actor=actor, department=department, subject_id=subject.id, scope=scope)


def _purpose_state(tenant, version):
    actor, department, subject = tenant
    return get_purpose_consent(
        actor=actor,
        department=department,
        subject_id=subject.id,
        purpose=ConsentPurpose(version.definition_id, version.purpose_revision),
    )


def _hash(document):
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def test_publication_is_authoritative_ordered_exact_and_disabled(tenant):
    actor, department, subject = tenant
    purpose = _version(tenant, PERSONNEL, PHONEBOOK)
    scope_free = _version(tenant)
    portal = _publish(tenant, scope_free, purpose)
    latest_definition = _version(tenant, PERSONNEL, previous=purpose)
    latest = get_latest_privacy_portal_version(actor=actor, department=department)
    assert latest and latest.id == portal.id
    assert latest.content_digest == _hash(latest.content_snapshot)
    snapshot = latest.content_snapshot
    assert snapshot["published_by_id"] == str(actor.id)
    assert snapshot["version_number"] == 1
    assert snapshot["content"]["privacy_information_content"] == CONTENT.privacy_information_content
    assert snapshot["content"]["invitation_email"]["markdown_body"] == "Exact invitation"
    assert [b["definition_version_id"] for b in snapshot["blocks"]] == [scope_free.id, purpose.id]
    assert snapshot["blocks"][1]["markdown_body"] == purpose.markdown_body
    assert snapshot["blocks"][1]["fingerprint"] == purpose.content_fingerprint
    assert latest_definition.id != purpose.id
    assert not PrivacyPolicy.objects.exists()
    assert _state(tenant, PHONEBOOK) == UNDECIDED
    assert _purpose_state(tenant, purpose) == UNDECIDED
    assert not EffectiveConsent.objects.exists() and not EffectiveScopeConsent.objects.exists()
    with pytest.raises(ValidationError, match="cannot be enabled"):
        update_privacy_policy(actor=actor, department=department, portal_enabled=True)
    update_privacy_policy(actor=actor, department=department, expect_phonebook_consent=True)
    with pytest.raises(IntegrityError), transaction.atomic():
        PrivacyPolicy.objects.filter(department=department).update(portal_enabled=True)
    assert evaluate_subject_consent(
        actor=actor,
        department=department,
        subject_id=subject.id,
        scope=PHONEBOOK,
        action=ConsentAction.MANUAL_WRITE,
    ).needs_attention


def test_publication_validates_blocks_labels_and_fingerprints(tenant):
    actor, department, _ = tenant
    version = _version(tenant, PHONEBOOK)
    editorial = _version(tenant, PHONEBOOK, previous=version, editorial=True)
    overlapping = _version(tenant, PHONEBOOK)
    for blocks in [(version, version), (version, editorial), (version, overlapping)]:
        with pytest.raises(ValidationError, match="only once"):
            _publish(tenant, *blocks)
    with pytest.raises(ValidationError, match="privacy information"):
        _publish(tenant, content=replace(CONTENT, privacy_information_content=" "))
    with pytest.raises(ValidationError, match="distinct"):
        _version(tenant, accept_label="I agree", decline_label=" I agree ")
    with pytest.raises(ValidationError):
        _version(tenant, decline_label="  ")
    definition = ConsentDefinition.objects.create(department=department)
    forged = ConsentDefinitionVersion(
        definition=definition,
        version_number=1,
        purpose_revision=1,
        title="Original",
        markdown_body="Original",
        accept_label="Yes",
        decline_label="No",
        scopes=[],
        content_fingerprint="a" * 64,
        created_by=actor,
    )
    ConsentDefinitionVersion.objects.bulk_create([forged])
    with pytest.raises(ValidationError, match="fingerprint"):
        _publish(tenant, forged)
    assert not PrivacyPortalVersion.objects.exists()
    assert not AuditEvent.objects.filter(action="privacy.portal_version_published").exists()


def test_full_submission_records_exact_evidence_scope_free_and_denies_implicit_answers(tenant):
    _, department, subject = tenant
    phone = _version(tenant, PHONEBOOK)
    scope_free = _version(tenant)
    portal = _publish(tenant, scope_free, phone)
    for answers in (
        {},
        {phone.definition_id: GRANTED},
        {phone.definition_id: UNDECIDED, scope_free.definition_id: GRANTED},
        {phone.definition_id: GRANTED, scope_free.definition_id: DECLINED, uuid4(): DECLINED},
    ):
        with pytest.raises(ValidationError):
            _submit(tenant, portal, answers)
    with pytest.raises(ValidationError, match="names"):
        _submit(tenant, portal, {}, first_name=" ")
    assert not PrivacyDeclaration.objects.exists()

    member = Person.objects.create(department=department, first_name="Existing", last_name="Member")
    entry = PhonebookEntry.objects.create(
        department=department, organization_unit="Office", phone_number="123"
    )
    declaration = _submit(
        tenant,
        portal,
        {
            phone.definition_id: DECLINED,
            scope_free.definition_id: GRANTED,
        },
    )
    subject.station.name = "Renamed"
    subject.station.save()
    PrivacySubject.objects.filter(pk=subject.id).update(email="different@example.test")
    declaration.refresh_from_db()
    assert declaration.evidence_digest == _hash(declaration.evidence_snapshot)
    assert declaration.previous_id is None and declaration.sequence == 1
    assert declaration.evidence_snapshot["recorded_at"].endswith("+00:00")
    assert declaration.evidence_snapshot["identity"] == {
        "first_name": "Confirmed",
        "last_name": "Name",
        "email": "member@example.test",
    }
    assert declaration.evidence_snapshot["station"]["name"] == "Initial station"
    assert declaration.evidence_snapshot["portal"]["snapshot"] == portal.content_snapshot
    assert list(declaration.events.values_list("position", "kind", "scopes")) == [
        (1, ConsentEventKind.CONSENT_GRANTED, []),
        (2, ConsentEventKind.CONSENT_DECLINED, [PHONEBOOK]),
    ]
    assert _purpose_state(tenant, scope_free) == GRANTED
    assert _state(tenant, PHONEBOOK) == DECLINED
    audit = AuditEvent.objects.get(
        action="privacy.declaration_recorded", target_uuid=declaration.id
    )
    assert audit.metadata == {"kind": "SUBMISSION", "granted": 1, "declined": 1, "withdrawn": 0}
    assert audit.actor_user_id is None and audit.source_ip is None and not audit.user_agent
    assert list(Person.objects.values_list("id", flat=True)) == [member.id]
    assert list(PhonebookEntry.objects.values_list("id", flat=True)) == [entry.id]


def test_grant_applicability_editorial_semantic_removed_and_reintroduced(tenant):
    version = _version(tenant, PERSONNEL, PHONEBOOK)
    portal = _publish(tenant, version)
    original = _submit(tenant, portal, {version.definition_id: GRANTED})
    editorial = _version(tenant, PERSONNEL, PHONEBOOK, previous=version, editorial=True)
    _publish(tenant, editorial)
    assert _state(tenant, PERSONNEL) == _state(tenant, PHONEBOOK) == GRANTED
    semantic = _version(tenant, PERSONNEL, previous=editorial)
    assert _state(tenant, PERSONNEL) == GRANTED
    _publish(tenant, semantic)
    assert _state(tenant, PERSONNEL) == _state(tenant, PHONEBOOK) == UNDECIDED
    assert _purpose_state(tenant, version) == GRANTED
    assert _purpose_state(tenant, semantic) == UNDECIDED

    latest = _publish(tenant, semantic)
    _submit(tenant, latest, {semantic.definition_id: GRANTED}, previous=original)
    _publish(tenant)
    _publish(tenant, semantic)
    assert _state(tenant, PERSONNEL) == UNDECIDED
    assert _purpose_state(tenant, semantic) == GRANTED


def test_refusal_survives_replacement_policy_and_disabled_portal_until_current_regrant(tenant):
    actor, department, subject = tenant
    version = _version(tenant, PERSONNEL, REPORT)
    portal = _publish(tenant, version)
    decline = _submit(tenant, portal, {version.definition_id: DECLINED})
    _publish(tenant)
    update_privacy_policy(actor=actor, department=department, expect_report_recipient_consent=True)
    assert _state(tenant, PERSONNEL) == _state(tenant, REPORT) == DECLINED
    assert not PrivacyPolicy.objects.get(department=department).portal_enabled
    eligibility = evaluate_subject_consent(
        actor=actor,
        department=department,
        subject_id=subject.id,
        scope=REPORT,
        action=ConsentAction.REPORT_RECEIPT,
    )
    assert eligibility.eligibility == ConsentEligibility.BLOCKED
    assert not eligibility.needs_attention
    replacement = _version(tenant, REPORT)
    current = _publish(tenant, replacement)
    assert _state(tenant, REPORT) == DECLINED
    _submit(tenant, current, {replacement.definition_id: GRANTED}, previous=decline)
    assert _state(tenant, REPORT) == GRANTED
    assert _state(tenant, PERSONNEL) == DECLINED
    assert _purpose_state(tenant, version) == DECLINED


def test_historical_and_full_withdrawal_block_overlapping_scopes_and_keep_original_versions(tenant):
    first = _version(tenant, PHONEBOOK, REPORT)
    free = _version(tenant)
    declined = _version(tenant, PERSONNEL)
    old = _publish(tenant, first, free, declined)
    old_grant = _submit(
        tenant,
        old,
        {
            first.definition_id: GRANTED,
            free.definition_id: GRANTED,
            declined.definition_id: DECLINED,
        },
    )
    second = _version(tenant, PHONEBOOK, previous=first)
    unanswered = _version(tenant)
    current = _publish(tenant, second)
    latest = _submit(tenant, current, {second.definition_id: GRANTED}, previous=old_grant)
    key = uuid4()
    historical = _withdraw(tenant, ConsentPurpose(first.definition_id, 1), key=key)
    assert historical.previous_id == latest.id and historical.portal_version_id is None
    assert historical.events.get().definition_version_id == first.id
    assert historical.events.get().scopes == [PHONEBOOK, REPORT]
    decision = historical.evidence_snapshot["decisions"][0]
    assert decision["original_grant"]["portal_version_id"] == str(old.id)
    assert _state(tenant, PHONEBOOK) == _state(tenant, REPORT) == DECLINED
    assert _purpose_state(tenant, second) == GRANTED
    assert _withdraw(tenant, ConsentPurpose(first.definition_id, 1), key=key).id == historical.id
    with pytest.raises(ConsentConflict):
        _withdraw(tenant, key=key)
    _publish(tenant)
    full = _withdraw(tenant)
    assert full.previous_id == historical.id
    assert set(full.events.values_list("definition_version_id", flat=True)) == {second.id, free.id}
    assert set(full.events.values_list("kind", flat=True)) == {ConsentEventKind.CONSENT_WITHDRAWN}
    assert _purpose_state(tenant, free) == DECLINED
    assert _purpose_state(tenant, unanswered) == UNDECIDED
    with pytest.raises(ValidationError, match="no matching"):
        _withdraw(tenant)
    regrant = _publish(tenant, second)
    _submit(tenant, regrant, {second.definition_id: GRANTED}, previous=full)
    assert _state(tenant, PHONEBOOK) == GRANTED
    assert _state(tenant, REPORT) == DECLINED


def test_replay_precedes_staleness_and_does_not_reverse_later_withdrawal(tenant):
    version = _version(tenant, PERSONNEL)
    free = _version(tenant)
    portal = _publish(tenant, version, free)
    key = uuid4()
    answers = {version.definition_id: GRANTED, free.definition_id: GRANTED}
    original = _submit(tenant, portal, answers, key=key)
    withdrawal = _withdraw(tenant)
    with pytest.raises(ConsentConflict, match="fresh confirmation"):
        _submit(tenant, portal, answers, previous=original)
    new = _publish(tenant, version, free)
    with pytest.raises(ConsentConflict, match="fresh confirmation"):
        _submit(tenant, portal, answers, previous=withdrawal)
    replay = _submit(tenant, portal, dict(reversed(list(answers.items()))), key=key)
    assert replay.id == original.id and _state(tenant, PERSONNEL) == DECLINED
    with pytest.raises(ConsentConflict, match="idempotency"):
        _submit(tenant, portal, answers, key=key, first_name="New")
    with pytest.raises(ConsentConflict, match="idempotency"):
        _submit(tenant, new, answers, key=key, previous=withdrawal)
    assert PrivacyDeclaration.objects.count() == 2
    assert ConsentEvent.objects.count() == 4
    assert AuditEvent.objects.filter(action="privacy.declaration_recorded").count() == 2


def test_failed_audit_rolls_back_publishing_and_decisions(tenant):
    version = _version(tenant, PERSONNEL)
    with patch(
        "apps.privacy.portal_versions.record_event", side_effect=RuntimeError("test failure")
    ):
        with pytest.raises(RuntimeError, match="test failure"):
            _publish(tenant, version)
    assert not PrivacyPortalVersion.objects.exists()

    portal = _publish(tenant, version)
    answers = {version.definition_id: GRANTED}
    key = uuid4()
    with patch("apps.privacy.decisions.record_event", side_effect=RuntimeError("test failure")):
        with pytest.raises(RuntimeError, match="test failure"):
            _submit(tenant, portal, answers, key=key)
    for model in (PrivacyDeclaration, ConsentEvent, EffectiveConsent, EffectiveScopeConsent):
        assert not model.objects.exists()
    declaration = _submit(tenant, portal, answers, key=key)
    with patch("apps.privacy.decisions.record_event", side_effect=RuntimeError("test failure")):
        with pytest.raises(RuntimeError, match="test failure"):
            _withdraw(tenant)
    assert PrivacyDeclaration.objects.get() == declaration
    assert ConsentEvent.objects.count() == EffectiveConsent.objects.count() == 1
    assert _state(tenant, PERSONNEL) == GRANTED


def test_invalid_portal_and_definition_hashes_are_rejected_at_evidence_write(tenant):
    actor, department, _ = tenant
    with transaction.atomic():
        good = _version(tenant, PERSONNEL)
        original = _publish(tenant, good)
        forged = PrivacyPortalVersion.objects.create(
            department=department,
            version_number=2,
            published_by=actor,
            published_at=original.published_at,
            content_snapshot=original.content_snapshot,
            content_digest="a" * 64,
        )
        with pytest.raises(ValidationError, match="digest"):
            _submit(tenant, forged, {good.definition_id: GRANTED})
        transaction.set_rollback(True)
    definition = ConsentDefinition.objects.create(department=department)
    invalid = ConsentDefinitionVersion(
        definition=definition,
        version_number=1,
        purpose_revision=1,
        title="Title",
        markdown_body="Altered",
        accept_label="Yes",
        decline_label="No",
        scopes=[],
        content_fingerprint="a" * 64,
        created_by=actor,
    )
    ConsentDefinitionVersion.objects.bulk_create([invalid])
    original = _publish(tenant, _version(tenant))
    source = original.content_snapshot
    source["blocks"][0]["definition_version_id"] = invalid.id
    forged = PrivacyPortalVersion(
        department=department,
        version_number=2,
        published_by=actor,
        published_at=original.published_at,
    )
    source.update(id=str(forged.id), version_number=2)
    forged.content_snapshot = source
    forged.content_digest = _hash(source)
    forged.save()
    with pytest.raises(ValidationError, match="fingerprint"):
        _submit(tenant, forged, {invalid.definition_id: GRANTED})
    assert not PrivacyDeclaration.objects.exists()


def test_service_and_database_tenant_integrity(tenant):
    actor, department, subject = tenant
    version = _version(tenant, PERSONNEL)
    portal = _publish(tenant, version)
    original = _submit(tenant, portal, {version.definition_id: GRANTED})
    event = original.events.get()
    foreign_actor = User.objects.create_user("elsewhere@example.test", "Foreign")
    foreign = Department.objects.create(name="Foreign", short_code="FOR", created_by=foreign_actor)
    DepartmentMembership.objects.create(user=foreign_actor, department=foreign, created_by=actor)
    other_subject = PrivacySubject.objects.create(department=foreign, email=subject.email)
    other = (foreign_actor, foreign, other_subject)
    other_version = _version(other, PERSONNEL)
    other_portal = _publish(other, other_version)
    other_declaration = _submit(other, other_portal, {other_version.definition_id: GRANTED})
    scope = dict(actor=actor, department=department, subject_id=other_subject.id)
    with pytest.raises(PermissionDenied):
        get_scope_consent(**scope, scope=PERSONNEL)
    with pytest.raises(PermissionDenied):
        get_purpose_consent(**scope, purpose=ConsentPurpose(version.definition_id, 1))
    with pytest.raises(PermissionDenied):
        _publish(tenant, other_version)
    with pytest.raises(PermissionDenied):
        _submit(tenant, portal, {version.definition_id: GRANTED}, subject_id=other_subject.id)
    with pytest.raises(PermissionDenied):
        _withdraw((actor, department, other_subject))
    with pytest.raises(ConsentConflict):
        _submit(tenant, other_portal, {other_version.definition_id: GRANTED}, previous=original)
    with pytest.raises(ValidationError, match="no matching"):
        _withdraw(tenant, ConsentPurpose(other_version.definition_id, 1))

    for declaration_changes in (
        {"subject": other_subject},
        {"portal_version": other_portal},
        {"sequence": 2, "previous": other_declaration},
    ):
        fields = {
            "department": department,
            "subject": subject,
            "portal_version": portal,
            "sequence": 1 if "subject" in declaration_changes else 2,
            "kind": original.kind,
            "previous": None if "subject" in declaration_changes else original,
            "authentication_method": AUTH,
            "recorded_at": original.recorded_at,
            "evidence_snapshot": {},
            "evidence_digest": "a" * 64,
            "idempotency_key": uuid4(),
            "request_digest": "b" * 64,
        }
        with pytest.raises(IntegrityError), transaction.atomic():
            PrivacyDeclaration.objects.create(**(fields | declaration_changes))

    for event_changes in (
        {"definition": other_version.definition, "definition_version": other_version},
        {"definition_version": other_version},
        {"subject": other_subject},
        {"scopes": [PHONEBOOK]},
        {"kind": ConsentEventKind.CONSENT_WITHDRAWN},
    ):
        fields = {
            "declaration": original,
            "subject": subject,
            "department": department,
            "definition_version": version,
            "definition": version.definition,
            "purpose_revision": 1,
            "position": 2,
            "kind": event.kind,
            "scopes": [PERSONNEL],
        }
        with pytest.raises(IntegrityError), transaction.atomic():
            ConsentEvent.objects.create(**(fields | event_changes))

    foreign_event = other_declaration.events.get()
    with pytest.raises(IntegrityError), transaction.atomic():
        EffectiveConsent.objects.filter(subject=subject).update(event=foreign_event)
    with pytest.raises(IntegrityError), transaction.atomic():
        EffectiveScopeConsent.objects.filter(subject=subject).update(event=foreign_event)
    with pytest.raises(IntegrityError), transaction.atomic():
        EffectiveScopeConsent.objects.filter(subject=subject).update(scope=PHONEBOOK)


def test_publisher_and_admin_reads_require_persisted_department_admin(tenant):
    actor, department, subject = tenant
    version = _version(tenant)
    station_admin = User.objects.create_user("station-engine@example.test", "Station")
    StationAdminAssignment.objects.create(
        user=station_admin, station=subject.station, created_by=actor
    )
    system_admin = User.objects.create_user("system-engine@example.test", "System")
    SystemRole.objects.create(user=system_admin, created_by=actor)
    User.objects.filter(pk=actor.pk).update(is_active=False)
    for denied in (actor, station_admin, system_admin, cast(User, AnonymousUser())):
        with pytest.raises(PermissionDenied):
            _publish((denied, department, subject), version)
        with pytest.raises(PermissionDenied):
            get_latest_privacy_portal_version(actor=denied, department=department)
        with pytest.raises(PermissionDenied):
            get_scope_consent(
                actor=denied, department=department, subject_id=subject.id, scope=PHONEBOOK
            )
    assert not PrivacyPortalVersion.objects.exists()


def test_evidence_and_subject_identity_are_immutable(tenant):
    actor, department, subject = tenant
    version = _version(tenant, PERSONNEL)
    portal = _publish(tenant, version)
    declaration = _submit(tenant, portal, {version.definition_id: GRANTED})
    event = declaration.events.get()
    for evidence in (portal, declaration, event):
        with pytest.raises(ValidationError, match="immutable"):
            evidence.save()
        with pytest.raises(DatabaseError, match="evidence is immutable"), transaction.atomic():
            type(evidence).objects.filter(pk=evidence.pk).update(id=evidence.pk)
    foreign = Department.objects.create(name="Other", short_code="OTH", created_by=actor)
    for fields in ({"id": uuid4()}, {"department": foreign}):
        with pytest.raises(IntegrityError, match="identity and department"), transaction.atomic():
            PrivacySubject.objects.filter(pk=subject.id).update(**fields)
    assert PrivacySubject.objects.get(id=subject.id).department_id == department.id


@pytest.mark.django_db(transaction=True)
def test_database_nonowner_cannot_mutate_privacy_evidence(tenant):
    actor, _, _ = tenant
    version = _version(tenant, PERSONNEL)
    portal = _publish(tenant, version)
    declaration = _submit(tenant, portal, {version.definition_id: GRANTED})

    def assert_runtime_permissions(cursor):
        cursor.execute("SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = 'application_runtime')")
        if cursor.fetchone() == (True,):
            cursor.execute("""
                SELECT relname, has_table_privilege('application_runtime', oid, 'SELECT'),
                    has_table_privilege('application_runtime', oid, 'INSERT'),
                    has_table_privilege('application_runtime', oid, 'UPDATE,DELETE,TRUNCATE')
                FROM pg_class WHERE oid IN (
                    'privacy_privacyportalversion'::regclass,
                    'privacy_privacydeclaration'::regclass,
                    'privacy_consentevent'::regclass, 'privacy_consentdefinition'::regclass,
                    'privacy_consentdefinitionversion'::regclass
                )
            """)
            assert len(rows := cursor.fetchall()) == 5
            assert all(
                (read, append, mutate) == (True, True, False) for _, read, append, mutate in rows
            )
            cursor.execute("""
                SELECT has_column_privilege('application_runtime', 'privacy_consentdefinition',
                    'id', 'UPDATE'),
                    has_column_privilege('application_runtime', 'privacy_consentdefinition',
                    'department_id', 'UPDATE'),
                    has_any_column_privilege('application_runtime',
                        'privacy_privacydeclaration', 'UPDATE')
            """)
            assert cursor.fetchone() == (True, False, False)

    with transaction.atomic(), connection.cursor() as cursor:
        assert_runtime_permissions(cursor)
        # The implicit database-owner role can be assumed on this disposable DB,
        # but its current_user does not own these tables.
        cursor.execute("""
            GRANT USAGE ON SCHEMA public TO pg_database_owner;
            GRANT SELECT, INSERT ON privacy_consentdefinition, privacy_consentdefinitionversion,
                privacy_privacyportalversion, privacy_privacydeclaration, privacy_consentevent
                TO pg_database_owner;
            GRANT USAGE ON SEQUENCE privacy_consentdefinitionversion_id_seq TO pg_database_owner;
            GRANT UPDATE (id) ON privacy_consentdefinition TO pg_database_owner;
            SET LOCAL ROLE pg_database_owner;
        """)
        cursor.execute("SELECT id FROM privacy_consentdefinition FOR NO KEY UPDATE")
        assert cursor.fetchone() == (version.definition_id,)
        cursor.execute(
            """
            INSERT INTO privacy_consentdefinitionversion
                (definition_id, version_number, purpose_revision, title, markdown_body,
                 accept_label, decline_label, scopes, created_at, created_by_id,
                 content_fingerprint)
            SELECT definition_id, 2, purpose_revision, title, markdown_body,
                accept_label, decline_label, scopes, created_at, created_by_id, content_fingerprint
                FROM privacy_consentdefinitionversion WHERE id = %s
            """,
            [version.id],
        )
        with pytest.raises(DatabaseError, match="history is immutable"), transaction.atomic():
            cursor.execute("UPDATE privacy_consentdefinition SET id = id")
        with pytest.raises(DatabaseError, match="permission denied"), transaction.atomic():
            cursor.execute("DELETE FROM privacy_privacydeclaration")
        cursor.execute("RESET ROLE")
        # Even an accidental broad table grant cannot bypass the evidence trigger.
        cursor.execute("""
            GRANT UPDATE, DELETE, TRUNCATE ON privacy_privacyportalversion,
                privacy_privacydeclaration, privacy_consentevent TO pg_database_owner;
            GRANT TRUNCATE ON privacy_effectiveconsent, privacy_effectivescopeconsent
                TO pg_database_owner;
            SET LOCAL ROLE pg_database_owner;
        """)
        with pytest.raises(DatabaseError, match="evidence is immutable"), transaction.atomic():
            cursor.execute("UPDATE privacy_privacyportalversion SET id = id")
        with pytest.raises(DatabaseError, match="evidence is immutable"), transaction.atomic():
            cursor.execute("DELETE FROM privacy_privacydeclaration")
        with pytest.raises(DatabaseError, match="evidence is immutable"), transaction.atomic():
            cursor.execute(
                "TRUNCATE privacy_consentevent, privacy_effectiveconsent, "
                "privacy_effectivescopeconsent"
            )
        transaction.set_rollback(True)
    assert PrivacyDeclaration.objects.filter(pk=declaration.pk).exists()
    assert ConsentDefinitionVersion.objects.filter(definition=version.definition).count() == 1
    assert AuditEvent.objects.filter(
        actor_user=actor, action="privacy.portal_version_published"
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_submissions_only_one_fresh_confirmation_wins(tenant):
    definition = _version(tenant, PERSONNEL)
    portal = _publish(tenant, definition)
    start = Barrier(2)

    def send(state):
        try:
            start.wait(timeout=10)
            try:
                return _submit(tenant, portal, {definition.definition_id: state}).events.get().state
            except ConsentConflict:
                return None
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(send, [GRANTED, DECLINED]))
    assert outcomes.count(None) == 1
    assert _state(tenant, PERSONNEL) in outcomes
    assert PrivacyDeclaration.objects.count() == ConsentEvent.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_publication_lock_serializes_with_a_submission_for_previous_form(tenant):
    _, department, _ = tenant
    version = _version(tenant, PERSONNEL)
    first = _publish(tenant, version)
    starts = Event()

    def send():
        try:
            starts.set()
            with pytest.raises(ConsentConflict, match="fresh confirmation"):
                _submit(tenant, first, {version.definition_id: GRANTED})
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as worker:
        with transaction.atomic():
            lock_department_sources(department.id)
            new = _publish(tenant, version)
            submitting = worker.submit(send)
            assert starts.wait(timeout=10)
        submitting.result(timeout=10)
    assert new.version_number == 2
    assert not PrivacyDeclaration.objects.exists()
