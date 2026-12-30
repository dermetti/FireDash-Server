# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""One encrypted recovery point for the database and durable application files."""

import argparse
import fcntl
import json
import os
import re
import signal
import socket
import stat
import subprocess  # nosec B404
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from deploy.lib.configuration import (
    ConfigurationError,
    read,
    tls_repository_config,
    validate_credential_metadata,
)

ETC = Path("/etc/fire-backend")
STAGING = Path("/var/lib/fire-backend/backup-staging")
RELEASE = Path("/srv/firedash/current")
COMPLETE = "firedash-combined-v1"
PENDING = "firedash-combined-incomplete-v1"
RELEASE_TAG = "firedash-release-"
POSTGRES_TAG = "firedash-postgres-"
SNAPSHOT_ID = re.compile(r"[a-f0-9]{64}")
INSTALLATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,127}")
RELEASE_ID = re.compile(r"[a-f0-9]{40}")
CONFIGS = ("fire-backend.env", "install.conf")
OPTIONAL_CONFIG = "overrides.env"
BACKUP_CREDENTIAL_FILES = {
    "PGPASSFILE": "backup-pgpass",
    "RESTIC_PASSWORD_FILE": "restic-password",
}
BACKUP_CREDENTIAL_SETTINGS = (
    *BACKUP_CREDENTIAL_FILES,
    "RESTIC_REPOSITORY_FILE",
    "RESTIC_REST_PASSWORD_FILE",
    "RESTIC_TLS_CLIENT_CERT",
    "RESTIC_CACERT",
)
TLS_BACKUP_CREDENTIAL_SETTINGS = ("RESTIC_PASSWORD_FILE", "RESTIC_REST_PASSWORD_FILE")
CREDENTIALS = (
    "application-secret-kek-ring.json",
    "publication-kek",
    "publication-signing-key",
    "publication-signing-public-key",
    "publication-signing-public-key-ring.json",
    "report-transfer-keyring.json",
    "feedback-keyring.json",
    "report-transfer-public-key.json",
    "feedback-public-key.json",
)
ROOTS = {
    "REFERENCE_DATA_ACCEPTED_ROOT": "/var/lib/fire-backend/fire-plans",
    "PUBLICATION_ARTIFACT_ROOT": "/var/lib/fire-backend/publications",
}
EXCLUDED_ROOTS = {
    "REPORT_TRANSFER_ROOT": "/var/spool/firedash-reports",
    "INGESTION_STAGING_ROOT": "/var/lib/fire-backend/import-staging",
    "REFERENCE_DATA_QUARANTINE_ROOT": "/var/lib/fire-backend/quarantine",
    "REFERENCE_DATA_SANITIZER_OUTPUT_ROOT": "/var/lib/fire-backend/sanitizer-output",
    "PUBLICATION_ARTIFACT_TEMP_ROOT": "/var/lib/fire-backend/publications/.tmp",
    "MEDIA_ROOT": "/var/lib/fire-backend/media",
    "TLS_RECOVERY_ROOT": "/var/lib/fire-backend-tls-restore",
}


class BackupError(Exception):
    pass


class RefreshRequired(BackupError):
    """Only domain readiness may request one combined backup (exit 3)."""


class BackupCommandError(BackupError):
    def __init__(self, label, returncode):
        super().__init__(f"{label} failed (exit {returncode}).")
        self.returncode = returncode


def postgres_port(value):
    if not re.fullmatch(r"0*[1-9][0-9]{0,4}", value) or int(value.lstrip("0")) > 65535:
        raise BackupError("The PostgreSQL port is invalid.")
    return value.lstrip("0")


class DatabaseConnection(NamedTuple):
    host: str
    port: str
    database: str
    user: str

    def arguments(self):
        return (
            "--host",
            self.host,
            "--port",
            self.port,
            "--dbname",
            self.database,
            "--username",
            self.user,
            "--no-password",
        )


