# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import time
from datetime import timedelta

import pytest
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.assignments.models import PersonnelStationAssignment
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.organizations.models import Department, Station
from apps.outbound_mail.recipients import ReportRecipientError, resolve_report_recipient
from apps.outbound_mail.services import set_department_recipient_policy
from apps.personnel.models import Person
from apps.personnel.services import (
    create_person,
    offboard_person,
    set_commander_eligibility,
    set_retention_policy,
)
from apps.publications.builders import build_summary
from apps.publications.models import DatasetPublication, DatasetScopeState, PublicationJob
from apps.publications.registry import get_dataset_definition
from apps.publications.services import claim_next_job


@pytest.fixture
def department_admin(db):
    user = User.objects.create_user("admin@example.test", "Department Admin", "safe-password")
    department = Department.objects.create(
        name="Test Department", short_code="TEST", created_by=user
    )
    DepartmentMembership.objects.create(user=user, department=department, created_by=user)
    station = Station.objects.create(department=department, name="Station One", short_code="ONE")
    return user, department, station


def _login_with_reauth(client, user) -> None:
    client.force_login(user)
    session = client.session
    session["recent_reauthentication_at"] = time.time()
    session.save()


def _messages(response) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "role", ["owner", "foreign", "station", "system", "suspended", "revoked", "none"]
)
def test_retention_policy_requires_owning_department_authority(client, department_admin, role):
    actor, department, station = department_admin
    set_retention_policy(actor=actor, department=department, retention_period=timedelta(days=137))
    if role == "owner":
        user = actor
    else:
        user = User.objects.create_user("reader@example.test", "Reader", "safe-password")
        if role in {"foreign", "suspended", "revoked"}:
            scope = department
            if role == "foreign":
                scope = Department.objects.create(name="Foreign", short_code="F", created_by=actor)
            membership = DepartmentMembership.objects.create(
                user=user, department=scope, created_by=actor
            )
            if role != "foreign":
                membership.status = role.upper()
                if role == "revoked":
                    membership.revoked_at = timezone.now()
                    membership.revoked_by = actor
                membership.save()
        elif role == "station":
            StationAdminAssignment.objects.create(user=user, station=station, created_by=actor)
        elif role == "system":
            SystemRole.objects.create(user=user)
    _login_with_reauth(client, user)
    audit_before = AuditEvent.objects.count()
    url = reverse("personnel-retention-policy", args=(department.id,))
    read = client.get(url)
    update = client.post(url, {"retention_days": "42"})
    department.refresh_from_db()
    if role == "owner":
        settings = reverse("portal-department-privacy", args=(department.id,))
        assert read.status_code == 302
        assert read.url == settings
        assert update.status_code == 302
        assert update.url == settings
        assert department.personnel_retention_policy.retention_period == timedelta(days=42)
        assert AuditEvent.objects.count() > audit_before
    else:
        expected_status = 403 if role in {"station", "system"} else 404
        assert read.status_code == update.status_code == expected_status
        assert b"137" not in read.content
        assert b"137" not in update.content
        assert department.personnel_retention_policy.retention_period == timedelta(days=137)
        assert AuditEvent.objects.count() == audit_before


def test_retention_policy_update_still_requires_reauthentication(client, department_admin):
    actor, department, _ = department_admin
    set_retention_policy(actor=actor, department=department, retention_period=timedelta(days=137))
    client.force_login(actor)
    audits = AuditEvent.objects.count()
    response = client.post(
        reverse("personnel-retention-policy", args=(department.pk,)), {"retention_days": "42"}
    )
    assert response.status_code == 302
    assert response.url.startswith(reverse("accounts-reauthenticate"))
    department.refresh_from_db()
    assert department.personnel_retention_policy.retention_period == timedelta(days=137)
    assert AuditEvent.objects.count() == audits


