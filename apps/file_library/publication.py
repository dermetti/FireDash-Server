# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""File-library adapter for the standard publication lifecycle."""

import uuid
from typing import Any, cast

from django.db import transaction

from apps.file_library.models import Content, Library, PublicationContent
from apps.publications.builders import PublicationBuildError
from apps.publications.document_dataset_adapters import FrozenDocument
from apps.publications.models import DatasetScopeState


def scope_kwargs(library):
    return {
        "department": library.department if library.department_id else library.station.department,
        "station": library.station,
        "dataset_type_code": "department_files" if library.department_id else "station_files",
        "scope_type": "DEPARTMENT" if library.department_id else "STATION",
    }


def lock_scope(library):
    from apps.file_library.locking import department_for, lock_department_sources

    lock_department_sources(department_for(library).id)
    scope, _ = DatasetScopeState.objects.get_or_create(
        **scope_kwargs(library), defaults={"source_revision": library.source_revision}
    )
    return DatasetScopeState.objects.select_for_update().get(pk=scope.pk)


@transaction.atomic
def source_payload(*, department, station):
    from apps.file_library.locking import lock_department_sources

    lock_department_sources(department.id)
    library, _ = Library.objects.get_or_create(
        **({"station": station} if station else {"department": department})
    )
    lock_scope(library)
    library = Library.objects.select_for_update().get(pk=library.pk)
    return snapshot_for_library(library)


def snapshot_for_library(library):
    """Read the full source, retaining revision and content IDs for freezing."""
    department = library.department if library.department_id else library.station.department
    station = library.station
    entries = list(library.entries.select_related("content").order_by("id"))
    return {
        "library": {
            "id": str(library.id),
            "name": library.name,
            "scope": {
                "type": "STATION" if station else "DEPARTMENT",
                "department_id": str(department.id),
                **({"station_id": str(station.id)} if station else {}),
            },
        },
        "source_revision": library.source_revision,
        "folders": [
            {
                "id": str(e.id),
                "name": e.name,
                "parent_id": str(e.parent_id) if e.parent_id else None,
            }
            for e in entries
            if e.is_folder
        ],
        "documents": [
            {
                "id": str(e.id),
                "name": e.name,
                "folder_id": str(e.parent_id) if e.parent_id else None,
                "size_bytes": cast(Content, e.content).size_bytes,
                "sha256": cast(Content, e.content).sha256,
                "content_id": str(e.content_id),
            }
            for e in entries
            if not e.is_folder
        ],
    }


def summary(snapshot, revision):
    return {
        "document_count": len(snapshot["documents"]),
        "total_accepted_bytes": sum(e["size_bytes"] for e in snapshot["documents"]),
        "source_revision": revision,
    }


def build_summary(*, department, station, source_revision):
    return summary(source_payload(department=department, station=station), source_revision)


def pin_source(publication):
    # Called under the scope lock, before BUILDING is committed. Edits acquire
    # that same lock before touching the source; current entries still protect bytes.
    snapshot = publication.source_snapshot
    for entry in snapshot["documents"]:
        content = Content.objects.get(pk=entry["content_id"], library_id=snapshot["library"]["id"])
        PublicationContent.objects.create(
            publication=publication, content=content, document_id=entry["id"]
        )


