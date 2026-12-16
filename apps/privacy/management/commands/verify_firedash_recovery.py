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

from apps.application_secrets.crypto import configured_application_secret_cipher
from apps.file_library.models import Content
from apps.health.services import check_postgis
from apps.outbound_mail.secret_rotation import _live_secret_references, _secret_value
from apps.privacy.models import PrivacyPolicy
from apps.publications.artifacts import _credential
from apps.publications.document_v2 import (
    validate_document_artifact_storage,
    validate_ready_document_generation,
)
from apps.publications.manifests import canonical_manifest_payload
from apps.publications.models import DatasetPublication, DocumentArtifact, DocumentGenerationKey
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
    if PrivacyPolicy.objects.filter(portal_enabled=True).exists():
        raise ValueError("Member portal must be disabled.")


def verify_keys():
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
    ring = publication_signing_public_key_ring()
    for artifact in (
        DocumentArtifact.objects.filter(publication_references__isnull=False).distinct().iterator()
    ):
        validate_document_artifact_storage(artifact)
        if (
            artifact.kek_version != settings.PUBLICATION_KEK_VERSION
            or artifact.signing_key_version not in ring
        ):
            raise ValueError("Missing key version for restored document ciphertext.")
        keywrap.aes_key_unwrap(kek, bytes(artifact.wrapped_cek))
    publications = DatasetPublication.objects.filter(
        status__in=("PUBLISHED", "READY_FOR_REVIEW", "SUPERSEDED"), artifact_status="READY"
    )
    for publication in publications.select_related("document_generation_manifest").iterator():
        definition = get_dataset_definition(publication.dataset_type_code)
        if publication.schema_version == 2 and definition.artifact_format == "document-manifest-v2":
            validate_ready_document_generation(
                publication, historical=publication.status != "READY_FOR_REVIEW", recovery=True
            )
            manifest = publication.document_generation_manifest
            Ed25519PublicKey.from_public_bytes(ring[manifest.signing_key_version]).verify(
                bytes(manifest.signature), canonical_manifest_payload(manifest.payload)
            )
            continue
        verify_file(
            settings.PUBLICATION_ARTIFACT_ROOT,
            publication.artifact_path,
            publication.artifact_size,
            publication.artifact_sha256,
        )
        if (
            publication.artifact_signing_key_version not in ring
            or publication.artifact_kek_version != settings.PUBLICATION_KEK_VERSION
        ):
            raise ValueError("Missing key version for a restored publication.")
        keywrap.aes_key_unwrap(kek, bytes(publication.artifact_wrapped_cek or b""))
    for generation in DocumentGenerationKey.objects.filter(publication__in=publications).iterator():
        if generation.kek_version != settings.PUBLICATION_KEK_VERSION:
            raise ValueError("Missing key version for a restored document generation.")
        keywrap.aes_key_unwrap(kek, bytes(generation.wrapped_key))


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