def test_edit_contact_validates_normalizes_and_preserves_noop(client, department_admin):
    actor, department, station = department_admin
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="42",
        first_name="Alex",
        last_name="Member",
    )
    client.force_login(actor)
    edit = reverse("personnel-edit", args=(department.id, person.id))
    detail = reverse("personnel-detail", args=(department.id, person.id))
    scope = DatasetScopeState.objects.get(department=department, station=station)
    original_revision = scope.source_revision
    original_updated_at = person.updated_at
    payload = {"personnel_number": "42", "first_name": "Alex", "last_name": "Member"}
    invalid = client.post(
        edit, payload | {"incident_commander_email": "bad"}, HTTP_HX_REQUEST="true"
    )
    assert invalid.status_code == 200
    assert "incident_commander_email" in invalid.context["form"].errors
    assert invalid.context["form"]["incident_commander_email"].value() == "bad"
    person.refresh_from_db()
    assert person.incident_commander_email is None
    assert person.updated_at == original_updated_at

    for address, stored in (
        (" First@Example.TEST ", "first@example.test"),
        ("second@example.test", "second@example.test"),
        ("", None),
    ):
        response = client.post(
            edit, payload | {"incident_commander_email": address}, HTTP_HX_REQUEST="true"
        )
        assert response.status_code == 204 and response["HX-Redirect"] == detail
        person.refresh_from_db()
        assert person.incident_commander_email == stored
        assert not person.incident_commander_eligible
        form = client.get(edit).context["form"]
        assert form["incident_commander_email"].value() == stored
        assert list(form.fields) == list(payload) + ["incident_commander_email"]
    scope.refresh_from_db()
    assert scope.source_revision == original_revision + 3
    events = AuditEvent.objects.filter(
        action="personnel.updated", actor_user=actor, target_uuid=person.id
    )
    assert events.count() == 3
    assert all(not event.metadata for event in events)
    updated_at = person.updated_at
    assert client.post(edit, payload | {"incident_commander_email": ""}).status_code == 302
    person.refresh_from_db()
    scope.refresh_from_db()
    assert person.updated_at == updated_at
    assert scope.source_revision == original_revision + 3
    assert events.count() == 3


def test_obsolete_email_endpoints_are_removed(client, department_admin):
    actor, department, station = department_admin
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="43",
        first_name="Taylor",
        last_name="Member",
    )
    client.force_login(actor)
    detail = reverse("personnel-detail", args=(department.id, person.id))
    for endpoint in ("email/", "verify-email/", "eligibility/"):
        assert client.get(detail + endpoint).status_code == 404
        assert client.post(detail + endpoint).status_code == 404


@pytest.mark.django_db
def test_offboard_without_retention_policy_is_handled(client, department_admin):
    actor, department, station = department_admin
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="44",
        first_name="Jordan",
        last_name="Member",
    )
    _login_with_reauth(client, actor)
    response = client.post(reverse("personnel-offboard", args=(department.id, person.id)))

    assert response.status_code == 302
    assert any("retention policy" in message.lower() for message in _messages(response))
    person.refresh_from_db()
    assert person.lifecycle_status == Person.LifecycleStatus.ACTIVE


@pytest.mark.django_db
def test_anonymize_before_retention_expiry_is_handled(client, department_admin):
    actor, department, station = department_admin
    set_retention_policy(actor=actor, department=department, retention_period=timedelta(days=30))
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="45",
        first_name="Morgan",
        last_name="Member",
    )
    offboard_person(actor=actor, person=person)
    _login_with_reauth(client, actor)
    response = client.post(reverse("personnel-anonymize", args=(department.id, person.id)))

    assert response.status_code == 302
    assert any("retention" in message.lower() for message in _messages(response))
    person.refresh_from_db()
    assert person.lifecycle_status == Person.LifecycleStatus.DEPARTED


@pytest.mark.django_db
def test_commander_eligibility_for_departed_person_is_handled(client, department_admin):
    actor, department, station = department_admin
    set_retention_policy(actor=actor, department=department, retention_period=timedelta(days=30))
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="46",
        first_name="Casey",
        last_name="Member",
    )
    offboard_person(actor=actor, person=person)
    client.force_login(actor)
    response = client.post(
        reverse("personnel-eligibility", args=(department.id, person.id, "grant"))
    )

    assert response.status_code == 200
    assert "Only active personnel" in response.context["error"]


