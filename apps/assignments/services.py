# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import datetime
from uuid import UUID

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from apps.assignments.models import (
    PersonnelStationAssignment,
    TabletVehicleAssignment,
    station_tablet_assignments,
    unresolved_personnel_assignment_at,
    unresolved_tablet_assignment_at,
)
from apps.audit.services import record_event
from apps.authorization.scopes import (
    StationAdminContextError,
    active_department_ids,
    station_admin_station,
)
from apps.authorization.services import require_department_admin
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department, Station, Vehicle
from apps.personnel.models import Person
from apps.publications.services import mark_dirty
from apps.tablets.models import Tablet


class AssignmentError(ValueError):
    pass


def _now(value: datetime | None) -> datetime:
    return value or timezone.now()


def _validate_operational_department(department: Department) -> None:
    if department.status != Department.Status.ACTIVE:
        raise AssignmentError("Department is not operationally active.")


def _validate_person_station(person: Person, station: Station) -> None:
    _validate_operational_department(person.department)
    if not person.active:
        raise AssignmentError("Only active personnel can change station assignments.")
    if not station.active or station.retired_at or person.department_id != station.department_id:
        raise AssignmentError("Choose an active station in the person's department.")


def _validate_tablet_vehicle(tablet: Tablet, vehicle: Vehicle) -> None:
    _validate_operational_department(tablet.department)
    if not tablet.active or not vehicle.active or tablet.department_id != vehicle.department_id:
        raise AssignmentError(
            "Tablet and vehicle must be active and belong to the same department."
        )
    if not vehicle.station.active:
        raise AssignmentError("Vehicle station is not operationally active.")


def current_home_assignment(
    person: Person, now: datetime, *, lock: bool = False
) -> PersonnelStationAssignment:
    queryset = (
        person.station_assignments.filter(
            unresolved_personnel_assignment_at(now),
            assignment_type=PersonnelStationAssignment.AssignmentType.HOME,
        )
        .select_related("station")
        .order_by("id")
    )
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    homes = list(queryset[:2])
    if not homes or (len(homes) == 1 and homes[0].valid_from > now):
        raise AssignmentError("This person has no current home assignment.")
    if len(homes) != 1 or homes[0].station.department_id != person.department_id:
        raise AssignmentError("This person has conflicting home assignment records.")
    return homes[0]


def _unresolved_temporary_assignments(person: Person, station: Station, at: datetime):
    return PersonnelStationAssignment.objects.filter(
        unresolved_personnel_assignment_at(at),
        person=person,
        station=station,
        assignment_type=PersonnelStationAssignment.AssignmentType.TEMPORARY,
    )


@transaction.atomic
def create_person_with_home(
    *, department: Department, station: Station, actor, effective_at: datetime | None = None
) -> Person:
    lock_department_sources(department.pk)
    department = Department.objects.get(pk=department.pk)
    require_department_admin(actor, department)
    station = Station.objects.get(pk=station.pk)
    if department.id != station.department_id:
        raise AssignmentError("Person and home station must belong to the same department.")
    _validate_operational_department(department)
    if not station.active:
        raise AssignmentError("Home station is not operationally active.")
    person = Person.objects.create(department=department)
    PersonnelStationAssignment.objects.create(
        person=person,
        station=station,
        assignment_type=PersonnelStationAssignment.AssignmentType.HOME,
        valid_from=_now(effective_at),
        created_by=actor,
    )
    ensure_current_home(person)
    return person


def _check_personnel_processing(person: Person, *, station_id: UUID | None = None):
    from apps.privacy.operations import OperationalConsentError, operational_consent

    gate = operational_consent(person.department)
    try:
        gate.check(person, station_id=station_id)
    except OperationalConsentError as error:
        raise AssignmentError(error.messages[0]) from error
    if person.incident_commander_eligible and not gate.commander_allowed(
        person, station_id=station_id
    ):
        from apps.personnel.services import _remove_commander_eligibility_for_privacy

        _remove_commander_eligibility_for_privacy(person)
    return gate


