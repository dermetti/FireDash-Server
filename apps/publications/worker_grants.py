# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Publication-worker-only CEK grant and manifest signing operations."""

import base64
from uuid import UUID

from cryptography.hazmat.primitives import keywrap
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.publications.artifacts import ArtifactError, _credential, upgrade_legacy_scope_signature
from apps.publications.hpke import HPKE_CIPHERSUITE, HPKEContext, hpke_seal, parse_p256_public_key
from apps.publications.manifests import (
    ManifestError,
    _is_document_manifest_delivery,
    _publication_manifest_entry,
    _publication_scope_payload,
    _request_authorized_dataset_key_grant,
    authorized_publications,
    canonical_manifest_payload,
    manifest_capabilities,
    manifest_publications,
    manifest_state_hash,
)
from apps.publications.models import DatasetKeyGrant, SignedManifest
from apps.publications.registry import get_dataset_definition
from apps.publications.signing_keys import (
    SigningKeyConfigurationError,
    active_publication_signing_key,
)
from apps.tablets.configuration import tablet_configuration


class KeyGrantError(ValueError):
    pass


def sign_manifest_payload(*, payload: dict[str, object]) -> bytes:
    """Sign a canonical payload in the worker context only."""
    signing_key = _credential(settings.PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH, "signing")
    if len(signing_key) != 32:
        raise KeyGrantError("Publication Ed25519 private key must be exactly 32 bytes.")
    private_key = Ed25519PrivateKey.from_private_bytes(signing_key)
    try:
        expected_public_key = active_publication_signing_key()
    except SigningKeyConfigurationError as error:
        raise KeyGrantError(str(error)) from error
    if private_key.public_key().public_bytes_raw() != expected_public_key:
        raise KeyGrantError("Publication Ed25519 private key does not match the active public key.")
    return private_key.sign(canonical_manifest_payload(payload))


@transaction.atomic
def claim_next_dataset_key_grant() -> DatasetKeyGrant | None:
    grant = (
        DatasetKeyGrant.objects.select_for_update(skip_locked=True)
        .filter(status=DatasetKeyGrant.Status.PENDING)
        .order_by("created_at")
        .first()
    )
    if grant is None:
        return None
    grant.status = DatasetKeyGrant.Status.RUNNING
    grant.error_message = ""
    grant.save(update_fields=("status", "error_message"))
    return grant


def process_next_dataset_key_grant() -> DatasetKeyGrant | None:
    grant = claim_next_dataset_key_grant()
    if grant is None:
        return None
    return build_claimed_dataset_key_grant(grant_id=grant.id)


@transaction.atomic
def build_claimed_dataset_key_grant(*, grant_id) -> DatasetKeyGrant:
    grant = (
        DatasetKeyGrant.objects.select_for_update(of=("self",))
        .select_related(
            "publication__department", "publication__station", "app_installation__tablet"
        )
        .get(pk=grant_id)
    )
    if grant.status != DatasetKeyGrant.Status.RUNNING:
        return grant
    now = timezone.now()
    try:
        installation, _, publications = authorized_publications(
            installation=grant.app_installation, now=now
        )
        publication = grant.publication
        if publication not in publications:
            raise ManifestError("Installation is not authorized for this publication.")
        kek = _credential(settings.PUBLICATION_KEK_CREDENTIAL_PATH, "KEK")
        if len(kek) != 32:
            raise KeyGrantError("Publication KEK must be exactly 32 bytes.")
        wrapped_cek = publication.artifact_wrapped_cek
        if wrapped_cek is None:
            raise KeyGrantError("Ready publication has no wrapped content-encryption key.")
        if publication.version_number is None:
            raise KeyGrantError("Ready publication has no assigned version.")
        cek = keywrap.aes_key_unwrap(kek, wrapped_cek)
        context = HPKEContext(
            publication_id=publication.id,
            installation_id=installation.id,
            tablet_id=installation.tablet_id,
            department_id=publication.department_id,
            station_id=publication.station_id,
            dataset_type_code=publication.dataset_type_code,
            version_number=publication.version_number,
            schema_version=publication.schema_version,
            ciphertext_sha256=publication.artifact_sha256,
        )
        encapsulated_key, wrapped_content_key = hpke_seal(
            plaintext=cek,
            recipient_public_key=parse_p256_public_key(bytes(installation.hpke_public_key)),
            context=context,
        )
    except ManifestError as error:
        grant.status = DatasetKeyGrant.Status.REVOKED
        grant.completed_at = now
        grant.revoked_at = now
        grant.error_message = str(error)[:512]
        grant.save(update_fields=("status", "completed_at", "revoked_at", "error_message"))
        return grant
    except (ArtifactError, KeyGrantError, ValueError) as error:
        grant.status = DatasetKeyGrant.Status.FAILED
        grant.completed_at = now
        grant.error_message = str(error)[:512]
        grant.save(update_fields=("status", "completed_at", "error_message"))
        return grant
    grant.status = DatasetKeyGrant.Status.READY
    grant.hpke_ciphersuite = HPKE_CIPHERSUITE
    grant.hpke_encapsulated_key = encapsulated_key
    grant.hpke_wrapped_content_key = wrapped_content_key
    grant.completed_at = now
    grant.save(
        update_fields=(
            "status",
            "hpke_ciphersuite",
            "hpke_encapsulated_key",
            "hpke_wrapped_content_key",
            "completed_at",
        )
    )
    return grant


