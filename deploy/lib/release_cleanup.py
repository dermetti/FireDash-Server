# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Release maintenance with mandatory review for manual execution."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path

from deploy.lib import backup, configuration, recovery, release_layout, static_activation, tls
from deploy.lib.eula_evidence import EvidenceStore

TIMERS = Path("/etc/systemd/system/timers.target.wants")
PROC = Path("/proc")
OWNER = (0, 0)
ROOT = Path("/srv/firedash/releases")
ETC = backup.ETC
COMPLETE = ".firedash-release-complete"
DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
TOP = set(
    """
.env.example .gitattributes .github .gitignore LICENSE README.md apps config conftest.py
deploy docs legal manage.py pyproject.toml requirements static templates tools venv __pycache__
""".split()
) | {COMPLETE}


class Blocked(Exception):
    """Only fixed, non-sensitive diagnostics may reach the console."""


def require(condition, reason):
    if not condition:
        raise Blocked(reason)


def present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def trusted_directory(path):
    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode) and info.st_uid == OWNER[0] and not info.st_mode & 0o022,
        "unsafe installation directory",
    )


@contextmanager
def directory(name, parent=None):
    fd = os.open(name, DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def exclusive(fd):
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


class ReadOnlyBackup(backup.Backup):
    def restic(self, label, *args):
        # The local backup lock and exclusive maintenance window exclude writers.
        return super().restic(label, "--no-lock", *args)


@contextmanager
def backup_inventory(reader=ReadOnlyBackup):
    if present(ETC / "backup.env"):
        repository = reader(etc=ETC, staging=backup.STAGING)
        # Do not let Backup.lock initialize persistent state during preview.
        configuration.validate_credential_metadata(repository.staging, directory=True)
        configuration.validate_credential_metadata(repository.staging / ".lock")
        with repository.lock():
            yield repository
        return
    remnants = [ETC / "credentials" / name for name in backup.BACKUP_CREDENTIAL_FILES.values()]
    remnants.extend(
        [
            backup.STAGING / ".lock",
            ETC / "restore.env",
            TIMERS / "fire-backup-prune.timer",
            TIMERS / "fire-backup.timer",
        ]
    )
    require(not any(map(present, remnants)), "incomplete backup configuration")
    yield None


def validate_roots():
    require(os.geteuid() == 0, "root required")
    for path in (*reversed(ROOT.parents), ROOT, ETC.parent, ETC):
        trusted_directory(path)
    static_activation.check_mounts(ROOT)


def validate_maintenance(fd):
    info = os.fstat(fd)
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == 0
        and info.st_nlink == 1
        and os.path.samestat(info, tls.LOCK.lstat()),
        "unsafe installer lock",
    )
    require(not recovery.maintenance_pending(), "recovery pending")
    tls.require_migration_reconciled()
    require(not present(ETC / "install.conf.pending"), "installation pending")
    configuration.validate_files(ETC)
    require(present(ETC / "fire-backend.env"), "missing runtime configuration")
    require(not present(ROOT.parent / "current.new"), "interrupted activation")


@contextmanager
def maintenance():
    validate_roots()
    with directory(ROOT) as root:
        exclusive(root)
        with tls.renewal_lock() as lock:
            validate_maintenance(lock.fileno())
            with backup_inventory() as repository:
                yield root, repository


def recovery_points(repository, *, tags_only=False):
    if repository is None:
        return {}
    hosts = {repository.host, repository.config.get("BACKUP_LEGACY_HOST", repository.host)}
    require(all(backup.INSTALLATION.fullmatch(h) for h in hosts), "invalid backup identity")
    points = {}
    configured_point = False
    for row in repository.snapshots():
        host = row["hostname"]
        require(backup.INSTALLATION.fullmatch(host), "invalid snapshot identity")
        tags = row.get("tags")
        # Guided recovery lists COMPLETE across hosts. Keep stricter legacy
        # and incomplete inventory checks for our configured identities.
        if host not in hosts and (
            tags is None or isinstance(tags, list) and backup.COMPLETE not in tags
        ):
            continue
        require(
            isinstance(tags, list) and all(isinstance(t, str) for t in tags),
            "invalid snapshot tags",
        )
        # Dedicated application repository. Unknown and legacy points have
        # no reliable release binding. Never infer one from snapshot dates.
        require(
            tags.count(backup.COMPLETE) == 1
            and isinstance(row["paths"], list)
            and backup.PENDING not in tags
            and row["paths"].count(str(repository.staging / "recovery.json")) == 1
            and row["id"] not in points,
            "legacy, incomplete or ambiguous recovery point",
        )
        releases = [
            t.removeprefix(backup.RELEASE_TAG) for t in tags if t.startswith(backup.RELEASE_TAG)
        ]
        majors = [
            t.removeprefix(backup.POSTGRES_TAG) for t in tags if t.startswith(backup.POSTGRES_TAG)
        ]
        require(
            len(releases) == len(majors) == 1
            and backup.RELEASE_ID.fullmatch(releases[0])
            and re.fullmatch(r"[1-9][0-9]", majors[0]),
            "invalid recovery identity",
        )
        if not tags_only:
            meta = repository.metadata(row)  # validates installation against this snapshot
            require(
                releases[0] == meta["release"] and majors[0] == str(meta["postgres_major"]),
                "inconsistent recovery tags",
            )
        points[row["id"]] = releases[0]
        configured_point |= host in hosts
    require(configured_point, "no recovery points for configured backup identity")
    return points