@pytest.mark.django_db
def test_valid_second_change_while_dirty_coalesces_and_builds_latest(department_admin):
    actor, department, station = department_admin
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="47",
        first_name="Riley",
        last_name="Member",
    )
    scope = DatasetScopeState.objects.get(
        department=department, station=station, dataset_type_code="station_personnel"
    )
    assert scope.source_revision == 1

    # Change A: make the person commander-eligible.
    set_commander_eligibility(actor=actor, person=person, eligible=True)
    scope.refresh_from_db()
    assert scope.source_revision == 2

    # Change B: a second valid change on the same scope (now ineligible again),
    # before any build runs.
    set_commander_eligibility(actor=actor, person=person, eligible=False)
    scope.refresh_from_db()
    assert scope.source_revision == 3

    jobs = PublicationJob.objects.filter(department=department, station=station)
    assert jobs.count() == 1
    job = jobs.get()
    assert job.status == PublicationJob.Status.PENDING
    assert job.source_revision == 3

    PublicationJob.objects.filter(pk=job.pk).update(
        not_before=timezone.now() - timedelta(seconds=1)
    )
    claimed = claim_next_job()
    assert claimed is not None
    assert claimed.source_revision == 3
    assert claimed.build_publication is not None
    assert claimed.build_publication.source_revision == 3
    assert claimed.build_publication.status == DatasetPublication.Status.BUILDING
    assert (
        PublicationJob.objects.filter(
            department=department,
            station=station,
            status__in=(PublicationJob.Status.PENDING, PublicationJob.Status.RUNNING),
        ).count()
        == 1
    )

    # The build is anchored to the latest scope state: the summary reflects change
    # B (ineligible) rather than the stale state A (eligible).
    definition = get_dataset_definition("station_personnel")
    summary = build_summary(
        definition=definition,
        department=department,
        station=station,
        source_revision=claimed.source_revision,
    )
    assert summary["source_revision"] == 3
    assert summary["commander_eligible_count"] == 0


def test_explicit_eligibility_confirmation_and_recipient_authorization(department_admin):
    actor, department, station = department_admin
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="48",
        first_name="Quinn",
        last_name="Member",
        incident_commander_email="cmd@example.test",
    )
    client = Client(enforce_csrf_checks=True)
    client.force_login(actor)
    detail = reverse("personnel-detail", args=(department.id, person.id))
    scope = DatasetScopeState.objects.get(department=department, station=station)
    original_revision = scope.source_revision
    for intent, eligible, text in (
        ("grant", True, b"If a permitted email address is configured"),
        ("remove", False, b"This person will no longer be eligible to receive incident reports."),
        ("grant", True, b"Grant commander eligibility to this person?"),
    ):
        url = reverse("personnel-eligibility", args=(department.id, person.id, intent))
        for confirmation in (client.get(url), client.get(url, HTTP_HX_REQUEST="true")):
            assert confirmation.status_code == 200 and text in confirmation.content
            assert b"Cancel" in confirmation.content
            if intent == "remove":
                assert b"btn btn-danger" in confirmation.content
        assert client.post(url).status_code == 403
        person.refresh_from_db()
        assert person.incident_commander_eligible is not eligible
        token = client.cookies["csrftoken"].value
        response = client.post(url, {"csrfmiddlewaretoken": token}, HTTP_HX_REQUEST="true")
        assert response.status_code == 204 and response["HX-Redirect"] == detail
        person.refresh_from_db()
        assert person.incident_commander_eligible is eligible
        assert person.incident_commander_email == "cmd@example.test"
        if eligible:
            recipient = resolve_report_recipient(
                department=department, recipient_personnel_id=person.id
            )
            assert recipient.email == "cmd@example.test"
        else:
            with pytest.raises(ReportRecipientError, match="recipient_not_authorized"):
                resolve_report_recipient(department=department, recipient_personnel_id=person.id)
    scope.refresh_from_db()
    assert scope.source_revision == original_revision + 3
    assert (
        AuditEvent.objects.filter(
            actor_user=actor,
            action="personnel.commander_eligibility_changed",
            target_uuid=person.id,
        ).count()
        == 3
    )


