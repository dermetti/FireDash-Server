# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Interactive, offline-first FireDash application recovery."""

import argparse
import grp
import json
import os
import pwd
import re
import shutil
import signal
import stat
from collections import Counter, deque
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from deploy.lib import configuration, tls
from deploy.lib.backup import (
    COMPLETE,
    CONFIGS,
    CREDENTIALS,
    EXCLUDED_ROOTS,
    INSTALLATION,
    OPTIONAL_CONFIG,
    POSTGRES_TAG,
    RELEASE,
    RELEASE_ID,
    RELEASE_TAG,
    ROOTS,
    Backup,
    BackupCommandError,
    BackupError,
    DatabaseConnection,
    path_locations,
    postgres_port,
    regular_file,
    run,
    snapshot_time,
    stop_operation,
    storage_roots,
    unique_tree,
)
from deploy.lib.configuration import ConfigurationError, read, validate_credential_metadata
from deploy.lib.recovery_validation import FAILURE_MESSAGES, UNKNOWN_FAILURE

RESTORE_ROOT = Path("/var/lib/fire-backend/restore-tests")
ISOLATED_ROOT = Path("/var/lib/postgresql/firedash-restore")
GUARD_NAME = "90-firedash-recovery.conf"
LEGACY_GUARD = b"[Unit]\nConditionPathExists=!/dev/null\n"
RELEASE_PERMISSION = Path("/run/fire-backend-recovery-release")
LEGACY_INGRESS_GUARD = f"[Unit]\nConditionPathExists={RELEASE_PERMISSION}\n".encode()
APPLICATION_PERMISSION = Path("/run/fire-backend-recovery-application")
PRIVATE_PERMISSION = Path("/run/fire-backend-recovery-private")
RUNTIME_PROBE = Path("/run/systemd/system/fire-backend.service.d/91-firedash-recovery-probe.conf")
RUNTIME_PROBE_CONTENT = (
    b"[Service]\nExecStartPre=/srv/firedash/current/venv/bin/python "
    b"manage.py verify_firedash_recovery --runtime\n"
)
BACKEND_UNITS = ("fire-backend.socket", "fire-backend.service")
REQUIRED_TIMERS = (
    "fire-publication-build.timer",
    "fire-publication-maintenance.timer",
    "fire-import-staging-maintenance.timer",
    "fire-temporary-assignment-expiry.timer",
    "fire-stale-installation.timer",
    "fire-report-expiry.timer",
    "fire-privacy-delivery.timer",
    "fire-feedback.timer",
)
PRODUCTION_DB = "fire_backend"
CANDIDATE_DB = "firedash_recovery_candidate"
RETIRED_DB = "firedash_recovery_retired"
DB_ROLES = ("database_owner", "application_runtime", "backup_role")
KEY_SELECTORS = (
    "PUBLICATION_KEK_VERSION",
    "PUBLICATION_SIGNING_KEY_VERSION",
    "APPLICATION_SECRET_KEK_VERSION",
    "REPORT_TRANSFER_ACTIVE_KEY",
    "FEEDBACK_ACTIVE_KEY",
)
KEY_PATHS = {
    "APPLICATION_SECRET_KEK_CREDENTIAL_PATH": "application-secret-kek-ring.json",
    "PUBLICATION_KEK_CREDENTIAL_PATH": "publication-kek",
    "PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH": "publication-signing-key",
    "PUBLICATION_SIGNING_PUBLIC_KEY_RING_CREDENTIAL_PATH": (
        "publication-signing-public-key-ring.json"
    ),
    "REPORT_TRANSFER_KEYRING_PATH": "report-transfer-keyring.json",
    "FEEDBACK_KEYRING_PATH": "feedback-keyring.json",
    "REPORT_TRANSFER_PUBLIC_KEY_PATH": "report-transfer-public-key.json",
    "FEEDBACK_PUBLIC_KEY_PATH": "feedback-public-key.json",
}
UNITS = (
    "nginx.service",
    "fire-backend.socket",
    "fire-backend.service",
    "fire-backup.timer",
    "fire-backup.service",
    "fire-backup-prune.timer",
    "fire-backup-prune.service",
    "fire-publication-build.socket",
    "fire-publication-build.timer",
    "fire-publication-build.service",
    "fire-publication-delivery.service",
    "fire-publication-worker.timer",
    "fire-publication-worker.service",
    "fire-publication-maintenance.timer",
    "fire-publication-maintenance.service",
    "fire-import-staging-maintenance.timer",
    "fire-import-staging-maintenance.service",
    "fire-temporary-assignment-expiry.timer",
    "fire-temporary-assignment-expiry.service",
    "fire-stale-installation.timer",
    "fire-stale-installation.service",
    "fire-report-expiry.timer",
    "fire-report-expiry.service",
    "fire-privacy-delivery.timer",
    "fire-feedback.timer",
    "fire-privacy-delivery.service",
    "fire-feedback.service",
)
OWNERSHIP = {
    "REFERENCE_DATA_ACCEPTED_ROOT": ("fire_backend", "fire_document_readers"),
    "PUBLICATION_ARTIFACT_ROOT": ("fire_publication", "fire_nginx"),
}


def confirm(explanation, word):
    print(explanation)
    return input(f"Enter {word} to continue, or press Enter to cancel: ").strip() == word


def rooted(root, path):
    return root / path.relative_to("/")


def check_tree(path):
    if path.resolve(strict=True) != path or not path.is_dir():
        raise BackupError("Restored file storage is missing or unsafe.")
    for base, directories, files in os.walk(path, followlinks=False):
        for name in directories + files:
            details = (Path(base) / name).lstat()
            if stat.S_ISLNK(details.st_mode) or not (
                stat.S_ISDIR(details.st_mode) or stat.S_ISREG(details.st_mode)
            ):
                raise BackupError(
                    "A restored storage tree contains a symbolic link or special file."
                )


def pg_postgres(label, *args, **kwargs):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    return run(label, "runuser", "-u", "postgres", "--", *args, env=env, **kwargs)


