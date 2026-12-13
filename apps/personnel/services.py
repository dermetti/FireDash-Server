# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import timedelta
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from apps.assignments.models import PersonnelStationAssignment
from apps.assignments.services import ensure_current_home
from apps.audit.services import record_event
from apps.authorization.scopes import (
    StationAdminContextError,
    active_department_ids,
    active_station_ids,
    station_admin_station,
)
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department, Station
from apps.personnel.models import Person, PersonnelRetentionPolicy
from apps.privacy.operations import (
    OperationalConsentError,
    operational_consent,
    reconcile_after_removal,
)
from apps.privacy.types import DataScope
from apps.publications.services import mark_dirty


class PersonnelError(ValueError):
    pass


def visible_to_user(*, user, department_id):
    if department_id in active_department_ids(user):
        return Person.objects.filter(department_id=department_id)
    station_ids = active_station_ids(user).filter(department_id=department_id)
    now = timezone.now()
    return Person.objects.filter(
        Q(station_assignments__valid_until__isnull=True)
        | Q(station_assignments__valid_until__gt=now),
        department_id=department_id,
        station_assignments__station_id__in=station_ids,
        station_assignments__valid_from__lte=now,
        station_assignments__ended_at__isnull=True,
    ).distinct()


def _is_department_admin(user, department_id) -> bool:
    return department_id in active_department_ids(user)


def _has_home_station_scope(user, person: Person) -> bool:
    now = timezone.now()
    return (
        PersonnelStationAssignment.objects.filter(
            person=person,
            assignment_type=PersonnelStationAssignment.AssignmentType.HOME,
            station_id__in=active_station_ids(user),
            valid_from__lte=now,
            ended_at__isnull=True,
        )
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now))
        .exists()
    )


def _visible_station_ids(person: Person) -> list[UUID]:
    now = timezone.now()
    return list(
        PersonnelStationAssignment.objects.filter(
            person=person,
            station__active=True,
            valid_from__lte=now,
            ended_at__isnull=True,
        )
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now))
        .values_list("station_id", flat=True)
        .distinct()
    )


def _mark_visible_station_scopes(*, person: Person, actor) -> None:
    for station_id in _visible_station_ids(person):
        mark_dirty(
            department=person.department,
            station=Station.objects.get(pk=station_id),
            dataset_type_code="station_personnel",
            actor=actor,
        )


def _require_department_person_admin(user, person: Person) -> None:
    if not _is_department_admin(user, person.department_id):
        raise PermissionDenied("Department administrator scope is required.")


def _station_can_manage_visible_person(*, user, person: Person, station: Station) -> bool:
    try:
        if station_admin_station(user) != station:
            return False
    except StationAdminContextError:
        return False
    now = timezone.now()
    return (
        PersonnelStationAssignment.objects.filter(
            person=person,
            station=station,
            valid_from__lte=now,
            ended_at__isnull=True,
        )
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now))
        .exists()
    )


def normalize_personnel_email(value: str) -> str | None:
    normalized = value.strip().casefold()
    if not normalized:
        return None
    try:
        validate_email(normalized)
    except ValidationError as error:
        raise PersonnelError("Enter a valid email address.") from error
    if len(normalized) > 254:
        raise PersonnelError("Enter a valid email address.")
    return normalized


def _personnel_number(value: str | None, *, department_id, person_id=None) -> str | None:
    normalized = (value or "").strip() or None
    if (
        normalized
        and Person.objects.filter(
            department_id=department_id,
            lifecycle_status=Person.LifecycleStatus.ACTIVE,
            personnel_number=normalized,
        )
        .exclude(pk=person_id)
        .exists()
    ):
        raise PersonnelError("This personnel number belongs to another active person.")
    return normalized


