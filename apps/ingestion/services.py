# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Canonical ingestion orchestration.

No function in this module calls a publication builder.  It commits canonical
rows first, then marks each unique publication scope dirty once in the same
transaction.  The worker pipeline remains the only artifact producer.
"""

import csv
import hashlib
import io
import json
import logging
import os
import shutil
import uuid
import zipfile
from collections import Counter, defaultdict
from copy import copy
from datetime import timedelta
from typing import Any, cast

from django.conf import settings
from django.contrib.gis.geos import Point
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.assignments.models import PersonnelStationAssignment, effective_personnel_assignment_at
from apps.assignments.services import AssignmentError, current_home_assignment, transfer_home
from apps.audit.services import record_event
from apps.authorization.services import require_department_admin, require_system_admin
from apps.file_library.locking import lock_department_sources
from apps.ingestion.dangerous_goods import DangerousGoodsValidationError, validate_dangerous_goods
from apps.ingestion.maintenance import PERSONAL_DOMAINS, minimize_personal_import
from apps.ingestion.models import ImportBatch
from apps.ingestion.parsers import (
    ImportValidationError,
    parse_hydrants,
    parse_personnel,
    parse_phonebook,
    parse_station_vehicles,
)
from apps.ingestion.pdf_packages import manifest_member_name, parse_pdf_package
from apps.ingestion.storage import ImportStorageError, read_staged, remove_staged, stage_upload
from apps.organizations.models import Department, Station, Vehicle
from apps.organizations.services import create_station, create_vehicle
from apps.personnel.models import Person
from apps.personnel.services import (
    PersonnelError,
    create_person,
    set_commander_eligibility,
    update_person,
)
from apps.privacy.operations import OperationalConsent, OperationalConsentError, operational_import
from apps.privacy.validators import normalize_identity_name
from apps.publications.models import DatasetScopeState, DatasetSourceRevision
from apps.publications.services import mark_dirty
from apps.reference_data.models import FirePlan, Hydrant, KlgvPlan, PhonebookEntry
from apps.reference_data.pdf_feedback import pdf_error_message, pdf_message
from apps.reference_data.pdf_sandbox import PdfSanitizerContentError, PdfSanitizerError
from apps.reference_data.pdf_validation import PdfValidationError
from apps.reference_data.phonebook import (
    entry_review_fingerprint,
    find_entry_duplicate_candidates,
    normalize_phone_number,
)
from apps.reference_data.services import create_phonebook_entry, update_phonebook_entry
from apps.reference_data.storage import (
    StorageError as ReferenceDataStorageError,
)
from apps.reference_data.storage import (
    cleanup,
    output_path,
    process_pdf,
    promote_preview,
    promotion_batch,
    retire_plan_content,
    write_quarantine,
)


class ImportError(ValueError):
    """Safe user-facing ingestion failure."""


# Internal bulk-write chunk size. Large authoritative hydrant snapshots are
# written with bulk_create/bulk_update in batches of this size inside a single
# surrounding transaction; the chunk size never changes the logical outcome.
_INGESTION_BULK_BATCH_SIZE = 1_000

logger = logging.getLogger(__name__)


def _locked_dangerous_goods_scope() -> DatasetScopeState:
    """Get the system source scope under the same lock used by publication."""
    scope = (
        DatasetScopeState.objects.select_for_update()
        .filter(
            scope_type="SYSTEM",
            department__isnull=True,
            station__isnull=True,
            dataset_type_code="dangerous_goods",
        )
        .first()
    )
    if scope is not None:
        return scope
    candidate = DatasetScopeState(
        scope_type="SYSTEM", department=None, station=None, dataset_type_code="dangerous_goods"
    )
    candidate.full_clean()
    try:
        with transaction.atomic():
            candidate.save()
    except IntegrityError:
        pass
    return DatasetScopeState.objects.select_for_update().get(
        scope_type="SYSTEM",
        department__isnull=True,
        station__isnull=True,
        dataset_type_code="dangerous_goods",
    )


def create_dangerous_goods_preview(*, actor, filename: str, payload: bytes) -> ImportBatch:
    """Validate and stage one curated file without changing the active source."""
    require_system_admin(actor)
    batch = ImportBatch(
        domain=ImportBatch.Domain.DANGEROUS_GOODS,
        department=None,
        import_format=ImportBatch.Format.JSON,
        import_mode=ImportBatch.Mode.AUTHORITATIVE_SNAPSHOT,
        original_filename=filename[:255],
        actor=actor,
        staging_key=f"pending-{uuid.uuid4()}.source",
    )
    try:
        _, summary = validate_dangerous_goods(payload)
        if len(payload) > settings.MAX_STRUCTURED_IMPORT_BYTES:
            raise ImportError("Import exceeds the configured source size limit.")
    except (DangerousGoodsValidationError, ImportError) as error:
        batch.status = ImportBatch.Status.INVALID
        batch.upload_sha256 = hashlib.sha256(payload).hexdigest()
        batch.validation_errors = [{"code": "invalid_dangerous_goods", "message": str(error)}]
        batch.validation_summary = {"error_count": 1}
        batch.save()
        return batch
    with transaction.atomic():
        scope = _locked_dangerous_goods_scope()
        key, digest = stage_upload(batch_id=batch.id, payload=payload)
        batch.staging_key, batch.upload_sha256 = key, digest
        batch.baseline = {"source_revision": scope.source_revision}
        batch.normalized_intent = {"summary": summary}
        batch.validation_summary = {"error_count": 0, **summary, "byte_size": len(payload)}
        batch.status, batch.previewed_at = ImportBatch.Status.PREVIEW_READY, timezone.now()
        batch.add_count = 1
        batch.save()
    record_event(
        action="ingestion.dangerous_goods_preview_created",
        actor_user=actor,
        department=None,
        target_type="import_batch",
        target_uuid=batch.id,
        metadata={"source_sha256": batch.upload_sha256, "byte_size": len(payload), **summary},
    )
    return batch


@transaction.atomic
def apply_dangerous_goods_preview(*, actor, batch_id) -> ImportBatch:
    """Atomically install a still-current curated source, retaining exact bytes."""
    require_system_admin(actor)
    batch = (
        ImportBatch.objects.select_for_update(of=("self",))
        .select_related("department")
        .get(pk=batch_id)
    )
    if (
        batch.department_id is not None
        or batch.station_id is not None
        or batch.domain != ImportBatch.Domain.DANGEROUS_GOODS
        or batch.status != ImportBatch.Status.PREVIEW_READY
    ):
        raise ImportError("Dangerous-goods import batch is not confirmable.")
    try:
        payload = read_staged(key=batch.staging_key)
    except ImportStorageError as error:
        _fail_batch(batch, "staging_unavailable")
        raise ImportError("Preview source is unavailable; create a new preview.") from error
    if hashlib.sha256(payload).hexdigest() != batch.upload_sha256:
        _fail_batch(batch, "staging_hash_mismatch")
        raise ImportError("Preview source changed; create a new preview.")
    try:
        _, summary = validate_dangerous_goods(payload)
    except DangerousGoodsValidationError as error:
        raise ImportError(str(error)) from error
    scope = _locked_dangerous_goods_scope()
    if batch.baseline.get("source_revision") != scope.source_revision:
        raise ImportError("Dangerous-goods source changed; re-preview is required.")
    current = DatasetSourceRevision.objects.filter(
        scope_state=scope, source_revision=scope.source_revision
    ).first()
    if current is not None and current.sha256 == batch.upload_sha256:
        batch.status, batch.applied_at, batch.unchanged_count = (
            ImportBatch.Status.APPLIED,
            timezone.now(),
            1,
        )
        batch.validation_summary = {
            "error_count": 0,
            "no_op": True,
            **summary,
            "byte_size": len(payload),
        }
        batch.save(update_fields=("status", "applied_at", "unchanged_count", "validation_summary"))
        record_event(
            action="ingestion.dangerous_goods_noop",
            actor_user=actor,
            department=batch.department,
            target_type="import_batch",
            target_uuid=batch.id,
            metadata={"source_sha256": batch.upload_sha256, "byte_size": len(payload), **summary},
        )
        return batch
    DatasetSourceRevision.objects.create(
        scope_state=scope,
        source_revision=scope.source_revision + 1,
        sha256=batch.upload_sha256,
        byte_size=len(payload),
        import_summary=summary,
        plaintext=payload,
        created_by=actor,
    )
    mark_dirty(department=batch.department, dataset_type_code="dangerous_goods", actor=actor)
    batch.status, batch.applied_at, batch.add_count = ImportBatch.Status.APPLIED, timezone.now(), 1
    batch.affected_scopes = [{"dataset_type_code": "dangerous_goods", "station_id": None}]
    batch.validation_summary = {"error_count": 0, **summary, "byte_size": len(payload)}
    batch.save(
        update_fields=("status", "applied_at", "add_count", "affected_scopes", "validation_summary")
    )
    record_event(
        action="ingestion.dangerous_goods_applied",
        actor_user=actor,
        department=batch.department,
        target_type="import_batch",
        target_uuid=batch.id,
        metadata={"source_sha256": batch.upload_sha256, "byte_size": len(payload), **summary},
    )
    return batch


def _log_sanitizer_failure(
    *,
    batch,
    domain: str,
    source_sha256: str,
    job_uuid: str,
    stage: str,
    error: BaseException,
    input_bytes: int,
) -> None:
    """Log only safe diagnostic metadata for a rejected PDF sanitizer stage."""
    logger.warning(
        "PDF sanitizer rejected member batch_id=%s domain=%s source_sha256=%s "
        "sanitizer_job=%s stage=%s exception=%s code=%s input_bytes=%d",
        str(batch.id),
        domain,
        source_sha256,
        job_uuid,
        stage,
        type(error).__name__,
        str(getattr(error, "code", "") or ""),
        input_bytes,
    )


def create_single_preview(
    *,
    actor,
    department,
    domain: str,
    values: dict[str, object],
    pdf_bytes: bytes | None = None,
    original_filename: str = "manual-entry",
    station=None,
) -> ImportBatch:
    """Normalize one form submission through the exact batch parser/apply path.

    UI callers never save a canonical record directly. A one-record CSV or a
    one-document ZIP is only a transport envelope; validation, diffing, stale
    checks, audit, and apply remain identical to file imports.
    """
    if domain == ImportBatch.Domain.HYDRANTS:
        payload = _csv_payload(
            (
                "external_identifier",
                "longitude",
                "latitude",
                "street",
                "house_number",
                "location",
                "hydrant_type",
                "diameter_mm",
                "status",
            ),
            values,
        )
        return create_preview(
            actor=actor,
            department=department,
            domain=domain,
            import_format=ImportBatch.Format.CSV,
            import_mode=ImportBatch.Mode.MERGE,
            filename=original_filename,
            payload=payload,
            station=station,
        )
    if domain == ImportBatch.Domain.PERSONNEL:
        payload = _csv_payload(
            (
                "personnel_number",
                "first_name",
                "last_name",
                "home_station",
                "incident_commander_eligible",
                "email",
            ),
            values
            | {
                "home_station": values.get("home_station")
                or (station.short_code if station else "")
            },
        )
        return create_preview(
            actor=actor,
            department=department,
            domain=domain,
            import_format=ImportBatch.Format.CSV,
            import_mode=ImportBatch.Mode.UPSERT,
            filename=original_filename,
            payload=payload,
            station=station,
        )
    if domain in {ImportBatch.Domain.FIRE_PLANS, ImportBatch.Domain.KLGV_PLANS}:
        if not pdf_bytes:
            raise ImportError("A PDF document is required.")
        payload = _single_pdf_package(domain=domain, values=values, pdf_bytes=pdf_bytes)
        return create_preview(
            actor=actor,
            department=department,
            domain=domain,
            import_format=ImportBatch.Format.ZIP,
            import_mode=ImportBatch.Mode.UPSERT,
            filename=original_filename,
            payload=payload,
            station=station,
        )
    raise ImportError("Unsupported single import domain.")


def _csv_payload(fields: tuple[str, ...], values: dict[str, object]) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerow(
        {
            field: (
                str(values[field]).lower()
                if isinstance(values.get(field), bool)
                else values.get(field, "")
            )
            for field in fields
        }
    )
    return output.getvalue().encode("utf-8")


def _single_pdf_package(*, domain: str, values: dict[str, object], pdf_bytes: bytes) -> bytes:
    fields: tuple[str, ...]
    if domain == ImportBatch.Domain.FIRE_PLANS:
        fields = (
            "external_identifier",
            "filename",
            "object_name",
            "address",
            "postal_code",
            "city",
            "longitude",
            "latitude",
            "fsd_location",
            "bmz_location",
            "rwa_info",
            "action",
        )
        row = {
            "external_identifier": values.get("external_identifier", ""),
            "filename": "document.pdf",
            "object_name": values.get("object_name", ""),
            "address": values.get("address", ""),
            "postal_code": values.get("postal_code", ""),
            "city": values.get("city", ""),
            "longitude": values.get("longitude", ""),
            "latitude": values.get("latitude", ""),
            "fsd_location": values.get("fsd_location", ""),
            "bmz_location": values.get("bmz_location", ""),
            "rwa_info": values.get("rwa_info", ""),
            "action": "upsert",
        }
    else:
        fields = (
            "external_identifier",
            "filename",
            "object_name",
            "address",
            "postal_code",
            "city",
            "longitude",
            "latitude",
            "action",
        )
        row = {
            "external_identifier": values.get("external_identifier", ""),
            "filename": "document.pdf",
            "object_name": values.get("object_name", ""),
            "address": values.get("address", ""),
            "postal_code": values.get("postal_code", ""),
            "city": values.get("city", ""),
            "longitude": values.get("longitude", ""),
            "latitude": values.get("latitude", ""),
            "action": "upsert",
        }
    manifest = _csv_payload(fields, row)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(manifest_member_name(domain), manifest)
        archive.writestr("document.pdf", pdf_bytes)
    return output.getvalue()


def _fingerprint(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _hydrant_identifiers(rows) -> list[str]:
    """Return the deduplicated, sorted, non-empty identifiers present in *rows*.

    The baseline and comparison set are scoped to these identifiers so a manual
    one-record edit never materializes or fingerprints the whole department.
    """
    return sorted(
        {str(row["external_identifier"]) for row in rows if str(row["external_identifier"])}
    )


def _hydrant_baseline(*, department, identifiers) -> dict[str, str]:
    """Fingerprint only the canonical hydrants relevant to *identifiers*.

    The set of identifiers is taken directly from the import, so this scales
    O(number of imported identifiers), not O(department hydrant count).  All
    fields later read by ``_hydrant_business_values`` are declared in ``only``
    so no deferred-field N+1 query can occur.
    """
    identifiers = [identifier for identifier in identifiers if identifier]
    if not identifiers:
        return {}
    return {
        hydrant.external_identifier: _fingerprint(
            {
                "updated_at": hydrant.updated_at.isoformat(),
                "business_values": _hydrant_business_values(hydrant),
            }
        )
        for hydrant in Hydrant.objects.filter(
            department=department, external_identifier__in=identifiers
        ).only(
            "external_identifier",
            "updated_at",
            "status",
            "geometry",
            "street",
            "house_number",
            "location",
            "hydrant_type",
            "diameter_mm",
        )
    }


def _hydrant_business_values(hydrant_or_row) -> dict[str, object]:
    """The import's canonical business representation, never persistence metadata."""
    if isinstance(hydrant_or_row, Hydrant):
        return {
            "longitude": hydrant_or_row.geometry.x,
            "latitude": hydrant_or_row.geometry.y,
            "street": hydrant_or_row.street,
            "house_number": hydrant_or_row.house_number,
            "location": hydrant_or_row.location,
            "hydrant_type": hydrant_or_row.hydrant_type,
            "diameter_mm": hydrant_or_row.diameter_mm,
            "status": hydrant_or_row.status,
        }
    return {
        field: hydrant_or_row[field]
        for field in (
            "longitude",
            "latitude",
            "street",
            "house_number",
            "location",
            "hydrant_type",
            "diameter_mm",
            "status",
        )
    }