def active():
    current = ROOT.parent / "current"
    target = Path(os.readlink(current))
    require(
        target.parent == ROOT
        and backup.RELEASE_ID.fullmatch(target.name)
        and current.resolve(strict=True) == target,
        "unsafe current link",
    )
    trusted_directory(target)
    marker = (target / COMPLETE).lstat()
    require(
        stat.S_ISREG(marker.st_mode)
        and marker.st_size == 0
        and (marker.st_uid, marker.st_gid) == OWNER
        and not marker.st_mode & 0o022
        and not present(target / ".firedash-release-building"),
        "active release incomplete",
    )
    return target.name


def process_releases(inspection=None, *, stage_zero=None):
    excluded = None
    if inspection is not None:
        fd, sha = inspection
        info = os.fstat(fd)
        require(
            stat.S_ISDIR(info.st_mode) and os.path.samestat(info, (ROOT / sha).lstat()),
            "release replaced",
        )
        excluded = PROC / str(os.getpid()) / "fd" / str(fd)
        require(os.path.samestat(info, excluded.stat()), "inspection descriptor changed")
    pattern = re.compile(re.escape(os.fsencode(ROOT)) + rb"/([a-f0-9]{40})(?![a-f0-9])")
    found: set[str] = set()

    def collect(data):
        found.update(match.decode() for match in pattern.findall(data))

    for proc in PROC.iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            command = (proc / "cmdline").read_bytes()
            # Older stage zero and the files-only drill do not take the
            # installer/backup locks throughout their lifetime.
            require(
                not any(
                    arg.endswith(b"/fire-restore")
                    or (
                        arg.endswith(b"/deploy/install.sh")
                        and not (
                            proc == stage_zero and index == 1 and (proc / "fd/8").samefile(ROOT)
                        )
                    )
                    for index, arg in enumerate(command.split(b"\0"))
                ),
                "installer or restore running",
            )
            collect(command)
            collect((proc / "maps").read_bytes())
            for link in (proc / "cwd", proc / "exe", proc / "root", *(proc / "fd").iterdir()):
                try:
                    if link != excluded:
                        collect(os.fsencode(os.readlink(link)))
                except FileNotFoundError:
                    # Exited process, closed descriptor or kernel thread.
                    continue
        except (FileNotFoundError, ProcessLookupError):
            if present(proc):
                raise
    if stage_zero is not None:
        require((stage_zero / "fd/8").samefile(ROOT), "installer no longer present")
    require(present(PROC / "1/status"), "process inventory unavailable")
    return found


def entry(parent, name):
    return os.stat(name, dir_fd=parent, follow_symlinks=False)


def identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_ctime_ns,
        info.st_size,
    )


def operational_file(name):
    """Recognizable local data only. Never open files to classify them."""
    name = name.lower()
    if name == ".env" or (
        name.startswith(".env.") and not name.endswith((".example", ".sample", ".template"))
    ):
        return True
    if name.endswith(("-private.pem", "-private.key", ".p12", ".pfx")) or name in {
        ".pgpass",
        ".netrc",
        "credentials",
        "credentials.json",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "privkey.pem",
        "private.pem",
        "private.key",
        "tls.key",
        "server.key",
        "private_key.pem",
        "private-key.pem",
        "backup.env",
        "fire-backend.env",
    }:
        return True
    base = re.sub(r"\.(gz|xz|bz2|zst)$", "", name)
    return base.endswith((".bak", ".backup", ".dump", ".sqlite", ".sqlite3")) or (
        base.endswith((".sql", ".tar", ".tgz", ".zip"))
        and re.search(r"(^|[._-])(backup|dump|pg_dump|pgdump|db|database)([._-]|$)", base)
        is not None
    )