@transaction.atomic
def create_person(
    *,
    actor,
    department: Department,
    home_station: Station,
    personnel_number: str | None = None,
    first_name: str,
    last_name: str,
    incident_commander_eligible: bool = False,
    email: str = "",
    portal_subject_id: UUID | None = None,
) -> Person:
    lock_department_sources(department.pk)
    home_station = Station.objects.get(pk=home_station.pk)
    if not _is_department_admin(actor, department.id):
        raise PermissionDenied("Only department administrators can create personnel.")
    if department.id != home_station.department_id or not home_station.active:
        raise PersonnelError("Home station must be active and in the personnel department.")
    display_name = f"{first_name.strip()} {last_name.strip()}".strip()
    if not display_name:
        raise PersonnelError("Personnel display name is required.")
    person = Person(
        department=department,
        personnel_number=_personnel_number(personnel_number, department_id=department.id),
        first_name=first_name.strip(),
        last_name=last_name.strip(),
        display_name=display_name,
        incident_commander_eligible=incident_commander_eligible,
        email=normalize_personnel_email(email),
    )
    if portal_subject_id is not None:
        from apps.privacy.transfers import lock_transfer_subject

        person.privacy_subject = lock_transfer_subject(
            actor=actor,
            department=department,
            subject_id=portal_subject_id,
            scope=DataScope.PERSONNEL,
        )
    gate = operational_consent(department)
    _check_processing(
        gate,
        person,
        station_id=home_station.pk,
        commander=incident_commander_eligible,
        portal_subject_id=portal_subject_id,
    )
    person.save()
    PersonnelStationAssignment.objects.create(
        person=person,
        station=home_station,
        assignment_type=PersonnelStationAssignment.AssignmentType.HOME,
        valid_from=timezone.now(),
        created_by=actor,
    )
    ensure_current_home(person)
    gate.changed(person, actor=actor, station_id=home_station.pk)
    record_event(
        action="personnel.created",
        actor_user=actor,
        department=department,
        station=home_station,
        target_type="person",
        target_uuid=person.id,
    )
    mark_dirty(
        department=department,
        station=home_station,
        dataset_type_code="station_personnel",
        actor=actor,
    )
    return person


@transaction.atomic
def update_person(
    *,
    actor,
    person: Person,
    personnel_number: str | None,
    first_name: str,
    last_name: str,
    email: str | None = None,
) -> Person:
    person = _lock_person_for_edit(actor=actor, person=person)
    changes = {
        "personnel_number": _personnel_number(
            personnel_number, department_id=person.department_id, person_id=person.pk
        ),
        "first_name": first_name.strip(),
        "last_name": last_name.strip(),
        "display_name": f"{first_name.strip()} {last_name.strip()}".strip(),
    }
    if not changes["display_name"]:
        raise PersonnelError("Personnel display name is required.")
    # Omitted values preserve contact data; an explicitly empty form value clears it.
    if email is not None:
        changes["email"] = normalize_personnel_email(email)
    if (
        "email" in changes
        and changes["email"] != person.email
        and person.privacy_subject is not None
        and (
            person.email or not changes["email"] or changes["email"] != person.privacy_subject.email
        )
    ):
        raise PersonnelError(
            "Ändern oder entfernen Sie diese verknüpfte E-Mail-Adresse in der Datenschutzübersicht."
        )
    gate = operational_consent(person.department)
    from copy import copy

    proposed = copy(person)
    for field, value in changes.items():
        setattr(proposed, field, value)
    _check_processing(gate, proposed)
    if person.incident_commander_eligible and not gate.commander_allowed(proposed):
        _remove_commander_eligibility_for_privacy(person)
    person = _save_person_update(actor=actor, person=person, changes=changes)
    gate.changed(person, actor=actor)
    return person


def _check_processing(gate, person: Person, **kwargs) -> None:
    try:
        gate.check(person, **kwargs)
    except OperationalConsentError as error:
        raise PersonnelError(error.messages[0]) from error


@transaction.atomic
def update_person_official_email(*, actor, person: Person, email: str | None) -> Person:
    """Update only the official address, including its operational side effects."""
    person = _lock_person_for_edit(actor=actor, person=person)
    normalized = normalize_personnel_email(email or "")
    if person.privacy_subject is None or person.privacy_subject.email != normalized:
        raise PersonnelError("The linked privacy identity must authorize this address.")
    return _save_person_update(actor=actor, person=person, changes={"email": normalized})


