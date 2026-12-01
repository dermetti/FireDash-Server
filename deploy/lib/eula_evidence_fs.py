# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Private Unix filesystem operations for the EULA evidence store."""

import fcntl
import json
import os
import stat
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from deploy.lib.eula import EULAError, require

AUDIT_LINE_LIMIT = 1024


@dataclass(frozen=True)
class _Owner:
    uid: int
    gid: int
    ancestor_uids: frozenset[int]


def _store_owner() -> _Owner:
    require(os.geteuid() == 0, "EULA evidence storage requires root")
    return _Owner(0, 0, frozenset({0}))


@contextmanager
def _fd(name: str, flags: int, parent: int | None = None, mode: int = 0o600) -> Iterator[int]:
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _exists(parent: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


@contextmanager
def _regular_fd(parent: int, name: str, flags: int) -> Iterator[int]:
    # Avoid opening even a device or FIFO. The no-follow open and the caller's
    # fstat still protect the descriptor if the name has changed.
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    require(stat.S_ISREG(info.st_mode), "EULA evidence path is not a regular file")
    with _fd(name, flags, parent) as fd:
        yield fd


def _write_all(fd: int, content: bytes) -> None:
    remaining = memoryview(content)
    while remaining:
        count = os.write(fd, remaining)
        if count <= 0:
            raise OSError("Evidence write failed")
        remaining = remaining[count:]


@dataclass(frozen=True)
class _Files:
    root: int
    acceptances: int
    owner: _Owner

    @classmethod
    @contextmanager
    def state_directory(cls, etc: Path, *, create: bool) -> Iterator[tuple[int, _Owner] | None]:
        require(
            etc.anchor == "/" and etc != Path("/") and ".." not in etc.parts,
            "Invalid protected installer state directory",
        )
        owner = _store_owner()
        with ExitStack() as stack:
            flags = os.O_RDONLY | os.O_DIRECTORY
            parent = stack.enter_context(_fd("/", flags))
            for index, component in enumerate((*etc.parts[1:], None)):
                info = os.fstat(parent)
                sticky = bool(info.st_mode & stat.S_ISVTX)
                require(
                    info.st_uid in owner.ancestor_uids
                    and (not info.st_mode & 0o022 or (sticky and component is not None)),
                    "Unsafe ancestor of the EULA evidence store",
                )
                if component is not None:
                    base_component = index == len(etc.parts) - 2
                    created = False
                    if not _exists(parent, component):
                        if not create:
                            yield None
                            return
                        if base_component:
                            # The installer lock protects creation of the state base.
                            # Create only this leaf, underneath checked ancestors.
                            try:
                                os.mkdir(component, 0o750, dir_fd=parent)
                                created = True
                            except FileExistsError:
                                pass  # An independent store caller created it.
                    child = stack.enter_context(_fd(component, flags, parent))
                    if created:
                        cls._set_new_permissions(child, owner, 0o750)
                    if create and base_component:
                        os.fsync(parent)
                    parent = child
            yield parent, owner

    @classmethod
    @contextmanager
    def open(cls, etc: Path, *, create: bool = False) -> Iterator["_Files | None"]:
        try:
            with ExitStack() as stack:
                state = stack.enter_context(cls.state_directory(etc, create=create))
                if state is None:
                    yield None
                    return
                parent, owner = state
                if not create and not _exists(parent, "eula"):
                    yield None
                    return
                root = stack.enter_context(cls.directory(parent, "eula", owner, create=create))
                lock = stack.enter_context(
                    cls.mutable_file(root, ".lock", owner, os.O_RDWR, create=create)
                )
                fcntl.flock(lock, fcntl.LOCK_EX)
                records = stack.enter_context(
                    cls.directory(root, "acceptances", owner, create=create)
                )
                if create:
                    # Also covers interrupted initializations where names already exist.
                    os.fsync(lock)
                    os.fsync(root)
                    os.fsync(parent)
                yield cls(root, records, owner)
        except OSError:
            raise EULAError("EULA evidence storage is unsafe, missing or inaccessible") from None

    @staticmethod
    def _check(fd: int, owner: _Owner, *, directory: bool = False) -> None:
        info = os.fstat(fd)
        require(
            (info.st_uid, info.st_gid) == (owner.uid, owner.gid)
            and stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600)
            and (
                stat.S_ISDIR(info.st_mode)
                if directory
                else (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            ),
            "Unsafe EULA evidence file type, owner, permissions or link count",
        )

    @staticmethod
    def _set_new_permissions(fd: int, owner: _Owner, mode: int) -> None:
        info = os.fstat(fd)
        if (info.st_uid, info.st_gid) != (owner.uid, owner.gid):
            os.fchown(fd, owner.uid, owner.gid)
        os.fchmod(fd, mode)

    @classmethod
    @contextmanager
    def directory(
        cls, parent: int, name: str, owner: _Owner, *, create: bool = False
    ) -> Iterator[int]:
        created = False
        if create:
            try:
                os.mkdir(name, 0o700, dir_fd=parent)
                created = True
            except FileExistsError:
                pass
        with _fd(name, os.O_RDONLY | os.O_DIRECTORY, parent) as fd:
            if created:
                cls._set_new_permissions(fd, owner, 0o700)
            cls._check(fd, owner, directory=True)
            yield fd

    @classmethod
    @contextmanager
    def mutable_file(
        cls, parent: int, name: str, owner: _Owner, flags: int, *, create: bool
    ) -> Iterator[int]:
        with ExitStack() as stack:
            if create:
                try:
                    fd = stack.enter_context(_fd(name, flags | os.O_CREAT | os.O_EXCL, parent))
                except FileExistsError:
                    fd = stack.enter_context(_regular_fd(parent, name, flags))
                else:
                    cls._set_new_permissions(fd, owner, 0o600)
            else:
                fd = stack.enter_context(_regular_fd(parent, name, flags))
            cls._check(fd, owner)
            yield fd

    def read(self, parent: int, name: str, limit: int) -> bytes:
        with _regular_fd(parent, name, os.O_RDONLY) as fd:
            self._check(fd, self.owner)
            with os.fdopen(fd, "rb", closefd=False) as stream:
                result = stream.read(limit + 1)
            require(len(result) <= limit, "EULA evidence file exceeds size limit")
            return result

    def _write_new(self, parent: int, name: str, content: bytes) -> None:
        with _fd(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, parent) as fd:
            self._set_new_permissions(fd, self.owner, 0o600)
            _write_all(fd, content)
            os.fsync(fd)

    @contextmanager
    def bundle(self, acceptance_id: str) -> Iterator[int]:
        with self.directory(self.acceptances, acceptance_id, self.owner) as fd:
            yield fd

    def has_bundle(self, acceptance_id: str) -> bool:
        return _exists(self.acceptances, acceptance_id)

    def require_unused(self, acceptance_id: str) -> None:
        require(not self.has_bundle(acceptance_id), "Acceptance UUID already exists")

    def publish(self, acceptance_id: str, artifacts: dict[str, bytes]) -> bool:
        """Publish a UUID reserved by require_unused() while holding the lock."""
        stage = f".staging-{uuid.uuid4()}"
        require(not _exists(self.acceptances, stage), "Acceptance staging directory already exists")
        try:
            # No cooperating writer can observe the staging name as a record or
            # insert a final name while we hold the protected store lock.
            os.mkdir(stage, 0o700, dir_fd=self.acceptances)
            with _fd(stage, os.O_RDONLY | os.O_DIRECTORY, self.acceptances) as fd:
                self._set_new_permissions(fd, self.owner, 0o700)
                for name, content in artifacts.items():
                    self._write_new(fd, name, content)
                os.fsync(fd)
            os.rename(
                stage, acceptance_id, src_dir_fd=self.acceptances, dst_dir_fd=self.acceptances
            )
            os.fsync(self.acceptances)
        except (OSError, KeyboardInterrupt, EULAError):
            # An interruption may land immediately after rename, before Python
            # regains control. The final name was absent under this same lock.
            if self.has_bundle(acceptance_id):
                return False
            if _exists(self.acceptances, stage):
                with _fd(stage, os.O_RDONLY | os.O_DIRECTORY, self.acceptances) as fd:
                    for name in artifacts:
                        if _exists(fd, name):
                            os.unlink(name, dir_fd=fd)
                os.rmdir(stage, dir_fd=self.acceptances)
            raise EULAError("Acceptance bundle publication failed before commit") from None
        return True

    def update_reference(self, content: bytes) -> None:
        self.replace_file("current-acceptance.json", content)

    def replace_file(self, name: str, content: bytes) -> None:
        if _exists(self.root, name):
            with _regular_fd(self.root, name, os.O_RDONLY) as fd:
                self._check(fd, self.owner)
        temp = f".reference-{uuid.uuid4()}"
        require(not _exists(self.root, temp), "EULA reference staging file already exists")
        try:
            self._write_new(self.root, temp, content)
            os.replace(temp, name, src_dir_fd=self.root, dst_dir_fd=self.root)
            os.fsync(self.root)
        finally:
            if _exists(self.root, temp):
                os.unlink(temp, dir_fd=self.root)

    def _audit_tail(self, fd: int, *, allow_partial: bool = False) -> tuple[int, bool]:
        size = os.fstat(fd).st_size
        offset = max(0, size - 2 * AUDIT_LINE_LIMIT)
        tail = os.pread(fd, size - offset, offset)
        if not tail:
            require(size == 0, "EULA audit log could not be read")
            return 0, False
        partial = not tail.endswith(b"\n")
        end = tail.rfind(b"\n") + 1 if partial else len(tail)
        require(
            not partial or (allow_partial and (end > 0 or offset == 0)),
            "EULA audit log has an incomplete tail; explicit repair required",
        )
        require(len(tail) - end < AUDIT_LINE_LIMIT, "EULA audit log has an oversized tail")
        if end:
            start = tail.rfind(b"\n", 0, end - 1) + 1
            line = tail[start:end]
            try:
                event = json.loads(line)
                canonical = json.dumps(
                    event, sort_keys=True, separators=(",", ":"), allow_nan=False
                )
            except (ValueError, RecursionError):
                raise EULAError("EULA audit log has an invalid tail") from None
            require(
                (start > 0 or offset == 0)
                and len(line) <= AUDIT_LINE_LIMIT
                and type(event) is dict
                and line == (canonical + "\n").encode("ascii")
                and set(event)
                == {
                    "timestamp",
                    "event",
                    "acceptance_id",
                    "agreement_set_sha256",
                    "outcome",
                },
                "EULA audit log has an invalid tail",
            )
        return offset + end, partial

    def append_audit(self, line: bytes, *, repair_tail: bool = False) -> None:
        require(len(line) <= AUDIT_LINE_LIMIT, "EULA audit event exceeds size limit")
        with self.mutable_file(
            self.root, "audit.log", self.owner, os.O_RDWR | os.O_APPEND, create=True
        ) as fd:
            offset, partial = self._audit_tail(fd, allow_partial=repair_tail)
            if partial:
                os.ftruncate(fd, offset)
                os.fsync(fd)
            try:
                if os.write(fd, line) != len(line):
                    raise OSError("Short EULA audit write")
                os.fsync(fd)
                os.fsync(self.root)
            except (OSError, KeyboardInterrupt):
                # Roll back only our own append, while holding the exclusive lock.
                os.ftruncate(fd, offset)
                os.fsync(fd)
                raise
