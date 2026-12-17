# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import hashlib
import json
import re
from collections.abc import Callable

from cryptography.hazmat.primitives import keywrap
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.models import Exists, F, OuterRef, Q

from apps.application_secrets.crypto import configured_application_secret_cipher
from apps.file_library.models import Content, PublicationContent
from apps.health.services import check_postgis
from apps.outbound_mail.secret_rotation import _live_secret_references, _secret_value
from apps.privacy.models import PrivacyPolicy
from apps.publications.artifacts import _credential, publication_artifact_signature_payload
from apps.publications.document_artifacts import TERMINAL_PUBLICATION_STATUSES
from apps.publications.document_authorization import is_retained_library_generation
from apps.publications.document_v2 import (
    validate_recovered_document_artifact,
    validate_recovered_document_generation,
)
from apps.publications.models import (
    DatasetPublication,
    DatasetScopeState,
    DocumentArtifact,
    PublicationDocumentArtifactReference,
)
from apps.publications.paths import publication_artifact_relative_path
from apps.publications.registry import get_dataset_definition
from apps.publications.signing_keys import (
    active_publication_signing_key,
    publication_signing_public_key_ring,
)
from apps.reference_data.models import FirePlan, KlgvPlan
from apps.report_transfer.contract import active_public_key_pem, private_keys, public_key_pem
from deploy.lib.recovery_validation import FAILURE_MESSAGES, RecoveryCheck


def verify_file(root, key, size, digest):
    path = root / key
    if not path.is_relative_to(root) or path.resolve(strict=True) != path:
        raise ValueError("Invalid storage path.")
    with path.open("rb") as source:
        if (
            path.stat().st_size != size
            or hashlib.file_digest(source, "sha256").hexdigest() != digest
        ):
            raise ValueError("Stored artifact integrity mismatch.")


def unique_mapping_entries(pairs: list[tuple[str, object]]) -> dict[str, object]:
    entries = dict(pairs)
    if len(entries) != len(pairs):
        raise ValueError("Duplicate beta baseline mapping entry.")
    return entries


def historical_migration_baselines(
    loader: MigrationLoader,
) -> dict[tuple[str, str], tuple[str, str]]:
    path = settings.BASE_DIR / "docs" / "migrations" / "beta-baseline-mapping.json"
    mapping = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_mapping_entries)
    if not isinstance(mapping, dict) or not mapping:
        raise ValueError("Invalid beta baseline migration mapping.")

    historical = {}
    for baseline_label, original_labels in mapping.items():
        app, _, name = baseline_label.partition(".")
        baseline = (app, name)
        if (
            baseline not in loader.graph.nodes
            # Django can infer an applied replacement from its original records.
            or baseline in loader.replacements
            or not isinstance(original_labels, list)
            or not original_labels
        ):
            raise ValueError("Invalid beta baseline migration mapping.")
        for label in original_labels:
            if not isinstance(label, str):
                raise ValueError("Invalid historical migration mapping entry.")
            original_app, _, original_name = label.partition(".")
            original = (original_app, original_name)
            if (
                original_app != app
                or not re.fullmatch(r"[0-9][A-Za-z0-9_]*", original_name)
                or original in loader.disk_migrations
                or original in historical
            ):
                raise ValueError("Invalid historical migration mapping entry.")
            historical[original] = baseline
    return historical


def verify_schema():
    executor = MigrationExecutor(connection)
    loader = executor.loader
    loader.check_consistent_history(connection)
    supported = set(loader.disk_migrations)
    for replacement in loader.replacements.values():
        supported.update(replacement.replaces)
    historical = historical_migration_baselines(loader)
    applied = set(loader.applied_migrations)
    for original in applied & historical.keys():
        if historical[original] not in applied:
            raise ValueError("Historical migration is missing its applied beta baseline.")
    if applied - supported - historical.keys() or executor.migration_plan(
        loader.graph.leaf_nodes()
    ):
        raise ValueError("Database migrations do not match this release.")
    check_postgis(connection)
    from apps.privacy import portal_versions

    for department_id in (
        PrivacyPolicy.objects.filter(portal_enabled=True)
        .values_list("department_id", flat=True)
        .iterator()
    ):
        version = portal_versions._latest_portal_versions(department_id).first()
        if version is None:
            raise ValueError("Enabled member portal lacks a publication.")
        portal_versions.verify_publication(version)