def _lock_person_for_edit(*, actor, person: Person) -> Person:
    lock_department_sources(
        Person.objects.values_list("department_id", flat=True).get(pk=person.pk)
    )
    person = Person.objects.select_for_update().get(pk=person.pk)
    _require_department_person_admin(actor, person)
    if not person.active or person.lifecycle_status != Person.LifecycleStatus.ACTIVE:
        raise PersonnelError("Only active personnel can be edited.")
    return person


def _save_person_update(*, actor, person: Person, changes: dict[str, str | None]) -> Person:
    changed_fields = [field for field, value in changes.items() if getattr(person, field) != value]
    if not changed_fields:
        return person
    for field in changed_fields:
        setattr(person, field, changes[field])
    person.save(update_fields=(*changed_fields, "updated_at"))
    record_event(
        action="personnel.updated",
        actor_user=actor,
        department=person.department,
        target_type="person",
        target_uuid=person.id,
    )
    if "display_name" in changed_fields:
        _mark_visible_station_scopes(person=person, actor=actor)
    return person


@transaction.atomic
def delete_person(*, actor, person: Person) -> None:
    """Permanently remove only an erroneous person with no protected history."""
    lock_department_sources(
        Person.objects.values_list("department_id", flat=True).get(pk=person.pk)
    )
    person = Person.objects.select_for_update().select_related("department").get(pk=person.pk)
    _require_department_person_admin(actor, person)
    affected_station_ids = _visible_station_ids(person)
    candidates = operational_consent(person.department).candidates(person, proposed=False)
    person_id = person.id
    department = person.department
    metadata: dict[str, str | int | bool | None] = {
        "personnel_number": person.personnel_number,
        "display_name": person.display_name,
    }
    try:
        person.delete()
    except ProtectedError as error:
        raise PersonnelError(
            "Personnel cannot be deleted while protected assignment or history records exist."
        ) from error
    reconcile_after_removal(actor=actor, record=person, candidates=candidates)
    record_event(
        action="personnel.deleted",
        actor_user=actor,
        department=department,
        target_type="person",
        target_uuid=person_id,
        metadata=metadata,
    )
    for station_id in affected_station_ids:
        mark_dirty(
            department=department,
            station=Station.objects.get(pk=station_id),
            dataset_type_code="station_personnel",
            actor=actor,
        )


@transaction.atomic
def set_commander_eligibility(
    *, actor, person: Person, eligible: bool, station: Station | None = None
) -> Person:
    lock_department_sources(
        Person.objects.values_list("department_id", flat=True).get(pk=person.pk)
    )
    person = Person.objects.select_for_update().get(pk=person.pk)
    if not _is_department_admin(actor, person.department_id) and not (
        station
        and station.department_id == person.department_id
        and _station_can_manage_visible_person(user=actor, person=person, station=station)
    ):
        raise PermissionDenied("Personnel is outside the administrator's scope.")
    if not person.active or person.lifecycle_status != Person.LifecycleStatus.ACTIVE:
        raise PersonnelError("Only active personnel can be commander eligible.")
    if eligible:
        _check_processing(operational_consent(person.department), person, commander=True)
    if person.incident_commander_eligible == eligible:
        return person
    person.incident_commander_eligible = eligible
    person.save(update_fields=("incident_commander_eligible", "updated_at"))
    record_event(
        action="personnel.commander_eligibility_changed",
        actor_user=actor,
        department=person.department,
        target_type="person",
        target_uuid=person.id,
    )
    _mark_visible_station_scopes(person=person, actor=actor)
    return person


def _remove_commander_eligibility_for_privacy(person: Person) -> None:
    """Called with the source and person row already locked."""
    person.incident_commander_eligible = False
    person.save(update_fields=("incident_commander_eligible", "updated_at"))
    record_event(
        action="personnel.commander_eligibility_removed_for_privacy",
        department=person.department,
        target_type="person",
        target_uuid=person.id,
    )
    _mark_visible_station_scopes(person=person, actor=None)


