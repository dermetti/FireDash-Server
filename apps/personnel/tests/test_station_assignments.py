# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import StringIO
from threading import Barrier
from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import connections
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.assignments.models import PersonnelStationAssignment as Assignment
from apps.assignments.services import (
    AssignmentError,
    create_temporary_assignment,
    end_temporary_assignment,
    transfer_home,
)
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.organizations.models import Department, Station
from apps.personnel.models import Person
from apps.personnel.services import create_person, set_commander_eligibility, update_person
from apps.publications.builders import build_artifact, build_summary
from apps.publications.models import DatasetScopeState, PublicationJob
from apps.publications.registry import get_dataset_definition

HOME = Assignment.AssignmentType.HOME
TEMPORARY = Assignment.AssignmentType.TEMPORARY


@dataclass
class AssignmentScope:
    actor: User
    department: Department
    person: Person
    home: Assignment
    receiving: Station
    third: Station

    def url(self, route, *extra):
        return reverse(f"personnel-{route}", args=(self.department.id, self.person.id, *extra))


@pytest.fixture
def scope(db):
    actor = User.objects.create_user("f11-admin@example.test", "Admin")
    department = Department.objects.create(
        name="Personnel", short_code="PER", created_by=actor, timezone="Europe/Lisbon"
    )
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    home_station = Station.objects.create(department=department, name="Home", short_code="HME")
    receiving = Station.objects.create(department=department, name="Receiving", short_code="RCV")
    third = Station.objects.create(department=department, name="Third", short_code="THD")
    person = create_person(
        actor=actor,
        department=department,
        home_station=home_station,
        personnel_number="10042",
        first_name="Ada",
        last_name="Lovelace",
        incident_commander_eligible=True,
        incident_commander_email="commander@example.test",
    )
    return AssignmentScope(
        actor, department, person, person.station_assignments.get(), receiving, third
    )


def _revisions(scope):
    return dict(
        DatasetScopeState.objects.filter(
            department=scope.department, dataset_type_code="station_personnel"
        ).values_list("station_id", "source_revision")
    )


def _mutation_state(scope):
    return (
        _revisions(scope),
        AuditEvent.objects.count(),
        list(PublicationJob.objects.order_by("id").values()),
        list(scope.person.station_assignments.order_by("id").values()),
    )


def _temporary(scope, station=None, *, expiry=None):
    return create_temporary_assignment(
        actor=scope.actor,
        person=scope.person,
        station=station or scope.receiving,
        valid_until=expiry or timezone.now() + timedelta(days=1),
        reason="  Coverage  ",
    )


def _legacy_temporary(scope, station, start, end):
    return scope.person.station_assignments.create(
        station=station,
        assignment_type=TEMPORARY,
        valid_from=start,
        valid_until=end,
        created_by=scope.actor,
    )


def _published_people(scope, station):
    return json.loads(
        build_artifact(
            definition=get_dataset_definition("station_personnel"),
            department=scope.department,
            station=station,
            source_revision=1,
        )
    )["people"]


def test_transfer_preserves_person_and_temporary_membership_and_dirties_both_stations(scope):
    unrelated = _temporary(scope, scope.third)
    original_person = Person.objects.filter(pk=scope.person.pk).values().get()
    revisions = _revisions(scope)
    before = timezone.now()
    new_home = transfer_home(
        actor=scope.actor,
        person=scope.person,
        station=scope.receiving,
        expected_home_id=scope.home.id,
    )
    scope.home.refresh_from_db()
    unrelated.refresh_from_db()
    assert before <= new_home.valid_from <= timezone.now()
    assert scope.home.valid_until == new_home.valid_from
    assert scope.home.ended_at == new_home.valid_from
    assert scope.home.ended_by == scope.actor
    assert scope.home.station != new_home.station
    assert scope.person.station_assignments.get(assignment_type=HOME, ended_at=None) == new_home
    assert unrelated.ended_at is None
    assert Person.objects.filter(pk=scope.person.pk).values().get() == original_person
    assert _revisions(scope) == revisions | {
        scope.home.station_id: revisions[scope.home.station_id] + 1,
        scope.receiving.id: 1,
    }
    queued_stations = set(
        PublicationJob.objects.filter(
            department=scope.department,
            dataset_type_code="station_personnel",
            station__in=(scope.home.station, scope.receiving),
        ).values_list("station_id", flat=True)
    )
    assert queued_stations == {scope.home.station_id, scope.receiving.id}
    event = AuditEvent.objects.get(
        action="personnel.home_station_transferred", target_uuid=scope.person.id
    )
    assert event.actor_user == scope.actor and event.station == scope.receiving
    assert _published_people(scope, scope.home.station) == []
    expected = [
        {
            "id": str(scope.person.pk),
            "display_name": "Ada Lovelace",
            "incident_commander_eligible": True,
            "commander_email": "commander@example.test",
        }
    ]
    assert _published_people(scope, scope.receiving) == expected
    assert _published_people(scope, scope.third) == expected