def pg_sql(port, database, sql):
    return pg_postgres(
        "PostgreSQL check or transition",
        "psql",
        "-XAtw",
        "-v",
        "ON_ERROR_STOP=1",
        "-p",
        port,
        "-d",
        database,
        "-c",
        sql,
    ).strip()


def restore_db(dump, *, port, database, host=None):
    connection = ("-h", host) if host else ()
    with dump.open("rb") as source:
        pg_postgres(
            "Database restoration",
            "pg_restore",
            "--single-transaction",
            "--exit-on-error",
            "--no-password",
            "--no-tablespaces",
            *connection,
            "-p",
            port,
            "-d",
            database,
            stdin=source,
        )


def stop_isolated_database(pg_ctl, data):
    if not (data / "postmaster.pid").exists():
        return
    try:
        pg_postgres("Isolated database shutdown", pg_ctl, "stop", "-w", "-m", "fast", "-D", data)
    except BackupCommandError:
        try:
            pg_postgres("Isolated database status", pg_ctl, "status", "-D", data)
        except BackupCommandError as status:
            if (
                status.returncode == 3
            ):  # PostgreSQL reports no server running for this data directory.
                return
        raise


@contextmanager
def isolated_postgres(major):
    executables = Path(f"/usr/lib/postgresql/{major}/bin")
    workspace = ISOLATED_ROOT
    postgres = pwd.getpwnam("postgres")
    data = workspace / "data"
    if workspace.exists() or workspace.is_symlink():
        details = workspace.lstat()
        if (
            not stat.S_ISDIR(details.st_mode)
            or details.st_uid != postgres.pw_uid
            or stat.S_IMODE(details.st_mode) != 0o700
        ):
            raise BackupError("Abandoned isolated PostgreSQL storage is unsafe.")
        stop_isolated_database(executables / "pg_ctl", data)
        shutil.rmtree(workspace)
    workspace.mkdir(mode=0o700)
    os.chown(workspace, postgres.pw_uid, postgres.pw_gid)
    try:
        pg_postgres(
            "Isolated database initialization",
            executables / "initdb",
            "-D",
            data,
            "--auth-local=trust",
            "--auth-host=reject",
            "--locale=C.utf8",
            "--encoding=UTF8",
            "--no-instructions",
        )
        # No TCP socket and a private Unix socket directory.
        pg_postgres(
            "Isolated database startup",
            executables / "pg_ctl",
            "start",
            "-w",
            "-D",
            data,
            "-l",
            workspace / "postgres.log",
            "-o",
            f"-c listen_addresses='' -k {workspace}",
        )
        roles = ";".join(f"CREATE ROLE {role} LOGIN" for role in DB_ROLES)
        pg_postgres(
            "Isolated role initialization",
            "psql",
            "-Xw",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            workspace,
            "-d",
            "postgres",
            "-c",
            roles,
        )
        pg_postgres(
            "Isolated database creation",
            "createdb",
            "-w",
            "-h",
            workspace,
            "-O",
            "database_owner",
            PRODUCTION_DB,
        )
        yield workspace
    finally:
        stop_isolated_database(executables / "pg_ctl", data)
        shutil.rmtree(workspace)


def manage(release, env, command, *args):
    try:
        return run(
            f"Django {command}",
            release / "venv/bin/python",
            release / "manage.py",
            command,
            *args,
            env={**env, "DJANGO_SETTINGS_MODULE": "config.settings.production"},
        )
    except BackupCommandError as error:
        if command != "verify_firedash_recovery":
            raise
        raise BackupError(FAILURE_MESSAGES.get(error.returncode, UNKNOWN_FAILURE)) from None
    except (OSError, UnicodeError):
        if command != "verify_firedash_recovery":
            raise
        raise BackupError(UNKNOWN_FAILURE) from None


def recovery_environment(runtime, source, paths, credentials, *, socket=None, workspace=None):
    env = runtime.copy()
    # Tablet credential hashes require the original Django secret. Preserve
    # the prepared target's DB password, hostname, mail proxy and other settings.
    env.update(
        {
            key: source.get(key, "feedback-1" if key == "FEEDBACK_ACTIVE_KEY" else "1")
            for key in KEY_SELECTORS
        }
    )
    env["DJANGO_SECRET_KEY"] = source["DJANGO_SECRET_KEY"]
    env.update({key: str(paths[key]) for key in ROOTS})
    env.update({key: str(credentials / filename) for key, filename in KEY_PATHS.items()})
    if socket and workspace:
        env.update(
            {
                "POSTGRES_HOST": str(socket),
                "POSTGRES_PORT": "5432",
                "PUBLICATION_ARTIFACT_TEMP_ROOT": str(paths["PUBLICATION_ARTIFACT_ROOT"] / ".tmp"),
                "REPORT_TRANSFER_ROOT": str(workspace / "excluded-reports"),
                "INGESTION_STAGING_ROOT": str(workspace / "excluded-imports"),
            }
        )
    return env


def guard_paths():
    return [Path("/etc/systemd/system") / f"{unit}.d" / GUARD_NAME for unit in UNITS]


def present(path):
    return path.exists() or path.is_symlink()


def guard_content(path, marker):
    unit = path.parent.name.removesuffix(".d")
    permissions: tuple[Path, ...]
    if path == marker:
        permissions = (RELEASE_PERMISSION,)
    elif unit in BACKEND_UNITS:
        permissions = (APPLICATION_PERMISSION, PRIVATE_PERMISSION)
    elif unit.startswith("fire-publication-worker."):
        permissions = ()  # Retired worker, deliberately disabled by activate_timers.
    else:
        permissions = (APPLICATION_PERMISSION,)
    if not permissions:
        return f"[Unit]\nConditionPathExists=!{marker}\n".encode()
    return (
        f"[Unit]\nConditionPathExists=|!{marker}\n"
        + "".join(f"ConditionPathExists=|{permission}\n" for permission in permissions)
    ).encode()


