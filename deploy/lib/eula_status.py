# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Read-only application projection of installer-verified infrastructure evidence."""

import os
import re
import stat
import struct
import sys
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path

from deploy.lib.eula import (
    DOCUMENT_LIMIT,
    TEMPLATE_LIMIT,
    VERSION,
    EULAError,
    agreement_identity_bytes,
    read_release_inputs,
    require,
    sha256,
)
from deploy.lib.eula_acceptance import AcceptanceRecord
from deploy.lib.safety_notice import supplementary_decision_identity

if sys.platform == "linux":
    import grp

    from deploy.lib.eula_evidence import (
        EvidenceStore,
        _accepted_at,
        _decode,
        _digest,
        _identity,
        _json,
        _utc,
        _uuid,
    )
    from deploy.lib.eula_evidence_fs import _fd, _regular_fd, _write_all

STATUS_DIRECTORY = Path("/var/lib/fire-backend/legal-status")
STATUS_FILE = "infrastructure.json"
STATUS_LIMIT = 4096
DOCUMENTS_FILE = "accepted-documents"
IDENTITY_FILE = "acceptance-identity.json"
_IDENTITY_LIMIT = 8192
_ASSEMBLED_LIMIT = TEMPLATE_LIMIT + DOCUMENT_LIMIT
_DOCUMENTS_HEADER = struct.Struct("!64sI")  # SHA-256 of acceptance identity and German byte length.
_DOCUMENTS_LIMIT = _DOCUMENTS_HEADER.size + 2 * _ASSEMBLED_LIMIT
SCHEMA_VERSION = 2


class OperatingModel(StrEnum):
    SELF_HOSTED = "self_hosted"
    HOSTED = "hosted"


class InfrastructureState(StrEnum):
    ACCEPTED = "accepted"
    NOT_ACCEPTED = "not_accepted"
    NEW_REVISION = "new_revision"
    UNAVAILABLE = "verification_unavailable"


@dataclass(frozen=True)
class ProjectedAcceptance:
    acceptance_id: str
    agreement_version: str
    agreement_revision: int
    provider_revision: int
    agreement_set_sha256: str
    manifest_sha256: str
    public_key_sha256: str
    accepted_at: str
    verified_at: str

    @classmethod
    def from_verified(cls, record: AcceptanceRecord) -> "ProjectedAcceptance":
        source = record.agreements.provenance
        return cls(
            record.acceptance_id,
            record.agreement_version,
            record.agreement_revision,
            record.provider_revision,
            record.agreement_set_sha256,
            source.manifest_sha256,
            source.public_key_sha256,
            _utc(record.accepted_at),
            _utc(datetime.now(UTC)),
        )


@dataclass(frozen=True)
class ProjectedAcceptanceIdentity:
    organization_legal_name: str = field(repr=False)
    representative_full_name: str = field(repr=False)
    representative_role: str = field(repr=False)


@dataclass(frozen=True)
class DocumentAcknowledgment:
    identity: dict[str, str]
    acknowledged_at: str


@dataclass(frozen=True)
class LegalModeDecision:
    mode: str
    agreement_identity: str | None
    decided_at: str


@dataclass(frozen=True)
class InfrastructureProjection:
    operating_model: OperatingModel | None
    acceptance: ProjectedAcceptance | None = None

    safety: DocumentAcknowledgment | None = None
    licensing: DocumentAcknowledgment | None = None
    decision: LegalModeDecision | None = None

    def encode(self) -> bytes:
        return _json({"schema_version": SCHEMA_VERSION, **asdict(self)})


@dataclass(frozen=True)
class InfrastructureStatus:
    state: InfrastructureState
    operating_model: OperatingModel | None = None
    acceptance: ProjectedAcceptance | None = None

    projection: InfrastructureProjection | None = None

    @property
    def applicable_acceptance_id(self) -> uuid.UUID | None:
        if self.state is InfrastructureState.ACCEPTED and self.acceptance:
            return uuid.UUID(self.acceptance.acceptance_id)
        return None