@transaction.atomic
def transfer_home(
    *,
    person: Person,
    station: Station,
    actor,
    effective_at: datetime | None = None,
    expected_home_id: UUID | None = None,
) -> PersonnelStationAssignment:
    lock_department_sources(
        Person.objects.values_list("department_id", flat=True).get(pk=person.pk)
    )
    person = Person.objects.select_for_update().select_related("department").get(pk=person.pk)
    station = Station.objects.get(pk=station.pk)
    require_department_admin(actor, person.department)
    _validate_person_station(person, station)
    now = timezone.now()
    current = current_home_assignment(person, now, lock=True)
    if expected_home_id is not None and current.id != expected_home_id:
        raise AssignmentError("The home assignment has changed. Close this form and open it again.")
    effective = effective_at if effective_at is not None else now
    if (
        not isinstance(effective, datetime)
        or timezone.is_naive(effective)
        or not current.valid_from < effective <= now
    ):
        raise AssignmentError(
            "The transfer time must be after the home assignment start and at or before now."
        )
    if current.station_id == station.id:
        raise AssignmentError("Person already has this home station.")
    if _unresolved_temporary_assignments(person, station, effective).exists():
        raise AssignmentError(
            "Resolve the temporary assignment at the new home station before transferring."
        )
    gate = _check_personnel_processing(person, station_id=station.pk)
    current.valid_until = effective
    current.ended_at = now
    current.ended_by = actor
    current.save(update_fields=("valid_until", "ended_at", "ended_by"))
    assignment = PersonnelStationAssignment.objects.create(
        person=person,
        station=station,
        assignment_type=PersonnelStationAssignment.AssignmentType.HOME,
        valid_from=effective,
        created_by=actor,
    )
    ensure_current_home(person)
    gate.changed(person, actor=actor, station_id=station.pk)
    mark_dirty(
        department=person.department,
        station=current.station,
        dataset_type_code="station_personnel",
        actor=actor,
    )
    mark_dirty(
        department=person.department,
        station=station,
        dataset_type_code="station_personnel",
        actor=actor,
    )
    record_event(
        action="personnel.home_station_transferred",
        actor_user=actor,
        department=person.department,
        station=station,
        target_type="person",
        target_uuid=person.id,
    )
    return assignment


@transaction.atomic
def create_temporary_assignment(
    *, person: Person, station: Station, actor, valid_until: datetime, reason: str = ""
) -> PersonnelStationAssignment:
    lock_department_sources(
        Person.objects.values_list("department_id", flat=True).get(pk=person.pk)
    )
    person = Person.objects.select_for_update().select_related("department").get(pk=person.pk)
    station = Station.objects.get(pk=station.pk)
    require_department_admin(actor, person.department)
    _validate_person_station(person, station)
    now = timezone.now()
    if (
        not isinstance(valid_until, datetime)
        or timezone.is_naive(valid_until)
        or valid_until <= now
    ):
        raise AssignmentError("Temporary assignments require a future expiry with a timezone.")
    current = current_home_assignment(person, now, lock=True)
    if current.station_id == station.id:
        raise AssignmentError("Choose a station other than the current home station.")
    if (
        _unresolved_temporary_assignments(person, station, now)
        .filter(valid_from__lt=valid_until)
        .exists()
    ):
        raise AssignmentError("This station already has a conflicting temporary assignment.")
    _check_personnel_processing(person)
    reason = reason.strip()
    if len(reason) > 512:
        raise AssignmentError("The reason must be at most 512 characters.")
    assignment = PersonnelStationAssignment.objects.create(
        person=person,
        station=station,
        assignment_type=PersonnelStationAssignment.AssignmentType.TEMPORARY,
        valid_from=now,
        valid_until=valid_until,
        reason=reason,
        created_by=actor,
    )
    mark_dirty(
        department=person.department,
        station=station,
        dataset_type_code="station_personnel",
        actor=actor,
    )
    record_event(
        action="personnel.temporary_assignment_created",
        actor_user=actor,
        department=person.department,
        station=station,
        target_type="personnel_station_assignment",
        target_uuid=assignment.id,
    )
    return assignment


@transaction.atomic
def end_temporary_assignment(*, assignment: PersonnelStationAssignment, actor=None) -> bool:
    lock_department_sources(
        PersonnelStationAssignment.objects.values_list("person__department_id", flat=True).get(
            pk=assignment.pk
        )
    )
    assignment = (
        PersonnelStationAssignment.objects.select_for_update()
        .select_related("person__department", "station")
        .get(pk=assignment.pk)
    )
    if actor is not None:
        require_department_admin(actor, assignment.person.department)
    if assignment.assignment_type != PersonnelStationAssignment.AssignmentType.TEMPORARY:
        raise AssignmentError("Only temporary assignments can be ended through this service.")
    if assignment.station.department_id != assignment.person.department_id:
        raise AssignmentError("The assignment station must belong to the person's department.")
    if assignment.ended_at is not None:
        return False
    now = timezone.now()
    expired = assignment.valid_until is not None and assignment.valid_until <= now
    if actor is None:
        if not expired:
            raise AssignmentError("Only expired assignments can be ended automatically.")
    elif not assignment.person.active or assignment.valid_from > now or expired:
        raise AssignmentError(
            "Only current temporary assignments for active personnel can be ended."
        )
    assignment.ended_at = now
    assignment.ended_by = actor
    assignment.save(update_fields=("ended_at", "ended_by"))
    mark_dirty(
        department=assignment.person.department,
        station=assignment.station,
        dataset_type_code="station_personnel",
        actor=actor,
    )
    record_event(
        action="personnel.temporary_assignment_ended"
        if actor is not None
        else "personnel.temporary_assignment_expired",
        actor_user=actor,
        department=assignment.person.department,
        station=assignment.station,
        target_type="personnel_station_assignment",
        target_uuid=assignment.id,
    )
    return True