def read_guard(path, marker):
    unique_tree(path.parent)
    if present(path):
        regular_file(path, allowed=0o644)
        content = path.read_bytes()
        legacy = (LEGACY_GUARD, LEGACY_INGRESS_GUARD) if path == marker else (LEGACY_GUARD,)
        if content != guard_content(path, marker) and content not in legacy:
            raise BackupError("A conflicting recovery unit drop-in needs administrator review.")
        return content
    return None


def maintenance_pending():
    marker, *others = guard_paths()
    if present(marker):
        return True
    try:
        return any(read_guard(path, marker) == LEGACY_GUARD for path in others)
    except (BackupError, OSError):
        return True


def systemctl(*args):
    return run("Systemd service control", "systemctl", *args)


def condition_overrides(text):
    lines = (line.strip() for line in text.splitlines())
    settings = "\n".join(line for line in lines if line and not line.startswith(("#", ";")))
    # systemd continues lines across comments. Additional triggers could satisfy
    # the guard's OR group, and an empty condition can reset the whole list.
    return Counter(
        re.findall(r"^Condition\w+[ \t]*=[ \t]*(\|[^\n]*|$)", settings.replace("\\\n", " "), re.M)
    )


def verify_guard_configuration(paths):
    expected: Counter[str] = Counter()
    for path in paths:
        expected.update(condition_overrides(guard_content(path, paths[0]).decode()))
    if condition_overrides(systemctl("cat", "--", *UNITS)) != expected:
        raise BackupError("Conflicting systemd unit conditions need administrator review.")


def remove_guard(path, marker):
    if read_guard(path, marker) != guard_content(path, marker):
        raise BackupError("A recovery unit drop-in changed during maintenance.")
    path.unlink()
    tls.sync_directory(path.parent)


def systemd_helper(release, label, action, *args):
    return run(
        label,
        "bash",
        "-c",
        'set -Eeuo pipefail; source "$1"; shift; "$@"',
        "recovery",
        release / "deploy/lib/systemd.sh",
        action,
        *args,
    )


def revoke_permissions():
    for path in (RELEASE_PERMISSION, APPLICATION_PERMISSION, PRIVATE_PERMISSION):
        path.unlink(missing_ok=True)


def remove_runtime_probe():
    unique_tree(RUNTIME_PROBE.parent)
    if present(RUNTIME_PROBE):
        regular_file(RUNTIME_PROBE, allowed=0o644)
        if RUNTIME_PROBE.read_bytes() != RUNTIME_PROBE_CONTENT:
            raise BackupError("A conflicting recovery health check drop-in needs review.")
        RUNTIME_PROBE.unlink()
        return True
    return False


def enter_maintenance(release):
    revoke_permissions()
    paths = guard_paths()
    marker = paths[0]
    previous = {path: read_guard(path, marker) for path in paths}
    # Install the ingress drop-in first. It also acts as the shared hold marker.
    for path in paths:
        expected = guard_content(path, marker)
        if previous[path] != expected:
            path.parent.mkdir(mode=0o755, exist_ok=True)
            tls.atomic(path, expected, 0o644, exclusive=previous[path] is None)
            if path == marker:
                tls.sync_directory(path.parent.parent)
    tls.sync_directory(marker.parent.parent)
    systemctl("daemon-reload")
    systemctl("stop", "nginx.service")
    systemd_helper(release, "Installer service quiescence", "quiesce")
    verify_guard_configuration(paths)
    if remove_runtime_probe():
        systemctl("daemon-reload")


def reconcile_maintenance(release):
    if maintenance_pending():
        enter_maintenance(release)
        return
    revoke_permissions()
    marker, *others = guard_paths()
    changed = remove_runtime_probe()
    for path in others:
        if present(path):
            remove_guard(path, marker)
            changed = True
    if changed:
        systemctl("daemon-reload")


def health_probe(release, runtime, *, isolated=False):
    host = urlsplit(runtime["FIREDASH_PUBLIC_ORIGIN"]).hostname
    if not host:
        raise BackupError("The target public origin is invalid.")
    systemd_helper(
        release,
        "Isolated application liveness/readiness" if isolated else "HTTPS liveness/readiness",
        "health_probe",
        host,
        "/run/fire-backend/gunicorn.sock" if isolated else "",
    )


def verify_running_application(release, runtime):
    RUNTIME_PROBE.parent.mkdir(mode=0o755, exist_ok=True)
    unique_tree(RUNTIME_PROBE.parent)
    remove_runtime_probe()
    tls.atomic(RUNTIME_PROBE, RUNTIME_PROBE_CONTENT, 0o644, exclusive=True)
    try:
        systemctl("daemon-reload")
        verify_guard_configuration(guard_paths())
        tls.atomic(PRIVATE_PERMISSION, b"", 0o600, exclusive=True)
        # ExecStartPre uses the web service's actual user, configuration,
        # systemd credentials and sandbox. Nothing starts Nginx or workers.
        systemctl("start", *BACKEND_UNITS)
        health_probe(release, runtime, isolated=True)
        for unit in BACKEND_UNITS:
            systemctl("is-active", "--quiet", unit)
    finally:
        PRIVATE_PERMISSION.unlink(missing_ok=True)
        systemctl("stop", *BACKEND_UNITS)
        remove_runtime_probe()
        systemctl("daemon-reload")


def release_services(release, runtime, *, backup_configured):
    marker, *others = guard_paths()
    try:
        if any(
            present(path)
            for path in (
                PRIVATE_PERMISSION,
                APPLICATION_PERMISSION,
                RELEASE_PERMISSION,
                RUNTIME_PROBE,
            )
        ):
            raise BackupError("Reconcile the previous recovery verification before release.")
        for path in (marker, *others):
            if read_guard(path, marker) != guard_content(path, marker):
                raise BackupError("A required recovery unit drop-in is missing or changed.")
        verify_guard_configuration([marker, *others])
        tls.atomic(APPLICATION_PERMISSION, b"", 0o600, exclusive=True)
        systemd_helper(release, "Installer socket activation", "activate_socket")
        systemd_helper(release, "Installer timer activation", "activate_timers", "recovery")
        required: tuple[str, ...] = (
            "fire-backend.socket",
            "fire-publication-build.socket",
            "fire-pdf-sanitizer-broker.socket",
            "fire-publication-delivery.service",
            *REQUIRED_TIMERS,
        )
        if backup_configured:
            required += ("fire-backup.timer", "fire-backup-prune.timer")
        for unit in required:
            systemctl("is-active", "--quiet", unit)
        # Keep ingress closed until the required sockets, services and timers are active.
        tls.atomic(RELEASE_PERMISSION, b"", 0o600, exclusive=True)
        systemctl("start", "nginx.service")
        health_probe(release, runtime)
        for unit in ("nginx.service", "fire-backend.service"):
            systemctl("is-active", "--quiet", unit)
        # This unlink and directory sync commit release for every guarded unit.
        # Loaded and on-disk drop-ins all allow normal activation without the marker.
        remove_guard(marker, marker)
    except BaseException:
        enter_maintenance(release)
        raise
    revoke_permissions()
    for path in others:
        remove_guard(path, marker)
    systemctl("daemon-reload")


