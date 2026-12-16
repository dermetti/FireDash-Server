# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Dataset-specific inputs for generic document-manifest-v2 generation."""

import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from uuid import UUID

from apps.publications.builders import PublicationBuildError
from apps.reference_data.models import FirePlan, KlgvPlan

if TYPE_CHECKING:
    from apps.file_library.publication import FileLibraryAdapter


@dataclass(frozen=True)
class FrozenDocument:
    canonical_document_id: UUID | str
    sanitized_pdf_sha256: str
    metadata: dict[str, object]
    accepted_document_key: str


@dataclass(frozen=True)
class DocumentDatasetAdapter:
    dataset_type_code: str
    snapshot_key: str
    manifest_metadata_key: str
    manifest_metadata_fields: tuple[str, ...]

    def frozen_documents(
        self, publication, *, resolve_accepted_source=True, for_integrity=False
    ) -> tuple[FrozenDocument, ...]:
        if (
            publication.station_id
            or not publication.department_id
            or publication.scope_type != "DEPARTMENT"
            or publication.dataset_type_code != self.dataset_type_code
        ):
            raise PublicationBuildError("Document dataset requires a department scope.")
        snapshot = publication.source_snapshot
        entries = snapshot.get(self.snapshot_key) if isinstance(snapshot, dict) else None
        if not isinstance(entries, list):
            raise PublicationBuildError("Frozen document source is unavailable.")
        identities = [
            (entry.get("id"), entry.get("sha256")) for entry in entries if isinstance(entry, dict)
        ]
        if (
            len(identities) != len(entries)
            or any(
                not isinstance(document_id, str)
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                for document_id, digest in identities
            )
            or len({document_id for document_id, _ in identities}) != len(identities)
        ):
            raise PublicationBuildError("Frozen document source is invalid.")
        try:
            if any(str(UUID(document_id)) != document_id for document_id, _ in identities):
                raise ValueError
        except (ValueError, TypeError) as error:
            raise PublicationBuildError("Frozen document identity is invalid.") from error
        validated_identities = cast(list[tuple[str, str]], identities)
        is_fire_plan = self.dataset_type_code == "department_fire_plans"
        model = FirePlan if is_fire_plan else KlgvPlan
        plans = {}
        if for_integrity:
            # The accepted source may have been replaced or deleted. If the
            # identity still exists, its tenant must agree with the frozen scope.
            if (
                model.objects.filter(
                    id__in=[document_id for document_id, _ in validated_identities],
                )
                .exclude(department_id=publication.department_id)
                .exists()
            ):
                raise PublicationBuildError("Frozen document belongs to another department.")
        if resolve_accepted_source:
            plans = {
                str(plan.id): plan
                for plan in model.objects.filter(
                    department_id=publication.department_id,
                    id__in=[document_id for document_id, _ in validated_identities],
                )
            }
            if len(plans) != len(identities) or any(
                plans[document_id].sha256 != digest for document_id, digest in validated_identities
            ):
                raise PublicationBuildError(
                    "Accepted document hash does not match frozen metadata."
                )
        metadata = {str(entry["id"]): entry for entry in entries}
        if not for_integrity:
            for entry in metadata.values():
                self.validate_delivery_metadata(entry)
        return tuple(
            FrozenDocument(
                canonical_document_id=UUID(document_id),
                sanitized_pdf_sha256=digest,
                metadata=(
                    metadata[document_id]
                    if for_integrity
                    else {
                        field: metadata[document_id][field]
                        for field in self.manifest_metadata_fields
                    }
                ),
                accepted_document_key=(
                    (
                        cast(FirePlan, plans[document_id]).document_key
                        if is_fire_plan
                        else cast(KlgvPlan, plans[document_id]).path
                    )
                    if resolve_accepted_source
                    else ""
                ),
            )
            for document_id, digest in validated_identities
        )

    def validate_delivery_metadata(self, entry):
        # The signed v2 wire contract is independent of the frozen builder input.
        if set(entry) != set(self.manifest_metadata_fields):
            raise PublicationBuildError("Frozen document metadata is invalid.")
        if self.dataset_type_code != "department_fire_plans":
            return
        if type(entry["page_count"]) is not int or entry["page_count"] <= 0:
            raise PublicationBuildError("Frozen document page count is invalid.")
        if any(
            entry[field] is not None and not isinstance(entry[field], str)
            for field in self.manifest_metadata_fields
            if field not in {"id", "sha256", "page_count", "longitude", "latitude"}
        ):
            raise PublicationBuildError("Frozen document metadata is invalid.")
        for field, bound in (("longitude", 180), ("latitude", 90)):
            value = entry[field]
            if value is not None and (
                type(value) not in (int, float) or not math.isfinite(value) or abs(value) > bound
            ):
                raise PublicationBuildError("Frozen document coordinate is invalid.")
        if (entry["longitude"] is None) != (entry["latitude"] is None):
            raise PublicationBuildError("Frozen document coordinates are incomplete.")


_KLGV_ADAPTER = DocumentDatasetAdapter(
    dataset_type_code="department_klgv_plans",
    snapshot_key="klgv_plans",
    manifest_metadata_key="klgv_plan",
    manifest_metadata_fields=(
        "id",
        "external_identifier",
        "object_name",
        "address",
        "postal_code",
        "city",
        "longitude",
        "latitude",
        "sha256",
        "page_count",
    ),
)


_FIRE_PLAN_ADAPTER = DocumentDatasetAdapter(
    dataset_type_code="department_fire_plans",
    snapshot_key="fire_plans",
    manifest_metadata_key="fire_plan",
    manifest_metadata_fields=(
        "id",
        "external_identifier",
        "object_name",
        "address",
        "postal_code",
        "city",
        "fsd_location",
        "bmz_location",
        "rwa_info",
        "longitude",
        "latitude",
        "sha256",
        "page_count",
    ),
)


def document_dataset_adapter(
    *, dataset_type_code: str
) -> "DocumentDatasetAdapter | FileLibraryAdapter":
    if dataset_type_code in {"department_files", "station_files"}:
        from apps.file_library.publication import FileLibraryAdapter

        return FileLibraryAdapter()
    if dataset_type_code == _FIRE_PLAN_ADAPTER.dataset_type_code:
        return _FIRE_PLAN_ADAPTER
    if dataset_type_code == _KLGV_ADAPTER.dataset_type_code:
        return _KLGV_ADAPTER
    raise PublicationBuildError("No document-manifest-v2 adapter is registered for this dataset.")
