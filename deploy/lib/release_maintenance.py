# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Optional maintenance called only by the finalized stage-one installer."""

import fcntl
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from deploy.lib import backup, configuration, tls, tls_backup
from deploy.lib import release_cleanup as cleanup


class InstallerBackup(backup.Backup):
    """One inventory per local backup lock. Bound only repository operations."""

    _rows = None
    _deadline: float | None = None

    def require_exclusive_writer(self):
        cleanup.require(
            self.config.get("BACKUP_EXCLUSIVE_WRITER") == "true",
            "exclusive backup writer not confirmed, use reviewed manual cleanup",
        )
        path = self.local_repository_path()
        if path is not None:
            cleanup.require(
                path.is_absolute() and path.resolve(strict=True) == path,
                "unsafe local backup repository",
            )
            for directory in (path, path / "snapshots"):
                cleanup.trusted_directory(directory)
        backup.regular_file(Path(self.env["PGPASSFILE"]), allowed=0o600)
        self.database_connection()

    def remaining(self):
        now = time.monotonic()
        if self._deadline is None:
            self._deadline = now + 300
        seconds = self._deadline - now
        cleanup.require(seconds > 0, "backup repository assessment time budget exceeded")
        return seconds

    def restic(self, label, *args):
        # Truncate to milliseconds. GNU timeout treats zero as unlimited.
        millis = int(min(90, self.remaining()) * 1000)
        cleanup.require(millis > 0, "backup repository assessment time budget exceeded")
        try:
            result = backup.run(
                label,
                "/usr/bin/timeout",
                "-k",
                "5s",
                f"{millis // 1000}.{millis % 1000:03d}s",
                "/usr/bin/restic",
                "--no-cache",
                "--no-lock",
                *args,
                env=self.env,
            )
        except backup.BackupCommandError as error:
            self.remaining()
            if error.returncode in (124, 137):
                raise cleanup.Blocked("backup repository command timed out") from None
            raise
        self.remaining()
        return result

    def snapshots(self):
        if self._rows is None:
            self._rows = super().snapshots()
        return self._rows


@contextmanager
def release_lock(stage):
    # The installer lock stays exclusive throughout. A competing stage zero
    # can take a shared lock in the gap, in which case we must defer.
    root = cleanup.ROOT
    info = (cleanup.PROC / "self/fdinfo/8").read_text()
    cleanup.require(
        os.path.samestat(os.fstat(8), root.lstat())
        and (stage / "fd/8").samefile(root)
        and "FLOCK  ADVISORY  READ " in info,
        "unverified stage-zero lock",
    )
    fcntl.flock(8, fcntl.LOCK_UN)
    try:
        with cleanup.directory(root) as fd:
            cleanup.exclusive(fd)
            cleanup.require(os.path.samestat(os.fstat(fd), os.fstat(8)), "release root changed")
            yield fd
    finally:
        fcntl.flock(8, fcntl.LOCK_SH | fcntl.LOCK_NB)


def local_candidates(sha):
    config = configuration.read(cleanup.ETC / "install.conf")
    configuration.validate_install(config)
    history = configuration.successful_releases(config)
    cleanup.require(history and history[0] == sha == cleanup.active(), "deployment state changed")
    remaining = {name for name in os.listdir(cleanup.ROOT) if backup.RELEASE_ID.fullmatch(name)}
    remaining.difference_update(history)
    if remaining:
        cleanup.require(len(history) == 3, "incomplete history, review predecessors manually")
    return remaining


class RetirementFailure(Exception):
    """The destructive phase started and may have made partial progress."""


def assess(root, stage, sha, remaining):
    remaining.difference_update(cleanup.EvidenceStore(cleanup.ETC).historical_releases())
    if not remaining:
        return 0
    with cleanup.backup_inventory(InstallerBackup) as repository:
        if repository is not None:
            remaining.difference_update(
                cleanup.recovery_points(repository, tags_only=True).values()
            )
            repository.remaining()
            if not remaining:
                return 0
            repository.require_exclusive_writer()
        # The preliminary set is never a deletion plan.
        rows, candidates, _, _ = cleanup.inventory(root, repository, [], stage_zero=stage)
        cleanup.require(
            "active" in rows[sha] and "last successful" in rows[sha], "deployment changed"
        )
        # No deadline interrupts a retirement after authorization.
        if repository is not None:
            repository.remaining()
        try:
            for candidate, expected in candidates.items():
                cleanup.retire(root, candidate, expected, sha, stage_zero=stage)
        except Exception as error:
            raise RetirementFailure from error
        return len(candidates)


def maintain(sha, stage_pid):
    cleanup.validate_roots()
    with tls_backup.operation_lock(inherited=True):
        cleanup.validate_maintenance(9)
        if not local_candidates(sha):
            return 0
        parent = cleanup.PROC / str(os.getppid())
        stage = cleanup.PROC / str(stage_pid)
        cleanup.require(
            f"PPid:\t{stage_pid}" in (parent / "status").read_text().splitlines()
            and (parent / "fd/9").samefile(tls.LOCK)
            and (parent / "fd/255").samefile(Path(__file__).parents[1] / "install-local.sh"),
            "installer context unavailable",
        )
        with release_lock(stage) as root:
            cleanup.validate_roots()
            cleanup.validate_maintenance(9)
            remaining = local_candidates(sha)
            # Bash keeps the script open across activation. Pin the original
            # physical release even if the command line names current.
            script = stage / "fd/255"
            argv = (stage / "cmdline").read_bytes().split(b"\0")
            if len(argv) > 1 and argv[1].endswith(b"/deploy/install.sh"):
                cleanup.require(cleanup.present(script), "original installer unavailable")
            if cleanup.present(script):
                source = script.resolve(strict=True)
                if source.is_relative_to(cleanup.ROOT):
                    remaining.discard(source.relative_to(cleanup.ROOT).parts[0])
            if not remaining:
                return 0
            return assess(root, stage, sha, remaining)


def after_success(sha, stage_pid, mode):
    start = time.monotonic()
    try:
        count = maintain(sha, stage_pid)
    except cleanup.Blocked as error:
        reason = str(error)
    except BlockingIOError:
        reason = "maintenance lock busy"
    except backup.BackupError:
        reason = "backup lock, inventory or metadata unavailable"
    except (OSError, ValueError, KeyError, TypeError, cleanup.static_activation.UnsafeMount):
        reason = "cannot verify deployment, repository or process state"
    except Exception:
        print("firedash warning: release cleanup failed, inspect manual preview", file=sys.stderr)
        return
    else:
        if mode != "quiet":
            result = "no cleanup required"
            if count:
                result = f"removed {count} release" + ("s" if count != 1 else "")
            print(f"firedash: release cleanup: {result}")
        return
    finally:
        if mode == "verbose":
            print(f"firedash: release cleanup elapsed {time.monotonic() - start:.2f}s")
    print(f"firedash warning: release cleanup deferred: {reason}", file=sys.stderr)
