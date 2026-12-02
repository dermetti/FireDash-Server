# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Installation-local monitoring credential state."""

import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.views.decorators.debug import sensitive_variables

APPLICATION_PATH = "/health/application"
PRODUCTION_DIRECTORY = Path("/var/lib/fire-backend/monitoring")
TOKEN_FORMAT = re.compile(r"fdm_[A-Za-z0-9_-]{43}", re.ASCII)
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
_GENERATION = re.compile(r"[0-9a-f]{32}")
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_STATE = "token.json"
_TEMP = ".token.tmp"
_MAX_STATE_BYTES = 512
_NOFOLLOW = os.O_NOFOLLOW | os.O_NONBLOCK


class StateUnavailable(Exception):
    """The protected monitoring state could not be used safely."""


class LockBusy(Exception):
    """Another process holds the monitoring lock."""


@dataclass(frozen=True)
class TokenState:
    generation: str
    digest: str | None = field(repr=False)


@contextmanager
def _directory() -> Iterator[int]:
    path = Path(settings.MONITORING_STATE_DIR)
    if not path.is_absolute() or ".." in path.parts or path == Path("/"):
        raise StateUnavailable
    # Ancestors only need traversal permission. The native state root is 0711.
    directory_flags = os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open("/", os.O_PATH | directory_flags)
    try:
        for index, name in enumerate(path.parts[1:], start=1):
            flags = os.O_RDONLY if index == len(path.parts) - 1 else os.O_PATH
            child = os.open(name, flags | directory_flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
            if path == PRODUCTION_DIRECTORY and index == len(path.parts) - 2:
                info = os.fstat(descriptor)
                if info.st_uid != 0 or info.st_mode & 0o022:
                    raise StateUnavailable
        info = os.fstat(descriptor)
        if (
            info.st_uid != os.geteuid()
            or info.st_gid != os.getegid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise StateUnavailable
        yield descriptor
    finally:
        os.close(descriptor)


def _check_file(info: os.stat_result, *, allow_unlinked: bool = False) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.geteuid()
        or info.st_gid != os.getegid()
        or (info.st_nlink != 1 and not (allow_unlinked and info.st_nlink == 0))
    ):
        raise StateUnavailable


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise StateUnavailable
    return fields


@sensitive_variables()
def _read_state(directory: int) -> TokenState:
    try:
        fd = os.open(_STATE, os.O_RDONLY | _NOFOLLOW, dir_fd=directory)
    except FileNotFoundError:
        return TokenState("initial", None)
    with os.fdopen(fd, "rb") as stream:
        # A concurrent atomic replacement can unlink the safely opened inode.
        _check_file(os.fstat(stream.fileno()), allow_unlinked=True)
        raw = stream.read(_MAX_STATE_BYTES + 1)
    if len(raw) > _MAX_STATE_BYTES:
        raise StateUnavailable
    try:
        data = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_fields)
        if not isinstance(data, dict) or set(data) != {
            "schema_version",
            "token_digest",
            "created_at",
            "generation",
        }:
            raise StateUnavailable
        version, digest, created_at, generation = (
            data["schema_version"],
            data["token_digest"],
            data["created_at"],
            data["generation"],
        )
        if (
            type(version) is not int
            or version != 1
            or (
                digest is not None
                and (not isinstance(digest, str) or not _HEX_DIGEST.fullmatch(digest))
            )
            or not isinstance(created_at, str)
            or not _TIMESTAMP.fullmatch(created_at)
            or not isinstance(generation, str)
            or not _GENERATION.fullmatch(generation)
        ):
            raise StateUnavailable
        datetime.fromisoformat(created_at)
    except (ValueError, RecursionError):
        raise StateUnavailable from None
    return TokenState(generation, digest)


def read_state() -> TokenState:
    with _directory() as directory:
        return _read_state(directory)


@sensitive_variables()
def authorized(state: TokenState, header: str) -> bool:
    if state.digest is None or len(header) != 54 or header[:7].lower() != "bearer ":
        return False
    token = header[7:]
    return TOKEN_FORMAT.fullmatch(token) is not None and secrets.compare_digest(
        state.digest, hashlib.sha256(token.encode("ascii")).hexdigest()
    )


@contextmanager
def _locked(directory: int, name: str) -> Iterator[None]:
    fd = os.open(name, os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600, dir_fd=directory)
    try:
        _check_file(os.fstat(fd))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LockBusy from None
        yield
    finally:
        os.close(fd)


@contextmanager
def evaluation_guard() -> Iterator[None]:
    with _directory() as directory, _locked(directory, ".evaluate.lock"):
        yield


@contextmanager
def management_lock() -> Iterator[tuple[int, TokenState]]:
    with _directory() as directory, _locked(directory, ".manage.lock"):
        yield directory, _read_state(directory)


@sensitive_variables()
def replace_token(directory: int, *, revoke: bool) -> tuple[str | None, bool]:
    """Return the one-time token and whether the replacement was synced."""
    token = None if revoke else "fdm_" + secrets.token_urlsafe(32)
    digest = None if token is None else hashlib.sha256(token.encode("ascii")).hexdigest()
    state = {
        "schema_version": 1,
        "token_digest": digest,
        "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generation": uuid4().hex,
    }
    # Only the management lock holder may clean up an interrupted write.
    try:
        previous_temp = os.stat(_TEMP, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        _check_file(previous_temp)
        os.unlink(_TEMP, dir_fd=directory)
    fd = os.open(_TEMP, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            _check_file(os.fstat(stream.fileno()))
            stream.write(json.dumps(state, separators=(",", ":")).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(_TEMP, _STATE, src_dir_fd=directory, dst_dir_fd=directory)
    except (OSError, StateUnavailable):
        with suppress(OSError):
            os.unlink(_TEMP, dir_fd=directory)
        raise
    try:
        os.fsync(directory)
    except OSError:
        # The new state is already visible. Never restore the old digest.
        return token, False
    return token, True