def replacement_workspace(target):
    return target.with_name(f".{target.name}.firedash-recovery")


def provision_tree(source, target, owner, group):
    """Replace one configured tree while all readers and writers are stopped."""
    uid = pwd.getpwnam(owner).pw_uid
    gid = grp.getgrnam(group).gr_gid
    # This sibling is on the target filesystem, including for configured roots.
    work = replacement_workspace(target)
    if work.exists() or work.is_symlink():
        validate_credential_metadata(work, directory=True)
        shutil.rmtree(work)
    work.mkdir(mode=0o700)
    try:
        prepared = work / "new"
        shutil.copytree(source, prepared)
        for directory, _, filenames in os.walk(prepared):
            os.chown(directory, uid, gid)
            os.chmod(directory, stat.S_ISGID | 0o750)
            for name in filenames:
                path = Path(directory) / name
                os.chown(path, uid, gid)
                os.chmod(path, 0o640)
                with path.open("rb") as file:
                    os.fsync(file.fileno())
        for directory, _, _ in os.walk(prepared, topdown=False):
            tls.sync_directory(Path(directory))
        if target.exists():
            target.rename(work / "retired")
        prepared.rename(target)
        tls.sync_directory(target.parent)
    finally:
        shutil.rmtree(work)


def validate_transient(path):
    info = unique_tree(path).lstat()
    owner = pwd.getpwnam("fire_backend").pw_uid
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & 0o027:
        raise BackupError(
            "Prepare private application-owned report and import staging directories."
        )


def empty_transient(path):
    validate_transient(path)
    for item in path.iterdir():
        if item.is_dir() and not item.is_symlink():
            shutil.rmtree(item)
        else:
            item.unlink()
    tls.sync_directory(path)


def list_recovery_points(backup, release):
    points = []
    for snapshot in backup.completed():
        tags = snapshot["tags"]
        release_ids = [tag.removeprefix(RELEASE_TAG) for tag in tags if tag.startswith(RELEASE_TAG)]
        majors = [tag.removeprefix(POSTGRES_TAG) for tag in tags if tag.startswith(POSTGRES_TAG)]
        host = snapshot["hostname"]
        if (
            len(release_ids) != 1
            or not RELEASE_ID.fullmatch(release_ids[0])
            or len(majors) != 1
            or not re.fullmatch(r"[0-9]{2}", majors[0])
            or not INSTALLATION.fullmatch(host)
        ):
            print("A combined snapshot is unavailable because its compatibility tags are invalid.")
            continue
        compatible = release_ids[0] == release.name
        stamp = snapshot_time(snapshot)
        age = datetime.now(UTC) - stamp
        if compatible:
            points.append(snapshot)
        choice = str(len(points)) if compatible else "unavailable"
        compatibility = "ready for validation" if compatible else "requires matching release"
        print(
            f"{choice}  {snapshot['id'][:12]}  {stamp.isoformat()}  age {age}  {host}  "
            f"release {release_ids[0]}  PostgreSQL {majors[0]}  "
            f"combined, backup complete, {compatibility}"
        )
    return points


def restore_selected(backup, snapshot, meta, restored):
    # Only the known durable source trees and explicitly named configuration
    # and credential files are admitted, even if a repository contains more.
    if set(meta["roots"]) != set(ROOTS):
        raise BackupError("Recovery metadata lacks the approved storage inventory.")
    source_roots, _ = storage_roots(meta["roots"])
    known = [
        backup.staging / "database.dump",
        backup.staging / "recovery.json",
        *(backup.etc / name for name in (*CONFIGS, OPTIONAL_CONFIG)),
        *(backup.etc / "credentials" / name for name in CREDENTIALS),
        *source_roots.values(),
    ]
    if any(path not in {str(p) for p in known} for path in snapshot["paths"]):
        raise BackupError("Snapshot contains an unexpected set of recovery roots.")
    backup.restic(
        "Isolated file restoration",
        "restore",
        snapshot["id"],
        "--verify",
        "--target",
        restored,
        *(arg for path in known for arg in ("--include", str(path))),
    )
    check_tree(restored)
    dump = rooted(restored, backup.staging / "database.dump")
    regular_file(dump, allowed=0o600)
    config = rooted(restored, backup.etc)
    for name in CONFIGS:
        regular_file(config / name)
    credentials = config / "credentials"
    for name in CREDENTIALS:
        validate_credential_metadata(credentials / name)
    source = read(config / "fire-backend.env")
    source_install = read(config / "install.conf")
    target_install = read(backup.etc / "install.conf")
    if any("FIREDASH_MIGRATION_ID" in v for v in (source_install, target_install)):
        configuration.validate_install(source_install)
        expected = {
            "previous_origin": source_install.get("FIREDASH_PREVIOUS_ORIGIN"),
            "new_origin": source_install.get("FIREDASH_BASE_URL"),
            "migration_id": source_install.get("FIREDASH_MIGRATION_ID"),
        }
        announcement = backup.etc / configuration.MIGRATION_ANNOUNCEMENT
        runtime = read(backup.etc / "fire-backend.env")
        if (
            not all(expected.values())
            or announcement.is_symlink()
            or json.loads(announcement.read_bytes()) != expected
            or any(
                source_install.get(k) != target_install.get(k)
                for k in (*configuration.MIGRATION_KEYS, "FIREDASH_BASE_URL")
            )
            or any(
                source.get(k) != runtime.get(k)
                for k in (
                    "FIREDASH_PUBLIC_ORIGIN",
                    "DJANGO_ALLOWED_HOSTS",
                    "DJANGO_CSRF_TRUSTED_ORIGINS",
                )
            )
        ):
            raise BackupError(
                "Reconcile both origins, announcement and migration ID before recovery."
            )
    if storage_roots(source)[0] != source_roots:
        raise BackupError("Restored configuration does not match the snapshot storage inventory.")
    paths = {name: rooted(restored, path) for name, path in source_roots.items()}
    for path in paths.values():
        check_tree(path)
    return dump, source, credentials, paths