@pytest.mark.parametrize(
    "state,message,visible_address",
    [
        ("eligible", b"set for report delivery.", b"person@example.test"),
        ("missing", b"No email address set for report delivery.", b""),
        ("disallowed", b"Email domain not permitted for report delivery.", b"person@example.test"),
        ("invalid", b"Email address is invalid.", b"invalid&lt;address"),
        ("ineligible", b"Not eligible for report delivery.", b""),
        ("inactive", b"Not eligible for report delivery.", b""),
    ],
)
def test_detail_cards_and_delivery_state(client, department_admin, state, message, visible_address):
    actor, department, station = department_admin
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="77",
        first_name="Casey",
        last_name="Member",
        incident_commander_eligible=state != "ineligible",
        incident_commander_email="" if state == "missing" else "person@example.test",
    )
    if state == "disallowed":
        set_department_recipient_policy(
            actor=actor,
            department=department,
            restriction_enabled=True,
            approved_domains=["other.test"],
        )
    elif state == "invalid":
        Person.objects.filter(pk=person.pk).update(incident_commander_email="invalid<address")
    elif state == "inactive":
        Person.objects.filter(pk=person.pk).update(
            active=False,
            lifecycle_status=Person.LifecycleStatus.DEPARTED,
            departed_at=timezone.now(),
        )
    client.force_login(actor)
    content = client.get(reverse("personnel-detail", args=(department.id, person.id))).content
    headings = [
        b"person-data-heading",
        b"station-assignments-heading",
        b"person-commander-heading",
        b"person-lifecycle-heading",
    ]
    positions = [
        content.index(b'<section class="card mb-4" aria-labelledby="' + heading + b'"')
        for heading in headings
    ]
    assert positions == sorted(positions)
    assert message in content
    if visible_address:
        assert content.count(visible_address) == 1
    else:
        assert b"person@example.test" not in content
    assert b"Edit Data" in content and b"Delete Data" in content
    assert b"Offboard" in content and b"Anonymize" in content
    assert b"Assignment history" not in content
    commander = content[positions[2] : positions[3]]
    assert b"<input" not in commander and b"Verify email" not in commander
    if state == "ineligible":
        assert b"Not commander eligible" in commander and b"Grant eligibility" in commander
    elif state == "inactive":
        assert b"Remove eligibility" not in commander
    else:
        assert b"Commander eligible" in commander and b"Remove eligibility" in commander


@pytest.mark.django_db
def test_permission_denied_is_not_converted_to_302(client, department_admin):
    actor, department, station = department_admin
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="49",
        first_name="Sam",
        last_name="Member",
    )
    station_admin = User.objects.create_user(
        "station@example.test", "Station Admin", "safe-password"
    )
    StationAdminAssignment.objects.create(
        user=station_admin,
        station=station,
        status=StationAdminAssignment.Status.ACTIVE,
        created_by=actor,
    )
    client.force_login(station_admin)
    response = client.post(
        reverse("personnel-edit", args=(department.id, person.id)),
        {"incident_commander_email": "cmd@example.test"},
    )
    assert response.status_code == 403
    assert response.status_code != 302


@pytest.mark.django_db
def test_offboard_success_message_only_on_success(client, department_admin):
    actor, department, station = department_admin
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="50",
        first_name="Riley",
        last_name="Member",
    )
    _login_with_reauth(client, actor)

    failed = client.post(reverse("personnel-offboard", args=(department.id, person.id)))
    failed_messages = _messages(failed)
    assert any("retention policy" in message.lower() for message in failed_messages)
    assert not any("offboarded" in message.lower() for message in failed_messages)

    set_retention_policy(actor=actor, department=department, retention_period=timedelta(days=30))
    succeeded = client.post(reverse("personnel-offboard", args=(department.id, person.id)))
    succeeded_messages = _messages(succeeded)
    assert any("offboarded" in message.lower() for message in succeeded_messages)