def _hydrant_changed_fields(*, current: Hydrant, proposed: dict[str, object]) -> list[str]:
    current_values = _hydrant_business_values(current)
    proposed_values = _hydrant_business_values(proposed)
    return [field for field in proposed_values if current_values[field] != proposed_values[field]]


_PERSONNEL_IMPORT_CONTRACT = 3


def _personnel_inventory(*, department):
    return (
        Person.objects.filter(department=department)
        .exclude(lifecycle_status=Person.LifecycleStatus.REMOVED)
        .select_related("privacy_subject")
        .order_by("id")
    )


def _personnel_baseline(*, department) -> dict[str, str]:
    people = [
        (
            str(person.pk),
            person.updated_at.isoformat(),
            person.active,
            person.lifecycle_status,
            person.email,
            person.first_name,
            person.last_name,
            person.personnel_number,
            person.display_name,
            person.incident_commander_eligible,
            str(person.privacy_subject_id),
            person.privacy_subject.email if person.privacy_subject else None,
            str(person.privacy_subject.merged_into_id) if person.privacy_subject else None,
        )
        for person in _personnel_inventory(department=department)
    ]
    homes = list(
        PersonnelStationAssignment.objects.filter(
            effective_personnel_assignment_at(timezone.now()),
            person__department=department,
            person__active=True,
            assignment_type=PersonnelStationAssignment.AssignmentType.HOME,
        )
        .order_by("id")
        .values_list("person_id", "station_id", "valid_from", "valid_until")
    )
    stations = list(
        Station.objects.filter(department=department)
        .order_by("id")
        .values_list("id", "active", "retired_at", "name", "short_code")
    )
    return {"identity": _fingerprint((people, homes, stations))}


def _personnel_match_keys(*, first_name, last_name, email, personnel_number):
    name = (normalize_identity_name(first_name), normalize_identity_name(last_name))
    keys = [("name", name)] if all(name) else []
    if email:
        keys.append(("email", email.strip().casefold()))
    if personnel_number:
        keys.append(("number", personnel_number))
    return keys


def _personnel_row_keys(row):
    return _personnel_match_keys(
        first_name=row["first_name"],
        last_name=row["last_name"],
        email=row.get("email"),
        personnel_number=row.get("personnel_number"),
    )


def _personnel_consent_record(department, row, current=None):
    record = copy(current) if current is not None else Person(department=department)
    record.first_name = row["first_name"]
    record.last_name = row["last_name"]
    record.email = row.get("email", record.email)
    return record


def _check_import_consent(expected, actual):
    fingerprint, label = actual
    if fingerprint != expected:
        raise ImportError(
            "Datenschutzangaben haben sich geändert. Erstellen Sie eine neue Vorschau."
        )
    if label == "Verarbeitung gesperrt":
        raise ImportError("Schließen Sie die gesperrte Zeile aus oder klären Sie die Identität.")
    if label == "Identitätsprüfung erforderlich":
        raise ImportError("Klären Sie die Identität oder schließen Sie die Zeile aus.")


def _personnel_import_intent(*, rows, department, fallback_station=None):
    consent = OperationalConsent(department, prepare_reviews=True)
    existing = defaultdict(list)
    for person in _personnel_inventory(department=department):
        address = (person.email or "").strip().casefold()
        for key in _personnel_match_keys(
            first_name=person.first_name,
            last_name=person.last_name,
            email=address,
            personnel_number=person.personnel_number if person.active else None,
        ):
            existing[key].append(person)
        linked_email = person.privacy_subject.email if person.privacy_subject else None
        if linked_email and linked_email != address:
            existing[("email", linked_email)].append(person)
    homes = dict(
        PersonnelStationAssignment.objects.filter(
            effective_personnel_assignment_at(timezone.now()),
            person__department=department,
            person__active=True,
            assignment_type=PersonnelStationAssignment.AssignmentType.HOME,
        )
        .order_by("valid_from", "id")
        .values_list("person_id", "station__name")
    )
    frequencies = Counter(key for row in rows for key in _personnel_row_keys(row))
    station_refs = {}
    intent: list[dict[str, Any]] = []
    review_items: list[dict[str, Any]] = []
    for index, source in enumerate(rows):
        row = dict(source)
        row["key"] = f"personnel:{index}"
        row["identity_key"] = f"personnel-identity:{index}"
        keys = _personnel_row_keys(row)
        name_matches = existing.get(keys[0], []) if keys and keys[0][0] == "name" else []
        email_matches = existing.get(("email", row.get("email")), [])
        number_matches = existing.get(("number", row.get("personnel_number")), [])
        # Large ambiguous groups require narrowing the source data before review.
        bounded = max(len(name_matches), len(email_matches), len(number_matches)) <= 25
        plausible = {p.pk: p for p in (*email_matches, *name_matches)} if bounded else {}
        repeated = any(frequencies[key] > 1 for key in keys)
        current = None
        if bounded and len(plausible) == 1 and len(email_matches) == 1 and not repeated:
            match = next(iter(plausible.values()))
            if (
                match in name_matches
                and (match.email or "").strip().casefold() == row.get("email")
                and match.active
                and all(p.pk == match.pk for p in number_matches)
            ):
                current = match
        row["person_id"] = str(current.pk) if current else None
        row["action"] = "existing" if current else "new"
        item = {
            "display_name": f"{row['first_name']} {row['last_name']}",
            "personnel_number": row.get("personnel_number", ""),
        }
        if current is None and (not bounded or plausible or number_matches or repeated):
            candidates = [
                p
                for p in plausible.values()
                if p.active
                and all(owner.pk == p.pk for owner in number_matches)
                and (not email_matches or p in email_matches)
            ]
            can_create = (
                bounded
                and not email_matches
                and not number_matches
                and (
                    not plausible
                    or bool(row.get("email"))
                    and all(p.email and p.active for p in plausible.values())
                )
            )
            row.update(
                action="review",
                candidate_person_ids=[str(p.pk) for p in candidates],
                allow_new=can_create,
            )
            review_items.append(
                {
                    **item,
                    "key": row["identity_key"],
                    "kind": "personnel_identity",
                    "email": row.get("email", ""),
                    "candidates": [
                        {
                            "id": str(p.pk),
                            "name": p.display_name,
                            "email": p.email,
                            "personnel_number": p.personnel_number,
                            "home_station": homes.get(p.pk),
                        }
                        for p in candidates
                    ],
                    "allow_new": can_create,
                    "number_conflict": bool(number_matches) and not candidates,
                    "batch_conflict": repeated,
                }
            )

        reference = row["home_station"].strip()
        if not reference and fallback_station is not None and current is None:
            row["home_station_resolution"] = {
                "state": "existing",
                "station_id": str(fallback_station.id),
                "new_only": True,
            }
        elif not reference and (current is not None or row.get("candidate_person_ids")):
            row["home_station_resolution"] = {"state": "retain"}
        elif not reference:
            row["home_station_resolution"] = {"state": "missing"}
            review_items.append(
                {
                    **item,
                    "key": row["key"],
                    "kind": "personnel_missing_home_station",
                    "reference": "(blank)",
                }
            )
        else:
            if reference not in station_refs:
                station_refs[reference] = _station_matches(
                    department=department, short_code=reference, name=reference
                )
            matches = station_refs[reference]
            if len(matches) == 1:
                row["home_station_resolution"] = {
                    "state": "existing",
                    "station_id": str(matches[0].id),
                }
            else:
                row["home_station_resolution"] = {"state": "ambiguous" if matches else "missing"}
                review_items.append(
                    {
                        **item,
                        "key": row["key"],
                        "reference": reference,
                        "kind": "personnel_ambiguous_home_station"
                        if matches
                        else "personnel_missing_home_station",
                        "candidate_ids": [str(station.id) for station in matches],
                    }
                )
        site_id = row["home_station_resolution"].get("station_id")
        station_id = uuid.UUID(site_id) if site_id else None
        row["privacy_fingerprint"], row["privacy_status"] = consent.import_status(
            _personnel_consent_record(department, row, current),
            station_id=station_id,
            commander=bool(row["incident_commander_eligible"]),
        )
        row["privacy_targets"] = {
            str(person.pk): consent.import_status(
                _personnel_consent_record(department, row, person),
                station_id=station_id,
                commander=bool(row["incident_commander_eligible"]),
            )[0]
            for person in plausible.values()
            if person.active
        }
        intent.append(row)
    return intent, review_items


def _require_current_personnel_preview(batch: ImportBatch) -> None:
    if (
        batch.normalized_intent.get("personnel_contract") != _PERSONNEL_IMPORT_CONTRACT
        or batch.previewed_at is None
        or batch.previewed_at
        < timezone.now() - timedelta(days=settings.IMPORT_PREVIEW_RETENTION_DAYS)
        or _personnel_baseline(department=batch.department) != batch.baseline
    ):
        raise ImportError(
            "Personnel preview expired or its identity evidence changed; re-preview is required."
        )


def _station_reference_key(value: object) -> str:
    """Normalize an imported Station reference without changing its display value."""
    return " ".join(str(value or "").split()).casefold()


def _station_vehicle_baseline(*, department) -> dict[str, str]:
    """Fingerprint the canonical rows which Station/Vehicle import may observe."""
    stations = Station.objects.filter(department=department).only("id", "updated_at", "active")
    vehicles = Vehicle.objects.filter(department=department).only("id", "updated_at", "active")
    return {
        **{
            f"station:{station.id}": _fingerprint(
                {"updated_at": station.updated_at.isoformat(), "active": station.active}
            )
            for station in stations
        },
        **{
            f"vehicle:{vehicle.id}": _fingerprint(
                {"updated_at": vehicle.updated_at.isoformat(), "active": vehicle.active}
            )
            for vehicle in vehicles
        },
    }


def _station_matches(*, department, short_code: str, name: str) -> list[Station]:
    """Resolve operational identities before checking for retired-only references."""
    stations = Station.objects.filter(department=department).only("id", "short_code", "name")
    active = list(stations.filter(active=True, retired_at__isnull=True))
    code_key = _station_reference_key(short_code)
    name_key = _station_reference_key(name)
    matches = [
        station
        for station in active
        if code_key and _station_reference_key(station.short_code) == code_key
    ] or [
        station
        for station in active
        if name_key and _station_reference_key(station.name) == name_key
    ]
    if matches:
        return matches
    if any(
        (code_key and _station_reference_key(station.short_code) == code_key)
        or (name_key and _station_reference_key(station.name) == name_key)
        for station in stations.filter(retired_at__isnull=False).iterator()
    ):
        raise ImportError(
            "A Station reference matches a permanently retired Station without an active match. "
            "Check the Station name and Short Code and create a new preview."
        )
    return []


def _phonebook_baseline(*, department) -> dict[str, str]:
    return {
        str(entry.pk): _fingerprint(
            (
                entry_review_fingerprint(entry),
                entry.privacy_subject.email if entry.privacy_subject else None,
            )
        )
        for entry in PhonebookEntry.objects.filter(department=department).select_related(
            "privacy_subject"
        )
    }