def takeover_path_locations(path):
    locations = path_locations(path)
    current = Path("/")
    pending = deque((Path.cwd() / path).parts[1:])
    links = 0
    while pending:
        part = pending.popleft()
        if part == "..":
            locations.add(current)
            current = current.parent
            continue
        candidate = current / part
        if candidate.is_symlink():
            # An intermediate link can be deleted by takeover even if both
            # the configured path and the final target are outside its trees.
            locations.add(candidate)
            links += 1
            if links > 40:
                raise BackupError("Resolve ambiguous independent credential or repository links.")
            link = candidate.readlink()
            if link.is_absolute():
                current = Path("/")
                pending.extendleft(reversed(link.parts[1:]))
            else:
                pending.extendleft(reversed(link.parts))
        else:
            current = candidate
    return locations


def target_config(backup):
    for name in CONFIGS:
        regular_file(backup.etc / name)
    runtime = read(backup.etc / "fire-backend.env")
    if (
        runtime.get("POSTGRES_DB") != PRODUCTION_DB
        or runtime.get("POSTGRES_HOST") != "127.0.0.1"
        or runtime.get("POSTGRES_USER") != "application_runtime"
    ):
        raise BackupError("Prepare the target using the supported local PostgreSQL deployment.")
    port = postgres_port(runtime.get("POSTGRES_PORT", "5432"))
    cred_dir = backup.etc / "credentials"
    validate_credential_metadata(cred_dir, directory=True)
    for name in ("database-owner-password", "backup-role-password"):
        validate_credential_metadata(cred_dir / name)
    if any(runtime.get(key) for key in KEY_PATHS) or runtime.get("SECRET_KEY_FALLBACKS"):
        raise BackupError("Reconcile custom credential overrides before recovery.")
    roots, _ = storage_roots(runtime)
    if any(path.is_mount() for path in roots.values()):
        raise BackupError(
            "Mount durable storage at its parent so recovery can replace the dataset directories."
        )
    replaced = [ISOLATED_ROOT, RESTORE_ROOT / "assistant", *roots.values()]
    replaced.extend(replacement_workspace(path) for path in roots.values())
    for name in ("REPORT_TRANSFER_ROOT", "INGESTION_STAGING_ROOT"):
        path = Path(runtime.get(name, EXCLUDED_ROOTS[name]))
        validate_transient(path)
        if any(path.is_relative_to(root) or root.is_relative_to(path) for root in roots.values()):
            raise BackupError(
                "Temporary staging and durable storage must be separated for takeover."
            )
        replaced.append(path)
    if any(
        location.is_relative_to(tree)
        for path in set(backup.independent_paths())
        for location in takeover_path_locations(path)
        for tree in replaced
    ):
        raise BackupError(
            "An independent backup or TLS credential overlaps a recovery tree. "
            "Move or reprovision the affected configuration outside the managed recovery trees."
        )
    repository = backup.local_repository_path()
    if repository is not None:
        locations = takeover_path_locations(repository)
        if any(location.is_relative_to(tree) for location in locations for tree in replaced) or any(
            tree.is_relative_to(location)
            for location in path_locations(repository)
            for tree in replaced
        ):
            raise BackupError(
                "Local Restic repository storage overlaps a recovery tree. "
                "Place the repository outside the managed recovery trees before takeover."
            )
    return runtime, port


def check_capacity(backup, snapshot, meta, runtime, port):
    try:
        pg_dir = Path(pg_sql(port, "postgres", "SHOW data_directory"))
    except BackupError:
        pg_dir = ISOLATED_ROOT.parent
    stats = json.loads(backup.restic("Restored size estimate", "stats", "--json", snapshot["id"]))
    size = int(stats["total_size"])
    targets = storage_roots(runtime)[0]
    # Check every implicated filesystem, including repeated copies on a shared device.
    demands = [
        (RESTORE_ROOT, size),
        (Path("/var/lib/postgresql"), 2 * meta["database_bytes"]),
        (pg_dir, 2 * meta["database_bytes"]),
        (targets[next(iter(ROOTS))].parent, size),
        (targets["PUBLICATION_ARTIFACT_ROOT"].parent, size),
    ]
    require_capacity(
        demands, "Insufficient disk space for isolated restoration and protected takeover."
    )


def require_capacity(demands, message):
    devices: dict[int, tuple[Path, int]] = {}
    for path, needed in demands:
        device = path.stat().st_dev
        devices[device] = (path, needed + devices.get(device, (path, 0))[1])
    if any(
        shutil.disk_usage(path).free < needed + 64 * 1024**2 for path, needed in devices.values()
    ):
        raise BackupError(message)


def restore_candidate(dump, port):
    # Fixed private names. The database is never exposed by the installation HBA.
    pg_postgres(
        "Remove abandoned candidate", "dropdb", "-w", "-p", port, "--if-exists", CANDIDATE_DB
    )
    pg_postgres(
        "Create protected candidate",
        "createdb",
        "-w",
        "-p",
        port,
        "--template=template0",
        "--locale=C.utf8",
        "--encoding=UTF8",
        "--owner=database_owner",
        CANDIDATE_DB,
    )
    restore_db(dump, port=port, database=CANDIDATE_DB)
    pg_sql(
        port,
        "postgres",
        f"REVOKE ALL ON DATABASE {CANDIDATE_DB} FROM PUBLIC;"
        f"GRANT CONNECT ON DATABASE {CANDIDATE_DB} TO {', '.join(DB_ROLES)}",
    )
    privilege_check(port, CANDIDATE_DB)