@transaction.atomic
def set_retention_policy(
    *, actor, department: Department, retention_period: timedelta
) -> PersonnelRetentionPolicy:
    if not _is_department_admin(actor, department.id) or retention_period <= timedelta(0):
        raise PermissionDenied("A positive retention period and department scope are required.")
    # Serialize initialization as well as updates when no policy row exists yet.
    Department.objects.select_for_update().get(pk=department.pk)
    policy = (
        PersonnelRetentionPolicy.objects.select_for_update().filter(department=department).first()
    )
    if policy is not None and policy.retention_period == retention_period:
        return policy
    if policy is None:
        policy = PersonnelRetentionPolicy.objects.create(
            department=department, retention_period=retention_period, updated_by=actor
        )
    else:
        policy.retention_period = retention_period
        policy.updated_by = actor
        policy.save(update_fields=("retention_period", "updated_by", "updated_at"))
    record_event(
        action="personnel.retention_policy_changed",
        actor_user=actor,
        department=department,
        target_type="personnel_retention_policy",
        target_uuid=department.id,
    )
    from apps.file_library.services import revoke_temporary_access

    revoke_temporary_access(actor=actor, reason="department_mutation")
    return policy


@transaction.atomic
def offboard_person(*, actor, person: Person) -> Person:
    lock_department_sources(
        Person.objects.values_list("department_id", flat=True).get(pk=person.pk)
    )
    person = Person.objects.select_for_update().select_related("department").get(pk=person.pk)
    if not _is_department_admin(actor, person.department_id):
        raise PermissionDenied("Only department administrators can offboard personnel.")
    policy = PersonnelRetentionPolicy.objects.filter(department=person.department).first()
    if policy is None:
        raise PersonnelError("A department retention policy is required before offboarding.")
    now = timezone.now()
    affected_station_ids = _visible_station_ids(person)
    candidates = operational_consent(person.department).candidates(person, proposed=False)
    outstanding = PersonnelStationAssignment.objects.filter(
        person=person, ended_at__isnull=True
    ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now))
    outstanding.filter(valid_from__lt=now).update(valid_until=now, ended_at=now, ended_by=actor)
    outstanding.update(ended_at=now, ended_by=actor)
    person.lifecycle_status = Person.LifecycleStatus.DEPARTED
    person.active = False
    person.departed_at = now
    person.retention_until = now + policy.retention_period
    person.incident_commander_eligible = False
    person.email = None
    person.save()
    reconcile_after_removal(actor=actor, record=person, candidates=candidates)
    record_event(
        action="personnel.offboarded",
        actor_user=actor,
        department=person.department,
        target_type="person",
        target_uuid=person.id,
    )
    for station_id in affected_station_ids:
        mark_dirty(
            department=person.department,
            station=Station.objects.get(pk=station_id),
            dataset_type_code="station_personnel",
            actor=actor,
        )
    return person


@transaction.atomic
def anonymize_person(*, actor, person: Person) -> Person:
    lock_department_sources(
        Person.objects.values_list("department_id", flat=True).get(pk=person.pk)
    )
    person = Person.objects.select_for_update().select_related("department").get(pk=person.pk)
    if not _is_department_admin(actor, person.department_id):
        raise PermissionDenied("Only department administrators can anonymize personnel.")
    if (
        person.lifecycle_status != Person.LifecycleStatus.DEPARTED
        or not person.retention_until
        or person.retention_until > timezone.now()
    ):
        raise PersonnelError("Personnel retention period has not expired.")
    person.personnel_number = None
    person.first_name = None
    person.last_name = None
    person.display_name = "Former member"
    person.incident_commander_eligible = False
    person.email = None
    person.lifecycle_status = Person.LifecycleStatus.ANONYMIZED
    person.active = False
    person.anonymized_at = timezone.now()
    person.anonymized_by = actor
    person.save()
    record_event(
        action="personnel.anonymized",
        actor_user=actor,
        department=person.department,
        target_type="person",
        target_uuid=person.id,
    )
    _mark_visible_station_scopes(person=person, actor=actor)
    return person