def test_temporary_overlap_and_expiry_preserve_valid_membership(scope):
    now = timezone.now()
    expired = _legacy_temporary(scope, scope.receiving, now - timedelta(days=1), now)
    assert _published_people(scope, scope.receiving) == []
    temporary = _temporary(scope)
    other = _temporary(scope, scope.third)
    scheduled = _legacy_temporary(
        scope, scope.receiving, now + timedelta(hours=2), now + timedelta(days=2)
    )
    assert temporary.reason == "Coverage"
    assert len(_published_people(scope, scope.home.station)) == 1
    assert len(_published_people(scope, scope.receiving)) == 1
    state = _mutation_state(scope)
    with pytest.raises(AssignmentError, match="conflicting temporary"):
        _temporary(scope)
    with pytest.raises(AssignmentError, match="Resolve the temporary"):
        transfer_home(actor=scope.actor, person=scope.person, station=scope.receiving)
    with pytest.raises(AssignmentError, match="other than the current home"):
        _temporary(scope, scope.home.station)
    with pytest.raises(AssignmentError, match="already has this home"):
        transfer_home(actor=scope.actor, person=scope.person, station=scope.home.station)
    with pytest.raises(AssignmentError, match="expired assignments"):
        end_temporary_assignment(assignment=temporary)
    assert _mutation_state(scope) == state

    assert end_temporary_assignment(assignment=temporary, actor=scope.actor)
    assert _revisions(scope)[scope.receiving.id] == state[0][scope.receiving.id] + 1
    assert _published_people(scope, scope.receiving) == []
    assert len(_published_people(scope, scope.third)) == 1
    assert len(_published_people(scope, scope.home.station)) == 1
    state = _mutation_state(scope)
    assert not end_temporary_assignment(assignment=temporary, actor=scope.actor)
    outsider = User.objects.create_user("unrelated@example.test", "Unrelated")
    with pytest.raises(PermissionDenied):
        end_temporary_assignment(assignment=temporary, actor=outsider)
    with pytest.raises(AssignmentError, match="conflicting temporary"):
        _temporary(scope)
    with pytest.raises(AssignmentError, match="Resolve the temporary"):
        transfer_home(actor=scope.actor, person=scope.person, station=scope.receiving)
    assert _mutation_state(scope) == state
    assert _temporary(scope, expiry=scheduled.valid_from).valid_until == scheduled.valid_from

    call_command("expire_temporary_assignments", stdout=StringIO())
    expired.refresh_from_db()
    assert expired.ended_at is not None and expired.ended_by_id is None
    assert (
        AuditEvent.objects.filter(
            action="personnel.temporary_assignment_expired", target_uuid=expired.id
        ).count()
        == 1
    )
    assert len(_published_people(scope, scope.receiving)) == 1
    other.refresh_from_db()
    assert other.ended_at is None
    state = _mutation_state(scope)
    call_command("expire_temporary_assignments", stdout=StringIO())
    assert _mutation_state(scope) == state