# Git object IDs, maximum aggregate bytes and file count. Never inspect other payloads.
HISTORICAL = {
    "API_documentation.md": (
        {
            "945686720823077df8f4a783f21f88d18830843e",
            "3ebac256feb59eff0bb44ddb12699ce79e35d355",
            "442dc947b87b29f946b5e854b15737987e5c9088",
        },
        34579,
        1,
    ),
    ".audit-cache": ({"b369347439ea1c8ab4a3f2037e4c76374c65259b"}, 20148979, 336),
    ".firedash-fake-ipad": ({"c63ee481abddab6f6608361ea08b6cf923456592"}, 475, 1),
    ".firedash-fake-ipad-dg": ({"b7d59c572cb56b1572cb770fda473c14243105f7"}, 604, 1),
}
UNRECOGNIZED = "unrecognized historical content"


def git_blob(parent, name, info):
    digest = hashlib.sha1(f"blob {info.st_size}\0".encode(), usedforsecurity=False)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as stream:
        require(identity(os.fstat(stream.fileno())) == identity(info), UNRECOGNIZED)
        remaining = info.st_size
        while remaining:
            chunk = stream.read(min(65536, remaining))
            require(chunk, UNRECOGNIZED)
            digest.update(chunk)
            remaining -= len(chunk)
        require(identity(os.fstat(stream.fileno())) == identity(info), UNRECOGNIZED)
    return digest.digest()


def git_tree(children):
    # Git sorts directory names as though suffixed by '/'.
    body = b"".join(children[key] for key in sorted(children))
    return hashlib.sha1(f"tree {len(body)}\0".encode() + body, usedforsecurity=False).digest()


def inspect_tree(root, sha, manifest=None):
    """Fingerprint every entry without following any links, including venv links."""
    digest = hashlib.sha256()
    device = os.fstat(root).st_dev

    def visit(parent, name, relative, budget=None):
        if relative in HISTORICAL:
            _, limit, count = HISTORICAL[name]
            budget = [limit, count, 1024]
        if budget is not None:
            budget[2] -= 1
            require(budget[2] >= 0 and relative.count("/") <= 32, UNRECOGNIZED)
        info = entry(parent, name)
        require(
            (info.st_uid, info.st_gid) == OWNER and info.st_dev == device, "ownership or filesystem"
        )
        if relative in HISTORICAL:
            expected_type = stat.S_ISREG if name == "API_documentation.md" else stat.S_ISDIR
            require(expected_type(info.st_mode), UNRECOGNIZED)
        if manifest is not None:
            manifest[relative] = identity(info)
        digest.update(os.fsencode(relative) + b"\0" + repr(identity(info)).encode())
        size = info.st_blocks * 512
        if stat.S_ISLNK(info.st_mode):
            require(relative.startswith("venv/") and info.st_nlink == 1, "unexpected link")
            return size, None
        require(not info.st_mode & 0o6022, "unsafe permissions")
        if stat.S_ISREG(info.st_mode):
            require(info.st_nlink == 1, "hard link")
            require(not operational_file(name), "unexpected operational file")
            if budget is None:
                return size, None
            budget[0] -= info.st_size
            budget[1] -= 1
            require(min(budget) >= 0, UNRECOGNIZED)
            mode = b"100755" if info.st_mode & stat.S_IXUSR else b"100644"
            return size, (mode, git_blob(parent, name, info))
        require(stat.S_ISDIR(info.st_mode), "unexpected file type")
        with directory(name, parent) as child:
            require(identity(os.fstat(child)) == identity(info), "changed directory")
            if budget is None:
                names = os.listdir(child)
            else:
                names = []
                with os.scandir(child) as entries:
                    for item_entry in entries:
                        require(len(names) < budget[2], UNRECOGNIZED)
                        names.append(item_entry.name)
            if not relative:
                require(
                    {COMPLETE, "manage.py", "deploy", "venv"} <= set(names),
                    "unknown layout or incomplete build",
                )
                if release_layout.LAYOUT in names:
                    try:
                        release_layout.verify(child, sha, names, OWNER)
                    except ValueError:
                        raise Blocked("invalid release layout") from None
                else:
                    require(
                        set(names) <= TOP | HISTORICAL.keys(), "unknown layout or incomplete build"
                    )
                marker = entry(child, COMPLETE)
                require(
                    stat.S_ISREG(marker.st_mode)
                    and marker.st_size == 0
                    and stat.S_ISREG(entry(child, "manage.py").st_mode)
                    and stat.S_ISDIR(entry(child, "deploy").st_mode)
                    and stat.S_ISDIR(entry(child, "venv").st_mode),
                    "invalid build evidence",
                )
                with directory("venv", child) as venv, directory("bin", venv) as binary:
                    gunicorn = entry(binary, "gunicorn")
                    require(
                        stat.S_ISREG(gunicorn.st_mode) and gunicorn.st_mode & 0o111,
                        "unrecognized virtual environment",
                    )
            children = {}
            for item in sorted(names):
                amount, obj = visit(child, item, f"{relative}/{item}" if relative else item, budget)
                size += amount
                if obj is not None:
                    mode, oid = obj
                    if not relative:
                        require(oid.hex() in HISTORICAL[item][0], UNRECOGNIZED)
                    else:
                        raw = os.fsencode(item)
                        key = raw + (b"/" if mode == b"40000" else b"")
                        children[key] = mode + b" " + raw + b"\0" + oid
            require(identity(os.fstat(child)) == identity(info), "tree changed")
        return size, (b"40000", git_tree(children)) if budget is not None else None

    size, _ = visit(root, sha, "")
    return digest.hexdigest(), size