def verify_keys():
    from apps.feedback.maintenance import verify

    verify()
    signer = Ed25519PrivateKey.from_private_bytes(
        _credential(settings.PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH, "signing")
    )
    if signer.public_key().public_bytes_raw() != active_publication_signing_key():
        raise ValueError("Publication signing keys differ.")
    verify_application_credentials()


def verify_web_runtime():
    with connection.cursor() as cursor:
        cursor.execute("SELECT session_user, current_user, current_database()")
        if cursor.fetchone() != ("application_runtime", "application_runtime", "fire_backend"):
            raise ValueError("Unexpected application database identity.")
    check_postgis(connection)
    active_publication_signing_key()
    verify_application_credentials()


def verify_application_credentials():
    if active_public_key_pem() != public_key_pem(
        private_keys()[settings.REPORT_TRANSFER_ACTIVE_KEY].public_key()
    ):
        raise ValueError("Report keys differ.")
    cipher = configured_application_secret_cipher()
    for reference in _live_secret_references():
        if value := _secret_value(reference):
            cipher.decrypt(value, context=reference.context)


def verify_assets():
    for rows in (
        Content.objects.values_list("storage_key", "size_bytes", "sha256"),
        FirePlan.objects.filter(active=True).values_list("document_key", "file_size", "sha256"),
        KlgvPlan.objects.filter(active=True).values_list("path", "file_size", "sha256"),
    ):
        for key, length, digest in rows.iterator():
            verify_file(settings.REFERENCE_DATA_ACCEPTED_ROOT, key, length, digest)

    kek = _credential(settings.PUBLICATION_KEK_CREDENTIAL_PATH, "KEK")
    if len(kek) != 32:
        raise ValueError("Invalid publication KEK.")
    signing_keys = {
        version: Ed25519PublicKey.from_public_bytes(key)
        for version, key in publication_signing_public_key_ring().items()
    }
    for artifact in DocumentArtifact.objects.filter(
        Exists(
            PublicationDocumentArtifactReference.objects.filter(document_artifact_id=OuterRef("pk"))
        )
    ).iterator():
        validate_recovered_document_artifact(artifact, kek=kek, signing_keys=signing_keys)

    if (
        DatasetScopeState.objects.filter(current_published_publication__isnull=False)
        .exclude(
            current_published_publication__scope_state_id=F("pk"),
            current_published_publication__status=DatasetPublication.Status.PUBLISHED,
            current_published_publication__artifact_status=DatasetPublication.ArtifactStatus.READY,
        )
        .exists()
    ):
        raise ValueError("Invalid current publication pointer.")

    publications = (
        DatasetPublication.objects.filter(
            Q(artifact_status=DatasetPublication.ArtifactStatus.READY)
            | Q(artifact_ready=True)
            | Q(
                status__in=(
                    DatasetPublication.Status.PUBLISHED,
                    DatasetPublication.Status.READY_FOR_REVIEW,
                )
            )
        )
        .select_related(
            "scope_state",
            "station",
            "document_generation_manifest",
            "document_generation_key",
            "legacy_scope_signature_upgrade",
        )
        .annotate(
            has_document_references=Exists(
                PublicationDocumentArtifactReference.objects.filter(publication_id=OuterRef("pk"))
            ),
            has_content_pins=Exists(
                PublicationContent.objects.filter(publication_id=OuterRef("pk"))
            ),
        )
    )
    # Terminal cleanup explicitly allows deleting their bytes while
    # retaining immutable envelope and manifest rows.
    publications = publications.exclude(
        status__in=TERMINAL_PUBLICATION_STATUSES,
        has_document_references=False,
        has_content_pins=False,
    )
    for publication in publications.iterator(chunk_size=100):
        verify_publication(publication, kek=kek, signing_keys=signing_keys)


