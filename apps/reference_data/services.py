# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.contrib.gis.geos import Point
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models.deletion import ProtectedError

from apps.audit.services import record_event
from apps.authorization.services import require_department_admin
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Station
from apps.privacy.operations import operational_consent, reconcile_after_removal
from apps.privacy.types import DataScope
from apps.publications.services import mark_dirty
from apps.reference_data.models import (
    FirePlan,
    Hydrant,
    KlgvPlan,
    PhonebookDuplicateDecision,
    PhonebookEntry,
)
from apps.reference_data.phonebook import (
    entry_fingerprint,
    entry_review_fingerprint,
    normalize_phone_number,
)
from apps.reference_data.storage import retire_plan_content


def _mark_phonebook_scope_dirty(*, department, station, actor, metadata_only=False) -> None:
    code = "station_phonebook" if station is not None else "department_phonebook"
    if (
        metadata_only
        and not department.dataset_scopes.filter(dataset_type_code=code, station=station).exists()
    ):
        return
    mark_dirty(
        department=department,
        station=station,
        dataset_type_code=code,
        actor=actor,
        only_if_changed=metadata_only,
    )


@transaction.atomic
def create_phonebook_entry(
    *, actor, department, portal_subject_id=None, **values
) -> PhonebookEntry:
    lock_department_sources(department.pk)
    require_department_admin(actor, department)
    if "privacy_subject" in values or "privacy_subject_id" in values:
        raise ValidationError("Use identity reconciliation to link a privacy subject.")
    station = values.get("station")
    if station is not None:
        if not Station.objects.filter(pk=station.pk, department=department, active=True).exists():
            raise PermissionDenied("Select an active station in this department.")
    entry = PhonebookEntry(department=department, **values)
    entry.phone_number = normalize_phone_number(entry.phone_number)
    if portal_subject_id is not None:
        from apps.privacy.transfers import lock_transfer_subject

        entry.privacy_subject = lock_transfer_subject(
            actor=actor,
            department=department,
            subject_id=portal_subject_id,
            scope=DataScope.PHONEBOOK,
        )
    entry.full_clean()
    if entry.personal_email and not (entry.first_name.strip() and entry.last_name.strip()):
        raise ValidationError("Eine dienstliche E-Mail-Adresse erfordert Vor- und Nachnamen.")
    gate = operational_consent(department)
    gate.check(entry, station_id=entry.station_id, portal_subject_id=portal_subject_id)
    if (
        portal_subject_id is not None
        and PhonebookEntry.objects.filter(
            department=department,
            privacy_subject_id=portal_subject_id,
            station=entry.station,
            function=entry.function,
            phone_number=entry.phone_number,
            organization_unit=entry.organization_unit,
        ).exists()
    ):
        raise ValidationError("Für diese Person gibt es bereits einen entsprechenden Eintrag.")
    entry.save()
    gate.changed(entry, actor=actor, station_id=entry.station_id)
    record_event(
        action="reference_data.phonebook_created",
        actor_user=actor,
        department=department,
        station=station,
        target_type="phonebook_entry",
        target_uuid=entry.id,
    )
    _mark_phonebook_scope_dirty(department=department, station=station, actor=actor)
    return entry


@transaction.atomic
def update_phonebook_entry(*, actor, entry: PhonebookEntry, **values) -> PhonebookEntry:
    entry = _lock_phonebook_entry_for_edit(actor=actor, entry=entry)
    old_station = entry.station
    published_fields = (
        "station",
        "first_name",
        "last_name",
        "organization_unit",
        "function",
        "phone_number",
    )
    original = {field: getattr(entry, field) for field in (*published_fields, "personal_email")}
    for field in original.keys() & values.keys():
        setattr(entry, field, values[field])
    _require_active_phonebook_station(entry)
    entry.phone_number = normalize_phone_number(entry.phone_number)
    entry.full_clean()
    if (
        entry.personal_email != original["personal_email"]
        and entry.privacy_subject is not None
        and (
            original["personal_email"]
            or not entry.personal_email
            or entry.personal_email != entry.privacy_subject.email
        )
    ):
        raise ValidationError(
            "Ändern oder entfernen Sie diese verknüpfte E-Mail-Adresse in der Datenschutzübersicht."
        )
    changes = [field for field, value in original.items() if getattr(entry, field) != value]
    if changes:
        gate = operational_consent(entry.department)
        gate.check(entry, station_id=entry.station_id)
        entry.save(update_fields=(*changes, "updated_at"))
        gate.changed(entry, actor=actor, station_id=entry.station_id)
        _audit_phonebook_update(actor=actor, entry=entry, old_station=old_station)
        _mark_phonebook_scope_dirty(
            department=entry.department,
            station=old_station,
            actor=actor,
            metadata_only=not set(changes).intersection(published_fields),
        )
        if old_station != entry.station:
            _mark_phonebook_scope_dirty(
                department=entry.department, station=entry.station, actor=actor
            )
    return entry