def remove_contents(fd, manifest, prefix=""):
    for name in os.listdir(fd):
        relative = prefix + name
        info = entry(fd, name)
        require(manifest.pop(relative, None) == identity(info), "retired entry changed")
        if stat.S_ISDIR(info.st_mode):
            with directory(name, fd) as child:
                require(os.path.samestat(info, os.fstat(child)), "directory replaced")
                remove_contents(child, manifest, relative + "/")
            os.rmdir(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)


def dependencies(repository, keep, stage_zero=None):
    config = configuration.read(ETC / "install.conf")
    configuration.validate_install(config)
    history = configuration.successful_releases(config)
    require(history, "no verified deployment history")
    current = active()
    pins = defaultdict(list)
    pins[current].append("active")
    for index, sha in enumerate(history):
        pins[sha].append("previous" if index else "last successful")
    require(len(set(keep)) == len(keep) <= 3 - len(history), "invalid predecessor count")
    for sha in keep:
        require(backup.RELEASE_ID.fullmatch(sha) and sha not in pins, "invalid predecessor")
        trusted_directory(ROOT / sha)
        pins[sha].append("operator predecessor")
    points = recovery_points(repository)
    for sha in sorted(set(points.values())):
        pins[sha].append("backup")
    for sha in EvidenceStore(ETC).historical_releases():
        require(backup.RELEASE_ID.fullmatch(sha), "unknown evidence format")
        pins[sha].append("legal evidence")
    tool = Path(__file__).resolve(strict=True).parents[2]
    if tool.parent == ROOT:
        pins[tool.name].append("maintenance command")
    paths = [
        Path(v)
        for settings in (config, configuration.read(ETC / "fire-backend.env"))
        for v in settings.values()
        if v.startswith("/")
    ]
    if repository:
        paths.extend(repository.independent_paths())
        local = repository.local_repository_path()
        if local:
            require(local.is_absolute(), "ambiguous local repository")
            paths.append(local)
    for resolved in {location for path in paths for location in backup.path_locations(path)}:
        if resolved.is_relative_to(ROOT):
            require(resolved != ROOT, "configuration overlaps release root")
            sha = resolved.relative_to(ROOT).parts[0]
            if "configuration" not in pins[sha]:
                pins[sha].append("configuration")
    for sha in process_releases(stage_zero=stage_zero):
        pins[sha].append("in use")
    return pins, history, points


def inventory(root, repository, keep, *, stage_zero=None):
    pins, history, points = dependencies(repository, keep, stage_zero)
    for predecessor in keep:
        inspect_tree(root, predecessor)
    rows = {}
    candidates = {}
    unknown = 0
    for sha in sorted(os.listdir(root)):
        if not backup.RELEASE_ID.fullmatch(sha):
            unknown += 1
            continue
        reasons = pins[sha]
        if present(ROOT / (".retiring-" + sha)):
            reasons.append("interrupted retirement")
        if not reasons and len(history) + len(keep) < 3:
            reasons.append("incomplete history, review predecessors with --keep")
        if not reasons:
            try:
                candidates[sha] = inspect_tree(root, sha)
            except Blocked as error:
                reasons.append(str(error))
            except OSError:
                reasons.append("inaccessible or changed tree")
        rows[sha] = reasons
    review = hashlib.sha256(
        json.dumps(
            [rows, candidates, history, points, sorted(keep), unknown], sort_keys=True
        ).encode()
    ).hexdigest()
    return rows, candidates, unknown, review