def privilege_check(port, database):
    release = Path(__file__).resolve().parents[2]
    pg_postgres(
        "Effective database privilege validation",
        "psql",
        "-Xw",
        "-v",
        "ON_ERROR_STOP=1",
        "-p",
        port,
        "-d",
        database,
        "-f",
        release / "deploy/postgresql/verify-privileges.sql",
    )


def switch_database(port):
    # Only this exact maintenance-owned retired name can be discarded on retry.
    pg_postgres("Remove retired database", "dropdb", "-w", "-p", port, "--if-exists", RETIRED_DB)
    production_exists = (
        pg_sql(port, "postgres", "SELECT 1 FROM pg_database WHERE datname = 'fire_backend'") == "1"
    )
    retire = (
        (
            f"ALTER DATABASE {PRODUCTION_DB} RENAME TO {RETIRED_DB};"
            f"ALTER DATABASE {RETIRED_DB} WITH ALLOW_CONNECTIONS false;"
        )
        if production_exists
        else ""
    )
    pg_sql(
        port,
        "postgres",
        f"BEGIN;{retire}ALTER DATABASE {CANDIDATE_DB} RENAME TO {PRODUCTION_DB};COMMIT;",
    )
    pg_postgres(
        "Remove retired database after cutover",
        "dropdb",
        "-w",
        "-p",
        port,
        "--if-exists",
        RETIRED_DB,
    )


def install_recovered_files(backup, runtime, selected_env, credentials, paths):
    target_roots = storage_roots(runtime)[0]
    for name, target in target_roots.items():
        provision_tree(paths[name], target, *OWNERSHIP[name])
    temporary = Path(
        runtime.get(
            "PUBLICATION_ARTIFACT_TEMP_ROOT",
            str(target_roots["PUBLICATION_ARTIFACT_ROOT"] / ".tmp"),
        )
    )
    temporary.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chown(
        temporary, pwd.getpwnam("fire_publication").pw_uid, grp.getgrnam("fire_publication").gr_gid
    )
    os.chmod(temporary, 0o700)

    cred_dest = backup.etc / "credentials"
    validate_credential_metadata(cred_dest, directory=True)
    for name in CREDENTIALS:
        tls.atomic(cred_dest / name, (credentials / name).read_bytes(), 0o600)
    runtime = {
        **runtime,
        **{key: selected_env[key] for key in (*KEY_SELECTORS, "DJANGO_SECRET_KEY")},
    }
    rendered = "".join(f"{key}={value}\n" for key, value in runtime.items())
    tls.atomic(
        backup.etc / "fire-backend.env",
        rendered.encode("ascii"),
        0o640,
        group=grp.getgrnam("fire_backend").gr_gid,
    )
    for key in ("REPORT_TRANSFER_ROOT", "INGESTION_STAGING_ROOT"):
        empty_transient(Path(runtime.get(key, EXCLUDED_ROOTS[key])))
    return recovery_environment(runtime, runtime, target_roots, cred_dest)


def verify_runtime_storage(env):
    for setting, user, access in (
        ("REFERENCE_DATA_ACCEPTED_ROOT", "fire_backend", "-w"),
        ("REFERENCE_DATA_ACCEPTED_ROOT", "fire_publication", "-x"),
        ("PUBLICATION_ARTIFACT_ROOT", "fire_publication", "-w"),
        ("PUBLICATION_ARTIFACT_ROOT", "www-data", "-x"),
        ("REPORT_TRANSFER_ROOT", "fire_backend", "-w"),
        ("INGESTION_STAGING_ROOT", "fire_backend", "-w"),
    ):
        fallback = EXCLUDED_ROOTS.get(setting)
        path = env.get(setting, fallback)
        run(
            "Restored storage permissions",
            "runuser",
            "-u",
            user,
            "--",
            "/usr/bin/test",
            access,
            path,
        )
        if access == "-w":
            run(
                "Restored storage traversal",
                "runuser",
                "-u",
                user,
                "--",
                "/usr/bin/test",
                "-x",
                path,
            )


def legacy_transition(backup, snapshot):
    if COMPLETE not in snapshot["tags"] or snapshot["hostname"] != backup.host:
        raise BackupError("Validate this installation's own combined point before legacy deletion.")
    legacy_host = backup.config.get("BACKUP_LEGACY_HOST", backup.host)
    if not INSTALLATION.fullmatch(legacy_host):
        raise BackupError("BACKUP_LEGACY_HOST is invalid.")
    snapshots = backup.snapshots("--host", legacy_host, "--tag", "firedash")
    cutoff = datetime.now(UTC) - timedelta(days=7)
    legacy = [
        s
        for s in snapshots
        if snapshot_time(s) <= cutoff
        and len(s["paths"]) == 1
        and legacy_application_path(s["paths"][0], set(s["tags"]))
    ]
    for s in legacy:
        print(f"Legacy snapshot {s['id'][:12]}  {snapshot_time(s).isoformat()}  {legacy_host}")
    if legacy and confirm(
        f"Forget {len(legacy)} identified legacy points older than seven days. "
        "Daily pruning later reclaims unreferenced encrypted storage.",
        "FORGET LEGACY",
    ):
        backup.forget([s["id"] for s in legacy])


def legacy_application_path(path, tags):
    choices = {
        "/var/lib/fire-backend/fire-plans": "fire-plans",
        "/var/lib/fire-backend/publications": "publications",
        "/etc/fire-backend/credentials": "credentials",
    }
    expected = choices.get(path)
    if expected:
        return tags == {"firedash", expected}
    match = re.fullmatch(
        r"/var/lib/fire-backend/backup-staging/postgresql-(\d{8}T\d{6}Z)\.dump", path
    )
    return bool(match and tags == {"firedash", "database", match[1]})