@transaction.atomic
def update_phonebook_official_email(*, actor, entry: PhonebookEntry, email: str | None) -> None:
    """Update address metadata omitted from phonebook publication payloads."""
    entry = _lock_phonebook_entry_for_edit(actor=actor, entry=entry)
    _require_active_phonebook_station(entry)
    previous_email = entry.personal_email
    entry.personal_email = email
    entry.full_clean()
    if entry.privacy_subject is None or entry.privacy_subject.email != entry.personal_email:
        raise ValidationError("The linked privacy identity must authorize this address.")
    if entry.personal_email != previous_email:
        operational_consent(entry.department).check(entry)
        entry.save(update_fields=("personal_email", "updated_at"))
        _audit_phonebook_update(actor=actor, entry=entry, old_station=entry.station)
        _mark_phonebook_scope_dirty(
            department=entry.department, station=entry.station, actor=actor, metadata_only=True
        )


def _lock_phonebook_entry_for_edit(*, actor, entry: PhonebookEntry) -> PhonebookEntry:
    lock_department_sources(
        PhonebookEntry.objects.values_list("department_id", flat=True).get(pk=entry.pk)
    )
    entry = PhonebookEntry.objects.select_for_update().get(pk=entry.pk)
    require_department_admin(actor, entry.department)
    if entry.station is not None and entry.station.retired_at is not None:
        raise PermissionDenied("Retired Station entries are historical records.")
    return entry


def _require_active_phonebook_station(entry: PhonebookEntry) -> None:
    if (
        entry.station_id
        and not Station.objects.filter(
            pk=entry.station_id, department_id=entry.department_id, active=True
        ).exists()
    ):
        raise PermissionDenied("Select an active station in this department.")


def _audit_phonebook_update(*, actor, entry: PhonebookEntry, old_station) -> None:
    record_event(
        action="reference_data.phonebook_updated",
        actor_user=actor,
        department=entry.department,
        station=entry.station,
        target_type="phonebook_entry",
        target_uuid=entry.id,
        metadata={
            "old_department": str(entry.department_id),
            "old_station": str(old_station.id) if old_station else None,
        },
    )


@transaction.atomic
def require_current_phonebook_reconciliation_candidate(
    *, actor, department, entry_id, fingerprint: str
) -> PhonebookEntry:
    """Lock and verify the candidate selected by a reconciliation dialog."""
    lock_department_sources(department.pk)
    require_department_admin(actor, department)
    try:
        entry = PhonebookEntry.objects.select_for_update().get(pk=entry_id)
    except (PhonebookEntry.DoesNotExist, ValueError) as error:
        raise ValueError("Selected Phonebook entry is no longer available.") from error
    if entry.department_id != department.id:
        raise ValueError("Selected Phonebook entry is outside this department.")
    if entry_review_fingerprint(entry) != fingerprint:
        raise ValueError("Selected Phonebook entry changed; review it again.")
    return entry


@transaction.atomic
def delete_phonebook_entry(*, actor, entry: PhonebookEntry) -> None:
    lock_department_sources(
        PhonebookEntry.objects.values_list("department_id", flat=True).get(pk=entry.pk)
    )
    entry = PhonebookEntry.objects.select_for_update().get(pk=entry.pk)
    require_department_admin(actor, entry.department)
    entry_id, department, station = entry.id, entry.department, entry.station
    candidates = operational_consent(department).candidates(entry, proposed=False)
    entry.delete()
    reconcile_after_removal(actor=actor, record=entry, candidates=candidates)
    record_event(
        action="reference_data.phonebook_deleted",
        actor_user=actor,
        department=department,
        station=station,
        target_type="phonebook_entry",
        target_uuid=entry_id,
    )
    _mark_phonebook_scope_dirty(department=department, station=station, actor=actor)