def _decode_acknowledgment(
    value: object, version_key: str, hashes: set[str]
) -> DocumentAcknowledgment | None:
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() != {"identity", "acknowledged_at"}:
        raise EULAError("Invalid projected acknowledgment schema")
    identity = value["identity"]
    if not isinstance(identity, dict) or identity.keys() != hashes | {version_key}:
        raise EULAError("Invalid projected document identity")
    version = identity[version_key]
    require(
        isinstance(version, str)
        and (
            bool(re.fullmatch(r"[1-9][0-9]{0,17}", version))
            if version_key == "revision"
            else version == "AGPLv3"
        ),
        "Invalid projected document version",
    )
    for key in hashes:
        _digest(identity[key])
    _accepted_at(value["acknowledged_at"])
    return DocumentAcknowledgment(**value)


def decode_projection(raw: bytes) -> InfrastructureProjection:
    require(len(raw) <= STATUS_LIMIT, "Oversized infrastructure status")
    data = _decode(raw)
    schema = data.get("schema_version")
    base_keys = {"schema_version", "operating_model", "acceptance"}
    require(
        type(schema) is int
        and (
            (schema == 1 and data.keys() == base_keys)
            or (
                schema == SCHEMA_VERSION
                and data.keys() == base_keys | {"safety", "licensing", "decision"}
            )
        ),
        "Invalid infrastructure status schema",
    )
    safety = _decode_acknowledgment(data.get("safety"), "revision", {"sha256_de", "sha256_en"})
    licensing = _decode_acknowledgment(
        data.get("licensing"), "version", {"sha256_agpl", "sha256_de", "sha256_en"}
    )
    mode_decision = None
    decision = data.get("decision")
    if decision is not None:
        if (
            not isinstance(decision, dict)
            or decision.keys() != LegalModeDecision.__dataclass_fields__.keys()
        ):
            raise EULAError("Invalid infrastructure decision schema")
        require(
            decision["mode"] in ("agpl_only", "supplementary"), "Invalid infrastructure decision"
        )
        if decision["agreement_identity"] is not None:
            _digest(decision["agreement_identity"])
        _accepted_at(decision["decided_at"])
        mode_decision = LegalModeDecision(**decision)
    model = data["operating_model"]
    if model is not None and not isinstance(model, str):
        raise EULAError("Invalid operating model")
    try:
        operating_model = None if model is None else OperatingModel(model)
    except ValueError:
        raise EULAError("Invalid operating model") from None
    item = data["acceptance"]
    if item is None:
        return InfrastructureProjection(
            operating_model, safety=safety, licensing=licensing, decision=mode_decision
        )
    if not isinstance(item, dict) or item.keys() != ProjectedAcceptance.__dataclass_fields__.keys():
        raise EULAError("Invalid projected acceptance schema")
    _uuid(item["acceptance_id"])
    version = item["agreement_version"]
    require(
        isinstance(version, str) and re.fullmatch(VERSION, version), "Invalid projected version"
    )
    for key in ("agreement_revision", "provider_revision"):
        require(type(item[key]) is int and item[key] > 0, "Invalid projected revision")
    for key in ("agreement_set_sha256", "manifest_sha256", "public_key_sha256"):
        _digest(item[key])
    require(
        _accepted_at(item["accepted_at"]) <= _accepted_at(item["verified_at"]),
        "Invalid projected acceptance time",
    )
    return InfrastructureProjection(
        operating_model, ProjectedAcceptance(**item), safety, licensing, mode_decision
    )


def _owner() -> tuple[int, int]:
    return 0, grp.getgrnam("fire_backend").gr_gid


def _trusted_ancestor(info: os.stat_result) -> bool:
    return info.st_uid == 0 and not info.st_mode & 0o022