def test_legacy_overlaps_publish_unique_ordered_people_and_keep_remaining_membership(scope):
    temporary = _temporary(scope)
    now = timezone.now()
    overlap = _legacy_temporary(
        scope, scope.receiving, now - timedelta(minutes=5), now + timedelta(minutes=5)
    )
    second = create_person(
        actor=scope.actor,
        department=scope.department,
        home_station=scope.receiving,
        first_name="Grace",
        last_name="Hopper",
        personnel_number="10043",
        incident_commander_eligible=True,
        incident_commander_email="another@example.test",
    )
    people = _published_people(scope, scope.receiving)
    assert [row["id"] for row in people] == sorted((str(scope.person.pk), str(second.pk)))
    assert next(row for row in people if row["id"] == str(second.pk))["commander_email"] == (
        "another@example.test"
    )
    summary = build_summary(
        definition=get_dataset_definition("station_personnel"),
        department=scope.department,
        station=scope.receiving,
        source_revision=1,
    )
    assert summary["person_count"] == 2
    assert summary["commander_eligible_count"] == 2
    assert summary["verified_commander_email_count"] == 2

    assert end_temporary_assignment(assignment=temporary, actor=scope.actor)
    assert _published_people(scope, scope.receiving) == people
    Assignment.objects.filter(pk=overlap.pk).update(valid_until=timezone.now())
    assert [row["id"] for row in _published_people(scope, scope.receiving)] == [str(second.pk)]
    revisions = _revisions(scope)
    call_command("expire_temporary_assignments", stdout=StringIO())
    assert _revisions(scope)[scope.receiving.id] == revisions[scope.receiving.id] + 1
    assert [row["id"] for row in _published_people(scope, scope.receiving)] == [str(second.pk)]


@pytest.mark.parametrize("operation", ["transfer", "temporary", "end"])
@pytest.mark.django_db(transaction=True)
def test_concurrent_submissions_only_mutate_once(scope, operation):
    barrier = Barrier(2)
    temporary = _temporary(scope) if operation == "end" else None
    before = _revisions(scope)

    def submit(station, expiry):
        try:
            barrier.wait(timeout=10)
            if operation == "transfer":
                transfer_home(
                    actor=scope.actor,
                    person=scope.person,
                    station=station,
                    expected_home_id=scope.home.id,
                )
            elif temporary:
                return end_temporary_assignment(assignment=temporary, actor=scope.actor)
            else:
                create_temporary_assignment(
                    actor=scope.actor, person=scope.person, station=station, valid_until=expiry
                )
            return True
        except AssignmentError as error:
            assert ("has changed" if operation == "transfer" else "conflicting temporary") in str(
                error
            )
            return False
        finally:
            connections.close_all()

    expiry = timezone.now() + timedelta(hours=1)
    second_target = scope.third if operation == "transfer" else scope.receiving
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(submit, scope.receiving, expiry)
        second = pool.submit(submit, second_target, expiry)
        assert sorted((first.result(timeout=15), second.result(timeout=15))) == [False, True]

    action = {
        "transfer": "home_station_transferred",
        "temporary": "temporary_assignment_created",
        "end": "temporary_assignment_ended",
    }[operation]
    assert AuditEvent.objects.filter(action=f"personnel.{action}").count() == 1
    home = scope.person.station_assignments.get(assignment_type=HOME, ended_at=None)
    if operation == "transfer":
        assert _revisions(scope) == before | {
            scope.home.station_id: before[scope.home.station_id] + 1,
            home.station_id: 1,
        }
    else:
        assert home == scope.home
        assert _revisions(scope) == before | {
            scope.receiving.id: before.get(scope.receiving.id, 0) + 1
        }
    assert scope.person.station_assignments.count() == 2