def verify_publication(publication, *, kek, signing_keys):
    scope = publication.scope_state
    if (
        scope.scope_type != publication.scope_type
        or scope.department_id != publication.department_id
        or scope.station_id != publication.station_id
        or scope.dataset_type_code != publication.dataset_type_code
        or (
            publication.station_id
            and publication.station.department_id != publication.department_id
        )
    ):
        raise ValueError("Publication ownership does not match the persisted scope.")

    is_current = publication.pk == scope.current_published_publication_id
    if publication.status == publication.Status.PUBLISHED and not is_current:
        raise ValueError("Published publication does not match the current scope pointer.")

    # Verify the wire contract for potential delivery even if no tablet is
    # currently authorized. Requests still enforce their full entitlement.
    operational = is_current or is_retained_library_generation(publication)
    has_references = publication.has_document_references or publication.has_content_pins
    if publication.artifact_status != publication.ArtifactStatus.READY:
        raise ValueError("Retained publication has no ready artifact.")

    # Use the persisted storage representation first. The registry describes
    # what the service can offer today, even when older storage is retained.
    manifest = getattr(publication, "document_generation_manifest", None)
    generation_key = getattr(publication, "document_generation_key", None)
    document_format = not publication.artifact_path
    if operational or publication.status == publication.Status.READY_FOR_REVIEW:
        definition = get_dataset_definition(publication.dataset_type_code)
        if (
            publication.schema_version not in definition.supported_schema_versions
            or definition.scope.upper() != publication.scope_type
            or document_format != (definition.artifact_format == "document-manifest-v2")
        ):
            raise ValueError("Unsupported operational publication format.")
    if document_format:
        if publication.schema_version != 2 or not manifest or not generation_key:
            raise ValueError("A retained document publication is missing its manifest or key.")
        validate_recovered_document_generation(
            publication, operational=operational, kek=kek, signing_keys=signing_keys
        )
    else:
        if manifest or generation_key or has_references:
            raise ValueError("Publication storage representation is ambiguous.")
        verify_publication_artifact(publication, kek=kek, signing_keys=signing_keys)


def verify_publication_artifact(publication, *, kek, signing_keys):
    legacy_scope = hasattr(publication, "legacy_scope_signature_upgrade")
    nonce = bytes(publication.artifact_nonce or b"")
    wrapped_cek = bytes(publication.artifact_wrapped_cek or b"")
    if (
        publication.artifact_path
        != publication_artifact_relative_path(
            department_id=publication.department_id,
            publication_id=publication.pk,
            scope_type=publication.scope_type,
        )
        or publication.artifact_encryption_algorithm != "AES-256-GCM"
        or publication.artifact_wrapping_algorithm != "AES-KW-RFC3394"
        or publication.artifact_signature_algorithm != "Ed25519"
        or publication.artifact_kek_version != settings.PUBLICATION_KEK_VERSION
        or len(nonce) != 12
        or len(wrapped_cek) != 40
    ):
        raise ValueError("Invalid restored publication artifact envelope.")
    signing_keys[publication.artifact_signing_key_version].verify(
        bytes(publication.artifact_signature or b""),
        publication_artifact_signature_payload(
            publication=publication,
            wrapped_cek=wrapped_cek,
            nonce=nonce,
            ciphertext_sha256=publication.artifact_sha256,
            ciphertext_size=publication.artifact_size,
            kek_version=publication.artifact_kek_version,
            legacy_scope=legacy_scope,
        ),
    )
    keywrap.aes_key_unwrap(kek, wrapped_cek)
    verify_file(
        settings.PUBLICATION_ARTIFACT_ROOT,
        publication.artifact_path,
        publication.artifact_size,
        publication.artifact_sha256,
    )


class Command(BaseCommand):
    help = "Check a restored database and its durable files without starting FireDash services."

    def add_arguments(self, parser):
        parser.add_argument("--runtime", action="store_true")

    def handle(self, *args, **options):
        checks: tuple[tuple[RecoveryCheck, Callable[[], None]], ...] = (
            (RecoveryCheck.SCHEMA, verify_schema),
            (RecoveryCheck.CREDENTIALS, verify_keys),
            (RecoveryCheck.ASSETS, verify_assets),
        )
        if options["runtime"]:
            checks = ((RecoveryCheck.RUNTIME, verify_web_runtime),)
        for group, check in checks:
            try:
                check()
            except Exception:
                raise CommandError(FAILURE_MESSAGES[group], returncode=group) from None
        self.stdout.write("Recovery validation passed.")