def _without_extended_acl(fd: int) -> bool:
    return {"system.posix_acl_access", "system.posix_acl_default"}.isdisjoint(os.listxattr(fd))


@contextmanager
def _status_directory(
    directory: Path, *, create_for: tuple[int, int] | None = None
) -> Iterator[tuple[int, tuple[int, int]]]:
    require(directory.is_absolute() and ".." not in directory.parts, "Invalid status path")
    with ExitStack() as stack:
        flags = os.O_PATH | os.O_DIRECTORY
        parent = stack.enter_context(_fd("/", flags))
        for component in directory.parts[1:-1]:
            info = os.fstat(parent)
            require(_trusted_ancestor(info), "Unsafe status ancestor")
            parent = stack.enter_context(_fd(component, flags, parent))
        info = os.fstat(parent)
        require(_trusted_ancestor(info), "Unsafe status parent")
        if create_for is not None:
            try:
                os.mkdir(directory.name, 0o750, dir_fd=parent)
            except FileExistsError:
                pass
            else:
                with _fd(directory.name, os.O_RDONLY | os.O_DIRECTORY, parent) as created:
                    os.fchown(created, *create_for)
                    # Root writes; the service group needs read and traversal.
                    os.fchmod(created, 0o750)  # nosec B103
                    os.fsync(created)
                with _fd(".", os.O_RDONLY | os.O_DIRECTORY, parent) as sync_parent:
                    os.fsync(sync_parent)
        fd = stack.enter_context(_fd(directory.name, os.O_RDONLY | os.O_DIRECTORY, parent))
        # A fresh host can lack both the status directory and the service group.
        uid, gid = _owner() if create_for is None else create_for
        info = os.fstat(fd)
        require(
            (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (uid, gid, 0o750)
            and _without_extended_acl(fd),
            "Unsafe infrastructure status directory",
        )
        yield fd, (uid, gid)


def _read_projected_file(parent: int, owner: tuple[int, int], name: str, limit: int) -> bytes:
    with _regular_fd(parent, name, os.O_RDONLY) as fd:
        info = os.fstat(fd)
        require(
            (info.st_uid, info.st_gid) == owner
            and stat.S_IMODE(info.st_mode) == 0o640
            and stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and _without_extended_acl(fd),
            "Unsafe infrastructure projection file",
        )
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(limit + 1)
        require(len(raw) <= limit, "Oversized infrastructure projection file")
        return raw


def _read_at(parent: int, owner: tuple[int, int]) -> InfrastructureProjection:
    return decode_projection(_read_projected_file(parent, owner, STATUS_FILE, STATUS_LIMIT))


def _acceptance_binding(acceptance: ProjectedAcceptance) -> bytes:
    fields = asdict(acceptance)
    del fields["verified_at"]  # Reverification can update this time without changing evidence.
    return sha256(_json(fields)).encode("ascii")


def _check_documents(acceptance: ProjectedAcceptance, german: bytes, english: bytes) -> None:
    require(
        0 < len(german) <= _ASSEMBLED_LIMIT and 0 < len(english) <= _ASSEMBLED_LIMIT,
        "Invalid projected agreement size",
    )
    canonical = agreement_identity_bytes(
        acceptance.agreement_version,
        acceptance.agreement_revision,
        acceptance.provider_revision,
        sha256(german),
        sha256(english),
    )
    require(
        sha256(canonical) == acceptance.agreement_set_sha256,
        "Projected agreement document digest mismatch",
    )


def read_accepted_documents(
    acceptance: ProjectedAcceptance, directory: Path = STATUS_DIRECTORY
) -> tuple[bytes, bytes]:
    """Read both exact documents only when bound to the active status snapshot."""
    require(sys.platform == "linux", "Infrastructure document projection is unavailable")
    with _status_directory(directory) as (parent, owner):
        raw = _read_projected_file(parent, owner, DOCUMENTS_FILE, _DOCUMENTS_LIMIT)
        require(len(raw) > _DOCUMENTS_HEADER.size, "Incomplete projected agreement")
        binding, german_size = _DOCUMENTS_HEADER.unpack_from(raw)
        require(binding == _acceptance_binding(acceptance), "Projected agreement identity mismatch")
        start = _DOCUMENTS_HEADER.size
        german, english = raw[start : start + german_size], raw[start + german_size :]
        _check_documents(acceptance, german, english)
        current = _read_at(parent, owner).acceptance
        require(current == acceptance, "Infrastructure acceptance status changed")
        return german, english


def read_acceptance_identity(
    acceptance: ProjectedAcceptance, directory: Path = STATUS_DIRECTORY
) -> ProjectedAcceptanceIdentity:
    """Read self-declared identity from the projection of the active acceptance."""
    require(sys.platform == "linux", "Infrastructure acceptance identity is unavailable")
    with _status_directory(directory) as (parent, owner):
        data = _decode(_read_projected_file(parent, owner, IDENTITY_FILE, _IDENTITY_LIMIT))
        require(
            data.keys() == {"binding", "identity", "sha256"},
            "Invalid infrastructure acceptance identity schema",
        )
        binding, identity = data["binding"], data["identity"]
        require(
            binding == _acceptance_binding(acceptance).decode("ascii"),
            "Projected infrastructure acceptance identity mismatch",
        )
        if (
            not isinstance(identity, dict)
            or identity.keys() != ProjectedAcceptanceIdentity.__dataclass_fields__.keys()
        ):
            raise EULAError("Invalid projected identity fields")
        require(
            data["sha256"] == sha256(_json({"binding": binding, "identity": identity})),
            "Projected acceptance identity digest mismatch",
        )
        result = ProjectedAcceptanceIdentity(
            _identity(identity["organization_legal_name"]),
            _identity(identity["representative_full_name"], representative=True),
            _identity(identity["representative_role"]),
        )
        require(
            _read_at(parent, owner).acceptance == acceptance,
            "Infrastructure acceptance status changed",
        )
        return result


def publish_accepted_evidence(
    acceptance: ProjectedAcceptance,
    etc: Path,
    legal_dir: Path,
    directory: Path = STATUS_DIRECTORY,
    *,
    documents: bool = True,
    identity: bool = True,
) -> None:
    """Verify the exact root-only bundle once under the installer lock."""
    owner = _owner()
    require(os.geteuid() == owner[0], "Infrastructure evidence publication requires root")
    record = EvidenceStore(etc).verify_historical(acceptance.acceptance_id, legal_dir).acceptance
    binding = _acceptance_binding(acceptance)
    require(
        _acceptance_binding(ProjectedAcceptance.from_verified(record)) == binding,
        "Retained evidence differs from projected acceptance",
    )
    with _status_directory(directory, create_for=owner) as (parent, _):
        if documents:
            agreements = record.agreements
            german, english = agreements.german.content, agreements.english.content
            _check_documents(acceptance, german, english)
            _replace_projected_file(
                parent,
                owner,
                DOCUMENTS_FILE,
                _DOCUMENTS_HEADER.pack(binding, len(german)) + german + english,
            )
        if identity:
            fields = {
                "binding": binding.decode("ascii"),
                "identity": asdict(
                    ProjectedAcceptanceIdentity(
                        record.organization_legal_name,
                        record.representative_full_name,
                        record.representative_role,
                    )
                ),
            }
            raw = _json({**fields, "sha256": sha256(_json(fields))})
            require(len(raw) <= _IDENTITY_LIMIT, "Oversized projected acceptance identity")
            _replace_projected_file(parent, owner, IDENTITY_FILE, raw)


def read_projection(directory: Path = STATUS_DIRECTORY) -> InfrastructureProjection:
    with _status_directory(directory) as (parent, owner):
        return _read_at(parent, owner)


def publish_projection(
    projection: InfrastructureProjection, directory: Path = STATUS_DIRECTORY
) -> None:
    """Replace status under the root installer lock; affirmative publication follows activation."""
    uid, gid = _owner()
    require(os.geteuid() == uid, "Infrastructure status publication requires root")
    raw = projection.encode()
    decode_projection(raw)
    with _status_directory(directory, create_for=(uid, gid)) as (parent, owner):
        # Retire a superseded affirmative scope before writing its replacement.
        # An interrupted publication must not keep that earlier scope current.
        try:
            earlier = _read_at(parent, owner).acceptance
        except (FileNotFoundError, EULAError):
            earlier = None
        if earlier is not None and (
            projection.acceptance is None
            or projection.acceptance.acceptance_id != earlier.acceptance_id
        ):
            os.unlink(STATUS_FILE, dir_fd=parent)
            os.fsync(parent)
        _replace_projected_file(parent, owner, STATUS_FILE, raw)
        if projection.acceptance is None:
            for name in (DOCUMENTS_FILE, IDENTITY_FILE):
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=parent)
                    os.fsync(parent)