@transaction.atomic
def resolve_phonebook_duplicate(
    *,
    actor,
    department,
    first_id,
    second_id,
    first_fingerprint: str,
    second_fingerprint: str,
    action: str,
) -> None:
    lock_department_sources(department.pk)
    require_department_admin(actor, department)
    entries = {
        str(entry.id): entry
        for entry in PhonebookEntry.objects.select_for_update().filter(
            department=department, id__in=(first_id, second_id)
        )
    }
    first, second = entries.get(str(first_id)), entries.get(str(second_id))
    if first is None or second is None or first.id == second.id:
        raise ValueError("This review pair is no longer available.")
    # Candidates are always persisted in UUID order by the scanner.
    if (
        entry_fingerprint(first) != first_fingerprint
        or entry_fingerprint(second) != second_fingerprint
    ):
        raise ValueError("This review pair changed; refresh duplicate review before resolving it.")
    if action == "keep_both":
        PhonebookDuplicateDecision.objects.update_or_create(
            first_entry=first,
            second_entry=second,
            defaults={
                "department": department,
                "first_fingerprint": first_fingerprint,
                "second_fingerprint": second_fingerprint,
            },
        )
        record_event(
            action="reference_data.phonebook_duplicate_kept_both",
            actor_user=actor,
            department=department,
            target_type="phonebook_duplicate_pair",
            metadata={"first_entry": str(first.id), "second_entry": str(second.id)},
        )
        return
    if action == "keep_first":
        delete_phonebook_entry(actor=actor, entry=second)
    elif action == "keep_second":
        delete_phonebook_entry(actor=actor, entry=first)
    else:
        raise ValueError("Unknown duplicate-review action.")


@transaction.atomic
def create_hydrant(
    *,
    actor,
    department,
    longitude: float,
    latitude: float,
    external_identifier: str = "",
    street: str = "",
    house_number: str = "",
    location: str | None = None,
    hydrant_type: str = "",
    diameter_mm: int | None = None,
    status: str = "ACTIVE",
) -> Hydrant:
    require_department_admin(actor, department)
    hydrant = Hydrant.objects.create(
        department=department,
        geometry=Point(longitude, latitude, srid=4326),
        external_identifier=external_identifier.strip(),
        street=street.strip(),
        house_number=house_number.strip(),
        location=location.strip() if location else location,
        hydrant_type=hydrant_type.strip(),
        diameter_mm=diameter_mm,
        status=status,
        source_metadata={},
    )
    record_event(
        action="reference_data.hydrant_created",
        actor_user=actor,
        department=department,
        target_type="hydrant",
        target_uuid=hydrant.id,
    )
    mark_dirty(department=department, dataset_type_code="department_hydrants", actor=actor)
    return hydrant


@transaction.atomic
def update_hydrant(*, actor, hydrant: Hydrant, **values) -> Hydrant:
    hydrant = Hydrant.objects.select_for_update().select_related("department").get(pk=hydrant.pk)
    require_department_admin(actor, hydrant.department)
    previous_publication_values = (
        hydrant.external_identifier,
        hydrant.street,
        hydrant.house_number,
        hydrant.location,
        hydrant.hydrant_type,
        hydrant.diameter_mm,
        hydrant.status,
        hydrant.geometry.ewkt,
    )
    previous_flow_information = hydrant.flow_information
    previous_active = hydrant.active
    for field in (
        "external_identifier",
        "street",
        "house_number",
        "location",
        "hydrant_type",
        "status",
    ):
        if field in values:
            # Preserve the nullable location rather than publishing the text "None".
            value = (
                None
                if field == "location" and values[field] is None
                else str(values[field]).strip()
            )
            setattr(hydrant, field, value)
    if "flow_information" in values:
        hydrant.flow_information = str(values["flow_information"]).strip()
    if "diameter_mm" in values:
        hydrant.diameter_mm = values["diameter_mm"] or None
    if "longitude" in values and "latitude" in values:
        hydrant.geometry = Point(float(values["longitude"]), float(values["latitude"]), srid=4326)
    publication_changed = previous_publication_values != (
        hydrant.external_identifier,
        hydrant.street,
        hydrant.house_number,
        hydrant.location,
        hydrant.hydrant_type,
        hydrant.diameter_mm,
        hydrant.status,
        hydrant.geometry.ewkt,
    )
    changed = publication_changed or hydrant.flow_information != previous_flow_information
    if not changed:
        return hydrant
    hydrant.save()
    new_active = hydrant.active
    record_event(
        action=(
            "reference_data.hydrant_activated"
            if new_active and not previous_active
            else "reference_data.hydrant_deactivated"
            if not new_active and previous_active
            else "reference_data.hydrant_updated"
        ),
        actor_user=actor,
        department=hydrant.department,
        target_type="hydrant",
        target_uuid=hydrant.id,
        metadata={"status": hydrant.status, "diameter_mm": hydrant.diameter_mm},
    )
    if publication_changed:
        mark_dirty(
            department=hydrant.department, dataset_type_code="department_hydrants", actor=actor
        )
    return hydrant


