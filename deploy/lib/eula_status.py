# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Read-only application projection of installer-verified infrastructure evidence."""

import os
import re
import stat
import sys
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path

from deploy.lib.eula import VERSION, EULAError, read_release_inputs, require, sha256
from deploy.lib.eula_acceptance import AcceptanceRecord
from deploy.lib.safety_notice import supplementary_decision_identity

if sys.platform == "linux":
    import grp

    from deploy.lib.eula_evidence import _accepted_at, _decode, _digest, _json, _utc, _uuid
    from deploy.lib.eula_evidence_fs import _fd, _regular_fd, _write_all

STATUS_DIRECTORY = Path("/var/lib/fire-backend/legal-status")
STATUS_FILE = "infrastructure.json"
STATUS_LIMIT = 4096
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


@contextmanager
def _status_directory(directory: Path, *, create: bool = False) -> Iterator[int]:
    uid, gid = _owner()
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
        if create:
            try:
                os.mkdir(directory.name, 0o750, dir_fd=parent)
            except FileExistsError:
                pass
            else:
                with _fd(directory.name, os.O_RDONLY | os.O_DIRECTORY, parent) as created:
                    os.fchown(created, uid, gid)
                    # Root writes; the service group needs read and traversal.
                    os.fchmod(created, 0o750)  # nosec B103
                    os.fsync(created)
                with _fd(".", os.O_RDONLY | os.O_DIRECTORY, parent) as sync_parent:
                    os.fsync(sync_parent)
        fd = stack.enter_context(_fd(directory.name, os.O_RDONLY | os.O_DIRECTORY, parent))
        info = os.fstat(fd)
        require(
            (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (uid, gid, 0o750),
            "Unsafe infrastructure status directory",
        )
        yield fd


def _read_at(parent: int, owner: tuple[int, int]) -> InfrastructureProjection:
    with _regular_fd(parent, STATUS_FILE, os.O_RDONLY) as fd:
        info = os.fstat(fd)
        require(
            (info.st_uid, info.st_gid) == owner
            and stat.S_IMODE(info.st_mode) == 0o640
            and stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1,
            "Unsafe infrastructure status file",
        )
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return decode_projection(stream.read(STATUS_LIMIT + 1))


def read_projection(directory: Path = STATUS_DIRECTORY) -> InfrastructureProjection:
    with _status_directory(directory) as parent:
        return _read_at(parent, _owner())


def publish_projection(
    projection: InfrastructureProjection, directory: Path = STATUS_DIRECTORY
) -> None:
    """Replace status under the root installer lock; affirmative publication follows activation."""
    uid, gid = _owner()
    require(os.geteuid() == uid, "Infrastructure status publication requires root")
    raw = projection.encode()
    decode_projection(raw)
    with _status_directory(directory, create=True) as parent:
        # Retire a superseded affirmative scope before writing its replacement.
        # An interrupted publication must not keep that earlier scope current.
        try:
            earlier = _read_at(parent, (uid, gid)).acceptance
        except (FileNotFoundError, EULAError):
            earlier = None
        if earlier is not None and (
            projection.acceptance is None
            or projection.acceptance.acceptance_id != earlier.acceptance_id
        ):
            os.unlink(STATUS_FILE, dir_fd=parent)
            os.fsync(parent)
        staging = f".infrastructure-{uuid.uuid4()}"
        with _fd(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, parent) as fd:
            try:
                _write_all(fd, raw)
                os.fchown(fd, uid, gid)
                os.fchmod(fd, 0o640)
                os.fsync(fd)
                os.replace(staging, STATUS_FILE, src_dir_fd=parent, dst_dir_fd=parent)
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