@contextmanager
def isolated_files():
    workspace = RESTORE_ROOT / "assistant"
    if workspace.exists() or workspace.is_symlink():
        validate_credential_metadata(workspace, directory=True)
        shutil.rmtree(workspace)
    workspace.mkdir(mode=0o700)
    try:
        yield workspace
    finally:
        shutil.rmtree(workspace)


def verify_target_database(port, major):
    # The administrative socket and the application TCP endpoint must belong
    # to the same cluster under the supported single-address deployment.
    query = "SELECT current_setting('server_version_num'), current_setting('listen_addresses')"
    try:
        version, address = pg_sql(port, "postgres", query).split("|")
    except BackupError:
        if not confirm(
            "Production PostgreSQL is unavailable. Start the local PostgreSQL service "
            "before any production data is replaced.",
            "START POSTGRESQL",
        ):
            raise BackupError("Production PostgreSQL must be reachable for takeover.") from None
        systemctl("start", "postgresql.service")
        version, address = pg_sql(port, "postgres", query).split("|")
    if int(version) // 10000 != major:
        raise BackupError("Production PostgreSQL must match the validated PostgreSQL major.")
    if address != "127.0.0.1":
        raise BackupError("Prepare PostgreSQL with the supported local loopback binding.")
    names = pg_sql(
        port,
        "postgres",
        "SELECT rolname FROM pg_roles WHERE rolname IN "
        "('database_owner', 'application_runtime', 'backup_role')",
    )
    if set(names.splitlines()) != set(DB_ROLES):
        raise BackupError("Prepare the deployment database roles on the target host.")
    if (
        pg_sql(port, "postgres", "SELECT 1 FROM pg_available_extensions WHERE name = 'postgis'")
        != "1"
    ):
        raise BackupError("Install PostGIS for the production PostgreSQL version before takeover.")


def validate_recovery_point(backup, release, snapshot, meta, runtime, workspace):
    if (
        meta["release"] != release.name
        or f"{RELEASE_TAG}{meta['release']}" not in snapshot["tags"]
        or f"{POSTGRES_TAG}{meta['postgres_major']}" not in snapshot["tags"]
    ):
        raise BackupError("Recovery metadata does not match the listed compatibility.")
    restored = workspace / "files"
    restored.mkdir(mode=0o700)
    dump, source, credentials, paths = restore_selected(backup, snapshot, meta, restored)
    if source.get("FIREDASH_PUBLIC_ORIGIN") != runtime.get("FIREDASH_PUBLIC_ORIGIN"):
        raise BackupError("Prepare the target for the snapshot's original public origin.")
    with isolated_postgres(meta["postgres_major"]) as socket_dir:
        restore_db(dump, port="5432", database=PRODUCTION_DB, host=socket_dir)
        print("Validate the restored schema, files, keys and database privileges.", flush=True)
        pg_postgres(
            "Isolated database privileges",
            "psql",
            "-Xw",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            socket_dir,
            "-d",
            PRODUCTION_DB,
            "-f",
            release / "deploy/postgresql/verify-privileges.sql",
        )
        isolated_env = recovery_environment(
            runtime, source, paths, credentials, socket=socket_dir, workspace=workspace
        )
        manage(release, isolated_env, "verify_firedash_recovery")
    return dump, isolated_env, credentials, paths


def validate_rollback(backup, release, runtime, port, workspace):
    # Called only against a quiesced target before changing its data.
    connection = backup.database_connection()
    expected = DatabaseConnection(
        runtime["POSTGRES_HOST"], port, runtime["POSTGRES_DB"], "backup_role"
    )
    if connection != expected:
        raise BackupError(
            "The backup database host, port, database or role does not match the prepared "
            "production rollback source. Check the local endpoint and backup_role configuration."
        )
    rollback = backup.create(recovery=True, connection=connection)
    if rollback is None:
        raise BackupError("No rollback snapshot was created.")
    meta = backup.metadata(rollback)
    check_capacity(backup, rollback, meta, runtime, port)
    rollback_files = workspace / "rollback"
    rollback_files.mkdir(mode=0o700)
    try:
        validate_recovery_point(backup, release, rollback, meta, runtime, rollback_files)
    finally:
        shutil.rmtree(rollback_files)
    print(f"Validated rollback snapshot {rollback['id']}.")


def confirm_without_rollback():
    return confirm(
        "There is no validated rollback point for the current target. Continuing may discard "
        "the only usable copy. Cancel to leave the existing database and files intact in "
        "maintenance, or choose to proceed with the selected recovery point.",
        "CONTINUE WITHOUT VALIDATED ROLLBACK",
    )


def review_authorizations(release, env):
    # Inherit the interactive terminal. Never capture the private access review
    # or put credentials entered by the operator on a command line.
    try:
        run(
            "Restored authorization review",
            release / "venv/bin/python",
            release / "manage.py",
            "review_firedash_recovery",
            "--quiesced",
            env={**env, "DJANGO_SETTINGS_MODULE": "config.settings.production"},
            interactive=True,
        )
    except BackupCommandError:
        return False
    return True