def test_portal_transfer_stale_form_choices_and_home_filter(client, scope):
    client.force_login(scope.actor)
    inactive, retired, foreign = _unavailable_stations(scope)
    transfer_url = scope.url("transfer-home")
    detail_url = scope.url("detail")
    state = _mutation_state(scope)
    dialog = client.get(transfer_url, HTTP_HX_REQUEST="true")
    assert dialog.context["home"] == scope.home
    assert dialog.context["detail_url"] == detail_url
    assert set(dialog.context["form"].fields["station"].queryset) == {scope.receiving, scope.third}
    assert not dialog.context["form"].initial.get("station")
    assert dialog.context["form"].initial["expected_home_id"] == scope.home.id

    for station in (inactive, retired, foreign, scope.home.station):
        response = client.post(
            transfer_url, {"station": station.id, "expected_home_id": scope.home.id}
        )
        assert "station" in response.context["form"].errors
    malformed = client.post(transfer_url, {"station": scope.receiving.id})
    assert "expected_home_id" in malformed.context["form"].errors
    assert _mutation_state(scope) == state

    response = client.post(
        transfer_url,
        {"station": scope.receiving.id, "expected_home_id": scope.home.id},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 204 and response["HX-Redirect"] == detail_url
    detail = client.get(detail_url)
    assert detail.context["current_home"].station == scope.receiving
    scope.home.refresh_from_db()
    assert scope.home.ended_at is not None
    assert b"Assignment history" not in detail.content
    list_url = reverse("personnel-list", args=[scope.department.id])
    people = client.get(list_url, {"home_station": scope.receiving.id}, HTTP_HX_REQUEST="true")
    assert people.context["people"][0].current_home == scope.receiving
    assert not list(client.get(list_url, {"home_station": scope.home.station_id}).context["people"])

    state = _mutation_state(scope)
    for target in (scope.receiving, scope.third):
        stale = client.post(transfer_url, {"station": target.id, "expected_home_id": scope.home.id})
        assert "home assignment has changed" in str(stale.context["form"].non_field_errors())
    assert _mutation_state(scope) == state


def _unavailable_stations(scope):
    inactive = Station.objects.create(
        department=scope.department, name="Inactive", short_code="INA", active=False
    )
    retired = Station.objects.create(
        department=scope.department,
        name="Retired",
        short_code="RET",
        active=False,
        retired_at=timezone.now(),
    )
    other_department = Department.objects.create(
        name="Foreign", short_code="FOR", created_by=scope.actor
    )
    foreign = Station.objects.create(department=other_department, name="Foreign", short_code="FOR")
    return inactive, retired, foreign


def test_services_reject_unavailable_targets_and_invalid_expiry(scope):
    unavailable = _unavailable_stations(scope)
    state = _mutation_state(scope)
    for station in unavailable:
        with pytest.raises(AssignmentError, match="active station"):
            transfer_home(actor=scope.actor, person=scope.person, station=station)
        with pytest.raises(AssignmentError, match="active station"):
            _temporary(scope, station)
    for expiry in (timezone.now(), datetime(2035, 1, 1)):
        with pytest.raises(AssignmentError, match="future expiry"):
            create_temporary_assignment(
                actor=scope.actor, person=scope.person, station=scope.receiving, valid_until=expiry
            )
    assert _mutation_state(scope) == state


def test_portal_temporary_expiry_validation_detail_and_fallback(client, scope):
    client.force_login(scope.actor)
    unavailable = _unavailable_stations(scope)
    # The department timezone is Lisbon. On 2035-07-01 it is an hour ahead of UTC.
    valid = {
        "station": scope.receiving.id,
        "valid_until": "2035-07-01T10:30",
        "reason": "Entered reason",
    }
    add_url = scope.url("add-temporary-assignment")
    state = _mutation_state(scope)
    dialog = client.get(add_url)
    assert dialog.templates[0].name == "personnel/assignment_action.html"
    assert dialog.context["form"].fields["valid_until"].help_text.endswith("Europe/Lisbon")
    assert set(dialog.context["form"].fields["station"].queryset) == {scope.receiving, scope.third}

    for invalid_time in (
        "",
        "2000-07-01T10:30",
        "2035-07-01T10:30+02:00",
        "2035-03-25T01:30",
        "2035-10-28T01:30",
    ):
        invalid = client.post(
            add_url, valid | {"valid_until": invalid_time}, HTTP_HX_REQUEST="true"
        )
        assert (
            invalid.status_code == 200
            and invalid.templates[0].name == "personnel/_assignment_modal.html"
        )
        assert "valid_until" in invalid.context["form"].errors
        assert invalid.context["form"]["reason"].value() == valid["reason"]
        if invalid_time in ("2035-03-25T01:30", "2035-10-28T01:30"):
            assert (
                invalid.context["form"].errors.as_data()["valid_until"][0].code
                == "ambiguous_timezone"
            )
    for station in (*unavailable, scope.home.station):
        invalid = client.post(add_url, valid | {"station": station.id})
        assert "station" in invalid.context["form"].errors
    too_long = client.post(add_url, valid | {"reason": "a" * 513})
    assert "reason" in too_long.context["form"].errors
    assert _mutation_state(scope) == state

    detail_url = scope.url("detail")
    response = client.post(add_url, valid)
    assert response.status_code == 302 and response["Location"] == detail_url
    temporary = scope.person.station_assignments.get(assignment_type=TEMPORARY)
    assert temporary.valid_until == datetime(2035, 7, 1, 9, 30, tzinfo=UTC)
    assert temporary.reason == valid["reason"]
    other = client.post(add_url, valid | {"station": scope.third.id}, HTTP_HX_REQUEST="true")
    assert other.status_code == 204 and other["HX-Redirect"] == detail_url
    detail = client.get(detail_url)
    assert detail.context["current_home"] == scope.home
    assert len(list(detail.context["temporary_assignments"])) == 2

    end_url = scope.url("end-temporary-assignment", temporary.id)
    state = _mutation_state(scope)
    assert client.get(end_url).context["assignment"] == temporary
    assert client.get(end_url, HTTP_HX_REQUEST="true").context["detail_url"] == detail_url
    assert set(client.get(add_url).context["form"].fields["station"].queryset) == set()
    assert "station" in client.post(add_url, valid).context["form"].errors
    assert _mutation_state(scope) == state

    response = client.post(end_url, HTTP_HX_REQUEST="true")
    assert response.status_code == 204 and response["HX-Redirect"] == detail_url
    detail = client.get(detail_url)
    assert detail.context["current_home"] == scope.home
    assert detail.context["temporary_assignments"].get().station == scope.third
    temporary.refresh_from_db()
    assert temporary.ended_at is not None
    assert b"Assignment history" not in detail.content
    state = _mutation_state(scope)
    assert client.post(end_url).context["error"]
    assert _mutation_state(scope) == state


@pytest.mark.parametrize(
    "state", [Person.LifecycleStatus.DEPARTED, Person.LifecycleStatus.ANONYMIZED]
)
def test_inactive_person_cannot_change_assignments(client, scope, state):
    temporary = _temporary(scope)
    person = scope.person
    Person.objects.filter(pk=person.pk).update(
        active=False,
        lifecycle_status=state,
        departed_at=timezone.now() if state == Person.LifecycleStatus.DEPARTED else None,
        anonymized_at=timezone.now() if state == Person.LifecycleStatus.ANONYMIZED else None,
    )
    client.force_login(scope.actor)
    before = _mutation_state(scope)
    for route in (
        scope.url("transfer-home"),
        scope.url("add-temporary-assignment"),
        scope.url("end-temporary-assignment", temporary.id),
    ):
        assert client.get(route).context["error"]
        assert client.post(route).context["error"]
    with pytest.raises(AssignmentError, match="Only active personnel"):
        _temporary(scope, scope.third)
    with pytest.raises(AssignmentError, match="Only active personnel"):
        transfer_home(actor=scope.actor, person=person, station=scope.third)
    with pytest.raises(AssignmentError, match="active personnel"):
        end_temporary_assignment(assignment=temporary, actor=scope.actor)
    assert _mutation_state(scope) == before


@pytest.mark.parametrize("ambiguous", [False, True])
def test_legacy_home_integrity_fails_safely(client, scope, ambiguous):
    if ambiguous:
        now = timezone.now()
        scope.person.station_assignments.create(
            station=scope.third,
            assignment_type=HOME,
            valid_from=now - timedelta(minutes=5),
            valid_until=now + timedelta(minutes=5),
            created_by=scope.actor,
        )
    else:
        Assignment.objects.filter(pk=scope.home.pk).update(ended_at=timezone.now())
    client.force_login(scope.actor)
    detail = client.get(scope.url("detail"))
    error = "conflicting home" if ambiguous else "no current home"
    assert detail.context["current_home"] is None and error in detail.context["home_error"]
    before = _mutation_state(scope)
    with pytest.raises(AssignmentError, match=error):
        transfer_home(actor=scope.actor, person=scope.person, station=scope.receiving)
    with pytest.raises(AssignmentError, match=error):
        _temporary(scope)
    assert _mutation_state(scope) == before


def test_assignment_authority_csrf_and_forged_ids(client, scope):
    temporary = _temporary(scope)
    station_admin = User.objects.create_user("f11-station@example.test", "Station")
    StationAdminAssignment.objects.create(
        user=station_admin, station=scope.home.station, created_by=scope.actor
    )
    system_admin = User.objects.create_user("f11-system@example.test", "System")
    SystemRole.objects.create(user=system_admin, created_by=scope.actor)
    other_department = Department.objects.create(
        name="Other", short_code="OTH", created_by=scope.actor
    )
    unrelated = User.objects.create_user("f11-other@example.test", "Other")
    DepartmentMembership.objects.create(
        user=unrelated, department=other_department, created_by=scope.actor
    )
    suspended = User.objects.create_user("f11-suspended@example.test", "Suspended")
    DepartmentMembership.objects.create(
        user=suspended,
        department=scope.department,
        created_by=scope.actor,
        status=DepartmentMembership.Status.SUSPENDED,
        suspended_at=timezone.now(),
        suspended_by=scope.actor,
    )
    revoked = User.objects.create_user("f11-revoked@example.test", "Revoked")
    DepartmentMembership.objects.create(
        user=revoked,
        department=scope.department,
        created_by=scope.actor,
        status=DepartmentMembership.Status.REVOKED,
        revoked_at=timezone.now(),
        revoked_by=scope.actor,
    )
    sibling = create_person(
        actor=scope.actor,
        department=scope.department,
        home_station=scope.home.station,
        first_name="Other",
        last_name="Person",
        personnel_number="10043",
    )
    sibling_temp = create_temporary_assignment(
        actor=scope.actor,
        person=sibling,
        station=scope.third,
        valid_until=timezone.now() + timedelta(days=1),
    )
    routes = [
        scope.url("transfer-home"),
        scope.url("add-temporary-assignment"),
        scope.url("end-temporary-assignment", temporary.id),
    ]
    state = _mutation_state(scope)
    for route in routes:
        assert client.get(route).status_code == 302
        assert client.post(route).status_code == 302
    assert _mutation_state(scope) == state
    for actor in (station_admin, system_admin, unrelated, suspended, revoked):
        client.force_login(actor)
        state = _mutation_state(scope)
        for route in routes:
            assert client.get(route).status_code in (403, 404)
            assert client.post(route).status_code in (403, 404)
        assert _mutation_state(scope) == state

    client.force_login(station_admin)
    detail = client.get(scope.url("detail"))
    assert detail.status_code == 200
    assert "assignment_history" not in detail.context
    assert scope.receiving.name.encode() not in detail.content
    client.force_login(scope.actor)
    state = _mutation_state(scope)
    for forged in (scope.home.id, sibling_temp.id, uuid4()):
        route = scope.url("end-temporary-assignment", forged)
        assert client.get(route).status_code == 404
        assert client.post(route).status_code == 404
    foreign_path = reverse("personnel-transfer-home", args=(other_department.id, scope.person.id))
    assert client.get(foreign_path).status_code == 404
    assert client.post(foreign_path).status_code == 404
    assert _mutation_state(scope) == state

    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(scope.actor)
    state = _mutation_state(scope)
    for route in routes:
        assert csrf_client.get(route).status_code == 200
        assert csrf_client.post(route, HTTP_HX_REQUEST="true").status_code == 403
    assert _mutation_state(scope) == state
    token = csrf_client.cookies["csrftoken"].value
    assert csrf_client.post(routes[-1], {"csrfmiddlewaretoken": token}).status_code == 302


def test_filtered_list_paginates_with_assignment_context(client, scope, monkeypatch):
    monkeypatch.setattr("apps.personnel.views.PERSONNEL_LIST_PAGE_SIZE", 1)
    _temporary(scope)
    now = timezone.now()
    _legacy_temporary(scope, scope.third, now - timedelta(days=1), now)
    second = create_person(
        actor=scope.actor,
        department=scope.department,
        home_station=scope.home.station,
        first_name="Alice",
        last_name="Second",
        personnel_number="10043",
    )
    client.force_login(scope.actor)
    route = reverse("personnel-list", args=(scope.department.id,))
    filters = {"q": "1004", "home_station": scope.home.station_id}
    response = client.get(route, filters, HTTP_HX_REQUEST="true")
    assert response.templates[0].name == "personnel/_person_results.html"
    assert response.context["page"].has_next()
    assert response.context["total_count"] == 2
    assert "q=1004" in response.context["page_query"]
    assert f"home_station={scope.home.station_id}" in response.context["page_query"]
    first_person = response.context["people"][0]
    assert first_person == scope.person
    assert first_person.current_home == scope.home.station
    assert first_person.temporary_assignment_count == 1
    response = client.get(route, filters | {"page": 2}, HTTP_HX_REQUEST="true")
    assert response.context["page"].has_previous()
    assert list(response.context["people"]) == [second]
    assert response.context["people"][0].temporary_assignment_count == 0


def test_expired_history_stays_in_database_but_off_detail_page(client, scope):
    now = timezone.now()
    for hours in range(1, 23):
        _legacy_temporary(
            scope, scope.receiving, now - timedelta(hours=hours + 1), now - timedelta(hours=hours)
        )
    history = scope.person.station_assignments.filter(assignment_type=TEMPORARY)
    expiries = dict(history.values_list("pk", "valid_until"))
    assert len(expiries) == 22
    client.force_login(scope.actor)
    for after_cleanup in (False, True):
        if after_cleanup:
            call_command("expire_temporary_assignments", stdout=StringIO())
            assert history.filter(ended_at__isnull=False).count() == len(expiries)
            assert all(
                ended_at >= expiries[pk] for pk, ended_at in history.values_list("pk", "ended_at")
            )
        detail = client.get(scope.url("detail"))
        assert b"Assignment history" not in detail.content
        assert "assignment_history" not in detail.context
        assert list(detail.context["temporary_assignments"]) == []
        assert dict(history.values_list("pk", "valid_until")) == expiries


def test_contact_and_commander_changes_refresh_home_and_temporary_publications(scope):
    _temporary(scope)
    before = _revisions(scope)
    stations = (scope.home.station, scope.receiving)
    person = update_person(
        actor=scope.actor,
        person=scope.person,
        personnel_number=scope.person.personnel_number,
        first_name=scope.person.first_name or "",
        last_name=scope.person.last_name or "",
        incident_commander_email="changed@example.test",
    )
    after_email = _revisions(scope)
    assert after_email == {station_id: revision + 1 for station_id, revision in before.items()}
    for station in stations:
        assert _published_people(scope, station)[0]["commander_email"] == "changed@example.test"

    person = set_commander_eligibility(actor=scope.actor, person=person, eligible=False)
    assert person.incident_commander_email == "changed@example.test"
    assert _revisions(scope) == {
        station_id: revision + 1 for station_id, revision in after_email.items()
    }
    for station in stations:
        row = _published_people(scope, station)[0]
        assert row["incident_commander_eligible"] is False
        assert row["commander_email"] is None