def _replace_projected_file(parent: int, owner: tuple[int, int], name: str, raw: bytes) -> None:
    staging = f".infrastructure-{uuid.uuid4()}"
    with _fd(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, parent) as fd:
        try:
            _write_all(fd, raw)
            os.fchown(fd, *owner)
            os.fchmod(fd, 0o640)
            require(_without_extended_acl(fd), "Unsafe inherited infrastructure projection ACL")
            os.fsync(fd)
            os.replace(staging, name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(staging, dir_fd=parent)


def infrastructure_status(
    legal_dir: Path, *, directory: Path = STATUS_DIRECTORY
) -> InfrastructureStatus:
    """Compare the root projection to the running trusted release without I/O to the provider."""
    if sys.platform != "linux":
        return InfrastructureStatus(InfrastructureState.UNAVAILABLE)
    try:
        projection = read_projection(directory)
    except (OSError, EULAError, KeyError):
        return InfrastructureStatus(InfrastructureState.UNAVAILABLE)
    return evaluate_projection(projection, legal_dir)


def evaluate_projection(
    projection: InfrastructureProjection, legal_dir: Path
) -> InfrastructureStatus:
    model, acceptance = projection.operating_model, projection.acceptance
    if acceptance is None:
        decision = projection.decision
        state = InfrastructureState.NOT_ACCEPTED
        if decision is not None:
            current = supplementary_decision_identity(legal_dir)
            if current is None:
                state = InfrastructureState.UNAVAILABLE
            elif decision.agreement_identity != current:
                state = InfrastructureState.NEW_REVISION
        return InfrastructureStatus(state, model, projection=projection)
    try:
        manifest, raw, public_key, _templates = read_release_inputs(legal_dir)
        effective = date.fromisoformat(manifest.effective_date)
    except (OSError, ValueError):
        return InfrastructureStatus(InfrastructureState.UNAVAILABLE, model, projection=projection)
    if (
        manifest.status != "approved"
        or manifest.authoritative_language != "de"
        or effective > datetime.now(UTC).date()
    ):
        return InfrastructureStatus(InfrastructureState.UNAVAILABLE, model, projection=projection)
    if (manifest.agreement_version, manifest.agreement_revision, manifest.provider_revision) != (
        acceptance.agreement_version,
        acceptance.agreement_revision,
        acceptance.provider_revision,
    ):
        return InfrastructureStatus(InfrastructureState.NEW_REVISION, model, acceptance, projection)
    if (
        effective > _accepted_at(acceptance.accepted_at).date()
        or sha256(raw) != acceptance.manifest_sha256
        or sha256(public_key) != acceptance.public_key_sha256
    ):
        return InfrastructureStatus(InfrastructureState.UNAVAILABLE, model, projection=projection)
    return InfrastructureStatus(InfrastructureState.ACCEPTED, model, acceptance, projection)