def wizard(backup):
    release = backup.release.resolve(strict=True)
    print("Step 1 of 10. Select an encrypted recovery point, or press Enter to cancel.")
    points = list_recovery_points(backup, release)
    if not points:
        raise BackupError(
            "No compatible combined point. Prepare the matching release and repository."
        )
    selected = input("Recovery point number: ").strip()
    if not selected:
        return
    if not selected.isdecimal() or not 1 <= int(selected) <= len(points):
        raise BackupError("Select one of the displayed recovery point numbers.")
    snapshot = points[int(selected) - 1]
    meta = backup.metadata(snapshot)

    print("Step 2 of 10. Check the prepared host, repository, release and PostgreSQL.")
    runtime, port = target_config(backup)
    validate_credential_metadata(RESTORE_ROOT, directory=True)
    major = meta["postgres_major"]
    if not (Path(f"/usr/lib/postgresql/{major}/bin/initdb")).is_file():
        raise BackupError("Install the target PostgreSQL server tools before continuing.")
    check_capacity(backup, snapshot, meta, runtime, port)
    if not confirm(
        "Restore into private staging and an isolated PostgreSQL server. Production is unchanged.",
        "VALIDATE",
    ):
        return
    with isolated_files() as workspace:
        print("Steps 3 and 4 of 10. Restore and validate the selected point in isolation.")
        dump, isolated_env, credentials, paths = validate_recovery_point(
            backup, release, snapshot, meta, runtime, workspace
        )
        print("Isolated validation complete.")
        action = input(
            "Enter TAKEOVER, LEGACY for approved legacy cleanup, or Enter to exit: "
        ).strip()
        if action == "LEGACY":
            legacy_transition(backup, snapshot)
            return
        if action != "TAKEOVER":
            print("Production was unchanged.")
            return

        print("Step 5 of 10. Confirm production replacement and rollback preparation.")
        # pg_dump's database snapshot is taken after this lower-bound timestamp.
        since = meta["started_at"]
        print(
            f"Selected {snapshot['id'][:12]} from {meta['installation']} at {since}. "
            f"Target {backup.host}, age {datetime.now(UTC) - datetime.fromisoformat(since)}."
        )
        if not confirm(
            "Public ingress and workers will stop. This replaces the production database, "
            "durable files and application keys. Report and import staging files will be removed. "
            "Later withdrawals, offboardings and other changes may be lost. "
            "The assistant will first attempt an encrypted rollback backup.",
            "REPLACE PRODUCTION",
        ):
            return
        pending = maintenance_pending()
        enter_maintenance(release)
        verify_target_database(port, major)
        if pending:
            if not confirm(
                "Recovery maintenance is already active and the target may be partially restored. "
                "The assistant will use the selected validated point and cannot validate a new "
                "rollback point of the interrupted target.",
                "CONTINUE IN MAINTENANCE",
            ):
                return
        else:
            try:
                validate_rollback(backup, release, runtime, port, workspace)
            except BackupError as error:
                print(f"Rollback creation or isolated validation failed. {error}")
                if not confirm_without_rollback():
                    return
            except (OSError, ConfigurationError, KeyError, ValueError, TypeError):
                print("Rollback validation failed. Check protected prerequisites and storage.")
                if not confirm_without_rollback():
                    return

        print("Step 6 of 10. Activate the validated data while ingress and workers stay blocked.")
        restore_candidate(dump, port)
        live_env = install_recovered_files(backup, runtime, isolated_env, credentials, paths)
        switch_database(port)

        print(
            "Step 7 of 10. Invalidate restored credentials and reconcile excluded temporary data."
        )
        summary = manage(release, live_env, "prepare_firedash_recovery", "--quiesced")
        # Never echo arbitrary management command output.
        disabled = re.search(r"^Member portals disabled: ([0-9]+)\.", summary, re.MULTILINE)
        if not disabled:
            raise BackupError("Missing recovery portal reconciliation summary.")
        print(
            f"Member portals disabled: {disabled[1]}. "
            "Department administrators must review and explicitly reactivate them."
        )
        manage(release, live_env, "cleanup_orphan_artifacts")
        manage(release, live_env, "cleanup_signed_manifests")
        manage(release, live_env, "reconcile_library_storage")

        print("Step 8 of 10. Run Django, PostgreSQL, storage and ingress configuration checks.")
        manage(release, live_env, "check", "--deploy")
        manage(release, live_env, "verify_firedash_recovery")
        privilege_check(port, PRODUCTION_DB)
        verify_runtime_storage(live_env)
        run("Nginx configuration check", "nginx", "-t")
        verify_running_application(release, live_env)

        print("Step 9 of 10. Review the data-loss window and restored authorizations.")
        print(
            f"Review the interval from {since} until takeover against authorized records. "
            "Withdrawals, refusals, offboardings and access changes after the backup may be lost. "
            "If a missing withdrawal or offboarding cannot be safely reapplied now, stop and "
            "keep the system in maintenance while organizing the correction. Reapply verified "
            "operational changes through the normal authorized workflows. Ask members to "
            "confirm missing consent decisions through approved channels. The assistant does "
            "not reconstruct evidence."
        )
        if not review_authorizations(release, live_env):
            print("The access review is incomplete. Public ingress remains blocked.")
            return

        print("Step 10 of 10. Controlled public release.")
        if confirm(
            "Start approved services and timers and reopen public FireDash access.",
            "RELEASE FIREDASH",
        ):
            release_services(
                release,
                live_env,
                backup_configured=all(
                    (backup.etc / path).is_file()
                    for path in (
                        "backup.env",
                        "credentials/backup-pgpass",
                        "credentials/restic-password",
                    )
                ),
            )
            print(
                "Recovery released. Verify authorized clients and monitor worker and backup status."
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        if os.geteuid() != 0:
            raise BackupError("Run as the deployment administrator (root).")
        if not os.isatty(0) or not os.isatty(1):
            raise BackupError("Open a private interactive terminal for recovery and access review.")
        os.umask(0o077)
        signal.signal(signal.SIGTERM, stop_operation)
        signal.signal(signal.SIGHUP, stop_operation)
        with tls.renewal_lock():
            reconcile_maintenance(RELEASE)
            tls.require_migration_reconciled()
            if maintenance_pending():
                print(
                    "Recovery maintenance is active. Select the same or a rollback recovery point."
                )
            backup = Backup()
            with backup.lock():
                wizard(backup)
    except (BackupError, ConfigurationError, tls.TLSError) as error:
        print(f"FireDash recovery stopped. {error}")
        raise SystemExit(1) from None
    except BlockingIOError:
        parser.exit(
            1, "FireDash recovery stopped. The installer or another recovery holds the lock.\n"
        )
    except (OSError, EOFError, ValueError, KeyError, TypeError, KeyboardInterrupt):
        print("Recovery stopped. Check PostgreSQL, repository access and protected prerequisites.")
        raise SystemExit(1) from None
    finally:
        if maintenance_pending():
            print(
                "Public ingress and workers must stay stopped. Rerun fire-restore with the same "
                "or a validated rollback point and leave the recovery systemd overrides in place."
            )


if __name__ == "__main__":
    main()
