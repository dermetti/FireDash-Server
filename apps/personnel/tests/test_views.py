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
from apps.authorization.models import DepartmentMembership, StationAdminAssignment
from apps.organizations.models import Department, Station
from apps.outbound_mail.recipients import ReportRecipientError, resolve_report_recipient
from apps.outbound_mail.services import set_department_recipient_policy
from apps.personnel.models import Person
from apps.personnel.services import (
    create_person,
    set_commander_eligibility,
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


def test_offboarding_requires_reauthentication_and_fresh_confirmation(client, department_admin):
    actor, department, station = department_admin
    person = create_person(
        actor=actor,
        department=department,
        home_station=station,
        first_name="Ada",
        last_name="Member",
    )
    client.force_login(actor)
    url = reverse("personnel-offboard", args=(department.id, person.id))
    token = client.get(url).context["token"]
    assert client.post(url, {"confirmation": token, "confirmed": "on"}).url.startswith(
        reverse("accounts-reauthenticate")
    )
    _login_with_reauth(client, actor)
    assert client.post(url, {"confirmation": token}).status_code == 409
    Person.objects.filter(pk=person.id).update(first_name="Changed")
    assert client.post(url, {"confirmation": token, "confirmed": "on"}).status_code == 409
    assert Person.objects.get(pk=person.id).first_name == "Changed"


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
    invalid = client.post(edit, payload | {"email": "bad"}, HTTP_HX_REQUEST="true")
    assert invalid.status_code == 200
    assert "email" in invalid.context["form"].errors
    assert invalid.context["form"]["email"].value() == "bad"
    person.refresh_from_db()
    assert person.email is None
    assert person.updated_at == original_updated_at

    for address, stored in (
        (" First@Example.TEST ", "first@example.test"),
        ("second@example.test", "second@example.test"),
        ("", None),
    ):
        response = client.post(edit, payload | {"email": address}, HTTP_HX_REQUEST="true")
        assert response.status_code == 204 and response["HX-Redirect"] == detail
        person.refresh_from_db()
        assert person.email == stored
        assert not person.incident_commander_eligible
        form = client.get(edit).context["form"]
        assert form["email"].value() == stored
        assert list(form.fields) == list(payload) + ["email"]
    scope.refresh_from_db()
    assert scope.source_revision == original_revision
    events = AuditEvent.objects.filter(
        action="personnel.updated", actor_user=actor, target_uuid=person.id
    )
    assert events.count() == 3
    assert all(not event.metadata for event in events)
    updated_at = person.updated_at
    assert client.post(edit, payload | {"email": ""}).status_code == 302
    person.refresh_from_db()
    scope.refresh_from_db()
    assert person.updated_at == updated_at
    assert scope.source_revision == original_revision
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
    for endpoint in ("email/", "verify-email/", "eligibility/", "delete/", "anonymize/"):
        assert client.get(detail + endpoint).status_code == 404
        assert client.post(detail + endpoint).status_code == 404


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
        email="cmd@example.test",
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
        assert person.email == "cmd@example.test"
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
        ("ineligible", b"Not eligible for report delivery.", b"person@example.test"),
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
        email="" if state == "missing" else "person@example.test",
    )
    if state == "disallowed":
        set_department_recipient_policy(
            actor=actor,
            department=department,
            restriction_enabled=True,
            approved_domains=["other.test"],
        )
    elif state == "invalid":
        Person.objects.filter(pk=person.pk).update(email="invalid<address")
    client.force_login(actor)
    content = client.get(reverse("personnel-detail", args=(department.id, person.id))).content
    headings = [
        b"person-data-heading",
        b"station-assignments-heading",
        b"person-commander-heading",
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
    assert b"Edit Data" in content and b"Delete Data" not in content
    assert "Endgültiges Ausscheiden".encode() in content and b"Anonymize" not in content
    assert b"Assignment history" not in content
    commander = content[positions[2] :]
    assert b"<input" not in commander and b"Verify email" not in commander
    if state == "ineligible":
        assert b"Not commander eligible" in commander and b"Grant eligibility" in commander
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
        {"email": "cmd@example.test"},
    )
    assert response.status_code == 403
    assert response.status_code != 302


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
        email="person@example.test",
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
                "email": "forged@example.test",
            },
        ).status_code
        == status
    )
    assert client.post(grant).status_code == status
    person.refresh_from_db()
    assert person.email == "person@example.test"
    assert not person.incident_commander_eligible


def test_technical_record_cannot_be_edited_or_granted_eligibility(client, department_admin):
    actor, department, _ = department_admin
    person = Person.objects.create(
        department=department,
        active=False,
        lifecycle_status=Person.LifecycleStatus.REMOVED,
    )
    client.force_login(actor)
    assert (
        client.post(reverse("personnel-edit", args=(department.id, person.id))).status_code == 404
    )
    assert (
        client.post(
            reverse("personnel-eligibility", args=(department.id, person.id, "grant"))
        ).status_code
        == 404
    )
    person.refresh_from_db()
    assert person.email is None and not person.incident_commander_eligible