@transaction.atomic
def delete_hydrant(*, actor, hydrant: Hydrant) -> None:
    """Permanently remove an erroneous hydrant without deleting dependencies."""
    hydrant = Hydrant.objects.select_for_update().select_related("department").get(pk=hydrant.pk)
    require_department_admin(actor, hydrant.department)
    hydrant_id = hydrant.id
    department = hydrant.department
    metadata: dict[str, str | int | bool | None] = {
        "external_identifier": hydrant.external_identifier or None,
        "longitude": str(hydrant.geometry.x),
        "latitude": str(hydrant.geometry.y),
    }
    try:
        hydrant.delete()
    except ProtectedError as error:
        raise ValueError("Hydrant cannot be deleted while protected records exist.") from error
    record_event(
        action="reference_data.hydrant_deleted",
        actor_user=actor,
        department=department,
        target_type="hydrant",
        target_uuid=hydrant_id,
        metadata=metadata,
    )
    mark_dirty(department=department, dataset_type_code="department_hydrants", actor=actor)


@transaction.atomic
def set_fire_plan_active(*, actor, fire_plan, active: bool):
    require_department_admin(actor, fire_plan.department)
    previous_active = fire_plan.active
    if previous_active == active:
        return fire_plan
    fire_plan.active = active
    fire_plan.save(update_fields=("active", "updated_at"))
    record_event(
        action=(
            "reference_data.fire_plan_activated"
            if active and not previous_active
            else "reference_data.fire_plan_deactivated"
            if not active and previous_active
            else "reference_data.fire_plan_updated"
        ),
        actor_user=actor,
        department=fire_plan.department,
        target_type="fire_plan",
        target_uuid=fire_plan.id,
        metadata={"active": active},
    )
    mark_dirty(
        department=fire_plan.department, dataset_type_code="department_fire_plans", actor=actor
    )
    return fire_plan


@transaction.atomic
def update_fire_plan(*, actor, fire_plan: FirePlan, **values) -> FirePlan:
    fire_plan = (
        FirePlan.objects.select_for_update().select_related("department").get(pk=fire_plan.pk)
    )
    require_department_admin(actor, fire_plan.department)
    previous = (
        fire_plan.external_identifier,
        fire_plan.object_name,
        fire_plan.address,
        fire_plan.postal_code,
        fire_plan.city,
        fire_plan.fsd_location,
        fire_plan.bmz_location,
        fire_plan.rwa_info,
        fire_plan.location.ewkt if fire_plan.location is not None else None,
    )
    for field in (
        "external_identifier",
        "object_name",
        "address",
        "postal_code",
        "city",
        "fsd_location",
        "bmz_location",
        "rwa_info",
    ):
        if field in values:
            setattr(fire_plan, field, str(values[field] or "").strip())
    if "longitude" in values and "latitude" in values:
        longitude, latitude = values["longitude"], values["latitude"]
        fire_plan.location = (
            Point(float(longitude), float(latitude), srid=4326)
            if longitude is not None and latitude is not None
            else None
        )
    current = (
        fire_plan.external_identifier,
        fire_plan.object_name,
        fire_plan.address,
        fire_plan.postal_code,
        fire_plan.city,
        fire_plan.fsd_location,
        fire_plan.bmz_location,
        fire_plan.rwa_info,
        fire_plan.location.ewkt if fire_plan.location is not None else None,
    )
    if current == previous:
        return fire_plan
    fire_plan.full_clean()
    fire_plan.save()
    record_event(
        action="reference_data.fire_plan_updated",
        actor_user=actor,
        department=fire_plan.department,
        target_type="fire_plan",
        target_uuid=fire_plan.id,
        metadata={"external_identifier": fire_plan.external_identifier or None},
    )
    mark_dirty(
        department=fire_plan.department, dataset_type_code="department_fire_plans", actor=actor
    )
    return fire_plan