@pytest.mark.parametrize(
    ("assignment", "visible"),
    [
        ("home", True),
        ("temporary", True),
        ("expired", False),
        ("ended", False),
        ("future", False),
        ("other_station", False),
    ],
)
def test_station_personnel_visibility_uses_current_assignment(
    client, department_admin, assignment, visible
):
    actor, department, station = department_admin
    other_station = Station.objects.create(
        department=department, name="Station Two", short_code="TWO"
    )
    person = create_person(
        actor=actor,
        department=department,
        home_station=station if assignment == "home" else other_station,
        personnel_number="51",
        first_name="Avery",
        last_name="Member",
    )
    station_admin = User.objects.create_user(
        "station@example.test", "Station Admin", "safe-password"
    )
    StationAdminAssignment.objects.create(user=station_admin, station=station, created_by=actor)
    now = timezone.now()
    if assignment not in {"home", "other_station"}:
        PersonnelStationAssignment.objects.create(
            person=person,
            station=station,
            assignment_type=PersonnelStationAssignment.AssignmentType.TEMPORARY,
            valid_from=now + timedelta(hours=1 if assignment == "future" else -2),
            valid_until=now + timedelta(hours=-1 if assignment == "expired" else 2),
            ended_at=now if assignment == "ended" else None,
            ended_by=actor if assignment == "ended" else None,
            created_by=actor,
        )

    listing = reverse("personnel-list", args=(department.id,))
    detail = reverse("personnel-detail", args=(department.id, person.id))
    client.force_login(station_admin)
    response = client.get(listing)
    assert response.status_code == 200
    assert (person in response.context["people"]) is visible
    assert client.get(detail).status_code == (200 if visible else 404)

    edit = reverse("personnel-edit", args=(department.id, person.id))
    assert client.post(edit, {"first_name": "Changed"}).status_code == (403 if visible else 404)
    person.refresh_from_db()
    assert person.first_name == "Avery"

    client.force_login(actor)
    assert person in client.get(listing).context["people"]
    assert client.get(detail).status_code == 200


@pytest.mark.parametrize("role,status", [("foreign", 404), ("suspended", 404), ("revoked", 404)])
def test_email_and_eligibility_reject_inactive_or_foreign_authority(
    client, department_admin, role, status
):
    actor, department, station = department_admin
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="91",
        first_name="Alex",
        last_name="Member",
        incident_commander_email="person@example.test",
    )
    user = User.objects.create_user("other@example.test", "Other", "safe-password")
    if role == "foreign":
        foreign = Department.objects.create(name="Foreign", short_code="F", created_by=actor)
        DepartmentMembership.objects.create(user=user, department=foreign, created_by=actor)
    else:
        membership = DepartmentMembership.objects.create(
            user=user, department=department, created_by=actor
        )
        membership.status = role.upper()
        if role == "revoked":
            membership.revoked_at = timezone.now()
            membership.revoked_by = actor
        membership.save()
    client.force_login(user)
    edit = reverse("personnel-edit", args=(department.id, person.id))
    grant = reverse("personnel-eligibility", args=(department.id, person.id, "grant"))
    assert client.get(edit).status_code == status
    assert client.get(grant).status_code == status
    assert (
        client.post(
            edit,
            {
                "personnel_number": "91",
                "first_name": "Alex",
                "last_name": "Member",
                "incident_commander_email": "forged@example.test",
            },
        ).status_code
        == status
    )
    assert client.post(grant).status_code == status
    person.refresh_from_db()
    assert person.incident_commander_email == "person@example.test"
    assert not person.incident_commander_eligible


def test_departed_person_contact_cannot_be_edited(client, department_admin):
    actor, department, station = department_admin
    set_retention_policy(actor=actor, department=department, retention_period=timedelta(days=30))
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="92",
        first_name="Alex",
        last_name="Member",
        incident_commander_email="person@example.test",
    )
    offboard_person(actor=actor, person=person)
    client.force_login(actor)
    edit = reverse("personnel-edit", args=(department.id, person.id))
    response = client.post(
        edit,
        {
            "personnel_number": "92",
            "first_name": "Alex",
            "last_name": "Member",
            "incident_commander_email": "updated@example.test",
        },
    )
    assert response.status_code == 200
    assert "Only active personnel can be edited." in response.context["form"].non_field_errors()
    person.refresh_from_db()
    assert person.incident_commander_email is None