def retire(root, sha, expected, current, *, stage_zero=None):
    require(backup.RELEASE_ID.fullmatch(sha), "invalid release")
    require(os.path.samestat(ROOT.lstat(), os.fstat(root)), "release root replaced")
    static_activation.check_mounts(ROOT)
    with directory(sha, root) as target:
        manifest: dict[str, tuple[int, ...]] = {}
        require(inspect_tree(root, sha, manifest) == expected, "release changed since review")
        require(
            sha not in process_releases((target, sha), stage_zero=stage_zero), "release now in use"
        )
        require(sha != current == active(), "active release changed")
        require(not recovery.maintenance_pending(), "recovery pending")
        static_activation.check_mounts(ROOT)
        require(
            identity(entry(root, sha)) == identity(os.fstat(target)) == manifest[""],
            "release replaced",
        )
        # Never leave a partial tree under a reusable completed SHA.
        retired = ".retiring-" + sha
        require(not present(ROOT / retired), "interrupted cleanup requires inspection")
        os.rename(sha, retired, src_dir_fd=root, dst_dir_fd=root)
        os.fsync(root)
        require(os.path.samestat(entry(root, retired), os.fstat(target)), "retired tree changed")
        static_activation.check_mounts(ROOT)
        remove_contents(target, manifest)
        require(set(manifest) == {""}, "retired tree changed")
        os.rmdir(retired, dir_fd=root)
        os.fsync(root)


def execute(root, repository, args):
    rows, candidates, unknown, review = inventory(root, repository, args.keep)
    counts = Counter(reasons[0] if reasons else "eligible" for reasons in rows.values())
    print(f"Release inventory: {len(rows)} SHA entries, {unknown} unknown (protected)")
    if any(name.startswith(".retiring-") for name in os.listdir(root)):
        print("Interrupted retirement requires separate inspection. Protected.")
    for reason, count in sorted(counts.items()):
        print(f"  {reason}: {count}")
    for sha, reasons in rows.items():
        print(sha, ", ".join(reasons) or "eligible")
    print(f"Estimated reclaimable: {sum(size for _, size in candidates.values())} bytes")
    if not args.apply:
        print(f"PREVIEW. No releases deleted. Review: {review}")
        return
    require(review == args.review, "inventory changed or review missing; repeat preview")
    current = next(sha for sha, reasons in rows.items() if "active" in reasons)
    before = os.fstatvfs(root)
    deleted = 0
    try:
        for sha, expected in candidates.items():
            retire(root, sha, expected, current)
            deleted += 1
            print(f"Deleted {sha}", flush=True)
    finally:
        after = os.fstatvfs(root)
        delta = (after.f_bfree - before.f_bfree) * before.f_frsize
        print(f"APPLY. Deleted {deleted}. Actual filesystem free-space change: {delta} bytes")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="fire-release-cleanup", description=__doc__, allow_abbrev=False
    )
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--review", help="digest from the reviewed preview")
    parser.add_argument("--keep", action="append", default=[], help="historical predecessor SHA")
    args = parser.parse_args(argv)
    if args.apply != bool(args.review):
        parser.error("--apply and --review must be supplied together")
    try:
        with maintenance() as (root, repository):
            execute(root, repository, args)
    except Blocked as error:
        print(f"Cleanup stopped: {error}", file=sys.stderr)
    except PermissionError:
        print("Cleanup stopped: insufficient filesystem or process visibility", file=sys.stderr)
    except BlockingIOError:
        print("Cleanup stopped: maintenance lock busy", file=sys.stderr)
    except configuration.ConfigurationError:
        print("Cleanup stopped: invalid installation history or configuration", file=sys.stderr)
    except static_activation.UnsafeMount:
        print("Cleanup stopped: unexpected mount or unavailable mount inventory", file=sys.stderr)
    except backup.BackupError:
        print("Cleanup stopped: backup lock, inventory or metadata unavailable", file=sys.stderr)
    except Exception:
        # Never disclose paths, credentials, command output or repository metadata.
        print(
            "Cleanup stopped: cannot verify installation, processes, backup or filesystem",
            file=sys.stderr,
        )
    else:
        return 0
    return 1
