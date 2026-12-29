# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Guided provisioning of a new local application backup."""

import os
import re
import shutil
import signal
import socket
import sys
import tempfile
import termios
from pathlib import Path

from deploy.lib import admin_cli, backup, configuration, recovery, release_cleanup, tls

SYSTEM_PATHS = tuple(
    Path("/" + name)
    for name in (
        "etc usr proc sys dev boot run home root tmp var/tmp var/lib/postgresql var/log var/cache"
    ).split()
)
DEFAULT = "/var/backups/firedash"
TIMERS = tuple(job + ".timer" for job in admin_cli.JOBS)
present = release_cleanup.present


class SetupError(Exception):
    """Fixed operator guidance only."""


def require(condition, message):
    if not condition:
        raise SetupError(message)


def ask(tty, prompt, *, hidden=False):
    fd = tty.fileno()
    flags = termios.tcgetattr(fd)
    require(flags[3] & termios.ICANON, "Use a terminal in canonical input mode.")
    try:
        if hidden:
            private = flags.copy()
            private[3] &= ~(termios.ECHO | termios.ECHONL)
            termios.tcsetattr(fd, termios.TCSAFLUSH, private)
        os.write(fd, prompt.encode())
        line = tty.readline()
    finally:
        if hidden:
            termios.tcsetattr(fd, termios.TCSAFLUSH, flags)
            os.write(fd, b"\n")
    if not line.endswith("\n"):
        raise KeyboardInterrupt
    return line[:-1]


def confirm(tty, prompt, default=False):
    answer = ask(tty, prompt + (" [Y/n]: " if default else " [y/N]: ")).strip().lower()
    require(answer in ("", "y", "yes", "n", "no"), "Please answer yes or no. Retry setup.")
    return answer in ("y", "yes") if answer else default


def password(tty):
    print("Use a password manager. Preserve the password separately from this host.", flush=True)
    value = ask(tty, "New backup password (at least 16 characters): ", hidden=True)
    require(
        len(value) >= 16 and value.isprintable() and value == value.strip(),
        "Use at least 16 printable characters without surrounding whitespace.",
    )
    require(
        value == ask(tty, "Confirm backup password: ", hidden=True),
        "Passwords did not match. Retry setup.",
    )
    return value


def private(path):
    configuration.validate_credential_metadata(path)
    require(
        path.lstat().st_nlink == 1 and path.stat().st_size, "Review empty or linked credentials."
    )


def existing():
    config = backup.ETC / "backup.env"
    files = [backup.ETC / "credentials" / name for name in backup.BACKUP_CREDENTIAL_FILES.values()]
    if not any(present(p) for p in (config, *files)):
        require(not present(backup.ETC / "restore.env"), "Review existing recovery configuration.")
        return False
    require(
        all(present(p) for p in (config, *files)),
        "Incomplete application backup. Preserve credentials and review files before retrying.",
    )
    for path in files:
        private(path)
    backup.regular_file(config)
    require(
        config.stat().st_nlink == 1 and config.stat().st_mode & 0o400,
        "Review linked or unreadable backup configuration.",
    )
    job = backup.Backup(etc=backup.ETC)
    local = job.local_repository_path()
    if local is not None:
        require(
            local.is_absolute() and local.is_dir() and (local / "config").is_file(),
            "Review existing local repository or mount before continuing.",
        )
    job.database_connection()
    require(
        backup.INSTALLATION.fullmatch(job.config.get("BACKUP_LEGACY_HOST", job.host))
        and job.config.get("BACKUP_EXCLUSIVE_WRITER", "false") in ("true", "false"),
        "Review existing backup identity and writer declaration.",
    )
    return True