class FileLibraryAdapter:
    manifest_metadata_key = "file"
    delivery_fields = {"id", "name", "folder_id", "size_bytes", "sha256"}

    def validate_delivery_metadata(self, entry):
        if (
            set(entry) != self.delivery_fields
            or not isinstance(entry["name"], str)
            or not entry["name"]
            or type(entry["size_bytes"]) is not int
            or entry["size_bytes"] <= 0
            or (entry["folder_id"] is not None and not isinstance(entry["folder_id"], str))
        ):
            raise PublicationBuildError("Signed file metadata is invalid.")

    def validate_frozen_library(self, publication, payload, *, operational):
        from apps.publications.manifests import (
            _publication_scope_payload,
            signed_metadata_matches_frozen,
        )

        snapshot = publication.source_snapshot
        library = payload.get("library")
        folders = payload.get("folders")
        revision = payload.get("source_revision")
        if (
            not isinstance(library, dict)
            or not isinstance(folders, list)
            or type(revision) is not int
            or revision != publication.source_revision
            or type(snapshot.get("source_revision")) is not int
            or revision != snapshot["source_revision"]
            or not signed_metadata_matches_frozen(library, snapshot["library"])
            or not isinstance(snapshot.get("folders"), list)
            or len(folders) != len(snapshot["folders"])
            or not all(
                signed_metadata_matches_frozen(signed, frozen)
                for signed, frozen in zip(folders, snapshot["folders"], strict=True)
            )
            or library.get("scope") != _publication_scope_payload(publication)
        ):
            raise PublicationBuildError("Signed file library does not match the frozen scope.")
        owner_scope = (
            Library.objects.filter(station_id=publication.station_id, department__isnull=True)
            if publication.station_id
            else Library.objects.filter(
                department_id=publication.department_id, station__isnull=True
            )
        )
        owner = owner_scope.values_list("id", flat=True).first()
        if owner is None or library.get("id") != str(owner):
            raise PublicationBuildError("Frozen file library belongs to another scope.")
        if operational and (
            set(library) != {"id", "name", "scope"}
            or not isinstance(library["name"], str)
            or not library["name"]
        ):
            raise PublicationBuildError("Signed file library metadata is invalid.")
        parents: dict[str, str | None] = {}
        for folder in folders:
            if (
                not isinstance(folder, dict)
                or not isinstance(folder.get("id"), str)
                or str(uuid.UUID(folder["id"])) != folder["id"]
                or "parent_id" not in folder
                or (folder["parent_id"] is not None and not isinstance(folder["parent_id"], str))
                or (
                    operational
                    and (
                        set(folder) != {"id", "name", "parent_id"}
                        or not isinstance(folder["name"], str)
                        or not folder["name"]
                    )
                )
                or folder["id"] in parents
            ):
                raise PublicationBuildError("Signed file library folder is invalid.")
            parents[folder["id"]] = folder["parent_id"]
        if operational and list(parents) != sorted(parents):
            raise PublicationBuildError("Signed file library folders are out of delivery order.")
        for folder_id in parents:
            ancestor: str | None = folder_id
            for _ in range(5):
                if ancestor is None or ancestor not in parents:
                    raise PublicationBuildError("Signed file library folder parent is missing.")
                ancestor = parents[ancestor]
                if ancestor is None:
                    break
            else:
                raise PublicationBuildError("Signed file library folder depth is invalid.")
        for document in payload["documents"]:
            entry = document["file"]
            if (
                entry["id"] in parents
                or "folder_id" not in entry
                or (entry["folder_id"] is not None and entry["folder_id"] not in parents)
            ):
                raise PublicationBuildError("Signed file library document parent is invalid.")

    def frozen_documents(self, publication, *, for_integrity=False):
        snapshot = publication.source_snapshot
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("documents"), list):
            raise PublicationBuildError("Frozen file library is unavailable.")
        entries = snapshot["documents"]
        if (
            not isinstance(snapshot.get("library"), dict)
            or not isinstance(snapshot["library"].get("id"), str)
            or not all(
                isinstance(entry, dict)
                and (for_integrity or set(entry) == self.delivery_fields | {"content_id"})
                and isinstance(entry.get("id"), str)
                and isinstance(entry.get("content_id"), str)
                and "sha256" in entry
                and "size_bytes" in entry
                for entry in entries
            )
        ):
            raise PublicationBuildError("Frozen file library metadata is invalid.")
        refs = {
            str(ref.document_id): ref.content
            for ref in (
                publication.publicationcontent_set.all()
                if "publicationcontent_set" in getattr(publication, "_prefetched_objects_cache", {})
                else PublicationContent.objects.filter(publication=publication).select_related(
                    "content"
                )
            )
        }
        if set(refs) != {e["id"] for e in entries} or len(refs) != len(entries):
            raise PublicationBuildError("Frozen library membership is incomplete.")
        result = []
        for entry in entries:
            content = refs[entry["id"]]
            if (
                str(content.id) != entry["content_id"]
                or content.sha256 != entry["sha256"]
                or (for_integrity and type(entry["size_bytes"]) is not int)
                or content.size_bytes != entry["size_bytes"]
                or str(content.library_id) != snapshot["library"]["id"]
            ):
                raise PublicationBuildError("Frozen library content is invalid.")
            identity = uuid.UUID(entry["id"])
            if for_integrity and str(identity) != entry["id"]:
                raise PublicationBuildError("Frozen library document identity is invalid.")
            result.append(
                FrozenDocument(
                    identity,
                    content.sha256,
                    {k: v for k, v in entry.items() if k != "content_id"},
                    content.storage_key,
                )
            )
        return tuple(result)


@transaction.atomic
def initialize_library(library):
    from apps.publications.models import PublicationJob
    from apps.publications.services import enqueue_publication_job

    scope = lock_scope(library)
    if (
        scope.current_published_publication_id is None
        and not PublicationJob.objects.filter(scope_state=scope).exists()
    ):
        kwargs = scope_kwargs(library)
        kwargs.pop("scope_type")
        enqueue_publication_job(**kwargs)
    return scope