def _authorize_tablet_vehicle_assignment(
    actor, tablet: Tablet, vehicle: Vehicle, now: datetime
) -> None:
    if tablet.department_id in active_department_ids(actor):
        require_department_admin(actor, tablet.department)
        return
    try:
        station = station_admin_station(actor)
    except StationAdminContextError as error:
        raise PermissionDenied(str(error)) from error
    if (
        station is None
        or station.department_id != tablet.department_id
        or vehicle.station_id != station.id
        or vehicle.department_id != station.department_id
    ):
        raise PermissionDenied("Station administrator scope is required.")
    if (
        _unresolved_tablet_assignments(tablet, now)
        .exclude(vehicle__station=station, vehicle__department_id=station.department_id)
        .exists()
    ):
        raise PermissionDenied("Station administrator scope is required.")
    source_ids = list(
        station_tablet_assignments(station, now)
        .filter(tablet=tablet)
        .values_list("vehicle_id", flat=True)[:2]
    )
    if len(source_ids) != 1:
        raise PermissionDenied("A current operational assignment in your station is required.")
    if not tablet.eligible_for_vehicle_assignment:
        raise AssignmentError("Only active or inactive tablets can be transferred.")
    if source_ids[0] == vehicle.id:
        raise AssignmentError("Choose a different vehicle.")


def _unresolved_tablet_assignments(tablet: Tablet, now: datetime):
    return TabletVehicleAssignment.objects.filter(
        unresolved_tablet_assignment_at(now), tablet=tablet
    )


@transaction.atomic
def assign_tablet_vehicle(
    *, tablet: Tablet, vehicle: Vehicle, actor, effective_at: datetime | None = None
) -> TabletVehicleAssignment:
    lock_department_sources(
        Tablet.objects.values_list("department_id", flat=True).get(pk=tablet.pk)
    )
    # Match vehicle retirement's Vehicle -> Tablet -> assignment lock order and
    # validate persisted operational state rather than a potentially stale
    # caller-held Vehicle instance.
    vehicle = (
        Vehicle.objects.select_for_update()
        .select_related("department", "station")
        .get(pk=vehicle.pk)
    )
    tablet = Tablet.objects.select_for_update().select_related("department").get(pk=tablet.pk)
    now = timezone.now()
    _authorize_tablet_vehicle_assignment(actor, tablet, vehicle, now)
    _validate_tablet_vehicle(tablet, vehicle)
    effective = _now(effective_at)
    previous = list(_unresolved_tablet_assignments(tablet, now).select_for_update())
    for current in previous:
        if current.valid_from < effective and (
            current.valid_until is None or current.valid_until > effective
        ):
            current.valid_until = effective
        current.ended_at = now
        current.ended_by = actor
        current.end_reason = TabletVehicleAssignment.EndReason.REASSIGNED
        current.save(update_fields=("valid_until", "ended_at", "ended_by", "end_reason"))
    if previous:
        from apps.publications.manifests import revoke_dataset_key_grants
        from apps.tablets.models import AppInstallation

        for installation in AppInstallation.objects.filter(tablet=tablet):
            revoke_dataset_key_grants(installation=installation)
    assignment = TabletVehicleAssignment.objects.create(
        tablet=tablet,
        vehicle=vehicle,
        valid_from=effective,
        created_by=actor,
    )
    record_event(
        action="tablet.vehicle_assigned",
        actor_user=actor,
        department=tablet.department,
        station=vehicle.station,
        target_type="tablet_vehicle_assignment",
        target_uuid=assignment.id,
        metadata={"tablet_id": str(tablet.id), "vehicle_id": str(vehicle.id)},
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
    return assignment


def ensure_current_home(person: Person) -> None:
    if person.active:
        current_home_assignment(person, timezone.now(), lock=True)