def installation():
    release = admin_cli.active()
    install = configuration.read(backup.ETC / "install.conf")
    configuration.validate_install(install)
    require(
        install and install.get("FIREDASH_LAST_SUCCESSFUL_SHA", release.name) == release.name,
        "Check the active and last successful deployment with firedash version.",
    )
    runtime = configuration.read(backup.ETC / "fire-backend.env")
    require(
        all(
            runtime.get(key) == configuration.BASELINE[key]
            for key in ("POSTGRES_DB", "POSTGRES_HOST", "POSTGRES_USER")
        )
        and not any(k.startswith(("DATABASE_", "PG")) for k in runtime),
        "Setup requires the managed local PostgreSQL installation.",
    )
    connection = backup.DatabaseConnection(
        runtime["POSTGRES_HOST"],
        backup.postgres_port(runtime.get("POSTGRES_PORT", "5432")),
        runtime["POSTGRES_DB"],
        "backup_role",
    )
    for name in (*backup.CREDENTIALS, "backup-role-password"):
        private(backup.ETC / "credentials" / name)
    configuration.validate_credential_metadata(backup.STAGING, directory=True)
    require(
        not any(present(backup.STAGING / name) for name in ("database.dump", "recovery.json")),
        "Review abandoned backup staging files before setup.",
    )
    if present(backup.STAGING / ".lock"):
        configuration.validate_credential_metadata(backup.STAGING / ".lock")
        require((backup.STAGING / ".lock").stat().st_nlink == 1, "Review backup lock.")
    for tool in ("restic", "psql", "pg_dump", "systemctl", "findmnt", "du"):
        require(shutil.which(tool), f"Missing required tool: {tool}. Check deployment packages.")
    states = admin_cli.units()
    for name in (*TIMERS, *(job + ".service" for job in admin_cli.JOBS)):
        unit = states.get(name, {})
        require(
            unit.get("LoadState") == "loaded"
            and unit.get("ActiveState") == "inactive"
            and (name not in TIMERS or unit.get("UnitFileState") == "disabled"),
            f"Check {name}. Setup requires inactive jobs and disabled timers.",
        )
    return release.name, install, runtime, connection


