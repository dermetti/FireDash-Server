# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# ruff: noqa: F811

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.organizations.models import Department
from apps.personnel.models import Person
from apps.personnel.tests.test_lifecycle import confirmed_offboard
from apps.privacy.admission import Admission, admit_one
from apps.privacy.decisions import _scope_state
from apps.privacy.identities import (
    consolidate_privacy_subjects,
    get_subject_consolidation_fingerprint,
)
from apps.privacy.models import DeclarationIdentity, PrivacyPolicy, PrivacySubject
from apps.privacy.portal_versions import _digest
from apps.privacy.tests.test_consent_engine import (
    GRANTED,
    PERSONNEL,
    UNDECIDED,
    _publish,
    _submit,
    _version,
    tenant,  # noqa: F401
)
from apps.privacy.tests.test_invitations_access import _reauth
from apps.privacy.tests.test_operational_consent import _entry, _person
from apps.reference_data.models import PhonebookEntry
from apps.report_transfer.models import ReportTransfer
from apps.tablets.models import AppInstallation, Tablet

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("entry_point", ("person", "department", "station", "subject"))
def test_central_offboard_closes_family_and_reduces_evidence(client, tenant, entry_point):
    actor, department, subject = tenant
    old_email = subject.email
    member = PrivacySubject.objects.create(department=department, email="former@example.test")
    purpose = _version(tenant, PERSONNEL)
    portal = _publish(tenant, purpose)
    history = _submit((actor, department, member), portal, {purpose.definition_id: GRANTED})
    data = {
        "actor": actor,
        "department": department,
        "survivor_id": subject.id,
        "source_id": member.id,
    }
    consolidate_privacy_subjects(
        **data,
        expected_fingerprint=get_subject_consolidation_fingerprint(**data),
        confirm=True,
    )
    person = _person(tenant, incident_commander_eligible=True)
    station = _entry(tenant)
    central = _entry(tenant, station=None, phone_number="+4930123457")
    functional = PhonebookEntry.objects.create(
        department=department,
        organization_unit="Office",
        phone_number="+4930123458",
    )
    keys = {
        "person": ("personnel-offboard", person.pk),
        "department": ("reference-data-phonebook-offboard", central.pk),
        "station": ("reference-data-phonebook-offboard", station.pk),
        "subject": ("privacy-subject-offboard", subject.pk),
    }
    name, record_id = keys[entry_point]
    url = reverse(name, args=(department.id, record_id))
    if entry_point == "subject":
        client.force_login(actor)
        assert client.get(url).status_code == 409
        assert not PrivacySubject.objects.get(pk=subject.pk).closed_at
        url = reverse("personnel-offboard", args=(department.id, person.pk))
    response = confirmed_offboard(client, actor, url)
    assert response.status_code == 302
    for identity in (subject, member):
        identity.refresh_from_db()
        assert identity.closed_at and not identity.email and not identity.access_email_digest
        assert not identity.first_name and not identity.last_name and not identity.station_id
    assert member.merged_into_id == subject.id
    assert not Person.objects.filter(pk=person.pk).exists()
    assert list(PhonebookEntry.objects.values_list("pk", flat=True)) == [functional.pk]
    assert not DeclarationIdentity.objects.filter(declaration=history).exists()
    archive = reverse("privacy-evidence", args=(department.id, subject.id, history.id))
    downloaded = client.get(archive, {"download": "json"}).json()
    assert downloaded["core_digest"] == history.evidence_digest == _digest(downloaded["core"])
    assert downloaded["identity_status"] == "removed" and downloaded["identity"] is None
    assert downloaded["core"]["email"] == "former@example.test"
    assert (
        "Name und Wache wurden entfernt"
        in client.get(archive, {"download": "txt"}).content.decode()
    )
    assert (
        client.get(
            reverse("privacy-detail", args=(department.id, "subject", subject.id))
        ).status_code
        == 404
    )

    PrivacyPolicy.objects.create(
        department=department, portal_email_domains=["example.test"], updated_by=actor
    )
    replacement = admit_one(
        actor=actor,
        department=department,
        row=Admission(old_email),
        confirm=True,
    )
    assert replacement.id not in {subject.id, member.id}
    assert _scope_state(replacement, PERSONNEL) == UNDECIDED
    assert (
        client.get(
            reverse("privacy-evidence", args=(department.id, replacement.id, history.id))
        ).status_code
        == 404
    )

    former_holder = admit_one(
        actor=actor, department=department, row=Admission("former@example.test"), confirm=True
    )
    assert former_holder.pk not in {subject.pk, member.pk, replacement.pk}
    assert _scope_state(former_holder, PERSONNEL) == UNDECIDED
    assert (
        client.get(
            reverse("privacy-evidence", args=(department.id, former_holder.pk, history.pk))
        ).status_code
        == 404
    )
    release = reverse("privacy-access-action", args=(department.id, member.pk, "release"))
    assert client.get(release).status_code == 404 and client.post(release).status_code == 404

    for change in (
        lambda: PrivacySubject.objects.filter(pk=subject.pk).update(closed_at=None),
        lambda: PrivacySubject.objects.filter(pk=member.pk).update(merged_into=replacement),
        lambda: Person.objects.create(department=department, privacy_subject=subject),
        lambda: PhonebookEntry.objects.create(department=department, privacy_subject=member),
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            change()
    with pytest.raises(PermissionDenied):
        _submit(tenant, portal, {purpose.definition_id: GRANTED})


@pytest.mark.parametrize("kind", ("phonebook", "subject"))
def test_offboard_single_record_without_other_operational_records(client, tenant, kind):
    actor, department, subject = tenant
    if kind == "phonebook":
        # The department also has an unrelated subject.
        contact = _entry(tenant, first_name="Other", last_name="Member", personal_email=None)
        url = reverse("reference-data-phonebook-offboard", args=(department.id, contact.pk))
    else:
        url = reverse("privacy-subject-offboard", args=(department.id, subject.pk))
    assert confirmed_offboard(client, actor, url).status_code == 302
    subject.refresh_from_db()
    assert bool(subject.closed_at) == (kind == "subject")
    assert PrivacySubject.objects.filter(department=department).count() == 1
    assert not PhonebookEntry.objects.exists()


def test_stale_confirmation_functional_contact_and_unresolved_match(client, tenant):
    actor, department, subject = tenant
    client.force_login(actor)
    _reauth(client)
    url = reverse("privacy-subject-offboard", args=(department.id, subject.pk))
    token = client.get(url).context["token"]
    _entry(tenant)
    assert client.post(url, {"confirmation": token, "confirmed": "on"}).status_code == 409
    unresolved = _entry(tenant, personal_email="distinct@example.test", phone_number="+4930123460")
    assert unresolved.privacy_subject_id is None
    assert client.get(url).status_code == 409
    functional = PhonebookEntry.objects.create(
        department=department, organization_unit="Office", phone_number="+4930123470"
    )
    functional_url = reverse(
        "reference-data-phonebook-offboard", args=(department.id, functional.pk)
    )
    detail = client.get(reverse("reference-data-phonebook-detail", args=(functional.pk,)))
    assert functional_url not in detail.content.decode()
    assert "Dienstliche E-Mail-Adresse ändern" not in detail.content.decode()
    assert client.get(functional_url).status_code == 404
    assert (
        client.post(functional_url, {"confirmation": token, "confirmed": "on"}).status_code == 404
    )
    assert PhonebookEntry.objects.count() == 3
    assert not PrivacySubject.objects.get(pk=subject.pk).closed_at


@pytest.mark.parametrize("role,status", (("foreign", 404), ("station", 403), ("system", 403)))
def test_offboard_scope_checked_before_preview_or_authentication(client, tenant, role, status):
    actor, department, subject = tenant
    user = User.objects.create_user("other-role@example.test", "Other Role")
    if role == "station":
        StationAdminAssignment.objects.create(user=user, station=subject.station, created_by=actor)
    elif role == "system":
        SystemRole.objects.create(user=user)
    else:
        foreign = Department.objects.create(name="Foreign", short_code="FOR", created_by=actor)
        DepartmentMembership.objects.create(user=user, department=foreign, created_by=actor)
    client.force_login(user)
    url = reverse("privacy-subject-offboard", args=(department.id, subject.pk))
    assert client.get(url).status_code == status
    assert client.post(url, {"confirmed": "on"}).status_code == status
    assert not PrivacySubject.objects.get(pk=subject.pk).closed_at


def _report_reference(tenant, person):
    _, department, _ = tenant
    now = timezone.now()
    install = AppInstallation.objects.create(
        tablet=Tablet.objects.create(department=department, display_name="Test tablet"),
        installation_uuid=uuid4(),
        credential_hash="a" * 64,
        app_version="1.0.0",
        adopted_app_version="1.0.0",
        app_version_seen_at=now,
        hpke_public_key=b"synthetic-key",
        hpke_ciphersuite="synthetic",
        hpke_key_fingerprint="b" * 64,
        hpke_key_verified_at=now,
        adopted_at=now,
        authorization_valid_until=now,
    )
    return ReportTransfer.objects.create(
        installation=install,
        recipient=person,
        transfer_request_id=uuid4(),
        request_digest="c" * 64,
        recipient_email_digest="d" * 64,
        token_digest="e" * 64,
        issued_at=now,
        token_expires_at=now + timedelta(minutes=5),
    )


def test_offboard_preserves_protected_reference_and_rolls_back_on_failure(client, tenant):
    actor, department, subject = tenant
    person = _person(tenant, personnel_number="42", incident_commander_eligible=True)
    original_id = person.id
    report = _report_reference(tenant, person)
    client.force_login(actor)
    _reauth(client)
    url = reverse("personnel-offboard", args=(department.id, person.id))
    token = client.get(url).context["token"]
    with patch("apps.privacy.offboarding.record_event", side_effect=RuntimeError("test rollback")):
        response = client.post(url, {"confirmation": token, "confirmed": "on"})
    assert response.status_code == 503
    assert Person.objects.get(pk=original_id).email == subject.email
    assert not PrivacySubject.objects.get(pk=subject.id).closed_at

    assert client.post(url, {"confirmation": token, "confirmed": "on"}).status_code == 302
    person.refresh_from_db()
    report.refresh_from_db()
    assert report.recipient_id == original_id
    assert not person.active and person.lifecycle_status == Person.LifecycleStatus.REMOVED
    assert not person.station_assignments.exists() and not person.incident_commander_eligible
    assert not any(
        (
            person.first_name,
            person.last_name,
            person.display_name,
            person.email,
            person.personnel_number,
            person.privacy_subject_id,
        )
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        Person.objects.filter(pk=original_id).update(active=True, lifecycle_status="ACTIVE")


def test_active_supplement_cannot_be_updated_or_reduced(tenant):
    _, department, subject = tenant
    version = _version(tenant, PERSONNEL)
    declaration = _submit(tenant, _publish(tenant, version), {version.definition_id: GRANTED})
    with pytest.raises(DatabaseError), transaction.atomic():
        DeclarationIdentity.objects.filter(declaration=declaration).update(snapshot={})
    with pytest.raises(DatabaseError), transaction.atomic():
        DeclarationIdentity.objects.filter(declaration=declaration).delete()
    with pytest.raises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "SELECT public.privacy_reduce_closed_family(%s, %s)", [department.pk, subject.pk]
        )
    assert _digest(declaration.supplement.snapshot) == declaration.supplement.digest


@pytest.mark.django_db(transaction=True)
def test_admission_waits_for_atomic_closure_and_releases_address(tenant, rf):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import time

    from django.db import close_old_connections

    from apps.privacy.offboarding import offboard, preview_offboard

    actor, department, subject = tenant
    email = subject.email
    PrivacyPolicy.objects.create(
        department=department,
        portal_email_domains=["example.test"],
        updated_by=actor,
    )
    url = reverse("privacy-subject-offboard", args=(department.id, subject.pk))
    request = rf.post(url)
    request.user = actor
    request.session = {"recent_reauthentication_at": time()}
    _, token = preview_offboard(
        actor=actor,
        department=department,
        kind="subject",
        record_id=subject.id,
    )
    started = Event()

    def admit():
        close_old_connections()
        try:
            started.set()
            return admit_one(
                actor=actor,
                department=department,
                row=Admission(email),
                confirm=True,
            ).id
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            offboard(
                request=request,
                department=department,
                kind="subject",
                record_id=subject.id,
                confirmation=token,
                confirmed=True,
            )
            later = pool.submit(admit)
            assert started.wait(5)
            assert not later.done()
        replacement = later.result(timeout=10)
    assert replacement != subject.id
    assert PrivacySubject.objects.get(pk=replacement).email == email
    assert PrivacySubject.objects.get(pk=subject.id).closed_at is not None


def test_offboard_does_not_discard_unresolved_live_cleanup_target(client, tenant):
    from apps.privacy.models import IdentityReconciliation, OperationalCleanup
    from apps.privacy.tests.test_consent_engine import DECLINED, PHONEBOOK

    actor, department, subject = tenant
    contact = _entry(tenant, personal_email=None)
    scope = _version(tenant, PHONEBOOK)
    _submit(tenant, _publish(tenant, scope), {scope.definition_id: DECLINED})
    assert OperationalCleanup.objects.filter(subject=subject, target_id=contact.id).exists()
    # The original candidate evidence has disappeared, but the obligation persists.
    PhonebookEntry.objects.filter(pk=contact.id).update(first_name="Corrected")
    IdentityReconciliation.objects.filter(phonebook_entry=contact).delete()
    client.force_login(actor)
    url = reverse("privacy-subject-offboard", args=(department.id, subject.pk))
    assert client.get(url).status_code == 409
    assert PhonebookEntry.objects.filter(pk=contact.id).exists()
    assert PrivacySubject.objects.get(pk=subject.id).closed_at is None


def test_offboarding_refreshes_other_scope_when_distinct_pending_target_is_removed(tenant, client):
    from apps.privacy.models import OperationalCleanup
    from apps.privacy.types import DataScope
    from apps.publications.models import PublicationJob
    from apps.publications.services import mark_dirty

    actor, department, departing = tenant
    other = PrivacySubject.objects.create(
        department=department,
        station=departing.station,
        email="other@example.test",
        first_name="Other",
        last_name="Member",
    )
    obsolete_target = _entry(tenant, station=None)
    other_entry = _entry((actor, department, other))
    # A previous cleanup attempt for the other family still holds a restriction
    # after these people were distinguished. Only the exact departing record is removed.
    OperationalCleanup.objects.create(
        subject=other,
        scope=DataScope.PHONEBOOK,
        target_id=obsolete_target.pk,
        target_created_at=obsolete_target.created_at,
        retry_at=timezone.now(),
        status="FAILED",
    )
    scope = mark_dirty(
        department=department,
        station=other.station,
        dataset_type_code="station_phonebook",
    )
    staged = PublicationJob.objects.get(scope_state=scope, status="PENDING")
    assert staged.build_publication is not None
    assert staged.build_publication.source_snapshot == {"entries": []}

    url = reverse("reference-data-phonebook-offboard", args=(department.id, obsolete_target.id))
    assert confirmed_offboard(client, actor, url).status_code == 302

    assert not OperationalCleanup.objects.filter(subject=other).exists()
    assert PhonebookEntry.objects.filter(pk=other_entry.id).exists()
    staged.refresh_from_db()
    assert staged.build_publication is not None and staged.build_publication.source_snapshot
    assert [row["id"] for row in staged.build_publication.source_snapshot["entries"]] == [
        str(other_entry.id)
    ]