def _phonebook_intent(*, rows, department):
    consent = OperationalConsent(department, prepare_reviews=True)
    intent, review_items = [], []
    entries = list(
        PhonebookEntry.objects.filter(department=department)
        .select_related("station")
        .order_by("id")
    )
    for index, source in enumerate(rows):
        row = dict(source)
        scope = row.pop("scope")
        if _station_reference_key(scope) == "department":
            station = None
        else:
            matches = _station_matches(department=department, short_code=scope, name=scope)
            if not matches:
                raise ImportError(
                    f"Row {index + 2}: Unknown Phonebook scope. Use 'department' or enter the "
                    "Short Code or full name of an active Station in this Department."
                )
            if len(matches) > 1:
                raise ImportError(f"Row {index + 2}: ambiguous Phonebook scope.")
            station = matches[0]
        row["phone_number"] = normalize_phone_number(str(row["phone_number"]))
        row["station_id"] = str(station.id) if station else None
        row["scope_label"] = station.name if station else "Department"
        row["row_index"] = index
        staged = PhonebookEntry(
            department=department,
            station=station,
            personal_email=row.get("personal_email"),
            **{
                field: row[field]
                for field in (
                    "first_name",
                    "last_name",
                    "organization_unit",
                    "function",
                    "phone_number",
                )
            },
        )
        candidates = find_entry_duplicate_candidates(
            entry=staged,
            department=department,
            inventory=entries,
        )
        row["candidates"] = [
            {
                "id": str(candidate.second.id),
                "station_id": str(candidate.second.station_id)
                if candidate.second.station_id
                else None,
                "fingerprint": candidate.second_fingerprint,
                "reasons": list(candidate.reasons),
                "conflicts": list(candidate.conflicts),
                "name": candidate.second.display_name,
                "function": candidate.second.function,
                "phone_number": candidate.second.phone_number,
                "personal_email": candidate.second.personal_email,
                "scope": candidate.second.scope_label,
            }
            for candidate in candidates
            if candidate.second.station is None or candidate.second.station.active
        ]
        row["privacy_fingerprint"], row["privacy_status"] = consent.import_status(
            staged,
            station_id=staged.station_id,
        )
        by_id = {str(candidate.second.pk): candidate.second for candidate in candidates}
        for option in row["candidates"]:
            original = by_id[option["id"]]
            proposal = copy(staged)
            proposal.pk = original.pk
            proposal.privacy_subject_id = original.privacy_subject_id
            proposal.personal_email = proposal.personal_email or original.personal_email
            option["privacy_fingerprint"], option["privacy_status"] = consent.import_status(
                proposal,
                station_id=proposal.station_id,
            )
        row["key"] = f"phonebook:{index}"
        row["candidate_index"] = 0
        needs_review = bool(row["candidates"]) or row["privacy_status"] in {
            "Verarbeitung gesperrt",
            "Identitätsprüfung erforderlich",
        }
        row["resolution"] = "pending" if needs_review else "create"
        intent.append(row)
        if needs_review:
            review_items.append({"key": row["key"], "row_index": index})
    return intent, review_items


def phonebook_review_context(batch: ImportBatch) -> dict[str, Any]:
    rows = [dict(row) for row in batch.normalized_intent.get("rows", []) if isinstance(row, dict)]
    current = next((row for row in rows if row.get("resolution") == "pending"), None)
    review_items = batch.validation_summary.get("review_items", [])
    summary = {
        "create": sum(row.get("resolution") == "create" for row in rows),
        "update": sum(row.get("resolution") == "update" for row in rows),
        "skip": sum(row.get("resolution") == "skip" for row in rows),
        "errors": len(batch.validation_errors),
        "pending": sum(row.get("resolution") == "pending" for row in rows),
    }
    if current is not None:
        position = int(current.get("candidate_index", 0))
        candidates = current.get("candidates", [])
        current["candidate"] = candidates[position] if position < len(candidates) else None
        current["has_next"] = position + 1 < len(candidates)
    progress = None
    if current is not None:
        progress = {
            "current": next(
                index
                for index, row in enumerate(review_items, start=1)
                if row.get("row_index") == current.get("row_index")
            ),
            "total": len(review_items),
        }
    return {"current": current, "summary": summary, "progress": progress}


@transaction.atomic
def set_phonebook_reconciliation(*, actor, batch_id, row_index: int, action: str) -> ImportBatch:
    department_id = ImportBatch.objects.values_list("department_id", flat=True).get(pk=batch_id)
    if department_id is not None:
        lock_department_sources(department_id)
    batch = (
        ImportBatch.objects.select_for_update(of=("self",))
        .select_related("department")
        .get(pk=batch_id)
    )
    require_department_admin(actor, batch.department)
    if (
        batch.status != ImportBatch.Status.PREVIEW_READY
        or batch.domain != ImportBatch.Domain.PHONEBOOK
    ):
        raise ImportError("Phonebook review is unavailable.")
    rows = [dict(row) for row in batch.normalized_intent.get("rows", []) if isinstance(row, dict)]
    if row_index < 0 or row_index >= len(rows) or rows[row_index].get("resolution") != "pending":
        raise ImportError("Phonebook review target is unavailable.")
    row = rows[row_index]
    candidates = row.get("candidates", [])
    index = int(row.get("candidate_index", 0))
    if action == "next":
        if index + 1 >= len(candidates):
            raise ImportError("No further candidate is available; create or skip this row.")
        row["candidate_index"] = index + 1
    elif action in {"create", "skip"}:
        if action == "create" and row.get("privacy_status") in {
            "Verarbeitung gesperrt",
            "Identitätsprüfung erforderlich",
        }:
            raise ImportError("Schließen Sie die Zeile aus oder klären Sie die Identität.")
        row["resolution"] = action
    elif action == "update":
        if index >= len(candidates):
            raise ImportError("Select a valid Phonebook candidate.")
        if (
            row.get("privacy_status") == "Verarbeitung gesperrt"
            or candidates[index].get("privacy_status") == "Verarbeitung gesperrt"
        ):
            raise ImportError(
                "Schließen Sie die gesperrte Zeile aus oder klären Sie die Identität."
            )
        target_id = str(candidates[index]["id"])
        if not PhonebookEntry.objects.filter(
            Q(station__isnull=True) | Q(station__active=True),
            pk=target_id,
            department=batch.department,
        ).exists():
            raise ImportError(
                "The selected Phonebook entry is no longer operational. Create or skip this row."
            )
        if any(
            other.get("resolution") == "update" and other.get("target_id") == target_id
            for other in rows
        ):
            raise ImportError("This Phonebook entry is already selected by another imported row.")
        row["resolution"], row["target_id"], row["target_fingerprint"] = (
            "update",
            target_id,
            candidates[index]["fingerprint"],
        )
    else:
        raise ImportError("Invalid Phonebook review action.")
    rows[row_index] = row
    batch.normalized_intent["rows"] = rows
    batch.save(update_fields=("normalized_intent",))
    record_event(
        action="ingestion.phonebook_review",
        actor_user=actor,
        department=batch.department,
        target_type="import_batch",
        target_uuid=batch.id,
        metadata={"row": row_index, "action": action},
    )
    return batch