def repository(value, install, runtime):
    path = Path(value)
    require(
        re.fullmatch(r"/[A-Za-z0-9._/-]+", value)
        and str(path) == value
        and ".." not in path.parts
        and path.anchor == "/"
        and path != Path("/"),
        "Choose a canonical absolute local directory without spaces or traversal.",
    )
    roots, _ = backup.storage_roots(runtime)
    protected = [
        backup.ETC,
        backup.STAGING.parent,
        backup.RELEASE.parent,
        recovery.ISOLATED_ROOT,
        *roots.values(),
        *(recovery.replacement_workspace(p) for p in roots.values()),
        *(Path(runtime.get(k, v)) for k, v in backup.EXCLUDED_ROOTS.items()),
        *SYSTEM_PATHS,
    ]
    for key in ("FIREDASH_TLS_CERT_PATH", "FIREDASH_TLS_KEY_PATH", "FIREDASH_TLS_DNS_CREDENTIALS"):
        if install.get(key):
            protected.append(Path(install[key]))
    tls_config = configuration.tls_repository_config(backup.ETC)
    if present(tls_config):
        private(tls_config)
        settings = configuration.read(tls_config)
        location = settings["RESTIC_REPOSITORY"].removeprefix("local:")
        if location.startswith("/"):
            protected.append(Path(location))
        protected.extend(
            Path(settings[k]) for k in backup.TLS_BACKUP_CREDENTIAL_SETTINGS if settings.get(k)
        )
    require(
        not any(
            path.is_relative_to(p) or p.is_relative_to(path)
            for item in protected
            for p in backup.path_locations(item)
        ),
        "Choose storage separate from system, application, recovery and TLS paths.",
    )
    for parent in reversed(path.parents):
        release_cleanup.trusted_directory(parent)
    backup.unique_tree(path)
    exists = present(path)
    if exists:
        require(path.is_dir(), "Repository target must be a dedicated directory.")
        configuration.validate_credential_metadata(path, directory=True)
        require(
            not any(path.iterdir()),
            "Choose an empty dedicated directory. Repository adoption is unsupported.",
        )
    target = path if exists else path.parent
    kind, root, mount = backup.run(
        "Local filesystem check", "findmnt", "-n", "-o", "FSTYPE,FSROOT,TARGET", "-T", target
    ).split()
    require(
        kind in ("ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "overlay")
        and (root == "/" or mount == "/"),
        "Use a supported local filesystem without bind mounts.",
    )
    return path, exists


def pgpass(connection):
    secret = (
        (backup.ETC / "credentials/backup-role-password").read_bytes().decode().removesuffix("\n")
    )
    require(secret and secret.isprintable(), "Review the managed backup role credential.")
    return ":".join(
        field.replace("\\", "\\\\").replace(":", "\\:") for field in (*connection, secret)
    )


def preflight(job, target, runtime):
    print("Checking PostgreSQL backup access and free space...", flush=True)
    query = """SELECT pg_database_size(current_database()) FROM pg_roles
        WHERE rolname=current_user AND current_user='backup_role'
        AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
        AND has_table_privilege('public.organizations_department','SELECT')
        AND NOT EXISTS (SELECT FROM pg_class WHERE relnamespace='public'::regnamespace
          AND relowner='database_owner'::regrole AND relkind IN ('r','p','v','m','f','S')
          AND CASE WHEN relkind='S' THEN NOT has_sequence_privilege(oid,'SELECT')
              OR has_sequence_privilege(oid,'USAGE,UPDATE')
            ELSE NOT has_table_privilege(oid,'SELECT')
              OR has_table_privilege(oid,'INSERT,UPDATE,DELETE,TRUNCATE')
              OR has_any_column_privilege(oid,'INSERT,UPDATE') END)"""
    result = backup.run(
        "PostgreSQL backup access",
        "psql",
        "-XAt",
        "--set=ON_ERROR_STOP=1",
        *job.database_connection().arguments(),
        "-c",
        query,
        env=job.env,
    ).strip()
    require(result.isdecimal() and int(result) > 0, "Check backup_role login and read-only grants.")
    size = int(result)
    roots = backup.storage_roots(runtime)[0]
    require(all(p.is_dir() for p in roots.values()), "Check durable application directories.")
    durable = sum(
        int(backup.run("Storage size", "du", "-sb", "--", p).split()[0]) for p in roots.values()
    )
    recovery.require_capacity(
        [(job.staging, size), (target, size + durable)],
        "Insufficient free space for staging and the initial repository.",
    )


def prepare(path, value):
    with open(path, "x", encoding="utf-8", opener=backup.private_open) as stream:
        stream.write(value + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    private(path)


def publish(source, destination):
    # Link only our private, complete inode. EEXIST never replaces an operator file.
    os.link(source, destination, follow_symlinks=False)
    source.unlink()
    with release_cleanup.directory(destination.parent) as fd:
        os.fsync(fd)


def verify(job, sha):
    job.restic("Initial repository integrity", "check", "--read-data")
    job.status()
    points = job.completed(own=True)
    require(
        len(points) == 1
        and points[0]["hostname"] == job.host
        and backup.RELEASE_TAG + sha in points[0]["tags"]
        and job.metadata(points[0])["release"] == sha
        and admin_cli.active().name == sha,
        "Check initial recovery metadata and active release.",
    )


def activate():
    print("Enabling hourly backup and daily maintenance...", flush=True)
    backup.run("Timer activation", "systemctl", "enable", "--now", *TIMERS)
    states = admin_cli.units()
    for name in TIMERS:
        unit = states.get(name, {})
        require(
            unit.get("LoadState") == "loaded"
            and unit.get("UnitFileState") == "enabled"
            and unit.get("ActiveState") == "active",
            f"Check {name} with firedash status.",
        )


def provision(path, exists, install, runtime, connection, sha, identity, exclusive, secret):
    values = dict(
        BACKUP_INSTALLATION_ID=identity,
        BACKUP_PG_HOST=connection.host,
        BACKUP_PG_PORT=connection.port,
        BACKUP_PG_DATABASE=connection.database,
        BACKUP_PG_USER=connection.user,
        RESTIC_REPOSITORY=str(path),
        BACKUP_EXCLUSIVE_WRITER=str(exclusive).lower(),
    )
    phase = "Preflight failed. Check database access, storage and locks before retrying."
    try:
        with tempfile.TemporaryDirectory(dir=backup.ETC) as tmp:
            candidate = Path(tmp)
            credentials = candidate / "credentials"
            credentials.mkdir(mode=0o700)
            prepare(candidate / "backup.env", "\n".join(f"{k}={v}" for k, v in values.items()))
            prepare(credentials / "backup-pgpass", pgpass(connection))
            prepare(credentials / "restic-password", secret)
            job = backup.Backup(
                etc=backup.ETC, staging=backup.STAGING, release=backup.RELEASE, candidate=candidate
            )
            preflight(job, path if exists else path.parent, runtime)
            with job.lock():
                require(
                    repository(str(path), install, runtime) == (path, exists),
                    "Repository changed. Review before retrying.",
                )
                if not exists:
                    path.mkdir(mode=0o700)
                    configuration.validate_credential_metadata(path, directory=True)
                print("Preparing encrypted repository...", flush=True)
                phase = "Initialization incomplete. Preserve repository and credentials."
                for name in backup.BACKUP_CREDENTIAL_FILES.values():
                    publish(credentials / name, backup.ETC / "credentials" / name)
                for key, name in backup.BACKUP_CREDENTIAL_FILES.items():
                    job.env[key] = str(backup.ETC / "credentials" / name)
                job.restic("Repository initialization", "init")
                phase = (
                    "Repository initialized. Initial backup incomplete. "
                    "Preserve credentials and inspect storage."
                )
                print("Creating initial combined backup...", flush=True)
                job.create()
                phase = (
                    "Backup created but verification incomplete. "
                    "Preserve repository and credentials for review."
                )
                print("Verifying recovery metadata and reading all repository data...", flush=True)
                verify(job, sha)
                phase = (
                    "Backup verified. Check configuration publication "
                    "and timer activation with firedash status."
                )
                publish(candidate / "backup.env", backup.ETC / "backup.env")
        # A persistent timer may immediately start a job requiring the backup lock.
        phase = (
            "Backup verified and configured. Timer activation incomplete. "
            "Check both timers with firedash status."
        )
        activate()
    except (Exception, KeyboardInterrupt) as exc:
        detail = f" {exc}" if isinstance(exc, SetupError | backup.BackupError) else ""
        raise SetupError(phase + detail) from None


def setup(tty):
    with tls.renewal_lock() as lock:
        release_cleanup.validate_maintenance(lock.fileno())
        if existing():
            print("Application backup already configured. Run firedash backup status.")
            return
        print("FireDash - Application Backup Setup\nChecking installation...", flush=True)
        sha, install, runtime, connection = installation()
        identity = socket.gethostname()
        require(
            backup.INSTALLATION.fullmatch(identity), "Use manual configuration for this hostname."
        )
        print(
            "Local encrypted backups cannot protect against complete host or storage loss.",
            flush=True,
        )
        path, exists = repository(
            ask(tty, f"Repository directory [{DEFAULT}]: ") or DEFAULT, install, runtime
        )
        if exists and not confirm(tty, "Dedicate this existing empty directory to backups?"):
            print("Setup cancelled.")
            return
        secret = password(tty)
        print(
            "Automatic release cleanup requires all writers to use FireDash backup locking.\n"
            "Answering no prevents automatic release removal. Backup and pruning still run.",
            flush=True,
        )
        exclusive = confirm(tty, "Will this installation be the only repository writer?")
        print(
            f"Local encrypted repository: {path}\n"
            f"Installation: {identity}\nExclusive writer: {exclusive}\n"
            "Hourly backup, seven-day retention and daily maintenance (UTC).",
            flush=True,
        )
        if not confirm(tty, "Proceed with setup and enable automatic backups?", True):
            print("Setup cancelled.")
            return
        provision(path, exists, install, runtime, connection, sha, identity, exclusive, secret)
        print(
            f"Application backup configured: {path}\n"
            "Initial backup and repository integrity verified. "
            f"Both timers enabled and active. Exclusive writer: {exclusive}\n"
            "Preserve your password separately. Run firedash backup status."
        )


def main():
    try:
        require(not os.geteuid(), "Run sudo firedash backup setup.")
        os.umask(0o077)
        os.environ.clear()
        os.environ.update(admin_cli.ENV)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, backup.stop_operation)
        try:
            tty = open(
                "/dev/tty",
                encoding="utf-8",
                opener=lambda name, flags: os.open(name, os.O_RDWR),
            )
        except OSError:
            raise SetupError("Run setup with a controlling terminal.") from None
        with tty:
            require(
                tty.isatty() and os.tcgetpgrp(tty.fileno()) == os.getpgrp(),
                "Run setup in the foreground on a terminal.",
            )
            setup(tty)
        return 0
    except SetupError as exc:
        message = str(exc)
    except release_cleanup.Blocked as exc:
        message = f"Check installation before retrying ({exc})."
    except configuration.ConfigurationError:
        message = "Review protected installation files, configuration and credential permissions."
    except backup.BackupError:
        message = "Review existing backup settings, credentials and storage before retrying."
    except BlockingIOError:
        message = "Installer or maintenance busy. Retry later."
    except KeyboardInterrupt:
        message = "Setup interrupted."
    except Exception:
        message = (
            "Check installation, backup configuration, protected files and storage permissions."
        )
    print("Backup setup: " + message, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