@transaction.atomic
def claim_next_signed_manifest(*, exclude_ids: set[UUID] | None = None) -> SignedManifest | None:
    manifests = (
        SignedManifest.objects.select_for_update(skip_locked=True)
        .filter(status=SignedManifest.Status.PENDING)
        .order_by("created_at")
    )
    if exclude_ids:
        manifests = manifests.exclude(id__in=exclude_ids)
    manifest = manifests.first()
    if manifest is None:
        return None
    manifest.status = SignedManifest.Status.RUNNING
    manifest.error_message = ""
    manifest.save(update_fields=("status", "error_message"))
    return manifest


def _manifest_payload(
    *, installation, vehicle, publications, grants, generation, now, capabilities
):
    datasets = []
    grants_by_publication = {grant.publication_id: grant for grant in grants}
    for publication in publications:
        if _is_document_manifest_delivery(publication):
            datasets.append(_publication_manifest_entry(publication))
            continue
        grant = grants_by_publication[publication.id]
        definition = get_dataset_definition(publication.dataset_type_code)
        datasets.append(
            {
                "publication_id": str(publication.id),
                "type": publication.dataset_type_code,
                "scope": _publication_scope_payload(publication),
                "version": publication.version_number,
                "schema_version": publication.schema_version,
                "required": definition.required,
                "minimum_app_version": definition.minimum_app_version,
                "artifact_format": definition.artifact_format,
                "encrypted_size": publication.artifact_size,
                "ciphertext_sha256": publication.artifact_sha256,
                "content_encryption_algorithm": publication.artifact_encryption_algorithm,
                "content_encryption_nonce": base64.b64encode(
                    bytes(publication.artifact_nonce)
                ).decode("ascii"),
                "content_key_wrapped_for_kek": base64.b64encode(
                    bytes(publication.artifact_wrapped_cek)
                ).decode("ascii"),
                "content_key_wrapping_algorithm": publication.artifact_wrapping_algorithm,
                "content_key_kek_version": publication.artifact_kek_version,
                "artifact_signature": base64.b64encode(
                    bytes(publication.artifact_signature)
                ).decode("ascii"),
                "artifact_signature_algorithm": publication.artifact_signature_algorithm,
                "artifact_signing_key_version": publication.artifact_signing_key_version,
                "download_url": f"/api/v1/tablet/datasets/{publication.id}/download",
                "key_grant": {
                    "scheme": "HPKE",
                    "ciphersuite": grant.hpke_ciphersuite,
                    "encapsulated_key": base64.b64encode(bytes(grant.hpke_encapsulated_key)).decode(
                        "ascii"
                    ),
                    "wrapped_content_key": base64.b64encode(
                        bytes(grant.hpke_wrapped_content_key)
                    ).decode("ascii"),
                },
            }
        )
    return {
        "manifest_generation": generation,
        "signature_algorithm": "Ed25519",
        "signing_key_version": settings.PUBLICATION_SIGNING_KEY_VERSION,
        "generated_at": now.isoformat(),
        "authorization_valid_until": installation.authorization_valid_until.isoformat(),
        "configuration": tablet_configuration(installation=installation, vehicle=vehicle),
        "datasets": datasets,
        "capabilities": capabilities,
    }