@transaction.atomic
def delete_fire_plan(*, actor, fire_plan: FirePlan) -> None:
    """Delete an erroneous, exclusively-owned accepted document after commit."""
    fire_plan = (
        FirePlan.objects.select_for_update().select_related("department").get(pk=fire_plan.pk)
    )
    require_department_admin(actor, fire_plan.department)
    plan_id, department, document_key = fire_plan.id, fire_plan.department, fire_plan.document_key
    metadata: dict[str, str | int | bool | None] = {
        "external_identifier": fire_plan.external_identifier or None,
        "address": fire_plan.address or None,
        "object_name": fire_plan.object_name or None,
    }
    try:
        fire_plan.delete()
    except ProtectedError as error:
        raise ValueError("Fire Plan cannot be deleted while protected records exist.") from error
    record_event(
        action="reference_data.fire_plan_deleted",
        actor_user=actor,
        department=department,
        target_type="fire_plan",
        target_uuid=plan_id,
        metadata=metadata,
    )
    mark_dirty(department=department, dataset_type_code="department_fire_plans", actor=actor)
    retire_plan_content(key=document_key, document_id=plan_id, sha256=fire_plan.sha256)


@transaction.atomic
def set_klgv_plan_active(*, actor, klgv_plan: KlgvPlan, active: bool) -> KlgvPlan:
    """Explicit lifecycle action; an import omission never reaches this path."""
    require_department_admin(actor, klgv_plan.department)
    if klgv_plan.active == active:
        return klgv_plan
    klgv_plan.active = active
    klgv_plan.save(update_fields=("active", "updated_at"))
    record_event(
        action=(
            "reference_data.klgv_plan_activated"
            if active
            else "reference_data.klgv_plan_deactivated"
        ),
        actor_user=actor,
        department=klgv_plan.department,
        target_type="klgv_plan",
        target_uuid=klgv_plan.id,
        metadata={"active": active},
    )
    mark_dirty(
        department=klgv_plan.department,
        dataset_type_code="department_klgv_plans",
        actor=actor,
    )
    return klgv_plan


@transaction.atomic
def update_klgv_plan(*, actor, klgv_plan: KlgvPlan, **values) -> KlgvPlan:
    klgv_plan = (
        KlgvPlan.objects.select_for_update().select_related("department").get(pk=klgv_plan.pk)
    )
    require_department_admin(actor, klgv_plan.department)
    previous = (
        klgv_plan.external_identifier,
        klgv_plan.object_name,
        klgv_plan.address,
        klgv_plan.postal_code,
        klgv_plan.city,
    )
    for field in ("external_identifier", "object_name", "address", "postal_code", "city"):
        if field in values:
            setattr(klgv_plan, field, str(values[field] or "").strip())
    if (
        klgv_plan.external_identifier,
        klgv_plan.object_name,
        klgv_plan.address,
        klgv_plan.postal_code,
        klgv_plan.city,
    ) == previous:
        return klgv_plan
    klgv_plan.full_clean()
    klgv_plan.save()
    record_event(
        action="reference_data.klgv_plan_updated",
        actor_user=actor,
        department=klgv_plan.department,
        target_type="klgv_plan",
        target_uuid=klgv_plan.id,
        metadata={
            "external_identifier": klgv_plan.external_identifier,
            "object_name": klgv_plan.object_name,
        },
    )
    mark_dirty(
        department=klgv_plan.department, dataset_type_code="department_klgv_plans", actor=actor
    )
    return klgv_plan


@transaction.atomic
def delete_klgv_plan(*, actor, klgv_plan: KlgvPlan) -> None:
    klgv_plan = (
        KlgvPlan.objects.select_for_update().select_related("department").get(pk=klgv_plan.pk)
    )
    require_department_admin(actor, klgv_plan.department)
    plan_id, department, document_key = klgv_plan.id, klgv_plan.department, klgv_plan.path
    metadata: dict[str, str | int | bool | None] = {
        "external_identifier": klgv_plan.external_identifier,
        "object_name": klgv_plan.object_name,
    }
    try:
        klgv_plan.delete()
    except ProtectedError as error:
        raise ValueError("KLGV plan cannot be deleted while protected records exist.") from error
    record_event(
        action="reference_data.klgv_plan_deleted",
        actor_user=actor,
        department=department,
        target_type="klgv_plan",
        target_uuid=plan_id,
        metadata=metadata,
    )
    mark_dirty(department=department, dataset_type_code="department_klgv_plans", actor=actor)
    retire_plan_content(key=document_key, document_id=plan_id, sha256=klgv_plan.sha256)