def _station_vehicle_intent(
    *, rows, department
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Prepare staged Station/Vehicle rows and only review unresolved relationships.

    This deliberately does not create a Station.  It records enough immutable
    input and reviewer-owned resolution state for the final atomic apply.
    """
    intent: list[dict[str, object]] = []
    staged_by_code: dict[str, str] = {}
    staged_by_name: dict[str, str] = {}
    review_items: list[dict[str, object]] = []
    for index, source in enumerate(rows):
        row = dict(source)
        key = f"{row['row_type']}:{index}"
        row["key"] = key
        if row["row_type"] == "station":
            matches = _station_matches(
                department=department,
                short_code=str(row["station_short_code"]),
                name=str(row["station_name"]),
            )
            if len(matches) > 1:
                raise ImportValidationError("Station import matches multiple canonical Stations.")
            row["action"] = "existing" if matches else "new"
            if matches:
                row["station_id"] = str(matches[0].id)
            staged_by_code[_station_reference_key(row["station_short_code"])] = key
            staged_by_name[_station_reference_key(row["station_name"])] = key
        else:
            code_key = _station_reference_key(row["station_short_code"])
            name_key = _station_reference_key(row["station_name"])
            staged_key = staged_by_code.get(code_key) if code_key else staged_by_name.get(name_key)
            if staged_key:
                row["station_resolution"] = {"state": "staged", "station_key": staged_key}
            else:
                matches = _station_matches(
                    department=department,
                    short_code=str(row["station_short_code"]),
                    name=str(row["station_name"]),
                )
                if len(matches) == 1:
                    row["station_resolution"] = {
                        "state": "existing",
                        "station_id": str(matches[0].id),
                    }
                elif matches:
                    row["station_resolution"] = {"state": "ambiguous"}
                    review_items.append(
                        {
                            "key": key,
                            "kind": "ambiguous",
                            "vehicle_name": row["vehicle_name"],
                            "reference": row["station_short_code"] or row["station_name"],
                            "reference_kind": "Short Code"
                            if row["station_short_code"]
                            else "Station name",
                            "candidate_ids": [str(station.id) for station in matches],
                        }
                    )
                else:
                    row["station_resolution"] = {"state": "missing"}
                    review_items.append(
                        {
                            "key": key,
                            "kind": "missing",
                            "vehicle_name": row["vehicle_name"],
                            "reference": row["station_short_code"] or row["station_name"],
                            "reference_kind": "Short Code"
                            if row["station_short_code"]
                            else "Station name",
                        }
                    )
        intent.append(row)
    return intent, review_items


def _preview_station_vehicles(
    *, intent
) -> tuple[tuple[int, int, int, int], list[dict[str, object]]]:
    """Summarize staged creates; imports never retire resources by omission."""
    add = unchanged = 0
    updates: list[dict[str, object]] = []
    for row in intent:
        if row["row_type"] == "station":
            if row.get("action") == "new":
                add += 1
            else:
                unchanged += 1
        else:
            # Existing equivalent vehicles are rechecked while holding locks at
            # Apply; preview is deliberately conservative and staged-only.
            add += 1
        updates.append(
            {
                "key": row["key"],
                "row_type": row["row_type"],
                "label": row.get("station_name") or row.get("vehicle_name"),
            }
        )
    return (add, 0, 0, unchanged), updates


@transaction.atomic
def create_preview(
    *,
    actor,
    department,
    domain: str,
    import_format: str,
    import_mode: str,
    filename: str,
    payload: bytes,
    station=None,
) -> ImportBatch:
    """Stage and parse one exact upload without touching canonical records."""
    if station is not None or domain in {
        ImportBatch.Domain.PERSONNEL,
        ImportBatch.Domain.STATION_VEHICLES,
        ImportBatch.Domain.PHONEBOOK,
    }:
        lock_department_sources(department.pk)
    require_department_admin(actor, department)
    maximum_bytes = (
        settings.MAX_INGEST_UPLOAD_BYTES
        if domain in {ImportBatch.Domain.FIRE_PLANS, ImportBatch.Domain.KLGV_PLANS}
        else settings.MAX_STRUCTURED_IMPORT_BYTES
    )
    if len(payload) > maximum_bytes:
        if domain in {ImportBatch.Domain.FIRE_PLANS, ImportBatch.Domain.KLGV_PLANS}:
            raise ImportError(pdf_message("package_too_large"))
        raise ImportError("Import exceeds the configured source size limit.")
    if station is not None:
        station = Station.objects.filter(pk=station.pk, department=department, active=True).first()
        if station is None:
            raise ImportError("Import requires an active Station in this department.")
    batch = ImportBatch(
        domain=domain,
        department=department,
        import_format=import_format,
        import_mode=import_mode,
        original_filename=filename[:255],
        actor=actor,
        station=station,
        staging_key=f"pending-{__import__('uuid').uuid4()}.source",
    )
    document_failures: list[dict[str, str]] = []
    total_documents = 0
    document_summary: dict[str, Any] = {}
    try:
        if domain == ImportBatch.Domain.HYDRANTS:
            if import_mode != ImportBatch.Mode.MERGE:
                raise ImportError("Hydrant imports require merge mode.")
            intent = parse_hydrants(payload=payload, import_format=import_format)
            baseline = _hydrant_baseline(
                department=department, identifiers=_hydrant_identifiers(intent)
            )
            counts, hydrant_updates, updates_truncated = _preview_hydrants(
                intent=intent, department=department
            )
        elif domain == ImportBatch.Domain.PERSONNEL:
            if import_mode != ImportBatch.Mode.UPSERT:
                raise ImportError("Personnel imports support upsert mode only.")
            parsed_rows = parse_personnel(payload=payload, import_format=import_format)
            intent, review_items = _personnel_import_intent(
                rows=parsed_rows, department=department, fallback_station=station
            )
            baseline = _personnel_baseline(department=department)
            counts, updates, updates_truncated = _preview_personnel(
                intent=intent, department=department
            )
        elif domain == ImportBatch.Domain.STATION_VEHICLES:
            if import_format != ImportBatch.Format.CSV or import_mode != ImportBatch.Mode.UPSERT:
                raise ImportError("Station and Vehicle imports require CSV upsert mode.")
            vehicle_rows = parse_station_vehicles(payload=payload, import_format=import_format)
            intent, review_items = _station_vehicle_intent(rows=vehicle_rows, department=department)
            baseline = _station_vehicle_baseline(department=department)
            counts, updates = _preview_station_vehicles(intent=intent)
            updates_truncated = False
        elif domain == ImportBatch.Domain.PHONEBOOK:
            if import_format != ImportBatch.Format.CSV or import_mode != ImportBatch.Mode.UPSERT:
                raise ImportError("Phonebook imports require CSV upsert mode.")
            intent, review_items = _phonebook_intent(
                rows=parse_phonebook(payload=payload, import_format=import_format),
                department=department,
            )
            baseline = _phonebook_baseline(department=department)
            counts = (sum(row["resolution"] == "create" for row in intent), 0, 0, 0)
            updates, updates_truncated = [], False
        elif domain in {ImportBatch.Domain.FIRE_PLANS, ImportBatch.Domain.KLGV_PLANS}:
            if import_format != ImportBatch.Format.ZIP or import_mode != ImportBatch.Mode.UPSERT:
                raise ImportError("PDF package imports require ZIP upsert mode.")
            intent, document_failures, total_documents, cleaned_count = _sanitize_pdf_preview(
                batch=batch, payload=payload, department=department, domain=domain
            )
            document_summary = {
                "document_failures": document_failures,
                "cleaned_document_count": cleaned_count,
                "total_document_count": total_documents,
                "ready_document_count": len(intent),
                "rejected_document_count": len(document_failures),
            }
            if document_failures and not intent:
                raise ImportError(
                    "Kein Dokument wurde angenommen. "
                    "Bitte korrigieren Sie die unten aufgeführten Dateien."
                )
            baseline = _document_baseline(department=department, domain=domain)
            counts, updates, updates_truncated, review_items = _preview_documents(
                intent=intent, department=department, domain=domain
            )
        else:
            raise ImportError("This import domain is not available through structured ingestion.")
    except (ImportValidationError, ImportError) as error:
        batch.status = ImportBatch.Status.INVALID
        batch.validation_errors = [{"code": "invalid_import", "message": str(error)}]
        batch.validation_summary = {"error_count": 1, **document_summary}
        batch.upload_sha256 = hashlib.sha256(payload).hexdigest()
        batch.save()
        record_event(
            action="ingestion.preview_failed",
            actor_user=actor,
            department=department,
            target_type="import_batch",
            target_uuid=batch.id,
            metadata={
                "domain": domain,
                "format": import_format,
                **(
                    {"source_sha256": batch.upload_sha256} if domain not in PERSONAL_DOMAINS else {}
                ),
            },
        )
        return batch
    try:
        key, digest = stage_upload(batch_id=batch.id, payload=payload)
    except ImportStorageError as error:
        for row in intent:
            if isinstance(row, dict) and (sanitized_key := row.get("sanitized_staging_key")):
                remove_staged(key=str(sanitized_key))
        raise ImportError("Import source could not be staged.") from error
    batch.staging_key = key
    batch.upload_sha256 = digest
    batch.baseline = baseline
    batch.normalized_intent = {"rows": intent}
    if domain == ImportBatch.Domain.PERSONNEL:
        batch.normalized_intent["personnel_contract"] = _PERSONNEL_IMPORT_CONTRACT
    batch.status = ImportBatch.Status.PREVIEW_READY
    batch.previewed_at = timezone.now()
    batch.add_count, batch.update_count, batch.deactivate_count, batch.unchanged_count = counts
    batch.validation_summary = {"error_count": 0, "row_count": len(intent), **document_summary}
    if domain == ImportBatch.Domain.HYDRANTS:
        batch.validation_summary["updates"] = hydrant_updates
    elif domain in {
        ImportBatch.Domain.PERSONNEL,
        ImportBatch.Domain.FIRE_PLANS,
        ImportBatch.Domain.KLGV_PLANS,
        ImportBatch.Domain.STATION_VEHICLES,
        ImportBatch.Domain.PERSONNEL,
    }:
        batch.validation_summary["updates"] = updates
    batch.validation_summary["updates_truncated"] = updates_truncated
    if domain in {ImportBatch.Domain.FIRE_PLANS, ImportBatch.Domain.KLGV_PLANS}:
        batch.validation_summary["review_items"] = review_items
        batch.validation_summary["review_decisions"] = {}
        batch.validation_summary["skipped_update_count"] = 0
    if domain == ImportBatch.Domain.PERSONNEL:
        batch.validation_summary["review_items"] = review_items
        batch.validation_summary["review_decisions"] = {}
        batch.validation_summary["skipped_update_count"] = 0
    if domain == ImportBatch.Domain.STATION_VEHICLES:
        batch.validation_summary["review_items"] = review_items
        batch.validation_summary["review_decisions"] = {}
        batch.validation_summary["skipped_update_count"] = 0
    if domain == ImportBatch.Domain.PHONEBOOK:
        batch.validation_summary["review_items"] = review_items
    if domain == ImportBatch.Domain.FIRE_PLANS:
        batch.validation_summary["coordinate_conflicts"] = _coordinate_conflicts(
            department=department, intent=intent
        )
    batch.save()
    record_event(
        action="ingestion.preview_created",
        actor_user=actor,
        department=department,
        target_type="import_batch",
        target_uuid=batch.id,
        metadata={
            "domain": domain,
            "format": import_format,
            "mode": import_mode,
            **({"source_sha256": digest} if domain not in PERSONAL_DOMAINS else {}),
            "add": counts[0],
            "update": counts[1],
            "deactivate": counts[2],
            "unchanged": counts[3],
            "ready_documents": total_documents - len(document_failures),
            "rejected_documents": len(document_failures),
            "rejection_codes": ",".join(failure["code"] for failure in document_failures),
        },
    )
    return batch


def _preview_hydrants(*, intent, department):
    identifiers = _hydrant_identifiers(intent)
    existing = {
        hydrant.external_identifier: hydrant
        for hydrant in Hydrant.objects.filter(
            department=department, external_identifier__in=identifiers
        )
    }
    add = update = unchanged = 0
    details: list[dict[str, object]] = []
    for row in intent:
        current = existing.get(row["external_identifier"])
        if current is None:
            add += 1
        else:
            changed_fields = _hydrant_changed_fields(current=current, proposed=row)
            if changed_fields:
                update += 1
                if len(details) < settings.MAX_IMPORT_VALIDATION_ERRORS:
                    current_values = _hydrant_business_values(current)
                    proposed_values = _hydrant_business_values(row)
                    details.append(
                        {
                            "external_identifier": row["external_identifier"],
                            "fields": [
                                {
                                    "name": field,
                                    "current": current_values[field],
                                    "proposed": proposed_values[field],
                                }
                                for field in changed_fields
                            ],
                        }
                    )
            else:
                unchanged += 1
    # Hydrant lifecycle deactivation is explicit only: absence from an import
    # never deactivates; an explicit ``status=INACTIVE`` is an update.
    return (add, update, 0, unchanged), details, update > len(details)


def _personnel_changed_fields(*, current: Person, proposed: dict[str, object]) -> list[str]:
    return [
        field
        for field in (
            "first_name",
            "last_name",
            "personnel_number",
            "incident_commander_eligible",
        )
        if field in proposed and getattr(current, field) != proposed[field]
    ]


def _preview_personnel(*, intent, department):
    existing = Person.objects.filter(
        department=department, pk__in=[row["person_id"] for row in intent if row["person_id"]]
    ).in_bulk()
    homes = dict(
        PersonnelStationAssignment.objects.filter(
            person_id__in=existing,
            assignment_type=PersonnelStationAssignment.AssignmentType.HOME,
            ended_at__isnull=True,
            valid_until__isnull=True,
        ).values_list("person_id", "station_id")
    )
    add = update = unchanged = 0
    details: list[dict[str, object]] = []
    for row in intent:
        if row["action"] == "review":
            continue
        if row["action"] == "new":
            row["preview_status"] = "New record"
            add += 1
            continue
        current = existing[uuid.UUID(row["person_id"])]
        fields = [
            {"name": field, "current": getattr(current, field), "proposed": row[field]}
            for field in _personnel_changed_fields(current=current, proposed=row)
        ]
        station_id = row["home_station_resolution"].get("station_id")
        if station_id:
            home = homes.get(current.pk)
            if str(home) != station_id:
                fields.append(
                    {
                        "name": "home_station",
                        "current": str(home or ""),
                        "proposed": row["home_station"],
                    }
                )
        if fields or row["home_station_resolution"]["state"] in {"missing", "ambiguous"}:
            row["preview_status"] = "Proposed update"
            update += 1
            if len(details) < settings.MAX_IMPORT_VALIDATION_ERRORS:
                details.append(
                    {
                        "key": row["key"],
                        "external_identifier": current.display_name,
                        "fields": fields,
                    }
                )
        else:
            row["preview_status"] = "Unchanged"
            unchanged += 1
    return (add, update, 0, unchanged), details, update > len(details)


def apply_preview(*, actor, batch_id) -> ImportBatch:
    batch = _apply_preview(actor=actor, batch_id=batch_id)
    if batch.status == ImportBatch.Status.FAILED:
        raise ImportError("Preview source is unavailable or changed; create a new preview.")
    return batch


@promotion_batch()
@transaction.atomic
def _apply_preview(*, actor, batch_id) -> ImportBatch:
    """Apply exactly the staged, still-current preview once."""
    department_id = ImportBatch.objects.values_list("department_id", flat=True).get(pk=batch_id)
    if department_id is not None:
        lock_department_sources(department_id)
    batch = (
        ImportBatch.objects.select_for_update(of=("self",))
        .select_related("department")
        .get(pk=batch_id)
    )
    require_department_admin(actor, batch.department)
    if (
        batch.station_id
        and not Station.objects.filter(
            pk=batch.station_id, department=batch.department, active=True
        ).exists()
    ):
        raise ImportError("Import requires an active Station in this department.")
    if batch.status != ImportBatch.Status.PREVIEW_READY:
        raise ImportError("Import batch is not confirmable.")
    try:
        payload = read_staged(key=batch.staging_key)
    except ImportStorageError as error:
        _fail_batch(batch, "staging_unavailable")
        if batch.domain in PERSONAL_DOMAINS:
            minimize_personal_import(batch)
            return batch
        raise ImportError("Preview source is unavailable; create a new preview.") from error
    if hashlib.sha256(payload).hexdigest() != batch.upload_sha256:
        _fail_batch(batch, "staging_hash_mismatch")
        if batch.domain in PERSONAL_DOMAINS:
            minimize_personal_import(batch)
            return batch
        raise ImportError("Preview source changed; create a new preview.")
    try:
        if batch.domain == ImportBatch.Domain.HYDRANTS:
            rows = parse_hydrants(payload=payload, import_format=batch.import_format)
            if (
                _hydrant_baseline(
                    department=batch.department, identifiers=_hydrant_identifiers(rows)
                )
                != batch.baseline
            ):
                raise ImportError("Canonical hydrants changed; re-preview is required.")
            scopes, counts = _apply_hydrants(batch=batch, rows=rows)
        elif batch.domain == ImportBatch.Domain.PERSONNEL:
            _require_current_personnel_preview(batch)
            parse_personnel(payload=payload, import_format=batch.import_format)
            with operational_import(cast(Department, batch.department), actor=actor) as consent:
                scopes, counts = _apply_personnel(
                    batch=batch,
                    actor=actor,
                    rows=batch.normalized_intent.get("rows", []),
                    consent=consent,
                )
        elif batch.domain == ImportBatch.Domain.STATION_VEHICLES:
            # Re-parse the staged source to prove it is still a valid instance
            # of the documented CSV contract. Reviewer resolutions live in the
            # separately hash-bound normalized intent.
            parse_station_vehicles(payload=payload, import_format=batch.import_format)
            if _station_vehicle_baseline(department=batch.department) != batch.baseline:
                raise ImportError("Canonical Stations or Vehicles changed; re-preview is required.")
            scopes, counts = _apply_station_vehicles(batch=batch, actor=actor)
        elif batch.domain == ImportBatch.Domain.PHONEBOOK:
            parse_phonebook(payload=payload, import_format=batch.import_format)
            if _phonebook_baseline(department=batch.department) != batch.baseline:
                raise ImportError("Canonical Phonebook entries changed; re-preview is required.")
            with operational_import(cast(Department, batch.department), actor=actor) as consent:
                scopes, counts = _apply_phonebook(batch=batch, actor=actor, consent=consent)
        elif batch.domain in {ImportBatch.Domain.FIRE_PLANS, ImportBatch.Domain.KLGV_PLANS}:
            # Reconstructing package structure proves that stored preview bytes
            # still match the staged source; accepted PDF outputs are separately
            # hash-bound in normalized_intent.
            parse_pdf_package(payload=payload, domain=batch.domain)
            if (
                _document_baseline(department=batch.department, domain=batch.domain)
                != batch.baseline
            ):
                raise ImportError("Canonical documents changed; re-preview is required.")
            scopes, counts = _apply_documents(batch=batch)
        else:
            raise ImportError("This import domain is unavailable.")
    except OperationalConsentError as error:
        raise ImportError(error.messages[0]) from error
    except PersonnelError as error:
        raise ImportError(str(error)) from error
    for dataset_type_code, station in scopes:
        mark_dirty(
            department=batch.department,
            station=station,
            dataset_type_code=dataset_type_code,
            actor=actor,
        )
    batch.status = ImportBatch.Status.APPLIED
    batch.applied_at = timezone.now()
    batch.add_count, batch.update_count, batch.deactivate_count, batch.unchanged_count = counts
    batch.affected_scopes = [
        {"dataset_type_code": code, "station_id": str(station.id) if station else None}
        for code, station in scopes
    ]
    batch.save(
        update_fields=(
            "status",
            "applied_at",
            "add_count",
            "update_count",
            "deactivate_count",
            "unchanged_count",
            "affected_scopes",
            "validation_summary",
        )
    )
    record_event(
        action="ingestion.applied",
        actor_user=actor,
        department=batch.department,
        target_type="import_batch",
        target_uuid=batch.id,
        metadata={
            "domain": batch.domain,
            **(
                {"source_sha256": batch.upload_sha256}
                if batch.domain not in PERSONAL_DOMAINS
                else {}
            ),
            "add": counts[0],
            "update": counts[1],
            "deactivate": counts[2],
            "unchanged": counts[3],
            "affected_scope_count": len(scopes),
            "skipped_updates": batch.validation_summary.get("skipped_update_count", 0),
            "rejected_documents": len(batch.validation_summary.get("document_failures", [])),
            "rejection_codes": ",".join(
                failure["code"] for failure in batch.validation_summary.get("document_failures", [])
            ),
        },
    )
    if batch.domain in PERSONAL_DOMAINS:
        minimize_personal_import(batch)
    return batch


def _apply_phonebook(*, batch, actor, consent):
    rows = [dict(row) for row in batch.normalized_intent.get("rows", []) if isinstance(row, dict)]
    if any(row.get("resolution") == "pending" for row in rows):
        raise ImportError("Resolve each Phonebook review item before applying this import.")
    add = update = unchanged = 0
    for row in rows:
        resolution = row.get("resolution")
        if resolution == "skip":
            unchanged += 1
            continue
        station = None
        if row.get("station_id"):
            station = (
                Station.objects.select_for_update()
                .filter(
                    id=row["station_id"],
                    department=batch.department,
                    active=True,
                    retired_at__isnull=True,
                )
                .first()
            )
            if station is None:
                raise ImportError("A Phonebook scope changed; re-preview is required.")
        values = {
            field: row.get(field, "")
            for field in (
                "first_name",
                "last_name",
                "organization_unit",
                "function",
                "phone_number",
            )
        }
        values["station"] = station
        if row.get("personal_email"):
            values["personal_email"] = row["personal_email"]
        if resolution == "create":
            proposal = PhonebookEntry(department=batch.department, **values)
            _check_import_consent(
                row.get("privacy_fingerprint"),
                consent.import_status(proposal, station_id=proposal.station_id),
            )
            create_phonebook_entry(actor=actor, department=batch.department, **values)
            add += 1
        elif resolution == "update":
            entry = (
                PhonebookEntry.objects.select_for_update(of=("self",))
                .filter(
                    Q(station__isnull=True) | Q(station__active=True),
                    id=cast(str, row.get("target_id")),
                    department=batch.department,
                )
                .first()
            )
            if entry is None or entry_review_fingerprint(entry) != row.get("target_fingerprint"):
                raise ImportError("A selected Phonebook entry changed; re-preview is required.")
            proposal = copy(entry)
            for field, value in values.items():
                setattr(proposal, field, value)
            option = next(option for option in row["candidates"] if option["id"] == str(entry.id))
            _check_import_consent(
                option.get("privacy_fingerprint"),
                consent.import_status(proposal, station_id=proposal.station_id),
            )
            if row.get("privacy_status") == "Verarbeitung gesperrt":
                raise ImportError("Schließen Sie die gesperrte Zeile aus.")
            try:
                update_phonebook_entry(actor=actor, entry=entry, **values)
            except ValidationError as error:
                raise ImportError(
                    "The selected Phonebook entry could not be updated: " + " ".join(error.messages)
                ) from error
            update += 1
        else:
            raise ImportError("Phonebook reconciliation is incomplete.")
    return [], (add, update, 0, unchanged)


def _fail_batch(batch, code):
    batch.status = ImportBatch.Status.FAILED
    batch.failed_at = timezone.now()
    batch.validation_errors = [{"code": code, "message": "Preview must be recreated."}]
    batch.save(update_fields=("status", "failed_at", "validation_errors"))


@transaction.atomic
def cancel_preview(*, actor, batch_id) -> ImportBatch:
    """Cancel a preview once; canonical rows and publication state are untouched."""
    batch = (
        ImportBatch.objects.select_for_update(of=("self",))
        .select_related("department")
        .get(pk=batch_id)
    )
    require_department_admin(actor, batch.department)
    if batch.status != ImportBatch.Status.PREVIEW_READY:
        raise ImportError("Only a ready preview can be cancelled.")
    batch.status = ImportBatch.Status.CANCELLED
    batch.cancelled_at = timezone.now()
    batch.save(update_fields=("status", "cancelled_at"))
    record_event(
        action="ingestion.cancelled",
        actor_user=actor,
        department=batch.department,
        target_type="import_batch",
        target_uuid=batch.id,
        metadata={
            "domain": batch.domain,
            **(
                {"source_sha256": batch.upload_sha256}
                if batch.domain not in PERSONAL_DOMAINS
                else {}
            ),
        },
    )
    if batch.domain in PERSONAL_DOMAINS:
        minimize_personal_import(batch)
        return batch
    keys = [
        batch.staging_key,
        *[
            row.get("sanitized_staging_key", "")
            for row in batch.normalized_intent.get("rows", [])
            if isinstance(row, dict)
        ],
    ]

    def remove_cancelled_staging() -> None:
        for key in keys:
            if key:
                remove_staged(key=key)

    transaction.on_commit(remove_cancelled_staging)
    return batch


def _apply_hydrants(*, batch, rows):
    identifiers = _hydrant_identifiers(rows)
    existing = {
        hydrant.external_identifier: hydrant
        for hydrant in Hydrant.objects.select_for_update().filter(
            department=batch.department, external_identifier__in=identifiers
        )
    }
    add = update = unchanged = 0
    to_create: list[Hydrant] = []
    to_update: list[Hydrant] = []
    now = timezone.now()
    for row in rows:
        identifier = row["external_identifier"]
        values = {
            "geometry": Point(row["longitude"], row["latitude"], srid=4326),
            "street": row["street"],
            "house_number": row["house_number"],
            "location": row["location"],
            "hydrant_type": row["hydrant_type"],
            "diameter_mm": row["diameter_mm"],
            "status": row["status"],
        }
        hydrant = existing.get(identifier)
        if hydrant is None:
            to_create.append(
                Hydrant(
                    department=batch.department,
                    external_identifier=identifier,
                    source_metadata={},
                    created_at=now,
                    updated_at=now,
                    **values,
                )
            )
            add += 1
        elif _hydrant_changed_fields(current=hydrant, proposed=row):
            for field, value in values.items():
                setattr(hydrant, field, value)
            hydrant.updated_at = now
            to_update.append(hydrant)
            update += 1
        else:
            unchanged += 1
    if to_create:
        Hydrant.objects.bulk_create(to_create, batch_size=_INGESTION_BULK_BATCH_SIZE)
    if to_update:
        Hydrant.objects.bulk_update(
            to_update,
            fields=(
                "geometry",
                "street",
                "house_number",
                "location",
                "hydrant_type",
                "diameter_mm",
                "status",
                "updated_at",
            ),
            batch_size=_INGESTION_BULK_BATCH_SIZE,
        )
    # Hydrant lifecycle deactivation is explicit only: absence from an import
    # never deactivates a record. Deactivation is an update where the imported
    # row explicitly sets status=INACTIVE.
    scopes = [("department_hydrants", None)] if (add or update) else []
    return scopes, (add, update, 0, unchanged)


def _apply_personnel(*, batch, actor, rows, consent):
    if _review_summary(batch)["pending"]:
        raise ImportError(
            "Resolve each Home Station and identity review item before applying this import."
        )
    decisions = _review_decisions(batch)
    included = [
        row
        for row in rows
        if decisions.get(row["key"]) != "skipped"
        and decisions.get(row["identity_key"]) != "skipped"
    ]
    batch.validation_summary["skipped_update_count"] = len(rows) - len(included)
    rows = included
    selected = [row["person_id"] for row in rows if row["person_id"]]
    if len(set(selected)) != len(selected):
        raise ImportError("Several rows select the same person. Skip the duplicate rows.")
    # Existing matching evidence in a batch cannot authorize two conflicting writes.
    keys = Counter(key for row in rows for key in _personnel_row_keys(row))
    if any(count > 1 for count in keys.values()):
        raise ImportError(
            "Personnel rows contain overlapping identity evidence. Skip conflicting rows."
        )
    existing = (
        Person.objects.select_for_update()
        .filter(department=batch.department, active=True, pk__in=selected)
        .in_bulk()
    )
    add = update = unchanged = 0
    for row in rows:
        person = existing.get(uuid.UUID(row["person_id"])) if row["person_id"] else None
        if row["person_id"] and person is None:
            raise ImportError("A selected person changed; re-preview is required.")
        if row["action"] == "review":
            raise ImportError("Confirm the identity or skip this row before applying.")
        _check_import_consent(
            row.get("privacy_targets", {}).get(str(person.pk), row.get("privacy_fingerprint"))
            if person is not None
            else row.get("privacy_fingerprint"),
            consent.import_status(
                _personnel_consent_record(batch.department, row, person),
                station_id=uuid.UUID(row["home_station_resolution"]["station_id"])
                if row["home_station_resolution"].get("station_id")
                else None,
                commander=bool(row["incident_commander_eligible"]),
            ),
        )
        if person is not None:
            row = dict(row)
        if person is not None and row["action"] == "existing":
            # The address is matching evidence for an automatic update.
            row.pop("email", None)
        if person is not None and row["action"] == "selected":
            # Selecting an identity is independent of correcting its name or address.
            if person.email or person.privacy_subject_id:
                row.pop("email", None)
            if person.personnel_number:
                row.pop("personnel_number", None)
            row["first_name"] = person.first_name or row["first_name"]
            row["last_name"] = person.last_name or row["last_name"]
        resolution = row.get("home_station_resolution", {})
        state = resolution.get("state")
        if person is not None and resolution.get("new_only"):
            state = "retain"
        home_station = (
            Station.objects.filter(
                pk=resolution.get("station_id"),
                department=batch.department,
                active=True,
                retired_at__isnull=True,
            ).first()
            if state == "existing"
            else None
        )
        if state == "existing" and home_station is None:
            raise ImportError("A Home Station is no longer active; re-preview is required.")
        if person is None:
            if home_station is None:
                raise ImportError("New personnel require an active Home Station.")
            person = create_person(
                actor=actor,
                department=batch.department,
                home_station=home_station,
                personnel_number=row.get("personnel_number"),
                first_name=str(row["first_name"]),
                last_name=str(row["last_name"]),
                incident_commander_eligible=bool(row["incident_commander_eligible"]),
                email=row.get("email", ""),
            )
            add += 1
        else:
            changed = False
            if (
                set(_personnel_changed_fields(current=person, proposed=row))
                - {"incident_commander_eligible"}
                or "email" in row
            ):
                person = update_person(
                    actor=actor,
                    person=person,
                    personnel_number=row.get("personnel_number", person.personnel_number),
                    first_name=str(row["first_name"]),
                    last_name=str(row["last_name"]),
                    email=row.get("email"),
                )
                changed = True
            if person.incident_commander_eligible != bool(row["incident_commander_eligible"]):
                person = set_commander_eligibility(
                    actor=actor,
                    person=person,
                    eligible=bool(row["incident_commander_eligible"]),
                )
                changed = True
            try:
                current_home = current_home_assignment(person, timezone.now())
                if home_station is not None and current_home.station_id != home_station.id:
                    transfer_home(person=person, station=home_station, actor=actor)
                    changed = True
                elif not current_home.station.active:
                    raise ImportError(
                        "An existing Home Station is no longer active; re-preview is required."
                    )
            except AssignmentError as error:
                raise ImportError(str(error)) from error
            if changed:
                update += 1
            else:
                unchanged += 1
    # Personnel services already mark every affected current/previous HOME
    # scope exactly according to the authoritative assignment semantics.
    return [], (add, update, 0, unchanged)


def _staged_station_values(row: dict[str, object]) -> dict[str, str]:
    return {
        field: str(row.get(field, "") or "").strip()
        for field in ("short_code", "name", "street", "house_number", "postal_code", "city")
    }


def _apply_station_vehicles(*, batch, actor):
    """Create accepted Station/Vehicle rows atomically through canonical services."""
    rows = [dict(row) for row in batch.normalized_intent.get("rows", []) if isinstance(row, dict)]
    decisions = _review_decisions(batch)
    pending = _review_summary(batch)["pending"]
    if pending:
        raise ImportError("Resolve each Station relationship before applying this import.")

    # Serialize same-department import applies before checking non-database
    # normalized identifiers. The canonical models intentionally do not impose
    # a case-insensitive Short Code/name constraint.
    department = type(batch.department).objects.select_for_update().get(pk=batch.department_id)
    stations = list(Station.objects.select_for_update().filter(department=department))
    station_by_key: dict[str, Station] = {}
    existing_code_keys = {_station_reference_key(station.short_code) for station in stations}
    existing_name_keys = {_station_reference_key(station.name) for station in stations}
    add = unchanged = 0

    for row in rows:
        if row.get("row_type") != "station":
            continue
        key = str(row["key"])
        if decisions.get(key) == "skipped":
            unchanged += 1
            continue
        if row.get("action") == "existing":
            target_id = row.get("station_id") or row.get("station_resolution", {}).get("station_id")
            station = next(
                (station for station in stations if str(station.id) == target_id),
                None,
            )
            if station is None or not station.active or station.retired_at is not None:
                raise ImportError("A referenced Station changed; re-preview is required.")
            station_by_key[key] = station
            continue
        values = {
            "short_code": str(row["station_short_code"]),
            "name": str(row["station_name"]),
            "street": str(row.get("street", "")),
            "house_number": str(row.get("house_number", "")),
            "postal_code": str(row.get("postal_code", "")),
            "city": str(row.get("city", "")),
        }
        code_key, name_key = (
            _station_reference_key(values["short_code"]),
            _station_reference_key(values["name"]),
        )
        if code_key in existing_code_keys or name_key in existing_name_keys:
            raise ImportError(
                "A Station already uses this Short Code or name; re-preview is required."
            )
        station = create_station(actor=actor, department=department, **cast(dict[str, Any], values))
        stations.append(station)
        station_by_key[key] = station
        existing_code_keys.add(code_key)
        existing_name_keys.add(name_key)
        add += 1

    # Missing-Stations approved in review are created after CSV Station rows,
    # but before their dependent Vehicles, in this same outer transaction.
    for row in rows:
        if row.get("row_type") != "vehicle":
            continue
        resolution = dict(row.get("station_resolution", {}))
        if resolution.get("state") != "staged" or not str(
            resolution.get("station_key", "")
        ).startswith("resolution:"):
            continue
        resolution_key = str(resolution["station_key"])
        if resolution_key in station_by_key:
            continue
        staged = next(
            (
                candidate
                for candidate in batch.normalized_intent.get("staged_stations", [])
                if isinstance(candidate, dict) and candidate.get("key") == resolution_key
            ),
            None,
        )
        if staged is None:
            raise ImportError("The staged missing Station resolution is unavailable.")
        values = _staged_station_values(staged)
        code_key, name_key = (
            _station_reference_key(values["short_code"]),
            _station_reference_key(values["name"]),
        )
        if not values["short_code"] or not values["name"]:
            raise ImportError("The staged missing Station is incomplete.")
        if code_key in existing_code_keys or name_key in existing_name_keys:
            raise ImportError(
                "A Station already uses this Short Code or name; re-preview is required."
            )
        station = create_station(actor=actor, department=department, **cast(dict[str, Any], values))
        stations.append(station)
        station_by_key[resolution_key] = station
        existing_code_keys.add(code_key)
        existing_name_keys.add(name_key)
        add += 1

    existing_vehicles = {
        (vehicle.station_id, _station_reference_key(vehicle.display_name)): vehicle
        for vehicle in Vehicle.objects.select_for_update().filter(department=department)
    }
    for row in rows:
        if row.get("row_type") != "vehicle":
            continue
        key = str(row["key"])
        if decisions.get(key) == "skipped":
            unchanged += 1
            continue
        resolution = dict(row.get("station_resolution", {}))
        state = resolution.get("state")
        if state == "existing":
            station = next(
                (
                    candidate
                    for candidate in stations
                    if str(candidate.id) == str(resolution.get("station_id"))
                ),
                None,
            )
        elif state == "staged":
            station_key = str(resolution.get("station_key"))
            if decisions.get(station_key) == "skipped":
                unchanged += 1
                continue
            station = station_by_key.get(station_key)
        else:
            station = None
        if station is None or not station.active or station.retired_at is not None:
            raise ImportError("A Vehicle Station is unresolved; re-preview is required.")
        vehicle_key = (station.id, _station_reference_key(row.get("vehicle_name")))
        if vehicle_key in existing_vehicles:
            unchanged += 1
            continue
        vehicle = create_vehicle(
            actor=actor,
            department=department,
            station=station,
            display_name=str(row["vehicle_name"]),
            call_sign=str(row.get("vehicle_call_sign", "")),
            asset_identifier=str(row.get("vehicle_asset_identifier", "")),
        )
        existing_vehicles[vehicle_key] = vehicle
        add += 1
    # Stations and Vehicles do not themselves create or dirty a distributed
    # dataset. Existing downstream side effects remain exclusively in the
    # canonical services invoked above.
    return [], (add, 0, 0, unchanged)


def _document_identity_key(document_or_row, *, domain: str) -> str:
    """Return the canonical import identity, never storage/persistence metadata."""
    external_identifier = str(
        document_or_row["external_identifier"]
        if isinstance(document_or_row, dict)
        else document_or_row.external_identifier
    ).strip()
    if domain == ImportBatch.Domain.KLGV_PLANS:
        if external_identifier:
            return f"external_identifier:{external_identifier}"
        object_name = str(
            document_or_row["title"]
            if isinstance(document_or_row, dict)
            else document_or_row.object_name
        ).strip()
        address = str(
            document_or_row["address"]
            if isinstance(document_or_row, dict)
            else document_or_row.address
        ).strip()
        return f"object_name_address:{object_name}\x00{address}"
    if domain != ImportBatch.Domain.FIRE_PLANS:
        return f"external_identifier:{external_identifier}"
    address = str(
        document_or_row["address"] if isinstance(document_or_row, dict) else document_or_row.address
    ).strip()
    if external_identifier:
        return f"external_identifier:{external_identifier}"
    return f"address:{address}"


def _identity_match(row: dict[str, object], *, domain: str) -> dict[str, str]:
    """Describe which identity rule matched an incoming row (for the review wizard)."""
    external_identifier = str(row.get("external_identifier", "") or "").strip()
    if domain == ImportBatch.Domain.KLGV_PLANS:
        if external_identifier:
            return {"strategy": "external_identifier", "value": external_identifier}
        return {
            "strategy": "object_name_address",
            "value": f"{row.get('title', '')} · {row.get('address', '')}",
        }
    if domain != ImportBatch.Domain.FIRE_PLANS:
        return {"strategy": "external_identifier", "value": external_identifier}
    address = str(row.get("address", "") or "").strip()
    if external_identifier:
        return {"strategy": "external_identifier", "value": external_identifier}
    return {"strategy": "address_fallback", "value": address}


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Geodesic distance in kilometres (mean-earth-radius haversine)."""
    import math

    radius = 6371.0088
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def _mib_format(value: int) -> str:
    return f"{value / (1024 * 1024):.2f} MiB"


def _document_baseline(*, department, domain: str) -> dict[str, str]:
    if domain == ImportBatch.Domain.FIRE_PLANS:
        rows = FirePlan.objects.filter(department=department).only(
            "external_identifier",
            "updated_at",
            "active",
            "sha256",
            "object_name",
            "address",
            "postal_code",
            "city",
            "fsd_location",
            "bmz_location",
            "rwa_info",
        )
        return {
            _document_identity_key(row, domain=domain): _fingerprint(
                {
                    "updated_at": row.updated_at.isoformat(),
                    "active": row.active,
                    "sha256": row.sha256,
                    "object_name": row.object_name,
                    "address": row.address,
                    "postal_code": row.postal_code,
                    "city": row.city,
                    "fsd_location": row.fsd_location,
                    "bmz_location": row.bmz_location,
                    "rwa_info": row.rwa_info,
                }
            )
            for row in rows
        }
    klgv_rows = KlgvPlan.objects.filter(department=department).only(
        "external_identifier",
        "updated_at",
        "active",
        "sha256",
        "object_name",
        "address",
        "postal_code",
        "city",
        "location",
    )
    return {
        _document_identity_key(row, domain=domain): _fingerprint(
            {
                "updated_at": row.updated_at.isoformat(),
                "active": row.active,
                "sha256": row.sha256,
                "object_name": row.object_name,
                "address": row.address,
                "postal_code": row.postal_code,
                "city": row.city,
                "location": (
                    {"longitude": row.location.x, "latitude": row.location.y}
                    if row.location is not None
                    else None
                ),
            }
        )
        for row in klgv_rows
    }


def _preview_documents(*, intent, department, domain):
    model = FirePlan if domain == ImportBatch.Domain.FIRE_PLANS else KlgvPlan
    existing = {
        _document_identity_key(row, domain=domain): row
        for row in model.objects.filter(department=department)
    }
    add = update = deactivate = unchanged = 0
    details: list[dict[str, object]] = []
    review_items: list[dict[str, object]] = []
    for row in intent:
        current = existing.get(_document_identity_key(row, domain=domain))
        if row["action"] == "deactivate":
            if current is not None and current.active:
                deactivate += 1
            else:
                unchanged += 1
            continue
        if current is None:
            add += 1
        elif _document_content_changed(
            current=current, row=row, model=model
        ) or _document_metadata_changes(current=current, row=row, model=model):
            update += 1
            detail = _document_update_detail(current=current, row=row, model=model, domain=domain)
            review_items.append(
                {field: value for field, value in detail.items() if field != "fields"}
            )
            if len(details) < settings.MAX_IMPORT_VALIDATION_ERRORS:
                details.append(detail)
        else:
            unchanged += 1
    return (add, update, deactivate, unchanged), details, update > len(details), review_items


def _document_update_detail(*, current, row, model, domain) -> dict[str, object]:
    """Build a review-wizard explanation for one matched canonical update."""
    match = _identity_match(row, domain=domain)
    return {
        "key": str(current.id),
        "external_identifier": row["external_identifier"],
        "matched_record_id": str(current.id),
        "identity_strategy": match["strategy"],
        "matched_value": match["value"],
        "incoming_filename": row.get("original_filename", ""),
        "fields": _document_changed_fields(current=current, row=row, model=model),
    }


_REVIEW_DECISIONS = ("approved", "skipped")


def _review_keys(batch: ImportBatch) -> list[str]:
    """Return the ordered identity keys of every proposed document update."""
    return [
        str(item["key"])
        for item in batch.validation_summary.get("review_items", [])
        if isinstance(item, dict) and item.get("key")
    ]


def _review_decisions(batch: ImportBatch) -> dict[str, str]:
    """Return the persisted per-update decisions (``approved``/``skipped`` only)."""
    raw = batch.validation_summary.get("review_decisions", {})
    return {
        str(key): str(value["decision"])
        for key, value in raw.items()
        if isinstance(value, dict) and value.get("decision") in _REVIEW_DECISIONS
    }


def _review_summary(batch: ImportBatch) -> dict[str, int]:
    keys = _review_keys(batch)
    decisions = _review_decisions(batch)
    approved = sum(1 for key in keys if decisions.get(key) == "approved")
    skipped = sum(1 for key in keys if decisions.get(key) == "skipped")
    return {
        "total": len(keys),
        "pending": len(keys) - approved - skipped,
        "approved": approved,
        "skipped": skipped,
    }


@transaction.atomic
def set_review_decision(
    *, actor, batch_id, key: str, decision: str, personnel_identity: str = ""
) -> ImportBatch:
    """Record one approve/skip decision for a proposed document update.

    Decisions persist on the batch (JSON, no migration) and are therefore bound to
    the exact staged preview; any canonical mutation after review re-triggers the
    stale-baseline check in ``apply_preview``.
    """
    department_id, domain = ImportBatch.objects.values_list("department_id", "domain").get(
        pk=batch_id
    )
    if domain == ImportBatch.Domain.PERSONNEL:
        lock_department_sources(department_id)
    batch = (
        ImportBatch.objects.select_for_update(of=("self",))
        .select_related("department")
        .get(pk=batch_id)
    )
    require_department_admin(actor, batch.department)
    if batch.status != ImportBatch.Status.PREVIEW_READY:
        raise ImportError("Only a ready preview can be reviewed.")
    if batch.domain not in {
        ImportBatch.Domain.FIRE_PLANS,
        ImportBatch.Domain.KLGV_PLANS,
        ImportBatch.Domain.STATION_VEHICLES,
        ImportBatch.Domain.PERSONNEL,
    }:
        raise ImportError("Update review is not available for this import domain.")
    if decision not in _REVIEW_DECISIONS:
        raise ImportError("Invalid review decision.")
    review_keys = _review_keys(batch)
    if key not in review_keys and not (
        batch.domain == ImportBatch.Domain.PERSONNEL and decision == "skipped"
    ):
        raise ImportError("Review target is not a proposed update.")
    if batch.domain == ImportBatch.Domain.STATION_VEHICLES and decision == "approved":
        row = next(
            (
                row
                for row in batch.normalized_intent.get("rows", [])
                if isinstance(row, dict) and str(row.get("key")) == key
            ),
            None,
        )
        if not isinstance(row, dict) or row.get("station_resolution", {}).get("state") not in {
            "existing",
            "staged",
        }:
            raise ImportError("Resolve the Station before accepting this change.")
    decision_keys = [key]
    if batch.domain == ImportBatch.Domain.PERSONNEL:
        _require_current_personnel_preview(batch)
        rows = batch.normalized_intent.get("rows", [])
        row = next((row for row in rows if key in (row["key"], row["identity_key"])), None)
        if row is None:
            raise ImportError("Personnel review target is unavailable.")
        if decision == "skipped":
            decision_keys.extend(
                sibling
                for sibling in (row["key"], row["identity_key"])
                if sibling != key and sibling in review_keys
            )
        elif row.get("privacy_status") == "Verarbeitung gesperrt":
            raise ImportError(
                "Schließen Sie die gesperrte Zeile aus oder klären Sie die Identität."
            )
        elif key == row["identity_key"]:
            if personnel_identity == "new" and row.get("allow_new"):
                row["action"], row["person_id"] = "new", None
                if row["home_station_resolution"]["state"] == "retain":
                    raise ImportError("A new person requires an active Home Station in the CSV.")
            elif personnel_identity in row.get("candidate_person_ids", []):
                row["action"], row["person_id"] = "selected", personnel_identity
            else:
                raise ImportError("Select an eligible existing person or skip this row.")
            batch.save(update_fields=("normalized_intent",))
        elif row["home_station_resolution"]["state"] not in {"existing", "retain"}:
            raise ImportError("Resolve the Home Station before accepting this change.")
    decisions = dict(batch.validation_summary.get("review_decisions", {}))
    for decision_key in decision_keys:
        decisions[decision_key] = {
            "decision": decision,
            "decided_at": timezone.now().isoformat(),
            "decided_by": str(actor.id),
        }
    batch.validation_summary["review_decisions"] = decisions
    batch.save(update_fields=("validation_summary",))
    record_event(
        action=f"ingestion.review_{decision}",
        actor_user=actor,
        department=batch.department,
        target_type="import_batch",
        target_uuid=batch.id,
        metadata={"domain": batch.domain, "review_key": key},
    )
    return batch


@transaction.atomic
def set_station_vehicle_resolution(
    *, actor, batch_id, key: str, resolution_kind: str, values: dict[str, object]
) -> ImportBatch:
    """Persist a reviewer-selected Station relationship as staged batch state.

    The operation is intentionally not a canonical Station mutation.  It only
    makes the accepted Vehicle eligible for the later atomic Apply operation.
    """
    department_id = ImportBatch.objects.values_list("department_id", flat=True).get(pk=batch_id)
    if department_id is not None:
        lock_department_sources(department_id)
    batch = (
        ImportBatch.objects.select_for_update(of=("self",))
        .select_related("department")
        .get(pk=batch_id)
    )
    require_department_admin(actor, batch.department)
    if batch.status != ImportBatch.Status.PREVIEW_READY:
        raise ImportError("Only a ready preview can be reviewed.")
    if batch.domain != ImportBatch.Domain.STATION_VEHICLES:
        raise ImportError("Station resolution is only available for Station and Vehicle imports.")
    item = next(
        (
            item
            for item in batch.validation_summary.get("review_items", [])
            if isinstance(item, dict) and str(item.get("key")) == key
        ),
        None,
    )
    if item is None or item.get("kind") != resolution_kind:
        raise ImportError("Station review target is unavailable.")
    rows = [dict(row) for row in batch.normalized_intent.get("rows", []) if isinstance(row, dict)]
    row = next((candidate for candidate in rows if str(candidate.get("key")) == key), None)
    if row is None:
        raise ImportError("Station review data is unavailable.")
    if resolution_kind == "ambiguous":
        station = values.get("station_id")
        if (
            not isinstance(station, Station)
            or not Station.objects.filter(
                pk=station.pk, department=batch.department, active=True, retired_at__isnull=True
            ).exists()
        ):
            raise ImportError("Choose an active Station in this Department.")
        candidate_ids = {str(value) for value in item.get("candidate_ids", [])}
        if str(station.id) not in candidate_ids:
            raise ImportError("Choose one of the matching Department Stations.")
        row["station_resolution"] = {"state": "existing", "station_id": str(station.id)}
    else:
        resolution_key = f"resolution:{key}"
        staged = {
            "key": resolution_key,
            "short_code": str(values.get("short_code", "")).strip(),
            "name": str(values.get("name", "")).strip(),
            "street": str(values.get("street", "")).strip(),
            "house_number": str(values.get("house_number", "")).strip(),
            "postal_code": str(values.get("postal_code", "")).strip(),
            "city": str(values.get("city", "")).strip(),
        }
        if not staged["short_code"] or not staged["name"]:
            raise ImportError("Short Code and Station name are required.")
        staged_stations = [
            dict(candidate)
            for candidate in batch.normalized_intent.get("staged_stations", [])
            if isinstance(candidate, dict) and candidate.get("key") != resolution_key
        ]
        staged_stations.append(staged)
        batch.normalized_intent["staged_stations"] = staged_stations
        row["station_resolution"] = {"state": "staged", "station_key": resolution_key}
    batch.normalized_intent["rows"] = rows
    batch.save(update_fields=("normalized_intent",))
    # This records the decision, audit event, and review timestamp under the
    # same row lock.  The nested atomic block is safe and keeps both writes
    # transactional.
    return set_review_decision(actor=actor, batch_id=batch.id, key=key, decision="approved")


@transaction.atomic
def set_personnel_home_station_resolution(
    *, actor, batch_id, key: str, station: Station
) -> ImportBatch:
    """Stage an explicit same-department resolution for an ambiguous home station."""
    department_id = ImportBatch.objects.values_list("department_id", flat=True).get(pk=batch_id)
    if department_id is not None:
        lock_department_sources(department_id)
    batch = (
        ImportBatch.objects.select_for_update(of=("self",))
        .select_related("department")
        .get(pk=batch_id)
    )
    require_department_admin(actor, batch.department)
    if batch.status != ImportBatch.Status.PREVIEW_READY:
        raise ImportError("Only a ready preview can be reviewed.")
    if batch.domain != ImportBatch.Domain.PERSONNEL:
        raise ImportError("Home Station resolution is only available for Personnel imports.")
    item = next(
        (
            item
            for item in batch.validation_summary.get("review_items", [])
            if isinstance(item, dict) and str(item.get("key")) == key
        ),
        None,
    )
    candidate_ids = {str(candidate) for candidate in (item or {}).get("candidate_ids", [])}
    if not item or item.get("kind") != "personnel_ambiguous_home_station":
        raise ImportError("Home Station review target is unavailable.")
    if (
        str(station.id) not in candidate_ids
        or not Station.objects.filter(
            pk=station.pk, department=batch.department, active=True, retired_at__isnull=True
        ).exists()
    ):
        raise ImportError("Choose one of the matching active Department Stations.")
    rows = [dict(row) for row in batch.normalized_intent.get("rows", []) if isinstance(row, dict)]
    row = next((candidate for candidate in rows if str(candidate.get("key")) == key), None)
    if row is None:
        raise ImportError("Home Station review data is unavailable.")
    row["home_station_resolution"] = {"state": "existing", "station_id": str(station.id)}
    batch.normalized_intent["rows"] = rows
    batch.save(update_fields=("normalized_intent",))
    return set_review_decision(actor=actor, batch_id=batch.id, key=key, decision="approved")


@transaction.atomic
def approve_all_review_decisions(*, actor, batch_id) -> ImportBatch:
    """Approve every pending update; requires an explicit UI confirmation."""
    batch = (
        ImportBatch.objects.select_for_update(of=("self",))
        .select_related("department")
        .get(pk=batch_id)
    )
    require_department_admin(actor, batch.department)
    if batch.status != ImportBatch.Status.PREVIEW_READY:
        raise ImportError("Only a ready preview can be reviewed.")
    if batch.domain not in {ImportBatch.Domain.FIRE_PLANS, ImportBatch.Domain.KLGV_PLANS}:
        raise ImportError("Update review is only available for document imports.")
    decisions = dict(batch.validation_summary.get("review_decisions", {}))
    now = timezone.now().isoformat()
    actor_id = str(actor.id)
    for key in _review_keys(batch):
        decisions[key] = {"decision": "approved", "decided_at": now, "decided_by": actor_id}
    batch.validation_summary["review_decisions"] = decisions
    batch.save(update_fields=("validation_summary",))
    record_event(
        action="ingestion.review_approve_all",
        actor_user=actor,
        department=batch.department,
        target_type="import_batch",
        target_uuid=batch.id,
        metadata={"domain": batch.domain, "approved_count": len(_review_keys(batch))},
    )
    return batch


def personnel_preview_rows(batch: ImportBatch):
    if batch.normalized_intent.get("personnel_contract") != _PERSONNEL_IMPORT_CONTRACT:
        return
    decisions = _review_decisions(batch)
    for row in batch.normalized_intent.get("rows", []):
        if any(decisions.get(row.get(key)) == "skipped" for key in ("key", "identity_key")):
            status = "Skipped"
        elif row["action"] == "review":
            status = "Identity review required"
        elif row["action"] == "selected":
            status = "Existing record selected"
        else:
            status = row.get("preview_status", "New record")
        yield {
            "key": row["key"],
            "name": f"{row['first_name']} {row['last_name']}",
            "email": row.get("email"),
            "personnel_number": row.get("personnel_number"),
            "home_station": row.get("home_station"),
            "status": status,
            "privacy_status": row.get("privacy_status", ""),
        }


def review_context(batch: ImportBatch, index: int | None = None) -> dict[str, Any]:
    """Build the wizard view context for one document-import preview."""
    items = [
        item for item in batch.validation_summary.get("review_items", []) if isinstance(item, dict)
    ]
    decisions = _review_decisions(batch)
    total = len(items)
    if total:
        if index is None:
            next_pending = next(
                (
                    position
                    for position, item in enumerate(items)
                    if decisions.get(str(item["key"])) not in _REVIEW_DECISIONS
                ),
                None,
            )
            if next_pending is None:
                return {
                    "items": items,
                    "summary": _review_summary(batch),
                    "index": 0,
                    "current": None,
                    "previous_index": None,
                    "next_index": None,
                    "domain": batch.domain,
                    "coordinate_items": _coordinate_review_items(batch),
                }
            index = next_pending
        index = max(0, min(index, total - 1))
    else:
        index = 0
    current: dict[str, object] | None = None
    if total:
        item = dict(items[index])
        key = str(item["key"])
        item["decision"] = decisions.get(key, "pending")
        detail_fields = {
            str(detail["key"]): detail.get("fields", [])
            for detail in batch.validation_summary.get("updates", [])
            if isinstance(detail, dict) and detail.get("key")
        }
        item["fields"] = detail_fields.get(key, [])
        current = item
    return {
        "items": items,
        "summary": _review_summary(batch),
        "index": index,
        "current": current,
        "previous_index": index - 1 if total and index > 0 else None,
        "next_index": index + 1 if total and index < total - 1 else None,
        "domain": batch.domain,
        "coordinate_items": _coordinate_review_items(batch),
    }


def _coordinate_review_items(batch: ImportBatch) -> list[dict[str, object]]:
    if batch.domain not in {ImportBatch.Domain.FIRE_PLANS, ImportBatch.Domain.KLGV_PLANS}:
        return []
    model = FirePlan if batch.domain == ImportBatch.Domain.FIRE_PLANS else KlgvPlan
    existing_keys = {
        _document_identity_key(plan, domain=batch.domain): str(plan.id)
        for plan in model.objects.filter(department=batch.department).only(
            "id", "external_identifier", "address"
        )
    }
    return [
        {
            "index": row_index,
            "identity": identity,
            "review_key": existing_keys.get(identity),
            "external_identifier": row.get("external_identifier", ""),
            "address": row.get("address", ""),
            "longitude": row.get("longitude"),
            "latitude": row.get("latitude"),
        }
        for row_index, row in enumerate(batch.normalized_intent.get("rows", []))
        if isinstance(row, dict)
        and row.get("action") == "upsert"
        and (row.get("longitude") is None or row.get("latitude") is None)
        for identity in (_document_identity_key(row, domain=batch.domain),)
    ]


@transaction.atomic
def set_review_coordinates(
    *, actor, batch_id, row_index: int, longitude: object, latitude: object
) -> ImportBatch:
    """Store reviewer-supplied Fire Plan coordinates in the staged intent only.

    No canonical row changes until the normal confirmation path applies the
    re-diffed, hash-bound preview.  This keeps manual data-quality completion
    inside the existing ImportBatch transaction/state machine.
    """
    batch = (
        ImportBatch.objects.select_for_update(of=("self",))
        .select_related("department")
        .get(pk=batch_id)
    )
    require_department_admin(actor, batch.department)
    if batch.status != ImportBatch.Status.PREVIEW_READY:
        raise ImportError("Only a ready preview can be corrected.")
    if batch.domain not in {ImportBatch.Domain.FIRE_PLANS, ImportBatch.Domain.KLGV_PLANS}:
        raise ImportError("Coordinate completion is only available for document imports.")
    rows = list(batch.normalized_intent.get("rows", []))
    if row_index < 0 or row_index >= len(rows) or not isinstance(rows[row_index], dict):
        raise ImportError("Coordinate review target is unavailable.")
    try:
        parsed_longitude = float(cast(Any, longitude))
        parsed_latitude = float(cast(Any, latitude))
    except (TypeError, ValueError) as error:
        raise ImportError("Longitude and latitude must be numeric.") from error
    if not -180 <= parsed_longitude <= 180:
        raise ImportError("Longitude must be between -180 and 180.")
    if not -90 <= parsed_latitude <= 90:
        raise ImportError("Latitude must be between -90 and 90.")
    row = dict(rows[row_index])
    row["longitude"] = parsed_longitude
    row["latitude"] = parsed_latitude
    rows[row_index] = row
    counts, updates, updates_truncated, review_items = _preview_documents(
        intent=rows,
        department=batch.department,
        domain=batch.domain,
    )
    batch.normalized_intent = {"rows": rows}
    batch.add_count, batch.update_count, batch.deactivate_count, batch.unchanged_count = counts
    batch.validation_summary["updates"] = updates
    batch.validation_summary["updates_truncated"] = updates_truncated
    batch.validation_summary["review_items"] = review_items
    # A changed diff invalidates any prior decision made against the earlier
    # field set; retain decisions only for still-proposed update identities.
    valid_keys = {str(item["key"]) for item in review_items}
    batch.validation_summary["review_decisions"] = {
        key: value
        for key, value in batch.validation_summary.get("review_decisions", {}).items()
        if key in valid_keys
    }
    batch.save(
        update_fields=(
            "normalized_intent",
            "add_count",
            "update_count",
            "deactivate_count",
            "unchanged_count",
            "validation_summary",
        )
    )
    record_event(
        action="ingestion.review_coordinates_completed",
        actor_user=actor,
        department=batch.department,
        target_type="import_batch",
        target_uuid=batch.id,
        metadata={"domain": batch.domain, "row_index": row_index},
    )
    return batch


def _coordinate_conflicts(*, department, intent) -> list[dict[str, object]]:
    existing = {
        _document_identity_key(plan, domain=ImportBatch.Domain.FIRE_PLANS): plan
        for plan in FirePlan.objects.filter(department=department).only(
            "external_identifier", "location"
        )
    }
    conflicts: list[dict[str, object]] = []
    for row in intent:
        current = existing.get(_document_identity_key(row, domain=ImportBatch.Domain.FIRE_PLANS))
        incoming = _location(row)
        if current is None or current.location is None or incoming is None:
            continue
        if current.location != incoming:
            conflicts.append(
                {
                    "external_identifier": row["external_identifier"],
                    "existing": {"latitude": current.location.y, "longitude": current.location.x},
                    "incoming": {"latitude": incoming.y, "longitude": incoming.x},
                }
            )
    return conflicts[: settings.MAX_IMPORT_VALIDATION_ERRORS]


def _sanitize_pdf_preview(
    *, batch: ImportBatch, payload: bytes, department, domain: str
) -> tuple[list[dict[str, object]], list[dict[str, str]], int, int]:
    """Prepare each document through the quarantine/broker path, keeping outputs staged.

    A structurally valid package supports partial acceptance: a pre-validation
    content/safety rejection (``PdfValidationError``) is skipped and recorded,
    while package/sanitizer-infrastructure failures still abort the whole preview.
    Sanitizer-stage content rejections are only skipped when positively typed
    (``PdfSanitizerContentError``); ambiguous qpdf failures remain fatal.
    Returns ``(rows, failures, total, cleaned_count)``.
    """
    cleaned_count = 0
    entries = parse_pdf_package(payload=payload, domain=domain)
    model = FirePlan if domain == ImportBatch.Domain.FIRE_PLANS else KlgvPlan
    existing = {
        _document_identity_key(row, domain=domain): row
        for row in model.objects.filter(department=department)
    }
    result: list[dict[str, object]] = []
    failures: list[dict[str, str]] = []
    try:
        for entry in entries:
            metadata: dict[str, object] = {
                "external_identifier": entry.external_identifier,
                "title": entry.title,
                "address": entry.address,
                "postal_code": entry.postal_code,
                "city": entry.city,
                "fsd_location": entry.fsd_location,
                "bmz_location": entry.bmz_location,
                "rwa_info": entry.rwa_info,
                "category": entry.category,
                "latitude": entry.latitude,
                "longitude": entry.longitude,
                "action": entry.action,
                "original_filename": entry.filename,
            }
            if entry.action == "deactivate":
                result.append(metadata)
                continue
            source_sha256 = hashlib.sha256(entry.pdf_bytes or b"").hexdigest()
            current = existing.get(_document_identity_key(metadata, domain=domain))
            if current is not None and current.source_pdf_sha256 == source_sha256:
                result.append(
                    metadata
                    | {
                        "source_pdf_sha256": source_sha256,
                        "sanitized_pdf_sha256": (
                            current.sha256 if isinstance(current, FirePlan) else current.sha256
                        ),
                        "file_size": current.file_size,
                        "page_count": current.page_count,
                        "content_reused": True,
                    }
                )
                continue
            quarantine = sanitized = None
            stage = "quarantine_write"
            try:
                uploaded = SimpleUploadedFile(
                    entry.filename, entry.pdf_bytes or b"", content_type="application/pdf"
                )
                quarantine = write_quarantine(uploaded)
                stage = "input_validation"
                sanitized = output_path(job_id=quarantine.parent.name)
                stage = "sandbox_validation"
                file_size, page_count, sanitized_sha256, links_removed = process_pdf(
                    quarantine, sanitized, original_filename=entry.filename
                )
                stage = "staging_copy"
                output_key = f"{batch.id}.{uuid.uuid4()}.sanitized.pdf"
                target = settings.INGESTION_STAGING_ROOT / output_key
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.copyfile(sanitized, target)
                os.chmod(target, 0o600)
                cleaned_count += int(links_removed)
            except PdfSanitizerContentError as error:
                _log_sanitizer_failure(
                    batch=batch,
                    domain=domain,
                    source_sha256=source_sha256,
                    job_uuid=(quarantine.parent.name if quarantine is not None else ""),
                    stage=stage,
                    error=error,
                    input_bytes=len(entry.pdf_bytes or b""),
                )
                failures.append(_document_failure(entry.filename, error))
                continue
            except PdfValidationError as error:
                _log_sanitizer_failure(
                    batch=batch,
                    domain=domain,
                    source_sha256=source_sha256,
                    job_uuid=(quarantine.parent.name if quarantine is not None else ""),
                    stage=stage,
                    error=error,
                    input_bytes=len(entry.pdf_bytes or b""),
                )
                failures.append(_document_failure(entry.filename, error))
                continue
            except (PdfSanitizerError, ReferenceDataStorageError, OSError) as error:
                _log_sanitizer_failure(
                    batch=batch,
                    domain=domain,
                    source_sha256=source_sha256,
                    job_uuid=(quarantine.parent.name if quarantine is not None else ""),
                    stage=stage,
                    error=error,
                    input_bytes=len(entry.pdf_bytes or b""),
                )
                raise ImportError(pdf_error_message(error)) from error
            finally:
                cleanup(quarantine)
                cleanup(sanitized)
            result.append(
                metadata
                | {
                    "source_pdf_sha256": source_sha256,
                    "sanitized_pdf_sha256": sanitized_sha256,
                    "file_size": file_size,
                    "page_count": page_count,
                    "sanitized_staging_key": output_key,
                }
            )
    except ImportError:
        for row in result:
            if key := row.get("sanitized_staging_key"):
                remove_staged(key=str(key))
        raise
    return result, failures, len(entries), cleaned_count


def _document_failure(filename: str, error: BaseException) -> dict[str, str]:
    """Build a safe, deterministic per-document rejection record."""
    return {
        "filename": filename,
        "code": str(getattr(error, "code", None) or "invalid_pdf"),
        "message": pdf_error_message(error),
    }


def _apply_documents(*, batch: ImportBatch):
    model = FirePlan if batch.domain == ImportBatch.Domain.FIRE_PLANS else KlgvPlan
    decisions = _review_decisions(batch)
    existing = {
        _document_identity_key(row, domain=batch.domain): row
        for row in model.objects.select_for_update().filter(department=batch.department)
    }
    add = update = deactivate = unchanged = skipped = 0
    for row in batch.normalized_intent["rows"]:
        current = existing.get(_document_identity_key(row, domain=batch.domain))
        if row["action"] == "deactivate":
            if current is not None and current.active:
                current.active = False
                current.save(update_fields=("active", "updated_at"))
                deactivate += 1
            else:
                unchanged += 1
            continue
        if current is None:
            content_changed = False
        else:
            content_changed = _document_content_changed(current=current, row=row, model=model)
            metadata_changed = _document_metadata_changes(current=current, row=row, model=model)
            if content_changed or metadata_changed:
                # A proposed update is gated on an explicit review decision. Pending
                # blocks confirmation; skipped produces zero canonical/PDF/publication
                # effect; only approved updates mutate canonical rows.
                decision = decisions.get(str(current.id))
                if decision not in _REVIEW_DECISIONS:
                    raise ImportError(
                        "Pending update review requires approval or skip before import."
                    )
                if decision == "skipped":
                    skipped += 1
                    continue
        is_new_content = current is None or content_changed
        sanitized_path = None
        if is_new_content:
            sanitized_path = settings.INGESTION_STAGING_ROOT / row["sanitized_staging_key"]
            if (
                not sanitized_path.is_file()
                or hashlib.sha256(sanitized_path.read_bytes()).hexdigest()
                != row["sanitized_pdf_sha256"]
            ):
                raise ImportError("Sanitized preview output is unavailable; create a new preview.")
        if current is None:
            current = _create_document(
                batch=batch, row=row, model=model, sanitized_path=sanitized_path
            )
            add += 1
            if model is KlgvPlan:
                record_event(
                    action="reference_data.klgv_plan_created",
                    actor_user=batch.actor,
                    department=batch.department,
                    target_type="klgv_plan",
                    target_uuid=current.id,
                    metadata={"external_identifier": current.external_identifier or None},
                )
        elif is_new_content:
            _replace_document_content(
                current=current, row=row, model=model, sanitized_path=sanitized_path
            )
            update += 1
            if model is KlgvPlan:
                record_event(
                    action="reference_data.klgv_plan_updated",
                    actor_user=batch.actor,
                    department=batch.department,
                    target_type="klgv_plan",
                    target_uuid=current.id,
                    metadata={"external_identifier": current.external_identifier or None},
                )
        elif _merge_document_metadata(current=current, row=row, model=model):
            update += 1
            if model is KlgvPlan:
                record_event(
                    action="reference_data.klgv_plan_updated",
                    actor_user=batch.actor,
                    department=batch.department,
                    target_type="klgv_plan",
                    target_uuid=current.id,
                    metadata={"external_identifier": current.external_identifier or None},
                )
        else:
            unchanged += 1
    batch.validation_summary["skipped_update_count"] = skipped
    code = "department_fire_plans" if model is FirePlan else "department_klgv_plans"
    scopes = [(code, None)] if add or update or deactivate else []
    return scopes, (add, update, deactivate, unchanged)


def _create_document(*, batch, row, model, sanitized_path):
    document_id = uuid.uuid4()
    key = f"plans/{document_id}.pdf" if model is KlgvPlan else f"{document_id}.pdf"
    if model is KlgvPlan:
        (settings.REFERENCE_DATA_ACCEPTED_ROOT / "plans").mkdir(
            mode=0o750, parents=True, exist_ok=True
        )
    promote_preview(sanitized_path, key, sha256=row["sanitized_pdf_sha256"])
    common = {
        "id": document_id,
        "department": batch.department,
        "external_identifier": row["external_identifier"],
        "document_key": key,
        "original_filename": row["original_filename"],
        "file_size": row["file_size"],
        "page_count": row["page_count"],
        "active": True,
        "uploaded_by": batch.actor,
    }
    if model is FirePlan:
        return FirePlan.objects.create(
            **common,
            object_name=row["title"],
            address=row["address"],
            location=_location(row),
            postal_code=row["postal_code"],
            city=row["city"],
            fsd_location=row["fsd_location"],
            bmz_location=row["bmz_location"],
            rwa_info=row["rwa_info"],
            sha256=row["sanitized_pdf_sha256"],
            source_pdf_sha256=row["source_pdf_sha256"],
        )
    klgv_common = common | {"path": common["document_key"]}
    del klgv_common["document_key"]
    return KlgvPlan.objects.create(
        **klgv_common,
        object_name=row["title"],
        address=row["address"],
        postal_code=row["postal_code"],
        city=row["city"],
        location=_location(row),
        source_pdf_sha256=row["source_pdf_sha256"],
        sha256=row["sanitized_pdf_sha256"],
    )


def _replace_document_content(*, current, row, model, sanitized_path):
    previous_key = current.path if model is KlgvPlan else current.document_key
    previous_digest = current.sha256
    key = f"plans/{uuid.uuid4()}.pdf" if model is KlgvPlan else f"{uuid.uuid4()}.pdf"
    promote_preview(sanitized_path, key, sha256=row["sanitized_pdf_sha256"])
    if model is FirePlan:
        current.document_key = key
    current.original_filename = row["original_filename"]
    current.file_size = row["file_size"]
    current.page_count = row["page_count"]
    current.active = True
    if model is FirePlan:
        current.sha256 = row["sanitized_pdf_sha256"]
        current.source_pdf_sha256 = row["source_pdf_sha256"]
        for field, value in (
            ("object_name", row["title"]),
            ("address", row["address"]),
            ("postal_code", row["postal_code"]),
            ("city", row["city"]),
            ("fsd_location", row["fsd_location"]),
            ("bmz_location", row["bmz_location"]),
            ("rwa_info", row["rwa_info"]),
        ):
            if value:
                setattr(current, field, value)
        current.location = _location(row) or current.location
    else:
        current.path = key
        current.sha256 = row["sanitized_pdf_sha256"]
        current.source_pdf_sha256 = row["source_pdf_sha256"]
        current.object_name = row["title"]
        current.address = row["address"]
        current.postal_code = row["postal_code"]
        current.city = row["city"]
        current.location = _location(row)
    current.save()
    retire_plan_content(key=previous_key, document_id=current.id, sha256=previous_digest)


def _merge_document_metadata(*, current, row, model) -> bool:
    changed = _document_metadata_changes(current=current, row=row, model=model)
    if changed:
        if model is FirePlan:
            for field, value in (
                ("object_name", row["title"]),
                ("address", row["address"]),
                ("postal_code", row["postal_code"]),
                ("city", row["city"]),
                ("fsd_location", row["fsd_location"]),
                ("bmz_location", row["bmz_location"]),
                ("rwa_info", row["rwa_info"]),
            ):
                if value:
                    setattr(current, field, value)
            if _location(row) is not None:
                current.location = _location(row)
        else:
            for field, value in (
                ("object_name", row["title"]),
                ("address", row["address"]),
                ("postal_code", row["postal_code"]),
                ("city", row["city"]),
            ):
                setattr(current, field, value)
            current.location = _location(row)
        current.save()
    return changed


def _document_content_changed(*, current, row, model) -> bool:
    return bool(current.source_pdf_sha256 != row["source_pdf_sha256"])


def _document_changed_fields(*, current, row, model) -> list[dict[str, object]]:
    fields: list[dict[str, object]] = []
    if _document_content_changed(current=current, row=row, model=model):
        sanitized_current = current.sha256
        fields.extend(
            (
                {
                    "name": "source_pdf_sha256",
                    "label": "Source PDF SHA-256",
                    "current": current.source_pdf_sha256 or "",
                    "proposed": row["source_pdf_sha256"],
                },
                {
                    "name": "sanitized_pdf_sha256",
                    "label": "Sanitized PDF SHA-256",
                    "current": sanitized_current or "",
                    "proposed": row["sanitized_pdf_sha256"],
                },
                {
                    "name": "pdf_size",
                    "label": "PDF size",
                    "current": _mib_format(current.file_size),
                    "proposed": _mib_format(row["file_size"]),
                },
                {
                    "name": "page_count",
                    "label": "Pages",
                    "current": current.page_count,
                    "proposed": row["page_count"],
                },
            )
        )
    if model is FirePlan:
        for name, label, attribute, proposed in (
            ("object_name", "Object name", "object_name", row["title"]),
            ("address", "Address", "address", row["address"]),
            ("postal_code", "Postal code", "postal_code", row["postal_code"]),
            ("city", "City", "city", row["city"]),
            ("fsd_location", "FSD location", "fsd_location", row["fsd_location"]),
            ("bmz_location", "BMZ location", "bmz_location", row["bmz_location"]),
            ("rwa_info", "RWA information", "rwa_info", row["rwa_info"]),
        ):
            if proposed and getattr(current, attribute) != proposed:
                fields.append(
                    {
                        "name": name,
                        "label": label,
                        "current": getattr(current, attribute) or "",
                        "proposed": proposed,
                    }
                )
            incoming_location = _location(row)
            if incoming_location is not None and current.location != incoming_location:
                field: dict[str, object] = {
                    "name": "location",
                    "label": "Location",
                    "current": (
                        {"longitude": current.location.x, "latitude": current.location.y}
                        if current.location is not None
                        else None
                    ),
                    "proposed": {
                        "longitude": incoming_location.x,
                        "latitude": incoming_location.y,
                    },
                }
                if current.location is not None:
                    field["distance_km"] = round(
                        _haversine_km(
                            current.location.y,
                            current.location.x,
                            incoming_location.y,
                            incoming_location.x,
                        ),
                        3,
                    )
                fields.append(field)
    else:
        for name, label, proposed in (
            ("object_name", "Object name", row["title"]),
            ("address", "Address", row["address"]),
            ("postal_code", "Postal code", row["postal_code"]),
            ("city", "City", row["city"]),
        ):
            if proposed and getattr(current, name) != proposed:
                fields.append(
                    {
                        "name": name,
                        "label": label,
                        "current": getattr(current, name),
                        "proposed": proposed,
                    }
                )
    return fields


def _document_metadata_changes(*, current, row, model) -> bool:
    changed = False
    if model is FirePlan:
        for field, value in (
            ("object_name", row["title"]),
            ("address", row["address"]),
            ("postal_code", row["postal_code"]),
            ("city", row["city"]),
            ("fsd_location", row["fsd_location"]),
            ("bmz_location", row["bmz_location"]),
            ("rwa_info", row["rwa_info"]),
        ):
            if value and getattr(current, field) != value:
                changed = True
        if _location(row) is not None and current.location != _location(row):
            changed = True
    else:
        for field, value in (
            ("object_name", row["title"]),
            ("address", row["address"]),
            ("postal_code", row["postal_code"]),
            ("city", row["city"]),
        ):
            if getattr(current, field) != value:
                changed = True
        if _location(row) != current.location:
            changed = True
    return changed


def _location(row: dict[str, object]) -> Point | None:
    if row.get("longitude") is None or row.get("latitude") is None:
        return None
    longitude = cast(str | int | float, row["longitude"])
    latitude = cast(str | int | float, row["latitude"])
    return Point(float(longitude), float(latitude), srid=4326)
