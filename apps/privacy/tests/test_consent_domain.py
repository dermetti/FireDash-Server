# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import hashlib
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import cast
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from django.contrib import admin
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, IntegrityError, connection, connections, transaction
from django.db.models.deletion import ProtectedError

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.organizations.models import Department, Station
from apps.personnel.models import Person
from apps.privacy.models import (
    ConsentDefinition,
    ConsentDefinitionVersion,
    PrivacyPolicy,
    PrivacySubject,
)
from apps.privacy.services import append_consent_definition_version, create_privacy_subject
from apps.privacy.types import ConsentVersionChange, DataScope
from apps.reference_data.models import PhonebookEntry

pytestmark = pytest.mark.django_db

SEMANTIC = ConsentVersionChange.SEMANTIC
EDITORIAL = ConsentVersionChange.EDITORIAL
CONTENT = {
    "title": "Contact details",
    "markdown_body": "  **Purpose**\r\n\nGrüße\n",
    "accept_label": "I agree",
    "decline_label": "I decline",
}


@pytest.fixture
def scope(db):
    actor = User.objects.create_user("consent-admin@example.test", "Consent Administrator")
    first = Department.objects.create(name="First", short_code="FIRST", created_by=actor)
    second = Department.objects.create(name="Second", short_code="SECOND", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=first, created_by=actor)
    return actor, first, second


def _append(actor, department, *, change=SEMANTIC, scopes=(), definition_id=None, **content):
    return append_consent_definition_version(
        actor=actor,
        department=department,
        change=change,
        scopes=scopes,
        definition_id=definition_id,
        **(CONTENT | content),
    )


