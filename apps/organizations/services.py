# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from dataclasses import dataclass
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.assignments.models import PersonnelStationAssignment, TabletVehicleAssignment
from apps.assignments.services import AssignmentError
from apps.audit.services import record_event
from apps.authorization.services import require_department_admin
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department, Station, Vehicle
from apps.personnel.models import Person
from apps.publications.manifests import revoke_dataset_key_grants
from apps.tablets.models import AppInstallation, Tablet


@transaction.atomic
def create_station(
    *,
    actor,
    department,
    name: str,
    short_code: str,
    street: str = "",
    house_number: str = "",
    postal_code: str = "",
    city: str = "",
    active: bool = True,
) -> Station:
    lock_department_sources(department.pk)
    department = Department.objects.get(pk=department.pk)
    require_department_admin(actor, department)
    station = Station.objects.create(
        department=department,
        name=name.strip(),
        short_code=short_code.strip(),
        street=street.strip(),
        house_number=house_number.strip(),
        postal_code=postal_code.strip(),
        city=city.strip(),
        active=active,
    )
    record_event(
        action="organization.station_created",
        actor_user=actor,
        department=department,
        station=station,
        target_type="station",
        target_uuid=station.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
    return station


@transaction.atomic
def update_station(
    *,
    actor,
    station: Station,
    name: str,
    short_code: str,
    street: str = "",
    house_number: str = "",
    postal_code: str = "",
    city: str = "",
) -> Station:
    station = _locked_station(actor=actor, station=station)
    if station.retired_at is not None:
        raise AssignmentError("Retired stations cannot be edited.")
    normalized = {
        "name": name.strip(),
        "short_code": short_code.strip(),
        "street": street.strip(),
        "house_number": house_number.strip(),
        "postal_code": postal_code.strip(),
        "city": city.strip(),
    }
    if all(getattr(station, field) == value for field, value in normalized.items()):
        return station
    for field, value in normalized.items():
        setattr(station, field, value)
    station.save(update_fields=(*normalized, "updated_at"))
    record_event(
        action="organization.station_updated",
        actor_user=actor,
        department=station.department,
        station=station,
        target_type="station",
        target_uuid=station.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
    return station


@transaction.atomic
def create_vehicle(
    *,
    actor,
    department,
    station: Station,
    display_name: str,
    call_sign: str = "",
    asset_identifier: str = "",
    active: bool = True,
) -> Vehicle:
    lock_department_sources(department.pk)
    department = Department.objects.get(pk=department.pk)
    require_department_admin(actor, department)
    station = Station.objects.get(pk=station.pk)
    if station.department_id != department.id or not station.active:
        raise AssignmentError("Vehicle station must be active and in the selected department.")
    vehicle = Vehicle.objects.create(
        department=department,
        station=station,
        display_name=display_name.strip(),
        call_sign=call_sign.strip(),
        asset_identifier=asset_identifier.strip(),
        active=active,
    )
    record_event(
        action="organization.vehicle_created",
        actor_user=actor,
        department=department,
        station=station,
        target_type="vehicle",
        target_uuid=vehicle.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
    return vehicle


@transaction.atomic
def update_vehicle(
    *,
    actor,
    vehicle: Vehicle,
    display_name: str,
    call_sign: str,
    asset_identifier: str,
    active: bool,
) -> Vehicle:
    lock_department_sources(
        Vehicle.objects.values_list("department_id", flat=True).get(pk=vehicle.pk)
    )
    vehicle = (
        Vehicle.objects.select_for_update()
        .select_related("department", "station")
        .get(pk=vehicle.pk)
    )
    require_department_admin(actor, vehicle.department)
    if vehicle.station.retired_at is not None or (
        active and not vehicle.active and not vehicle.station.active
    ):
        raise AssignmentError("This vehicle cannot be changed while its station is unavailable.")
    if (
        vehicle.display_name == display_name.strip()
        and vehicle.call_sign == call_sign.strip()
        and vehicle.asset_identifier == asset_identifier.strip()
        and vehicle.active == active
    ):
        return vehicle
    if not active and vehicle.active:
        retire_vehicle(actor=actor, vehicle=vehicle)
    else:
        vehicle.display_name, vehicle.call_sign, vehicle.asset_identifier, vehicle.active = (
            display_name.strip(),
            call_sign.strip(),
            asset_identifier.strip(),
            active,
        )
        vehicle.save(
            update_fields=("display_name", "call_sign", "asset_identifier", "active", "updated_at")
        )
    record_event(
        action="organization.vehicle_updated",
        actor_user=actor,
        department=vehicle.department,
        station=vehicle.station,
        target_type="vehicle",
        target_uuid=vehicle.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
    return vehicle


@transaction.atomic
def retire_vehicle(*, actor, vehicle: Vehicle) -> Vehicle:
    """Terminally retire a Vehicle and end its open Tablet assignments.

    Lock ordering is department source, Vehicle, Tablet (ascending primary key), then the
    corresponding assignment. Reassignment locks the Tablet before its open
    assignment as well, preventing a retirement/reassignment deadlock.
    """
    lock_department_sources(
        Vehicle.objects.values_list("department_id", flat=True).get(pk=vehicle.pk)
    )
    vehicle = (
        Vehicle.objects.select_for_update()
        .select_related("department", "station")
        .get(pk=vehicle.pk)
    )
    require_department_admin(actor, vehicle.department)
    if vehicle.station.retired_at is not None:
        raise AssignmentError("Vehicles at retired stations are historical records.")
    if not vehicle.active:
        raise AssignmentError("Vehicle is already retired.")
    now = timezone.now()
    tablet_ids = list(
        _unresolved(TabletVehicleAssignment.objects.filter(vehicle=vehicle), now)
        .order_by("tablet_id")
        .values_list("tablet_id", flat=True)
        .distinct()
    )
    for tablet_id in tablet_ids:
        tablet = Tablet.objects.select_for_update().get(pk=tablet_id)
        assignments = _unresolved(
            TabletVehicleAssignment.objects.select_for_update().filter(
                tablet=tablet, vehicle=vehicle
            ),
            now,
        )
        for assignment in assignments:
            if assignment.valid_from < now:
                assignment.valid_until = now
            assignment.ended_at = now
            assignment.ended_by = actor
            assignment.end_reason = TabletVehicleAssignment.EndReason.VEHICLE_RETIRED
            assignment.save(update_fields=("valid_until", "ended_at", "ended_by", "end_reason"))
        for installation in AppInstallation.objects.select_for_update().filter(
            tablet=tablet,
            status__in=(AppInstallation.Status.ACTIVE, AppInstallation.Status.STALE),
        ):
            revoke_dataset_key_grants(installation=installation)
        for assignment in assignments:
            record_event(
                action="tablet.vehicle_assignment_ended_vehicle_retired",
                actor_user=actor,
                department=vehicle.department,
                station=vehicle.station,
                target_type="tablet_vehicle_assignment",
                target_uuid=assignment.id,
                metadata={"tablet_id": str(tablet.id), "vehicle_id": str(vehicle.id)},
            )
    vehicle.active = False
    vehicle.save(update_fields=("active", "updated_at"))
    record_event(
        action="organization.vehicle_retired",
        actor_user=actor,
        department=vehicle.department,
        station=vehicle.station,
        target_type="vehicle",
        target_uuid=vehicle.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
    return vehicle


def _locked_station(*, actor, station: Station) -> Station:
    department_id = Station.objects.values_list("department_id", flat=True).get(pk=station.pk)
    lock_department_sources(department_id)
    # Authorization services take the Department before Station or account rows.
    department = Department.objects.select_for_update(no_key=True).get(pk=department_id)
    require_department_admin(actor, department)
    return Station.objects.select_for_update(no_key=True).get(pk=station.pk, department=department)


def _unresolved(queryset, now):
    return queryset.filter(ended_at__isnull=True).filter(
        Q(valid_until__isnull=True) | Q(valid_until__gt=now)
    )


@dataclass(frozen=True)
class StationDependency:
    label: str
    count: int
    destination: str = ""
    target_id: UUID | None = None


@dataclass(frozen=True)
class StationAssessment:
    transition_error: str = ""
    blockers: tuple[StationDependency, ...] = ()
    retained_resources: tuple[StationDependency, ...] = ()
    revoke_access: bool = False

    @property
    def allowed(self) -> bool:
        return not self.transition_error and not self.blockers


def _station_admin_assignments(station):
    from apps.authorization.models import StationAdminAssignment

    return StationAdminAssignment.objects.filter(
        station=station,
        status__in=(StationAdminAssignment.Status.ACTIVE, StationAdminAssignment.Status.SUSPENDED),
    )


def assess_station_lifecycle(*, actor, station: Station, action: str) -> StationAssessment:
    from apps.file_library.models import Entry, TemporaryStationAccess
    from apps.ingestion.models import ImportBatch
    from apps.publications.models import DatasetPublication, PublicationJob
    from apps.reference_data.models import PhonebookEntry
    from apps.report_transfer.models import ReportSubmission

    require_department_admin(actor, station.department)
    if station.retired_at is not None:
        return StationAssessment("This station is permanently retired.")
    if action not in {"activate", "deactivate", "retire"}:
        return StationAssessment("Unknown station lifecycle action.")
    if (action == "activate" and station.active) or (action == "deactivate" and not station.active):
        return StationAssessment(
            "This station is already active."
            if station.active
            else "This station is already inactive."
        )

    now = timezone.now()
    personnel = PersonnelStationAssignment.objects.filter(station=station)
    tablets = TabletVehicleAssignment.objects.filter(vehicle__station=station)
    jobs = PublicationJob.objects.filter(
        department=station.department,
        station=station,
        status__in=(PublicationJob.Status.PENDING, PublicationJob.Status.RUNNING),
    )
    administrators = _station_admin_assignments(station).count()
    station_id = str(station.pk)
    imports = ImportBatch.objects.filter(
        department=station.department,
        status__in=(ImportBatch.Status.UPLOADED, ImportBatch.Status.PREVIEW_READY),
    ).filter(
        Q(station=station)
        | Q(normalized_intent__rows__contains=[{"station_id": station_id}])
        | Q(
            normalized_intent__rows__contains=[
                {"home_station_resolution": {"station_id": station_id}}
            ]
        )
        | Q(normalized_intent__rows__contains=[{"station_resolution": {"station_id": station_id}}])
        | Q(normalized_intent__rows__contains=[{"candidates": [{"station_id": station_id}]}])
        | Q(validation_summary__review_items__contains=[{"candidate_ids": [station_id]}])
    )
    unresolved_personnel = _unresolved(personnel, now).count()
    unresolved_tablets = _unresolved(tablets, now).count()
    blockers = (
        StationDependency(
            "Active vehicles", station.vehicles.filter(active=True).count(), "vehicles"
        ),
        StationDependency(
            "Current or scheduled personnel assignments",
            unresolved_personnel,
            "personnel",
        ),
        StationDependency("Current or scheduled tablet assignments", unresolved_tablets, "tablets"),
        StationDependency(
            "Unfinished imports",
            imports.count(),
            "imports",
            imports.order_by("created_at", "pk").values_list("pk", flat=True).first(),
        ),
        StationDependency(
            "Queued or running publication builds",
            jobs.count(),
            "publications",
            jobs.order_by("created_at", "pk").values_list("scope_state_id", flat=True).first(),
        ),
        StationDependency(
            "Active or suspended Station Administrator assignments",
            administrators if action != "retire" else 0,
            "administrators",
        ),
    )
    retained: tuple[StationDependency, ...] = ()
    if action == "retire":
        retained = (
            StationDependency("Retired vehicles", station.vehicles.filter(active=False).count()),
            StationDependency(
                "Completed personnel and tablet assignments",
                personnel.count() + tablets.count() - unresolved_personnel - unresolved_tablets,
            ),
            StationDependency(
                "Library documents",
                Entry.objects.filter(library__station=station, is_folder=False).count(),
            ),
            StationDependency(
                "Phonebook entries", PhonebookEntry.objects.filter(station=station).count()
            ),
            StationDependency(
                "Publication records", DatasetPublication.objects.filter(station=station).count()
            ),
            StationDependency(
                "Report submissions", ReportSubmission.objects.filter(station=station).count()
            ),
        )
    return StationAssessment(
        blockers=tuple(dependency for dependency in blockers if dependency.count),
        retained_resources=tuple(resource for resource in retained if resource.count),
        revoke_access=bool(
            (action == "retire" and administrators)
            or TemporaryStationAccess.objects.filter(
                station=station, revoked_at__isnull=True
            ).exists()
        ),
    )


@transaction.atomic
def _transition_station(*, actor, station: Station, action: str) -> Station:
    from apps.authorization.services import revoke_station_admin
    from apps.file_library.services import revoke_station_temporary_accesses
    from apps.publications.services import withdraw_station_publications

    station = _locked_station(actor=actor, station=station)
    assessment = assess_station_lifecycle(actor=actor, station=station, action=action)
    if assessment.transition_error:
        raise AssignmentError(assessment.transition_error)
    if assessment.blockers:
        raise AssignmentError(
            "Resolve the listed dependencies before changing this station’s status."
        )
    previous = station.lifecycle_state

    if action == "retire":
        for assignment in _station_admin_assignments(station).order_by("user_id", "pk"):
            revoke_station_admin(actor=actor, assignment=assignment, revoke_actor_access=False)
    revoke_station_temporary_accesses(actor=actor, station=station)
    # Withdraw even for a legacy inactive station, which could retain a current publication.
    withdraw_station_publications(actor=actor, station=station)
    station.active = action == "activate"
    if action == "retire":
        station.retired_at = timezone.now()
    station.save(update_fields=("active", "retired_at", "updated_at"))
    record_event(
        action={
            "activate": "organization.station_activated",
            "deactivate": "organization.station_deactivated",
            "retire": "organization.station_retired",
        }[action],
        actor_user=actor,
        department=station.department,
        station=station,
        target_type="station",
        target_uuid=station.id,
        metadata={"previous_state": previous.value, "new_state": station.lifecycle_state.value},
    )
    return station


def activate_station(*, actor, station: Station) -> Station:
    return _transition_station(actor=actor, station=station, action="activate")


def deactivate_station(*, actor, station: Station) -> Station:
    return _transition_station(actor=actor, station=station, action="deactivate")


def retire_station(*, actor, station: Station) -> Station:
    return _transition_station(actor=actor, station=station, action="retire")


@transaction.atomic
def deactivate_person(*, person: Person, actor) -> None:
    person = Person.objects.select_for_update().get(pk=person.pk)
    now = timezone.now()
    PersonnelStationAssignment.objects.filter(
        person=person, valid_until__isnull=True, ended_at__isnull=True
    ).update(valid_until=now, ended_at=now, ended_by=actor)
    person.active = False
    person.save(update_fields=("active",))


@transaction.atomic
def deactivate_tablet(*, tablet: Tablet, actor) -> None:
    lock_department_sources(
        Tablet.objects.values_list("department_id", flat=True).get(pk=tablet.pk)
    )
    tablet = Tablet.objects.select_for_update().get(pk=tablet.pk)
    now = timezone.now()
    TabletVehicleAssignment.objects.filter(
        tablet=tablet, valid_until__isnull=True, ended_at__isnull=True
    ).update(valid_until=now, ended_at=now, ended_by=actor)
    tablet.active = False
    tablet.save(update_fields=("active",))
