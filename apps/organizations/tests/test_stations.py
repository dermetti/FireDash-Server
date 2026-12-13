# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment
from apps.organizations.models import Department, Station
from apps.organizations.services import (
    activate_station,
    create_station,
    deactivate_station,
    retire_station,
    update_station,
)


@pytest.fixture
def department_admin():
    actor = User.objects.create_user("admin@example.test", "Department Admin", "safe-password")
    department = Department.objects.create(name="Department", short_code="DEP", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    return actor, department


@pytest.mark.django_db
def test_create_station_uses_validated_active_value_and_records_audit_event(department_admin):
    actor, department = department_admin

    active_station = create_station(
        actor=actor, department=department, name="Active", short_code="ACT", active=True
    )
    inactive_station = create_station(
        actor=actor, department=department, name="Inactive", short_code="INA", active=False
    )

    assert active_station.active is True
    assert inactive_station.active is False
    assert active_station.department_id == department.id
    assert inactive_station.department_id == department.id
    assert AuditEvent.objects.filter(
        action="organization.station_created", actor_user=actor, target_uuid=active_station.id
    ).exists()
    assert AuditEvent.objects.filter(
        action="organization.station_created", actor_user=actor, target_uuid=inactive_station.id
    ).exists()


@pytest.mark.django_db
def test_create_station_defaults_to_active_and_denies_unscoped_actor(department_admin):
    actor, department = department_admin
    default_station = create_station(
        actor=actor, department=department, name="Default", short_code="DEF"
    )
    outsider = User.objects.create_user("outsider@example.test", "Outsider", "safe-password")

    assert default_station.active is True
    with pytest.raises(PermissionDenied, match="Department administrator scope"):
        create_station(actor=outsider, department=department, name="Denied", short_code="NO")


@pytest.mark.django_db
def test_station_forms_persist_submitted_fields_and_active_state(client, department_admin):
    actor, department = department_admin
    client.force_login(actor)

    response = client.post(
        reverse("portal-stations", args=(department.id,)),
        {
            "name": " North Station ",
            "short_code": " NOR ",
            "street": " Main Street ",
            "house_number": "12A",
            "postal_code": "12345",
            "city": "Springfield",
        },
    )

    assert response.status_code == 302
    list_response = client.get(response.url)
    assert b"Station created successfully." in list_response.content
    station = department.stations.get(short_code="NOR")
    assert (station.name, station.street, station.city, station.active) == (
        "North Station",
        "Main Street",
        "Springfield",
        True,
    )
    assert station in list_response.context["stations"]
    assert AuditEvent.objects.filter(
        action="organization.station_created", station=station
    ).exists()

    session = client.session
    session["recent_reauthentication_at"] = timezone.now().timestamp()
    session.save()
    assert client.post(reverse("portal-station-deactivate", args=[station.id])).status_code == 302

    response = client.post(
        reverse("portal-station-manage", args=(station.id,)),
        {
            "action": "station",
            "name": "North Updated",
            "short_code": "NUP",
            "street": "Second Street",
            "house_number": "14",
            "postal_code": "54321",
            "city": "Shelbyville",
            "active": "on",
        },
    )

    assert response.status_code == 302
    station.refresh_from_db()
    assert (station.name, station.short_code, station.city, station.active) == (
        "North Updated",
        "NUP",
        "Shelbyville",
        False,
    )
    assert client.post(reverse("portal-station-activate", args=[station.id])).status_code == 302
    station.refresh_from_db()
    assert station.lifecycle_state == Station.LifecycleState.ACTIVE


@pytest.mark.django_db
def test_creation_ignores_lifecycle_payload_and_preserves_invalid_submission(
    client, department_admin
):
    actor, department = department_admin
    client.force_login(actor)
    url = reverse("portal-stations", args=[department.pk])
    data = {"name": "New", "short_code": "NEW", "active": "false", "retired_at": "2026-03-01"}
    invalid = client.post(url, data | {"short_code": "", "city": "Preserved city"})
    assert invalid.context["form"].errors["short_code"]
    assert invalid.context["form"]["city"].value() == "Preserved city"
    assert not department.stations.exists()
    assert client.post(url, data).status_code == 302
    assert department.stations.get().lifecycle_state == Station.LifecycleState.ACTIVE


@pytest.mark.django_db
@pytest.mark.parametrize("initially_active", [True, False])
def test_retirement_is_terminal_and_retains_creation_audit(department_admin, initially_active):
    from apps.assignments.services import AssignmentError

    actor, department = department_admin
    station = create_station(
        actor=actor, department=department, name="Old", short_code="OLD", active=initially_active
    )
    retired = retire_station(actor=actor, station=station)
    assert retired.pk == station.pk
    assert retired.lifecycle_state == Station.LifecycleState.RETIRED
    assert retired.retired_at is not None
    for service in (activate_station, deactivate_station, retire_station):
        with pytest.raises(AssignmentError, match="permanently retired"):
            service(actor=actor, station=station)
    with pytest.raises(AssignmentError, match="cannot be edited"):
        update_station(actor=actor, station=station, name="Changed", short_code="NEW")
    station.refresh_from_db()
    assert station.retired_at == retired.retired_at
    events = AuditEvent.objects.filter(station=station).order_by("timestamp")
    assert list(events.values_list("action", flat=True)) == [
        "organization.station_created",
        "organization.station_retired",
    ]
    assert events.get(action="organization.station_retired").metadata["new_state"] == "RETIRED"


@pytest.mark.django_db
def test_station_authority_and_legacy_dependencies(department_admin):
    from apps.assignments.services import AssignmentError
    from apps.authorization.services import revoke_station_admin

    actor, department = department_admin
    station = create_station(actor=actor, department=department, name="Legacy", short_code="LEG")
    outsider = User.objects.create_user("station@admin.test", "Station", "test-password")
    assignment = StationAdminAssignment.objects.create(
        station=station, user=outsider, created_by=actor
    )
    for service in (activate_station, deactivate_station, retire_station):
        with pytest.raises(PermissionDenied):
            service(actor=outsider, station=station)
    with pytest.raises(AssignmentError):
        deactivate_station(actor=actor, station=station)
    # Simulate a pre-migration Station that was marked inactive while authority remained.
    Station.objects.filter(pk=station.pk).update(active=False)
    with pytest.raises(AssignmentError):
        activate_station(actor=actor, station=station)
    revoke_station_admin(actor=actor, assignment=assignment)
    activate_station(actor=actor, station=station)
    assignment.refresh_from_db()
    assert assignment.status == StationAdminAssignment.Status.REVOKED
    with pytest.raises(AssignmentError, match="already active"):
        activate_station(actor=actor, station=station)


@pytest.mark.django_db
@pytest.mark.parametrize("future_start", [False, True])
def test_unresolved_finite_assignments_block_both_transitions(department_admin, future_start):
    from apps.assignments.models import PersonnelStationAssignment, TabletVehicleAssignment
    from apps.assignments.services import AssignmentError
    from apps.organizations.models import Vehicle
    from apps.organizations.services import assess_station_lifecycle
    from apps.personnel.models import Person
    from apps.tablets.models import Tablet

    actor, department = department_admin
    station = create_station(actor=actor, department=department, name="One", short_code="ONE")
    person = Person.objects.create(department=department)
    vehicle = Vehicle.objects.create(department=department, station=station, active=False)
    tablet = Tablet.objects.create(department=department, display_name="Tablet", created_by=actor)
    now = timezone.now()
    start = now + timedelta(hours=1 if future_start else -1)
    window = {"valid_from": start, "valid_until": now + timedelta(hours=3), "created_by": actor}
    personnel = PersonnelStationAssignment.objects.create(
        station=station, person=person, assignment_type="TEMPORARY", **window
    )
    device = TabletVehicleAssignment.objects.create(tablet=tablet, vehicle=vehicle, **window)
    assessment = assess_station_lifecycle(actor=actor, station=station, action="retire")
    assert {blocker.destination: blocker.count for blocker in assessment.blockers} == {
        "personnel": 1,
        "tablets": 1,
    }
    for service in (deactivate_station, retire_station):
        with pytest.raises(AssignmentError):
            service(actor=actor, station=station)
    assert Station.objects.get(pk=station.pk).active
    PersonnelStationAssignment.objects.filter(pk=personnel.pk).update(ended_at=now)
    TabletVehicleAssignment.objects.filter(pk=device.pk).update(ended_at=now)
    retire_station(actor=actor, station=station)
    assert personnel.pk in station.personnel_assignments.values_list("pk", flat=True)
    assert tablet.vehicle_assignments.filter(pk=device.pk).exists()


@pytest.mark.django_db
def test_retirement_revokes_scoped_access_and_rolls_back_all_changes(department_admin, monkeypatch):
    from apps.file_library.models import Library, TemporaryStationAccess
    from apps.file_library.services import ACCESS_HISTORICAL, require_library_access
    from apps.organizations import services

    actor, department = department_admin
    station = create_station(actor=actor, department=department, name="One", short_code="ONE")
    other = create_station(actor=actor, department=department, name="Two", short_code="TWO")
    library = Library.objects.create(station=station)
    users = [
        User.objects.create_user(f"admin-{index}@example.test", "Administrator", "password")
        for index in range(5)
    ]
    active = StationAdminAssignment.objects.create(station=station, user=users[0], created_by=actor)
    suspended = StationAdminAssignment.objects.create(
        station=station,
        user=users[1],
        created_by=actor,
        status=StationAdminAssignment.Status.SUSPENDED,
    )
    unrelated = StationAdminAssignment.objects.create(
        station=other, user=users[2], created_by=actor
    )
    now = timezone.now()
    for user, scope in [(users[3], station), (users[4], station), (actor, other)]:
        DepartmentMembership.objects.get_or_create(
            user=user, department=department, defaults={"created_by": actor}
        )
        TemporaryStationAccess.objects.create(
            user=user,
            station=scope,
            department=department,
            activated_at=now,
            expires_at=now + timedelta(hours=1),
        )
    with monkeypatch.context() as patch:

        def fail_transition(**values):
            raise RuntimeError("Injected audit failure")

        patch.setattr(services, "record_event", fail_transition)
        with pytest.raises(RuntimeError, match="Injected audit failure"):
            retire_station(actor=actor, station=station)
    station.refresh_from_db()
    assert station.active
    assert not TemporaryStationAccess.objects.filter(revoked_at__isnull=False).exists()
    assert StationAdminAssignment.objects.get(pk=active.pk).status == "ACTIVE"
    retire_station(actor=actor, station=station)
    assert set(
        StationAdminAssignment.objects.filter(
            pk__in=[active.pk, suspended.pk], status="REVOKED"
        ).values_list("pk", flat=True)
    ) == {active.pk, suspended.pk}
    assert StationAdminAssignment.objects.get(pk=unrelated.pk).status == "ACTIVE"
    assert (
        TemporaryStationAccess.objects.filter(station=station, revoked_at__isnull=False).count()
        == 2
    )
    assert TemporaryStationAccess.objects.get(station=other).revoked_at is None
    assert require_library_access(actor, library, permission="read") == ACCESS_HISTORICAL
    with pytest.raises(PermissionDenied):
        require_library_access(actor, library, permission="delete")
    with pytest.raises(PermissionDenied):
        require_library_access(users[0], library, permission="read")


@pytest.mark.django_db(transaction=True)
def test_station_migration_preserves_existing_state_and_identity():
    from django.db import IntegrityError, transaction
    from django.db.migrations.executor import MigrationExecutor

    from tools.migration_catalog import disposable_database

    previous = [("organizations", "0012_system_impressum")]
    with disposable_database() as db:
        executor = MigrationExecutor(db)
        executor.migrate(previous)
        old = executor.loader.project_state(previous).apps
        creator = old.get_model("accounts", "User").objects.create(email="admin@example.test")
        department = old.get_model("organizations", "Department").objects.create(
            name="Department",
            short_code="DEP",
            created_by_id=creator.pk,
        )
        old_station = old.get_model("organizations", "Station")
        active = old_station.objects.create(
            department_id=department.pk, name="Active", short_code="A"
        )
        inactive = old_station.objects.create(
            department_id=department.pk, name="Inactive", short_code="I", active=False
        )
        MigrationExecutor(db).migrate(executor.loader.graph.leaf_nodes())

        assert list(
            Station.objects.filter(pk__in=[active.pk, inactive.pk])
            .order_by("-active")
            .values_list("pk", "department_id", "active", "retired_at")
        ) == [(active.pk, department.pk, True, None), (inactive.pk, department.pk, False, None)]
        with pytest.raises(IntegrityError), transaction.atomic():
            Station.objects.filter(pk=active.pk).update(retired_at=timezone.now())
        actor = User.objects.get(pk=creator.pk)
        DepartmentMembership.objects.create(
            user=actor,
            department_id=department.pk,
            created_by=actor,
        )
        assert activate_station(actor=actor, station=Station.objects.get(pk=inactive.pk)).active


@pytest.mark.django_db(transaction=True)
def test_dependency_creation_serializes_with_retirement(department_admin, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import connections

    from apps.assignments.services import AssignmentError
    from apps.organizations import services
    from apps.publications import services as publications

    actor, department = department_admin
    station = create_station(actor=actor, department=department, name="Station", short_code="STA")
    at_withdrawal = Event()
    writer_entered = Event()
    original = publications.withdraw_station_publications
    acquire_source_lock = services.lock_department_sources

    def observe_lock(department_id):
        if at_withdrawal.is_set():
            writer_entered.set()
        acquire_source_lock(department_id)

    def withdrawal_under_lock(**kwargs):
        at_withdrawal.set()
        assert writer_entered.wait(timeout=5)
        original(**kwargs)

    def retire():
        try:
            return retire_station(actor=actor, station=station)
        finally:
            connections.close_all()

    def create_vehicle():
        try:
            return services.create_vehicle(
                actor=actor, department=department, station=station, display_name="Too late"
            )
        finally:
            connections.close_all()

    monkeypatch.setattr(services, "lock_department_sources", observe_lock)
    monkeypatch.setattr(publications, "withdraw_station_publications", withdrawal_under_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        retirement = pool.submit(retire)
        assert at_withdrawal.wait(timeout=5)
        creation = pool.submit(create_vehicle)
        assert retirement.result(timeout=10).retired_at is not None
        with pytest.raises(AssignmentError, match="must be active"):
            creation.result(timeout=10)
    assert not station.vehicles.exists()
