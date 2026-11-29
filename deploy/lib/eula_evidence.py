# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Isolated protected evidence of manual EULA acceptance. No installer integration."""

import json
import os
import re
import unicodedata
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from deploy.lib.eula import (
    DOCUMENT_LIMIT,
    LANGUAGES,
    MANIFEST_LIMIT,
    PUBLIC_KEY_LIMIT,
    SIGNATURE_LIMIT,
    TEMPLATE_LIMIT,
    AssembledAgreementSet,
    EULAError,
    InvalidSignatureError,
    VerifiedDocument,
    VerifiedDocumentSet,
    assemble_agreement_set,
    parse_manifest,
    read_release_inputs,
    require,
    sha256,
    validate_public_key,
    verify_retained_signatures,
)
from deploy.lib.eula_acceptance import (
    AcceptanceOutcome,
    AcceptanceRecord,
    annex_a_statement,
    interrupt_on_termination,
    validate_eligibility,
    validate_identity,
)
from deploy.lib.eula_evidence_fs import _Files

SCHEMA_VERSION = 1
RECORD_LIMIT = 16 * 1024
REFERENCE_LIMIT = 512
ARTIFACT_LIMITS = {
    "manifest.json": MANIFEST_LIMIT,
    "provider-signing.pub": PUBLIC_KEY_LIMIT,
    **{f"EULA.public.{lang}.md": TEMPLATE_LIMIT for lang in LANGUAGES},
    **{f"PROVIDER.{lang}.md": DOCUMENT_LIMIT for lang in LANGUAGES},
    **{f"PROVIDER.{lang}.md.minisig": SIGNATURE_LIMIT for lang in LANGUAGES},
    **{f"EULA.{lang}.md": TEMPLATE_LIMIT + DOCUMENT_LIMIT for lang in LANGUAGES},
}


def _json(value: object) -> bytes:
    try:
        text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        raise EULAError("Invalid EULA evidence JSON value") from None
    return (text + "\n").encode("ascii")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        require(key not in result, "Duplicate EULA evidence JSON key")
        result[key] = value
    return result


def _decode(raw: bytes) -> dict[str, object]:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except EULAError:
        raise
    except (ValueError, RecursionError):
        raise EULAError("Invalid EULA evidence JSON") from None
    if type(value) is not dict:
        raise EULAError("Invalid EULA evidence JSON object")
    return value


def _uuid(value: object) -> str:
    if type(value) is str:
        try:
            parsed = uuid.UUID(value)
        except ValueError:
            pass
        else:
            if parsed.version == 4 and str(parsed) == value:
                return value
    raise EULAError("Invalid acceptance UUID")


def _digest(value: object) -> str:
    if type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value):
        return value
    raise EULAError("Invalid EULA evidence digest")


def _identity(value: object, *, representative: bool = False) -> str:
    if type(value) is not str or validate_identity(value, representative=representative) != value:
        raise EULAError("Invalid EULA evidence identity field")
    return value