def run(label, *args, env=None, stdin=None, interactive=False):
    """Keep diagnostics private. Commands can print repository URLs or personal paths."""
    # Call only fixed deployment tools and pass arguments without shell expansion.
    result = subprocess.run(  # nosec B603
        args,
        stdin=stdin if stdin is not None or interactive else subprocess.DEVNULL,
        env=env,
        stdout=None if interactive else subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    if result.returncode:
        raise BackupCommandError(label, result.returncode)
    return result.stdout or ""


def snapshot_time(snapshot):
    return datetime.fromisoformat(snapshot["time"]).astimezone(UTC)


def retention_cutoff(now):
    return now - timedelta(days=7)


def unique_tree(path):
    if (
        not path.is_absolute()
        or path == Path("/")
        or path.resolve() != path
        or any(char in str(path) for char in "*?[]\\")
    ):
        raise BackupError("Storage paths must be canonical absolute paths without links or globs.")
    return path


def path_locations(path):
    absolute = Path(os.path.abspath(path))
    return {absolute, path.resolve()}


def storage_roots(runtime):
    paths = {key: unique_tree(Path(runtime.get(key, default))) for key, default in ROOTS.items()}
    storage = list(paths.values())
    if storage[0].is_relative_to(storage[1]) or storage[1].is_relative_to(storage[0]):
        raise BackupError("Accepted source and publication storage must be disjoint.")
    protected = (ETC, STAGING, RELEASE.parent, STAGING.parent / "restore-tests")
    if any(a.is_relative_to(b) or b.is_relative_to(a) for a in storage for b in protected):
        raise BackupError("Storage overlaps protected configuration or recovery paths.")
    exclusions = dict(EXCLUDED_ROOTS)
    exclusions["PUBLICATION_ARTIFACT_TEMP_ROOT"] = str(storage[1] / ".tmp")
    excluded = [unique_tree(Path(runtime.get(k, v))) for k, v in exclusions.items()]
    if any(a.is_relative_to(b) for a in storage for b in excluded):
        raise BackupError("Durable storage is inside an excluded temporary or unrelated tree.")
    return paths, [b for b in excluded if any(b.is_relative_to(a) for a in storage)]


def regular_file(path, *, owner=0, allowed=0o640):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o777 & ~allowed:
        raise BackupError("A required file has unsafe ownership, type or permissions.")


def private_open(name, flags):
    return os.open(name, flags | os.O_NOFOLLOW, 0o600)


class Backup:
    assessment = False

    def __init__(self, *, etc=ETC, staging=STAGING, release=RELEASE, candidate=None):
        self.etc = etc
        self.staging = staging
        self.release = release
        config = (candidate or etc) / "backup.env"
        if not config.exists():
            raise BackupError("Create the protected application backup.env configuration first.")
        regular_file(config)
        self.config = read(config)
        self.env = {
            key: value for key, value in os.environ.items() if not key.startswith(("RESTIC_", "PG"))
        }
        self.env.update(self.config)
        self.env.pop("BACKUP_EXCLUSIVE_WRITER", None)
        for key, filename in BACKUP_CREDENTIAL_FILES.items():
            # systemd credentials take precedence. CLI defaults to protected on-host files.
            value = str((candidate or etc) / "credentials" / filename)
            if candidate is None:
                value = os.environ.get(key, value)
            if key == "RESTIC_PASSWORD_FILE":
                regular_file(Path(value), allowed=0o600)
            self.env[key] = value
        self.env.pop("RESTIC_PASSWORD_COMMAND", None)
        self.env.pop("RESTIC_PASSWORD", None)
        repository_file = self.env.get("RESTIC_REPOSITORY_FILE")
        if repository_file:
            regular_file(Path(repository_file), allowed=0o600)
            self.repository = Path(repository_file).read_text().strip()
        else:
            self.repository = self.env.get("RESTIC_REPOSITORY", "")
        if not self.repository:
            raise BackupError("Configure the Restic repository in the protected backup.env file.")
        tls_config = tls_repository_config(etc)
        tls_settings = read(tls_config) if tls_config.exists() else {}
        if self.repository == tls_settings.get("RESTIC_REPOSITORY"):
            raise BackupError("The application and independent TLS repository must be separate.")
        local = self.local_repository_path()
        tls_location = tls_settings.get("RESTIC_REPOSITORY", "").removeprefix("local:")
        if local and tls_location.startswith("/"):
            protected = Path(tls_location).resolve()
            if local.resolve().is_relative_to(protected) or protected.is_relative_to(
                local.resolve()
            ):
                raise BackupError("Application and TLS repositories overlap.")
        self.tls_settings = tls_settings
        rest_password = self.env.pop("RESTIC_REST_PASSWORD_FILE", None)
        if rest_password:
            regular_file(Path(rest_password), allowed=0o600)
            self.env["RESTIC_REST_PASSWORD"] = Path(rest_password).read_text().strip()
        self.host = self.config.get("BACKUP_INSTALLATION_ID", socket.gethostname())
        if not INSTALLATION.fullmatch(self.host):
            raise BackupError("Configure a stable, safe BACKUP_INSTALLATION_ID in backup.env.")
        # Do not let inherited PostgreSQL connection options change the backup target.
        for key in tuple(self.env):
            if key.startswith("PG") and key != "PGPASSFILE":
                del self.env[key]

    def independent_paths(self):
        """Include configured, effective and independently provisioned credential paths."""
        for key in BACKUP_CREDENTIAL_SETTINGS:
            for value in {self.config.get(key), self.env.get(key)}:
                if value:
                    yield Path(value)
        for filename in BACKUP_CREDENTIAL_FILES.values():
            yield self.etc / "credentials" / filename
        for key in TLS_BACKUP_CREDENTIAL_SETTINGS:
            if value := self.tls_settings.get(key):
                yield Path(value)
        if self.tls_settings:
            yield tls_repository_config(self.etc)
        install = read(self.etc / "install.conf")
        for key in (
            "FIREDASH_TLS_CERT_PATH",
            "FIREDASH_TLS_KEY_PATH",
            "FIREDASH_TLS_DNS_CREDENTIALS",
        ):
            if value := install.get(key):
                yield Path(value)

    def local_repository_path(self):
        if self.repository.startswith("local:") or ":" not in self.repository:
            return Path(self.repository.removeprefix("local:"))
        return None

    def database_connection(self):
        for key in ("BACKUP_PG_HOST", "BACKUP_PG_DATABASE", "BACKUP_PG_USER"):
            if not self.config.get(key):
                raise BackupError(f"Configure {key} in backup.env.")
        return DatabaseConnection(
            self.config["BACKUP_PG_HOST"],
            postgres_port(self.config.get("BACKUP_PG_PORT", "5432")),
            self.config["BACKUP_PG_DATABASE"],
            self.config["BACKUP_PG_USER"],
        )

    @contextmanager
    def lock(self):
        self.staging.mkdir(mode=0o700, exist_ok=True)
        validate_credential_metadata(self.staging, directory=True)
        descriptor = os.open(
            self.staging / ".lock", os.O_CREAT | os.O_NOFOLLOW | os.O_WRONLY, 0o600
        )
        with os.fdopen(descriptor, "wb"):
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise BackupError(
                    "Another backup, pruning or recovery operation holds the lock."
                ) from None
            yield

    def restic(self, label, *args):
        flags = ("--no-lock",) if self.assessment else ()
        return run(label, "restic", "--no-cache", *flags, *args, env=self.env)

    def snapshots(self, *args):
        rows = json.loads(self.restic("Repository inventory", "snapshots", "--json", *args))
        if not isinstance(rows, list) or not all(SNAPSHOT_ID.fullmatch(row["id"]) for row in rows):
            raise BackupError("Repository returned an invalid snapshot inventory.")
        return sorted(rows, key=snapshot_time, reverse=True)

    def completed(self, *, own=False):
        args = ("--host", self.host) if own else ()
        return self.snapshots("--tag", COMPLETE, *args)

    def metadata(self, snapshot):
        version = json.loads(
            self.restic(
                "Recovery metadata", "dump", snapshot["id"], str(self.staging / "recovery.json")
            )
        )
        if (
            version["format"] != COMPLETE
            or version["installation"] != snapshot["hostname"]
            or not INSTALLATION.fullmatch(version["installation"])
            or not RELEASE_ID.fullmatch(version["release"])
            or type(version["postgres_major"]) is not int
            or type(version["database_bytes"]) is not int
            or version["database_bytes"] <= 0
            or abs(snapshot_time(snapshot) - datetime.fromisoformat(version["started_at"]))
            > timedelta(hours=2)
        ):
            raise BackupError("Recovery metadata is invalid.")
        return version

    def forget(self, ids):
        if ids:
            self.restic("Logical retention", "forget", *ids)

    def _retention_points(self, tag):
        rows = (
            self.completed(own=True)
            if tag == COMPLETE
            else self.snapshots("--host", self.host, "--tag", PENDING)
        )
        seen = set()
        for row in rows:
            tags = row.get("tags")
            if (
                row.get("hostname") != self.host
                or not isinstance(tags, list)
                or tag not in tags
                or (PENDING if tag == COMPLETE else COMPLETE) in tags
                or row["id"] in seen
                or datetime.fromisoformat(row["time"]).tzinfo is None
            ):
                raise BackupError("Repository returned an invalid snapshot inventory.")
            seen.add(row["id"])
        return rows

    def _forget_due(self, points, cutoff):
        pending = self._retention_points(PENDING)
        if {s["id"] for s in points}.intersection(s["id"] for s in pending):
            raise BackupError("Repository returned an ambiguous snapshot inventory.")
        expired = [s["id"] for s in points[1:] if snapshot_time(s) <= cutoff]
        abandoned = [s["id"] for s in pending if snapshot_time(s) <= cutoff]
        self.forget(expired + abandoned)
        return expired, abandoned

    def forget_expired(self):
        cutoff = retention_cutoff(datetime.now(UTC))
        points = self._retention_points(COMPLETE)
        if not points or snapshot_time(points[0]) <= cutoff:
            raise BackupError(
                "Retention overrun. Preserve the newest backup until a fresh one succeeds."
            )
        self._forget_due(points, cutoff)

    def create(self, *, recovery=False, connection: DatabaseConnection | None = None):
        started = datetime.now(UTC)
        tick = time.monotonic()
        release = self.release.resolve(strict=True).name
        if not RELEASE_ID.fullmatch(release):
            raise BackupError("Activate a named FireDash release before taking a backup.")
        regular_file(Path(self.env["PGPASSFILE"]), allowed=0o600)
        arguments = (connection or self.database_connection()).arguments()
        major = (
            int(
                run(
                    "Database preflight",
                    "psql",
                    "-XAt",
                    "--set=ON_ERROR_STOP=1",
                    *arguments,
                    "-c",
                    "SHOW server_version_num",
                    env=self.env,
                )
            )
            // 10000
        )
        database_bytes = int(
            run(
                "Database size preflight",
                "psql",
                "-XAt",
                "--set=ON_ERROR_STOP=1",
                *arguments,
                "-c",
                "SELECT pg_database_size(current_database())",
                env=self.env,
            )
        )
        dump = self.staging / "database.dump"
        metadata = self.staging / "recovery.json"
        # Under the shared lock, unlink abandoned plaintext before creating fresh files.
        for path in (dump, metadata):
            path.unlink(missing_ok=True)
        try:
            configs = [self.etc / name for name in CONFIGS]
            if (self.etc / OPTIONAL_CONFIG).exists() or (self.etc / OPTIONAL_CONFIG).is_symlink():
                configs.append(self.etc / OPTIONAL_CONFIG)
            for path in configs:
                regular_file(path)
            credential_dir = self.etc / "credentials"
            validate_credential_metadata(credential_dir, directory=True)
            credentials = [credential_dir / name for name in CREDENTIALS]
            for path in credentials:
                validate_credential_metadata(path)
            roots, excluded = storage_roots(read(configs[0]))
            repository_path = self.local_repository_path()
            if repository_path is not None and any(
                repository_path.resolve().is_relative_to(root) for root in roots.values()
            ):
                raise BackupError(
                    "Keep the Restic repository outside backed-up source directories."
                )
            for path in set(self.independent_paths()):
                for secret in path_locations(path):
                    if any(secret.is_relative_to(root) for root in roots.values()):
                        excluded.append(unique_tree(secret))
            for path in roots.values():
                if not path.is_dir():
                    raise BackupError("A required durable storage root is missing.")
            with open(dump, "xb", opener=private_open):
                pass
            run(
                "PostgreSQL dump",
                "pg_dump",
                "--format=custom",
                "--file",
                dump,
                *arguments,
                env=self.env,
            )
            if not dump.stat().st_size:
                raise BackupError("PostgreSQL did not produce a usable dump.")
            with open(metadata, "x", encoding="utf-8", opener=private_open) as manifest:
                json.dump(
                    {
                        "format": COMPLETE,
                        "installation": self.host,
                        "release": release,
                        "postgres_major": major,
                        "database_bytes": database_bytes,
                        "started_at": started.isoformat(),
                        "roots": {name: str(path) for name, path in roots.items()},
                    },
                    manifest,
                )
            sources = [dump, metadata, *configs, *credentials, *roots.values()]
            output = self.restic(
                "Combined backup",
                "backup",
                "--json",
                "--host",
                self.host,
                "--tag",
                PENDING,
                *(arg for path in excluded for arg in ("--exclude", str(path))),
                "--exclude",
                str(roots["PUBLICATION_ARTIFACT_ROOT"] / ".tmp"),
                "--",
                *sources,
            )
            summaries = [
                row
                for line in output.splitlines()
                if (row := json.loads(line)).get("message_type") == "summary"
            ]
            if len(summaries) != 1:
                raise BackupError("Restic did not confirm snapshot creation.")
            identity = summaries[0]["snapshot_id"]
            if not re.fullmatch(r"[a-f0-9]{8,64}", identity):
                raise BackupError("Restic did not return a valid snapshot identifier.")
            matches = [
                s
                for s in self.snapshots("--tag", PENDING, "--host", self.host)
                if s["id"].startswith(identity)
            ]
            if len(matches) != 1:
                raise BackupError("The new snapshot could not be identified unambiguously.")
            point = matches[0]
            if set(point["paths"]) != {str(source) for source in sources}:
                raise BackupError("A required input is missing from the Restic snapshot.")
            self.metadata(point)
            self.restic(
                "Mark recovery point complete",
                "tag",
                "--add",
                COMPLETE,
                "--add",
                f"{RELEASE_TAG}{release}",
                "--add",
                f"{POSTGRES_TAG}{major}",
                "--remove",
                PENDING,
                point["id"],
            )
            print(f"Combined backup complete in {time.monotonic() - tick:.2f} seconds.", flush=True)
            if not recovery:
                self.forget_expired()
                return None
            # Retagging changes the snapshot ID. Restic records the original ID
            # in the replacement snapshot. Keep both recovery points available.
            matches = [
                candidate
                for candidate in self.completed(own=True)
                if candidate.get("original") == point["id"]
            ]
            if len(matches) != 1:
                raise BackupError("The newly sealed rollback snapshot could not be identified.")
            return matches[0]
        finally:
            dump.unlink(missing_ok=True)
            metadata.unlink(missing_ok=True)

    def _fresh_points(self, *, domain=False):
        points = self._retention_points(COMPLETE)
        if not points:
            raise (RefreshRequired if domain else BackupError)(
                "No complete application backup exists for this installation."
            )
        age = datetime.now(UTC) - snapshot_time(points[0])
        print(f"Last complete backup {snapshot_time(points[0]).isoformat()}, age {age}.")
        if age < timedelta(0):
            raise BackupError(
                "Newest complete backup timestamp is in the future. Check the system clock."
            )
        if not domain and age > timedelta(hours=2):
            raise BackupError("Backup is stale. Investigate the hourly backup timer and service.")
        return points

    @staticmethod
    def _verify_retention(points, cutoff):
        if snapshot_time(points[-1]) <= cutoff:
            raise BackupError("Logical retention overrun. Investigate the backup service.")

    def domain_readiness(self):
        regular_file(Path(self.env["PGPASSFILE"]), allowed=0o600)
        points = self._fresh_points(domain=True)
        point = points[0]
        metadata = self.metadata(point)
        required = {str(self.etc / name) for name in CONFIGS}
        required.update(str(self.etc / "credentials" / name) for name in CREDENTIALS)
        required.update(str(self.staging / name) for name in ("database.dump", "recovery.json"))
        required.update(
            str(path) for path in storage_roots(read(self.etc / "fire-backend.env"))[0].values()
        )
        if (
            not required.issubset(point.get("paths", []))
            or f"{RELEASE_TAG}{metadata['release']}" not in point["tags"]
            or f"{POSTGRES_TAG}{metadata['postgres_major']}" not in point["tags"]
        ):
            raise BackupError(
                "Incomplete or incompatible application backup. Run firedash backup run."
            )
        optional = self.etc / OPTIONAL_CONFIG
        present = optional.exists() or optional.is_symlink()
        included = str(optional) in point["paths"]
        changed = present != included
        if present:
            regular_file(optional)
        for name in (*CONFIGS, OPTIONAL_CONFIG) if included else CONFIGS:
            path = self.etc / name
            saved = self.restic("Configuration coverage", "dump", point["id"], str(path))
            if path != optional:
                regular_file(path)
            if path != optional or present:
                changed |= saved != path.read_text()
        # Validate even stale snapshots before classifying a routine refresh.
        if changed:
            raise RefreshRequired("Configuration changed since backup. Run firedash backup run.")
        if metadata["release"] != self.release.resolve(strict=True).name:
            raise RefreshRequired("Release changed since backup.")
        if datetime.now(UTC) - snapshot_time(point) > timedelta(hours=2):
            raise RefreshRequired("Backup is stale.")
        try:
            self._verify_retention(points, retention_cutoff(datetime.now(UTC)))
        except BackupError:
            print("WARNING: check application retention with firedash backup status")

    def status(self):
        self._verify_retention(self._fresh_points(), retention_cutoff(datetime.now(UTC)))

    def prune(self):
        # Keep the retention boundary fixed even if more points expire during forget.
        cutoff = retention_cutoff(datetime.now(UTC))
        points = self._fresh_points()
        newest = points[0]["id"]
        expired, abandoned = self._forget_due(points, cutoff)
        if expired or abandoned:
            points = self._fresh_points()
            remaining = {s["id"] for s in points}
            if newest not in remaining or remaining.intersection(expired + abandoned):
                raise BackupError("Complete backup retention verification failed.")
            if abandoned and any(
                snapshot_time(s) <= cutoff for s in self._retention_points(PENDING)
            ):
                raise BackupError("Pending backup retention verification failed.")
        self._verify_retention(points, cutoff)
        self.restic("Repository pruning", "prune")
        print("Daily encrypted repository pruning complete.")


def stop_operation(signum, frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("backup", "prune", "status", "domain-readiness"),
        nargs="?",
        default="backup",
    )
    options = parser.parse_args()
    try:
        if os.geteuid() != 0:
            raise BackupError("Run as the deployment administrator (root).")
        os.umask(0o077)
        signal.signal(signal.SIGTERM, stop_operation)
        signal.signal(signal.SIGHUP, stop_operation)
        backup = Backup()
        if options.command == "domain-readiness":
            backup.database_connection()
            backup.assessment = True
            backup.domain_readiness()
            return
        with backup.lock():
            if options.command == "backup":
                backup.create()
            elif options.command == "prune":
                backup.prune()
            else:
                backup.status()
    except RefreshRequired:
        parser.exit(3, "Application backup requires a refresh.\n")
    except BackupError as error:
        parser.exit(1, f"FireDash backup: {error}\n")
    except KeyboardInterrupt:
        parser.exit(1, "FireDash backup interrupted.\n")
    except (OSError, ValueError, ConfigurationError, TypeError, KeyError):
        parser.exit(
            1, "FireDash backup: invalid configuration, credentials or repository response.\n"
        )


if __name__ == "__main__":
    main()