def process_next_signed_manifest(*, exclude_ids: set[UUID] | None = None) -> SignedManifest | None:
    manifest = claim_next_signed_manifest(exclude_ids=exclude_ids)
    if manifest is None:
        return None
    return build_claimed_signed_manifest(manifest_id=manifest.id)


@transaction.atomic
def build_claimed_signed_manifest(*, manifest_id) -> SignedManifest:
    from apps.file_library.locking import lock_department_sources

    lock_department_sources(
        SignedManifest.objects.values_list(
            "app_installation__tablet__department_id", flat=True
        ).get(pk=manifest_id)
    )
    manifest = (
        SignedManifest.objects.select_for_update(of=("self",))
        .select_related("app_installation")
        .get(pk=manifest_id)
    )
    if manifest.status != SignedManifest.Status.RUNNING:
        return manifest
    now = timezone.now()
    try:
        installation, vehicle, publications = manifest_publications(
            installation=manifest.app_installation, now=now
        )
        grants = [
            _request_authorized_dataset_key_grant(
                publication=publication, installation=installation, retry_failed=False
            )
            for publication in publications
            if not _is_document_manifest_delivery(publication)
        ]
        capabilities = manifest_capabilities()
        state_hash = manifest_state_hash(
            installation=installation,
            vehicle=vehicle,
            publications=publications,
            generation=manifest.generation,
            capabilities=capabilities,
        )
        if state_hash != manifest.state_hash:
            manifest.status = SignedManifest.Status.OBSOLETE
            manifest.completed_at = now
            manifest.error_message = "Manifest authorization or publication state changed."
            manifest.save(update_fields=("status", "completed_at", "error_message"))
            return manifest
        failed_grant = next(
            (grant for grant in grants if grant.status == DatasetKeyGrant.Status.FAILED), None
        )
        if failed_grant is not None:
            manifest.status = SignedManifest.Status.FAILED
            manifest.completed_at = now
            manifest.error_message = "A required dataset key grant failed."
            manifest.save(update_fields=("status", "completed_at", "error_message"))
            return manifest
        if any(
            grant.status in (DatasetKeyGrant.Status.PENDING, DatasetKeyGrant.Status.RUNNING)
            for grant in grants
        ):
            manifest.status = SignedManifest.Status.PENDING
            manifest.save(update_fields=("status",))
            return manifest
        if any(grant.status != DatasetKeyGrant.Status.READY for grant in grants):
            manifest.status = SignedManifest.Status.OBSOLETE
            manifest.completed_at = now
            manifest.error_message = "A required dataset key grant is no longer usable."
            manifest.save(update_fields=("status", "completed_at", "error_message"))
            return manifest
        for publication in publications:
            if not _is_document_manifest_delivery(publication):
                upgrade_legacy_scope_signature(publication=publication)
        payload = _manifest_payload(
            installation=installation,
            vehicle=vehicle,
            publications=publications,
            grants=grants,
            generation=manifest.generation,
            now=now,
            capabilities=capabilities,
        )
        signature = sign_manifest_payload(payload=payload)
    except ManifestError as error:
        manifest.status = SignedManifest.Status.OBSOLETE
        manifest.completed_at = now
        manifest.error_message = str(error)[:512]
        manifest.save(update_fields=("status", "completed_at", "error_message"))
        return manifest
    except (ArtifactError, KeyGrantError, ValueError) as error:
        manifest.status = SignedManifest.Status.FAILED
        manifest.completed_at = now
        manifest.error_message = str(error)[:512]
        manifest.save(update_fields=("status", "completed_at", "error_message"))
        return manifest
    manifest.status = SignedManifest.Status.READY
    manifest.payload = payload
    manifest.signature = signature
    manifest.signature_algorithm = "Ed25519"
    manifest.signing_key_version = settings.PUBLICATION_SIGNING_KEY_VERSION
    manifest.completed_at = now
    manifest.save(
        update_fields=(
            "status",
            "payload",
            "signature",
            "signature_algorithm",
            "signing_key_version",
            "completed_at",
        )
    )
    return manifest