def test_subject_email_is_normalized_and_unique_per_department(scope):
    actor, first, second = scope
    subject = create_privacy_subject(
        actor=actor, department=first, email=" Alex@BÜCHER.Example.Test "
    )
    assert isinstance(subject.id, UUID)
    assert subject.email == "alex@xn--bcher-kva.example.test"
    assert (subject.first_name, subject.last_name, subject.station_id) == ("", "", None)
    assert subject.created_at <= subject.updated_at
    with pytest.raises(IntegrityError), transaction.atomic():
        PrivacySubject.objects.create(department=first, email="ALEX@xn--bcher-kva.example.test")
    with pytest.raises(IntegrityError), transaction.atomic():
        PrivacySubject.objects.bulk_create(
            [PrivacySubject(department=first, email="Alex@xn--bcher-kva.example.test")]
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        PrivacySubject.objects.bulk_create(
            [PrivacySubject(department=first, email="alex@bücher.example.test")]
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        PrivacySubject.objects.bulk_create([PrivacySubject(department=first, email="")])

    other = PrivacySubject.objects.create(department=second, email=" Alex@bücher.example.test")
    assert other.email == subject.email
    assert other.id != subject.id
    subject.refresh_from_db()
    assert subject.department_id == first.id
    event = AuditEvent.objects.get(action="privacy.subject_created", target_uuid=subject.id)
    assert event.department_id == first.id
    assert event.actor_user_id == actor.id
    assert not event.metadata


@pytest.mark.parametrize("email", ["", "invalid", "alex@localhost", "a@bad_.example.test"])
def test_invalid_email_rejected_in_model_save(email, scope):
    _, department, _ = scope
    with pytest.raises(ValidationError) as error:
        PrivacySubject.objects.create(department=department, email=email)
    assert "email" in error.value.message_dict


def test_station_ownership_enforced_by_model_service_and_database(scope):
    actor, first, second = scope
    local = Station.objects.create(department=first, name="Local", short_code="L")
    foreign = Station.objects.create(department=second, name="Foreign", short_code="F")
    subject = PrivacySubject(department=first, email="alex@example.test", station=foreign)
    with pytest.raises(ValidationError, match="station in this department"):
        subject.full_clean()
    with pytest.raises(ValidationError, match="station in this department"):
        subject.save()
    with pytest.raises(ValidationError, match="station in this department"):
        create_privacy_subject(
            actor=actor, department=first, email="alex@example.test", station=foreign
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        PrivacySubject.objects.bulk_create([subject])

    subject.station = local
    subject.save()
    with pytest.raises(IntegrityError), transaction.atomic():
        PrivacySubject.objects.filter(pk=subject.pk).update(station=foreign)
    with pytest.raises(IntegrityError), transaction.atomic():
        Station.objects.filter(pk=local.pk).update(department=second)
    subject.refresh_from_db()
    assert subject.station_id == local.id
    local.delete()
    subject.refresh_from_db()
    assert subject.station_id is None


def test_privacy_records_and_operational_records_are_independent(scope):
    actor, department, _ = scope
    person = Person.objects.create(department=department, first_name="Existing", last_name="Person")
    entry = PhonebookEntry.objects.create(
        department=department, organization_unit="Office", phone_number="123"
    )
    assert not PrivacySubject.objects.exists()
    assert not ConsentDefinition.objects.exists()
    create_privacy_subject(actor=actor, department=department, email="person@example.test")
    _append(actor, department, scopes=(DataScope.PERSONNEL, DataScope.PHONEBOOK))
    assert list(Person.objects.values_list("pk", flat=True)) == [person.pk]
    assert list(PhonebookEntry.objects.values_list("pk", flat=True)) == [entry.pk]
    assert not PrivacyPolicy.objects.exists()
    assert not any(
        admin.site.is_registered(model)
        for model in (PrivacySubject, ConsentDefinition, ConsentDefinitionVersion)
    )


def test_internal_services_require_persisted_department_administration(scope):
    actor, first, second = scope
    first_version = _append(actor, first)
    station = Station.objects.create(department=first, name="Local", short_code="LOCAL")
    station_admin = User.objects.create_user("station-consent@example.test", "Station")
    StationAdminAssignment.objects.create(user=station_admin, station=station, created_by=actor)
    system_admin = User.objects.create_user("system-consent@example.test", "System")
    SystemRole.objects.create(user=system_admin, created_by=actor)
    inactive = User.objects.create_user("inactive-consent@example.test", "Inactive")
    DepartmentMembership.objects.create(user=inactive, department=first, created_by=actor)
    User.objects.filter(pk=inactive.pk).update(is_active=False)
    for denied_actor, department in (
        (actor, second),
        (station_admin, first),
        (system_admin, first),
        (inactive, first),
        (AnonymousUser(), first),
    ):
        with pytest.raises(PermissionDenied):
            create_privacy_subject(
                actor=cast(User, denied_actor), department=department, email="a@example.test"
            )
        with pytest.raises(PermissionDenied):
            _append(denied_actor, department)

    second_admin = User.objects.create_user("other-consent@example.test", "Other Department")
    DepartmentMembership.objects.create(user=second_admin, department=second, created_by=actor)
    with pytest.raises(PermissionDenied):
        _append(second_admin, second, definition_id=first_version.definition_id)
    with pytest.raises(PermissionDenied):
        _append(second_admin, second, definition_id=uuid4())
    assert not PrivacySubject.objects.exists()
    assert ConsentDefinitionVersion.objects.count() == 1


def test_editorial_and_semantic_revisions_are_explicit(scope):
    actor, department, _ = scope
    with pytest.raises(ValidationError, match="initial version"):
        _append(actor, department, change=EDITORIAL)
    assert not ConsentDefinition.objects.exists()

    initial = _append(actor, department, scopes=(DataScope.PHONEBOOK, DataScope.PERSONNEL))
    definition_id = initial.definition_id
    reordered_scopes = (DataScope.PERSONNEL, DataScope.PHONEBOOK)
    assert initial.scopes == list(reordered_scopes)
    editorial = _append(
        actor,
        department,
        definition_id=definition_id,
        change=EDITORIAL,
        title="Edited title",
        scopes=reordered_scopes,
    )
    assert (initial.version_number, initial.purpose_revision) == (1, 1)
    assert (editorial.version_number, editorial.purpose_revision) == (2, 1)
    with pytest.raises(ValidationError, match="changed scope mapping"):
        _append(actor, department, definition_id=definition_id, change=EDITORIAL, scopes=())
    same_text_semantic = _append(
        actor,
        department,
        definition_id=definition_id,
        title=editorial.title,
        scopes=reordered_scopes,
    )
    scope_free = _append(actor, department, definition_id=definition_id, scopes=())
    assert (same_text_semantic.version_number, same_text_semantic.purpose_revision) == (3, 2)
    assert (scope_free.version_number, scope_free.purpose_revision, scope_free.scopes) == (4, 3, [])
    assert scope_free.created_by_id == actor.id
    assert scope_free.created_at is not None
    other = _append(actor, department, scopes=(DataScope.REPORT_RECIPIENT,))
    assert (other.version_number, other.purpose_revision) == (1, 1)
    assert other.definition_id != definition_id
    audit = AuditEvent.objects.get(
        action="privacy.consent_definition_version_created",
        target_uuid=definition_id,
        metadata__version_number=4,
    )
    assert audit.metadata == {
        "version_number": 4,
        "purpose_revision": 3,
        "change": "SEMANTIC",
        "scopes_changed": True,
    }


@pytest.mark.parametrize("scopes", [("UNKNOWN",), (DataScope.PHONEBOOK, DataScope.PHONEBOOK)])
def test_invalid_scopes_rejected_by_service_and_database(scope, scopes):
    actor, department, _ = scope
    initial = _append(actor, department)
    with pytest.raises(ValidationError):
        _append(actor, department, scopes=scopes)
    direct = ConsentDefinitionVersion(
        definition=initial.definition,
        version_number=2,
        purpose_revision=2,
        created_by=actor,
        content_fingerprint="a" * 64,
        scopes=list(scopes),
        **CONTENT,
    )
    with pytest.raises(ValidationError):
        direct.save()
    with pytest.raises(IntegrityError), transaction.atomic():
        ConsentDefinitionVersion.objects.bulk_create([direct])
    assert ConsentDefinition.objects.count() == 1
    assert ConsentDefinitionVersion.objects.count() == 1


@pytest.mark.parametrize(
    ("version", "revision", "scopes"),
    [(1, 1, []), (3, 1, []), (2, 0, []), (2, 3, []), (2, 1, [DataScope.PHONEBOOK])],
)
def test_database_rejects_nonconsecutive_and_inconsistent_appends(scope, version, revision, scopes):
    actor, department, _ = scope
    initial = _append(actor, department)
    with pytest.raises(IntegrityError), transaction.atomic():
        ConsentDefinitionVersion.objects.bulk_create(
            [
                ConsentDefinitionVersion(
                    definition=initial.definition,
                    version_number=version,
                    purpose_revision=revision,
                    created_by=actor,
                    content_fingerprint="a" * 64,
                    scopes=scopes,
                    **CONTENT,
                )
            ],
        )
    assert ConsentDefinitionVersion.objects.count() == 1


def test_initial_version_and_revision_validation(scope):
    actor, department, _ = scope
    definition = ConsentDefinition.objects.create(department=department)
    version = ConsentDefinitionVersion(
        definition=definition, version_number=0, purpose_revision=0, created_by=actor, **CONTENT
    )
    with pytest.raises(ValidationError) as error:
        version.save()
    assert {"version_number", "purpose_revision"} <= error.value.message_dict.keys()
    version.version_number = 1
    version.purpose_revision = 1
    version.full_clean()
    version.purpose_revision = 2
    with pytest.raises(IntegrityError), transaction.atomic():
        version.save()


def test_canonical_content_and_fingerprint(scope):
    actor, department, _ = scope
    definition_id = UUID("3bbc584d-4975-4770-a084-455f0f5071c4")
    ConsentDefinition.objects.create(pk=definition_id, department=department)
    version = _append(
        actor,
        department,
        definition_id=definition_id,
        scopes=(DataScope.PHONEBOOK, DataScope.PERSONNEL),
    )
    expected = (
        '{"accept_label":"I agree","decline_label":"I decline",'
        '"definition_id":"3bbc584d-4975-4770-a084-455f0f5071c4",'
        '"format":"firedash-consent-definition-v1",'
        '"markdown_body":"  **Purpose**\\r\\n\\nGrüße\\n",'
        '"purpose_revision":1,"scopes":["PERSONNEL","PHONEBOOK"],'
        '"title":"Contact details","version_number":1}'
    ).encode()
    assert version.canonical_content() == expected
    assert version.content_fingerprint == hashlib.sha256(expected).hexdigest()
    version.refresh_from_db()
    assert version.markdown_body == CONTENT["markdown_body"]
    version.scopes.reverse()
    assert version.canonical_content() == expected
    version.version_number += 1
    assert version.canonical_content() != expected
    version.version_number -= 1
    version.purpose_revision += 1
    assert version.canonical_content() != expected
    version.purpose_revision -= 1
    version.scopes.pop()
    assert version.canonical_content() != expected


def test_immutable_updates_and_owner_retention_boundary(scope):
    actor, department, other = scope
    version = _append(actor, department)
    version.title = "Altered"
    with pytest.raises(ValidationError, match="immutable"):
        version.save()
    with pytest.raises(DatabaseError, match="history is immutable"), transaction.atomic():
        ConsentDefinitionVersion.objects.filter(pk=version.pk).update(title="Altered")
    with pytest.raises(DatabaseError, match="history is immutable"), transaction.atomic():
        ConsentDefinitionVersion.objects.bulk_update([version], ["title"])
    with pytest.raises(DatabaseError, match="history is immutable"), transaction.atomic():
        ConsentDefinition.objects.filter(pk=version.definition_id).update(department=other)
    with pytest.raises(ProtectedError):
        version.definition.delete()
    version.refresh_from_db()
    assert version.title == CONTENT["title"]
    # The disposable test connection owns its tables, the retention escape hatch.
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_user = pg_get_userbyid(relowner) FROM pg_class "
            "WHERE oid = 'privacy_consentdefinitionversion'::regclass"
        )
        assert cursor.fetchone() == (True,)
    version.delete()
    version.definition.delete()
    assert not ConsentDefinitionVersion.objects.exists()
    assert not ConsentDefinition.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_non_owner_cannot_delete_or_truncate_consent_history(scope):
    actor, department, _ = scope
    version = _append(actor, department)
    with transaction.atomic(), connection.cursor() as cursor:
        # Exercise the trigger independently of ACLs using this disposable database's
        # implicit database-owner role, which is not the owner of the privacy tables.
        cursor.execute(
            "GRANT DELETE, TRUNCATE ON privacy_consentdefinitionversion TO pg_database_owner"
        )
        cursor.execute(
            "GRANT TRUNCATE ON privacy_consentevent, privacy_effectiveconsent, "
            "privacy_effectivescopeconsent TO pg_database_owner"
        )
        cursor.execute("SET LOCAL ROLE pg_database_owner")
        for statement in (
            "DELETE FROM privacy_consentdefinitionversion",
            "TRUNCATE privacy_consentdefinitionversion, privacy_consentevent, "
            "privacy_effectiveconsent, privacy_effectivescopeconsent",
        ):
            with pytest.raises(DatabaseError, match="history is immutable"), transaction.atomic():
                cursor.execute(statement)
        transaction.set_rollback(True)
    assert ConsentDefinitionVersion.objects.filter(pk=version.pk).exists()


def test_version_and_audit_write_are_atomic(scope):
    actor, department, _ = scope
    with patch("apps.privacy.services.record_event", side_effect=RuntimeError("test failure")):
        with pytest.raises(RuntimeError, match="test failure"):
            _append(actor, department)
        with pytest.raises(RuntimeError, match="test failure"):
            create_privacy_subject(actor=actor, department=department, email="a@example.test")
    assert not ConsentDefinition.objects.exists()
    assert not ConsentDefinitionVersion.objects.exists()
    assert not PrivacySubject.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_appends_allocate_distinct_versions(scope):
    actor, department, _ = scope
    initial = _append(actor, department)
    start = Barrier(2)

    def append():
        try:
            start.wait(timeout=10)
            return _append(
                actor, department, change=EDITORIAL, definition_id=initial.definition_id
            ).version_number
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(lambda _: append(), range(2))) == [2, 3]
    assert list(
        initial.definition.versions.order_by("version_number").values_list(
            "purpose_revision", flat=True
        )
    ) == [1, 1, 1]