def _utc(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _accepted_at(value: object) -> datetime:
    if type(value) is not str:
        raise EULAError("Invalid EULA acceptance timestamp")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise EULAError("Invalid EULA acceptance timestamp") from None
    if (
        moment.utcoffset() != timedelta(0)
        or value != _utc(moment)
        or not 2020 <= moment.year <= 9998
        or moment > datetime.now(UTC)
    ):
        raise EULAError("Invalid or future EULA acceptance timestamp")
    return moment


@dataclass(frozen=True)
class SoftwareRelease:
    """Metadata supplied by the trusted release resolver."""

    resolved_commit_sha: str
    requested_ref: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if type(self.resolved_commit_sha) is not str or not re.fullmatch(
            r"(?:[0-9a-f]{40}|[0-9a-f]{64})", self.resolved_commit_sha
        ):
            raise EULAError("Invalid resolved software commit SHA")
        ref = self.requested_ref
        if ref is not None and (
            type(ref) is not str
            or not 1 <= len(ref) <= 1024
            or ref != ref.strip()
            or any(unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in ref)
        ):
            raise EULAError("Invalid requested software ref")


@dataclass(frozen=True)
class StoredAcceptance:
    acceptance: AcceptanceRecord = field(repr=False)
    software: SoftwareRelease = field(repr=False)

    @property
    def acceptance_id(self) -> str:
        return self.acceptance.acceptance_id

    @property
    def agreement_set_sha256(self) -> str:
        return self.acceptance.agreement_set_sha256


@dataclass(frozen=True)
class PersistenceResult:
    """A bundle was published. False flags identify follow-up work."""

    acceptance_id: str
    bundle_synced: bool
    reference_updated: bool
    audit_written: bool


def _artifacts(agreements: AssembledAgreementSet) -> dict[str, bytes]:
    source = agreements.provenance
    artifacts = {
        "manifest.json": source.manifest_bytes,
        "provider-signing.pub": source.public_key_bytes,
        "EULA.de.md": agreements.german.content,
        "EULA.en.md": agreements.english.content,
    }
    for document in source.documents:
        lang = document.language
        artifacts[f"EULA.public.{lang}.md"] = document.template
        artifacts[f"PROVIDER.{lang}.md"] = document.provider
        artifacts[f"PROVIDER.{lang}.md.minisig"] = document.signature
    for name, limit in ARTIFACT_LIMITS.items():
        content = artifacts[name]
        require(type(content) is bytes and 0 < len(content) <= limit, "Invalid EULA evidence bytes")
    return artifacts


def _reconstruct(artifacts: dict[str, bytes]) -> AssembledAgreementSet:
    raw_manifest = artifacts["manifest.json"]
    manifest = parse_manifest(raw_manifest)
    key = artifacts["provider-signing.pub"]
    validate_public_key(key, manifest.key_id)
    documents = tuple(
        VerifiedDocument(
            lang,
            artifacts[f"EULA.public.{lang}.md"],
            artifacts[f"PROVIDER.{lang}.md"],
            artifacts[f"PROVIDER.{lang}.md.minisig"],
        )
        for lang in LANGUAGES
    )
    agreements = assemble_agreement_set(
        VerifiedDocumentSet(
            manifest, sha256(raw_manifest), sha256(key), documents, raw_manifest, key
        )
    )
    require(
        _artifacts(agreements) == artifacts, "Retained EULA bytes differ from reconstructed bytes"
    )
    return agreements


def _record_json(stored: StoredAcceptance) -> dict[str, object]:
    record = stored.acceptance
    source = record.agreements.provenance
    return {
        "schema_version": SCHEMA_VERSION,
        "acceptance_id": record.acceptance_id,
        "organization_legal_name": record.organization_legal_name,
        "representative_full_name": record.representative_full_name,
        "representative_role": record.representative_role,
        "authority_confirmed": record.authority_confirmed,
        "annex_a_confirmed": record.annex_a_confirmed,
        "accepted_at": _utc(record.accepted_at),
        "acceptance_method": record.acceptance_method,
        "presentation_language": record.presentation_language,
        "authoritative_language": source.manifest.authoritative_language,
        "agreement_version": record.agreement_version,
        "agreement_revision": record.agreement_revision,
        "provider_revision": record.provider_revision,
        "effective_date": record.effective_date,
        "status": source.manifest.status,
        "agreement_set_sha256": record.agreement_set_sha256,
        "assembled_sha256": {"de": record.german_sha256, "en": record.english_sha256},
        "template_sha256": {
            item.language: item.template_sha256 for item in source.manifest.languages
        },
        "provider_sha256": {
            item.language: item.provider_sha256 for item in source.manifest.languages
        },
        "signature_sha256": {item.language: sha256(item.signature) for item in source.documents},
        "manifest_sha256": source.manifest_sha256,
        "public_key_sha256": source.public_key_sha256,
        "minisign_key_id": source.manifest.key_id,
        "requested_ref": stored.software.requested_ref,
        "resolved_commit_sha": stored.software.resolved_commit_sha,
    }


def _read_record(
    raw: bytes, acceptance_id: str, agreements: AssembledAgreementSet
) -> StoredAcceptance:
    data = _decode(raw)
    require(data.get("acceptance_id") == acceptance_id, "EULA evidence UUID mismatch")
    presentation = data.get("presentation_language")
    if type(presentation) is not str or presentation not in LANGUAGES:
        raise EULAError("Invalid EULA evidence presentation language")
    accepted_at = _accepted_at(data.get("accepted_at"))
    validate_eligibility(agreements, accepted_at)
    for language in LANGUAGES:
        annex_a_statement(agreements, language)
    commit, ref = data.get("resolved_commit_sha"), data.get("requested_ref")
    if type(commit) is not str or (ref is not None and type(ref) is not str):
        raise EULAError("Invalid EULA evidence release metadata")
    result = StoredAcceptance(
        AcceptanceRecord(
            acceptance_id=acceptance_id,
            organization_legal_name=_identity(data.get("organization_legal_name")),
            representative_full_name=_identity(
                data.get("representative_full_name"), representative=True
            ),
            representative_role=_identity(data.get("representative_role")),
            authority_confirmed=True,
            annex_a_confirmed=True,
            accepted_at=accepted_at,
            presentation_language=presentation,
            agreement_version=agreements.agreement_version,
            agreement_revision=agreements.agreement_revision,
            provider_revision=agreements.provider_revision,
            effective_date=agreements.effective_date,
            german_sha256=agreements.german.sha256,
            english_sha256=agreements.english.sha256,
            agreement_set_sha256=agreements.agreement_set_sha256,
            agreements=agreements,
        ),
        SoftwareRelease(commit, ref),
    )
    # Exact canonical JSON comparison checks every field, value and JSON type.
    # Python equality alone would accept booleans and floats in integer fields.
    expected = _record_json(result)
    if set(data) != set(expected):
        raise EULAError("Unexpected or missing EULA evidence fields")
    require(
        _json(data) == _json(expected),
        "Inconsistent EULA acceptance metadata, confirmations or digests",
    )
    return result


def _trusted_key(stored: StoredAcceptance, legal_dir: Path) -> bytes | None:
    source = stored.acceptance.agreements.provenance
    manifest, raw, key, templates = read_release_inputs(legal_dir)
    if (
        source.manifest != manifest
        or source.manifest_bytes != raw
        or source.public_key_bytes != key
        or source.manifest_sha256 != sha256(raw)
        or source.public_key_sha256 != sha256(key)
        or any(item.template != templates[item.language] for item in source.documents)
    ):
        return None
    return key


def _reference(stored: StoredAcceptance) -> bytes:
    return _json(
        {
            "schema_version": SCHEMA_VERSION,
            "acceptance_id": stored.acceptance_id,
            "agreement_set_sha256": stored.agreement_set_sha256,
        }
    )


def _audit(
    files: _Files,
    event: Literal[
        "acceptance_persisted",
        "acceptance_validated",
        "current_reference_updated",
        "invalid_evidence",
        "evidence_repaired",
    ],
    acceptance_id: str | None,
    digest: str | None = None,
    *,
    repair_tail: bool = False,
) -> None:
    files.append_audit(
        _json(
            {
                "timestamp": _utc(datetime.now(UTC)),
                "event": event,
                "acceptance_id": acceptance_id,
                "agreement_set_sha256": digest,
                "outcome": "invalid" if event == "invalid_evidence" else "ok",
            }
        ),
        repair_tail=repair_tail,
    )


class EvidenceStore:
    """Protected local store. The caller passes a trusted FIREDASH_ETC base explicitly."""

    def __init__(self, firedash_etc: Path = Path("/etc/fire-backend")) -> None:
        etc = Path(firedash_etc)
        require(
            etc.anchor == "/"
            and etc != Path("/")
            and ".." not in etc.parts
            and not any(
                etc.is_relative_to(directory)
                for directory in (
                    Path(__file__).resolve().parents[2],
                    Path("/srv/firedash"),
                    Path("/var/www"),
                    Path("/usr/share/nginx/html"),
                )
            ),
            "The EULA evidence store requires a trusted absolute state directory",
        )
        self._etc = etc

    def persist(self, outcome: AcceptanceOutcome, software: SoftwareRelease) -> PersistenceResult:
        """Publish evidence from the existing trusted manual workflow, never from raw JSON."""
        if (
            type(outcome) is not AcceptanceOutcome
            or outcome.status != "accepted"
            or type(outcome.acceptance) is not AcceptanceRecord
            or type(software) is not SoftwareRelease
        ):
            raise EULAError("A successful manual EULA acceptance outcome is required")
        record = outcome.acceptance
        acceptance_id = _uuid(record.acceptance_id)
        require(
            type(record.accepted_at) is datetime and record.accepted_at.utcoffset() == timedelta(0),
            "EULA acceptance timestamp must be UTC",
        )
        _accepted_at(_utc(record.accepted_at))
        validate_eligibility(record.agreements, record.accepted_at)
        artifacts = _artifacts(record.agreements)
        reconstructed = _reconstruct(artifacts)
        require(reconstructed == record.agreements, "Verified EULA provenance is inconsistent")
        raw = _json(_record_json(StoredAcceptance(record, software)))
        require(len(raw) <= RECORD_LIMIT, "Acceptance record exceeds size limit")
        checked = _read_record(raw, acceptance_id, reconstructed)
        artifacts["acceptance.json"] = raw

        try:
            verify_retained_signatures(
                reconstructed.provenance, reconstructed.provenance.public_key_bytes
            )
            with interrupt_on_termination(), _Files.open(self._etc, create=True) as files:
                if files is None:
                    raise EULAError("EULA evidence store could not be initialized")
                return self._persist_locked(files, checked, artifacts)
        except KeyboardInterrupt:
            raise EULAError("EULA evidence persistence was interrupted") from None

    @staticmethod
    def _persist_locked(
        files: _Files, stored: StoredAcceptance, artifacts: dict[str, bytes]
    ) -> PersistenceResult:
        acceptance_id, digest = stored.acceptance_id, stored.agreement_set_sha256
        files.require_unused(acceptance_id)
        synced = reference_updated = audit_written = False
        try:
            synced = files.publish(acceptance_id, artifacts)
            if not synced:
                return PersistenceResult(acceptance_id, False, False, False)
            with suppress(OSError, KeyboardInterrupt, EULAError):
                files.update_reference(_reference(stored))
                reference_updated = True
            _audit(files, "acceptance_persisted", acceptance_id, digest)
            if reference_updated:
                _audit(files, "current_reference_updated", acceptance_id, digest)
            audit_written = True
        except (OSError, KeyboardInterrupt, EULAError):
            if not synced and not files.has_bundle(acceptance_id):
                raise
        return PersistenceResult(acceptance_id, synced, reference_updated, audit_written)

    @staticmethod
    def _load(files: _Files, acceptance_id: str) -> StoredAcceptance:
        try:
            with files.bundle(acceptance_id) as bundle:
                expected = {"acceptance.json", *ARTIFACT_LIMITS}
                with os.scandir(bundle) as entries:
                    for entry in entries:
                        require(entry.name in expected, "Unexpected EULA evidence artifact")
                        expected.remove(entry.name)
                require(not expected, "Missing EULA evidence artifact")
                raw = files.read(bundle, "acceptance.json", RECORD_LIMIT)
                artifacts = {
                    name: files.read(bundle, name, limit) for name, limit in ARTIFACT_LIMITS.items()
                }
            return _read_record(raw, acceptance_id, _reconstruct(artifacts))
        except (OSError, EULAError):
            with suppress(OSError, EULAError):
                _audit(files, "invalid_evidence", acceptance_id)
            raise EULAError(
                "Invalid, incomplete or inaccessible historical EULA evidence"
            ) from None

    def read_historical(self, acceptance_id: str) -> StoredAcceptance:
        """Check internal consistency only. The bundled public key is not a trust anchor."""
        acceptance_id = _uuid(acceptance_id)
        with _Files.open(self._etc) as files:
            if files is None:
                raise EULAError("Historical EULA evidence store does not exist")
            return self._load(files, acceptance_id)

    @staticmethod
    def _verify(files: _Files, stored: StoredAcceptance, key: bytes) -> None:
        try:
            verify_retained_signatures(stored.acceptance.agreements.provenance, key)
        except InvalidSignatureError:
            with suppress(OSError, EULAError):
                _audit(files, "invalid_evidence", stored.acceptance_id)
            raise

    def verify_historical(self, acceptance_id: str, trusted_legal_dir: Path) -> StoredAcceptance:
        """Check retained signatures against independently trusted historical release inputs."""
        acceptance_id = _uuid(acceptance_id)
        with _Files.open(self._etc) as files:
            if files is None:
                raise EULAError("Historical EULA evidence store does not exist")
            stored = self._load(files, acceptance_id)
            key = _trusted_key(stored, trusted_legal_dir)
            if key is None:
                raise EULAError("Historical evidence has a different release trust context")
            self._verify(files, stored, key)
            _audit(files, "acceptance_validated", acceptance_id, stored.agreement_set_sha256)
            return stored

    @staticmethod
    def _read_reference(files: _Files) -> tuple[str, str] | None:
        try:
            raw = files.read(files.root, "current-acceptance.json", REFERENCE_LIMIT)
        except FileNotFoundError:
            return None
        data = _decode(raw)
        acceptance_id = _uuid(data.get("acceptance_id"))
        digest = _digest(data.get("agreement_set_sha256"))
        require(
            _json(data)
            == _json(
                {
                    "schema_version": SCHEMA_VERSION,
                    "acceptance_id": acceptance_id,
                    "agreement_set_sha256": digest,
                }
            ),
            "Invalid current acceptance reference",
        )
        return acceptance_id, digest

    @classmethod
    def _applicable(
        cls, files: _Files, legal_dir: Path, organization: str, acceptance_id: str | None
    ) -> StoredAcceptance | None:
        reference = None
        if acceptance_id is None:
            try:
                reference = cls._read_reference(files)
            except (OSError, EULAError):
                with suppress(OSError, EULAError):
                    _audit(files, "invalid_evidence", None)
                raise EULAError("Invalid current acceptance reference") from None
            if reference is None:
                return None
            acceptance_id = reference[0]
        stored = cls._load(files, acceptance_id)
        if reference is not None and reference[1] != stored.agreement_set_sha256:
            with suppress(OSError, EULAError):
                _audit(files, "invalid_evidence", acceptance_id)
            raise EULAError("Current acceptance reference digest mismatch")
        if stored.acceptance.organization_legal_name != organization:
            return None
        key = _trusted_key(stored, legal_dir)
        if key is None:
            return None
        cls._verify(files, stored, key)
        return stored

    def find_applicable(
        self, legal_dir: Path, organization: str, *, acceptance_id: str | None = None
    ) -> StoredAcceptance | None:
        """Validate the named record or current reference offline. Never search other records."""
        organization = _identity(organization)
        if acceptance_id is not None:
            acceptance_id = _uuid(acceptance_id)
        with _Files.open(self._etc) as files:
            if files is None:
                return None
            stored = self._applicable(files, legal_dir, organization, acceptance_id)
            if stored is not None:
                _audit(
                    files, "acceptance_validated", stored.acceptance_id, stored.agreement_set_sha256
                )
            return stored

    def repair_current(
        self,
        legal_dir: Path,
        organization: str,
        acceptance_id: str,
        *,
        before_reference_update: Callable[[str], None] | None = None,
    ) -> None:
        """Explicitly restore the reference and repair any incomplete audit tail."""
        acceptance_id = _uuid(acceptance_id)
        organization = _identity(organization)
        try:
            with interrupt_on_termination(), _Files.open(self._etc) as files:
                if files is None:
                    raise EULAError("Historical EULA evidence store does not exist")
                stored = self._applicable(files, legal_dir, organization, acceptance_id)
                if stored is None:
                    raise EULAError("Explicitly selected EULA acceptance is not applicable")
                if before_reference_update is not None:
                    before_reference_update(stored.acceptance_id)
                os.fsync(files.acceptances)
                files.update_reference(_reference(stored))
                _audit(
                    files,
                    "evidence_repaired",
                    acceptance_id,
                    stored.agreement_set_sha256,
                    repair_tail=True,
                )
        except KeyboardInterrupt:
            raise EULAError(
                "EULA evidence repair was interrupted; revalidate the reference"
            ) from None