@transaction.atomic
def publish_now(*, actor, library_id):
    from apps.audit.services import record_event
    from apps.file_library.services import locked_library
    from apps.publications.models import PublicationJob
    from apps.publications.services import enqueue_publication_job
    from apps.publications.wake import wake_publication_build_worker

    library = locked_library(actor, library_id)
    readiness = candidate_readiness(library)
    if not readiness["can_publish"] and not readiness.get("publication_current"):
        from apps.file_library.services import LibraryError

        raise LibraryError("Publication is unavailable. Check the current build status.")
    kwargs = scope_kwargs(library)
    kwargs.pop("scope_type")
    job = enqueue_publication_job(
        **kwargs, requested_by=actor, trigger_type=PublicationJob.TriggerType.USER_REQUEST
    )
    transaction.on_commit(wake_publication_build_worker)
    record_event(
        action="file_library.publish_requested",
        actor_user=actor,
        department=kwargs["department"],
        station=kwargs["station"],
        target_type="library",
        target_uuid=library.id,
    )
    if library.department_id:
        from apps.file_library.services import revoke_temporary_access

        revoke_temporary_access(actor=actor, reason="department_mutation")
    return job


@transaction.atomic
def candidate_readiness(library):
    """Read publication readiness under the source and scope locks."""
    from apps.file_library.locking import department_for, lock_department_sources
    from apps.publications.builders import source_fingerprint_for_payload
    from apps.publications.models import PublicationJob
    from apps.publications.services import _scope_is_dirty

    lock_department_sources(department_for(library).id)
    scope = DatasetScopeState.objects.select_for_update().filter(**scope_kwargs(library)).first()
    library = Library.objects.select_for_update().get(pk=library.pk)
    if scope is None:
        return {"can_publish": False, "can_build": False}
    snapshot = snapshot_for_library(library)
    job = (
        PublicationJob.objects.filter(scope_state=scope, status__in=("PENDING", "RUNNING"))
        .select_related("build_publication")
        .order_by("created_at", "id")
        .first()
    )
    if not (job and job.allow_clean_rebuild) and not _scope_is_dirty(
        scope=scope, fingerprint=source_fingerprint_for_payload(snapshot)
    ):
        return {
            "can_publish": False,
            "can_build": False,
            "publication_current": True,
        }
    building = PublicationJob.objects.filter(scope_state=scope, status="RUNNING").exists()
    return {
        "can_publish": not building,
        "can_build": bool(
            job
            and job.status == "PENDING"
            and job.build_publication
            and job.build_publication.status == "STAGED"
        ),
    }


@transaction.atomic
def publication_state(library):
    from apps.publications.models import PublicationJob

    readiness = candidate_readiness(library)
    scope = DatasetScopeState.objects.filter(**scope_kwargs(library)).first()
    if scope is None:
        return {"label": "Unpublished changes"}
    current = scope.current_published_publication
    job = PublicationJob.objects.filter(scope_state=scope).order_by("-created_at").first()
    is_current = readiness.get("publication_current", False)
    label = "Current" if is_current else "Unpublished changes"
    if (
        job
        and job.status in {"PENDING", "RUNNING", "FAILED"}
        and (not is_current or job.status == "RUNNING")
    ):
        label = {"PENDING": "Queued", "RUNNING": "Building", "FAILED": "Failed"}[job.status]
    return {
        **readiness,
        "label": label,
        "current": current,
        "job": job,
        "unpublished": not is_current,
    }


def initialize_missing_libraries():
    """Worker discovery also publishes scopes never visited in the portal."""
    from apps.organizations.models import Department, Station

    for model, field, code in (
        (Department, "department", "department_files"),
        (Station, "station", "station_files"),
    ):
        existing = DatasetScopeState.objects.filter(dataset_type_code=code).values_list(
            field + "_id", flat=True
        )
        active: dict[str, Any] = (
            {"status": "ACTIVE"}
            if model == Department
            else {"active": True, "department__status": "ACTIVE"}
        )
        for owner in model.objects.filter(**active).exclude(pk__in=existing):
            from apps.file_library.locking import lock_department_sources

            with transaction.atomic():
                lock_department_sources(
                    owner.department_id if isinstance(owner, Station) else owner.pk
                )
                if not model.objects.filter(pk=owner.pk, **active).exists():
                    continue
                library, _ = Library.objects.get_or_create(**cast(dict[str, Any], {field: owner}))
                initialize_library(library)
