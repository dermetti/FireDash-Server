# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import json
import os
import shutil
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from deploy.lib import backup, recovery


@pytest.fixture
def local_postgres(tmp_path):
    """Actual source/restore server using an unprivileged private Unix socket."""
    binary_dir = Path(backup.run("PostgreSQL tools", "pg_config", "--bindir").strip())
    if not (binary_dir / "initdb").is_file() or os.getuid() == 0:
        pytest.skip("Disposable unprivileged PostgreSQL server tools are unavailable.")
    data = tmp_path / "postgres-data"
    # pytest workspace paths can exceed Unix socket sockaddr_un.sun_path.
    with pytest.MonkeyPatch.context() as monkeypatch:
        import tempfile

        with tempfile.TemporaryDirectory(prefix="fd-pg-", dir="/tmp") as name:
            socket_dir = Path(name)
            monkeypatch.setenv("LC_ALL", "C.utf8")
            backup.run("Fixture init", binary_dir / "initdb", "-D", data, "-A", "trust")
            backup.run(
                "Fixture start",
                binary_dir / "pg_ctl",
                "start",
                "-w",
                "-D",
                data,
                "-l",
                tmp_path / "postgres.log",
                "-o",
                f"-k {socket_dir} -c listen_addresses=''",
            )
            try:
                yield socket_dir
            finally:
                backup.run("Fixture stop", binary_dir / "pg_ctl", "stop", "-w", "-D", data)


@pytest.fixture
def encrypted_repository(tmp_path, monkeypatch):
    if not shutil.which("restic"):
        pytest.skip("Restic is unavailable for disposable encrypted repository tests.")

    # Verify the same filesystem type/mode rules with the current unprivileged
    # fixture owner. The deployment entry point still requires root.
    def fixture_regular(path, *, allowed=0o640):
        return regular_file(path, owner=os.getuid(), allowed=allowed)

    def private_file(path, *, directory=False):
        info = path.lstat()
        assert info.st_uid == os.getuid()
        assert stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600)
        assert not path.is_symlink() and (path.is_dir() if directory else path.is_file())

    regular_file = backup.regular_file
    for module in (backup, recovery):
        monkeypatch.setattr(module, "regular_file", fixture_regular)
        monkeypatch.setattr(module, "validate_credential_metadata", private_file)
    etc = tmp_path / "etc"
    etc.mkdir()
    credentials = etc / "credentials"
    credentials.mkdir(mode=0o700)
    for name in (*backup.CREDENTIALS, "backup-pgpass", "restic-password"):
        path = credentials / name
        path.write_text("fixture content\n")
        path.chmod(0o600)
    repo = tmp_path / "repository"
    config = etc / "backup.env"
    config.write_text(f"RESTIC_REPOSITORY={repo}\nBACKUP_INSTALLATION_ID=source-fixture\n")
    config.chmod(0o600)
    for var in ("RESTIC_PASSWORD_FILE", "PGPASSFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(backup, "ETC", etc)
    monkeypatch.setattr(backup, "STAGING", tmp_path / "backup-staging")
    release = tmp_path / ("a" * 40)
    release.mkdir()
    instance = backup.Backup(etc=etc, staging=backup.STAGING, release=release)
    instance.restic("Fixture repository", "init")
    return instance


@pytest.mark.skipif(shutil.which("pg_config") is None, reason="PostgreSQL client tools unavailable")
def test_combined_backup_restores_files_and_database(
    local_postgres, encrypted_repository, tmp_path, monkeypatch
):
    instance = encrypted_repository
    user = os.environ["USER"]
    with (instance.etc / "backup.env").open("a") as configuration:
        configuration.write(
            f"BACKUP_PG_HOST={local_postgres}\nBACKUP_PG_USER={user}\nBACKUP_PG_DATABASE=postgres\n"
        )
    instance.config = backup.read(instance.etc / "backup.env")
    monkeypatch.setenv("PATH", os.environ["PATH"])
    accepted, publications = tmp_path / "accepted", tmp_path / "publications"
    for path in (accepted, publications):
        path.mkdir()
        (path / "durable").write_text("expected contents")
    for path in (accepted / "spool", accepted / "imports", publications / ".tmp"):
        path.mkdir()
        (path / "excluded").write_text("temporary files are never backed up")
    env = instance.etc / "fire-backend.env"
    env.write_text(
        f"REFERENCE_DATA_ACCEPTED_ROOT={accepted}\nPUBLICATION_ARTIFACT_ROOT={publications}\n"
        f"REPORT_TRANSFER_ROOT={accepted / 'spool'}\n"
        f"INGESTION_STAGING_ROOT={accepted / 'imports'}\n"
    )
    env.chmod(0o640)
    install = instance.etc / "install.conf"
    install.touch(mode=0o640)
    conn = ("-XAt", "-h", local_postgres, "-d", "postgres")
    backup.run(
        "Fixture SQL",
        "psql",
        *conn,
        "-c",
        "CREATE TABLE restore_probe (value text); INSERT INTO restore_probe VALUES ('ok')",
    )
    previous = None
    for _ in range(2):
        with instance.lock():
            instance.create()
        current = instance.completed(own=True)[0]
        if previous:
            assert current["paths"] == previous["paths"]
            assert current["parent"] == previous["id"]
        previous = current
    assert not (instance.staging / "database.dump").exists()

    restored = tmp_path / "restored"
    restored.mkdir(mode=0o700)
    snapshot = instance.completed(own=True)[0]
    metadata = instance.metadata(snapshot)
    assert f"{backup.RELEASE_TAG}{metadata['release']}" in snapshot["tags"]
    dump, _, credentials, paths = recovery.restore_selected(instance, snapshot, metadata, restored)
    assert (credentials / "publication-kek").read_text() == "fixture content\n"
    assert not (credentials / "restic-password").exists()
    assert set(paths["REFERENCE_DATA_ACCEPTED_ROOT"].iterdir()) == {
        paths["REFERENCE_DATA_ACCEPTED_ROOT"] / "durable"
    }
    assert set(paths["PUBLICATION_ARTIFACT_ROOT"].iterdir()) == {
        paths["PUBLICATION_ARTIFACT_ROOT"] / "durable"
    }
    backup.run("Fixture recovered database", "createdb", "-h", local_postgres, "restored")
    # Use the actual pg_restore entry point, under the unprivileged cluster owner.
    monkeypatch.setattr(recovery, "pg_postgres", backup.run)
    recovery.restore_db(dump, port="5432", database="restored", host=local_postgres)
    output = backup.run(
        "Recovered SQL",
        "psql",
        "-XAt",
        "-h",
        local_postgres,
        "-d",
        "restored",
        "-c",
        "SELECT value FROM restore_probe",
    )
    assert output.strip() == "ok"

    with instance.lock(), pytest.raises(backup.BackupError, match="holds the lock"):
        with instance.lock():
            pytest.fail("A concurrent repository operation obtained the lock.")
    unreadable = accepted / "unreadable"
    unreadable.touch(mode=0o000)
    try:
        if not os.access(unreadable, os.R_OK):
            with instance.lock(), pytest.raises(backup.BackupError, match="Combined backup failed"):
                instance.create()
            assert len(instance.completed(own=True)) == 2
            assert len(instance.snapshots("--tag", backup.PENDING)) == 1
            assert not (instance.staging / "database.dump").exists()
    finally:
        unreadable.unlink()
    accepted.rename(accepted.with_suffix(".missing"))
    with instance.lock(), pytest.raises(backup.BackupError, match="storage root is missing"):
        instance.create()
    assert len(instance.completed(own=True)) == 2


def test_wall_clock_retention_and_repository_isolation(encrypted_repository, tmp_path):
    instance = encrypted_repository
    file = tmp_path / "retained-file"
    file.touch()
    old = (datetime.now(UTC) - timedelta(days=8)).strftime("%Y-%m-%d %H:%M:%S")
    for host, tag in (
        (instance.host, backup.COMPLETE),
        ("unrelated", backup.COMPLETE),
        (instance.host, "unrelated"),
        (instance.host, backup.PENDING),
    ):
        instance.restic(
            "Fixture snapshot", "backup", "--host", host, "--tag", tag, "--time", old, file
        )
    with pytest.raises(backup.BackupError, match="Preserve the newest backup"):
        instance.forget_expired()
    assert len(instance.snapshots()) == 4
    instance.restic(
        "Fresh fixture", "backup", "--host", instance.host, "--tag", backup.COMPLETE, file
    )
    instance.forget_expired()
    assert len(instance.snapshots()) == 3
    assert len(instance.completed(own=True)) == 1
    instance.prune()
    assert len(instance.snapshots()) == 3


def test_legacy_cleanup_requires_explicit_approval(monkeypatch):
    operator = Mock(spec=backup.Backup)
    operator.config = {}
    operator.host = "fixture"
    snapshot = {"tags": [backup.COMPLETE], "hostname": "fixture"}
    old = (datetime.now(UTC) - timedelta(days=8)).isoformat()
    owned = {
        "time": old,
        "id": "a" * 64,
        "tags": ["firedash", "credentials"],
        "paths": ["/etc/fire-backend/credentials"],
    }
    unrelated = dict(owned, id="b" * 64, paths=["/unrelated"])
    operator.snapshots.return_value = [owned, unrelated]
    monkeypatch.setattr(recovery, "confirm", lambda *args: False)
    recovery.legacy_transition(operator, snapshot)
    operator.forget.assert_not_called()
    monkeypatch.setattr(recovery, "confirm", lambda *args: True)
    recovery.legacy_transition(operator, snapshot)
    operator.forget.assert_called_once_with([owned["id"]])


def test_systemd_hold_survives_takeover_failure_until_explicit_release(tmp_path, monkeypatch):
    guards = [tmp_path / f"{name}.d" / recovery.GUARD_NAME for name in recovery.UNITS]
    actions = Mock()
    monkeypatch.setattr(recovery, "guard_paths", lambda: guards)
    monkeypatch.setattr(recovery, "systemctl", actions)
    monkeypatch.setattr(
        recovery,
        "regular_file",
        lambda path, **kwargs: backup.regular_file(path, owner=os.getuid(), **kwargs),
    )
    runner = Mock(side_effect=backup.BackupError("quiesce failed"))
    monkeypatch.setattr(recovery, "run", runner)
    with pytest.raises(backup.BackupError, match="quiesce failed"):
        recovery.enter_maintenance(tmp_path)
    assert all(path.read_bytes() == recovery.GUARD for path in guards)
    assert recovery.maintenance_pending()
    assert ("stop", "nginx.service") in [call.args for call in actions.call_args_list]
    assert ("start", "nginx.service") not in [call.args for call in actions.call_args_list]
    runner.side_effect = None
    recovery.enter_maintenance(tmp_path)
    recovery.release_services(tmp_path)
    assert not recovery.maintenance_pending()
    actions.assert_called_with("start", "nginx.service")


def test_missing_or_symlinked_restored_files_are_blocked(tmp_path):
    with pytest.raises(FileNotFoundError):
        recovery.check_tree(tmp_path / "missing")
    (tmp_path / "escape").symlink_to("/etc")
    with pytest.raises(backup.BackupError, match="symbolic link"):
        recovery.check_tree(tmp_path)


@pytest.mark.skipif(shutil.which("pg_config") is None, reason="PostgreSQL client tools unavailable")
def test_restored_application_schema_privileges_and_active_file(
    local_postgres, encrypted_repository, tmp_path, monkeypatch
):
    """Recover a migrated FireDash database and verify a referenced accepted PDF."""
    import base64
    import sys

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

    from apps.application_secrets.crypto import generate_application_secret_keyring
    from apps.report_transfer.contract import public_key_pem

    instance = encrypted_repository
    source_release = instance.release
    project = Path(__file__).resolve().parents[2]
    (source_release / "venv").symlink_to(Path(sys.executable).parent.parent)
    (source_release / "manage.py").symlink_to(project / "manage.py")
    with (instance.etc / "backup.env").open("a") as configuration:
        configuration.write(
            f"BACKUP_PG_HOST={local_postgres}\nBACKUP_PG_USER=backup_role\n"
            "BACKUP_PG_DATABASE=fire_backend\n"
        )
    instance.config = backup.read(instance.etc / "backup.env")
    source_connection = ("-Xw", "-h", local_postgres)
    backup.run(
        "Fixture roles",
        "psql",
        *source_connection,
        "-d",
        "postgres",
        "-c",
        "CREATE ROLE database_owner LOGIN; CREATE ROLE application_runtime LOGIN; "
        "CREATE ROLE backup_role LOGIN",
    )
    backup.run(
        "Fixture database", "createdb", "-h", local_postgres, "-O", "database_owner", "fire_backend"
    )
    source_database = (*source_connection, "-d", "fire_backend")
    backup.run("Fixture PostGIS", "psql", *source_database, "-c", "CREATE EXTENSION postgis")
    publication_root = tmp_path / "source-publications"
    source_paths = {
        "REFERENCE_DATA_ACCEPTED_ROOT": tmp_path / "accepted",
        "PUBLICATION_ARTIFACT_ROOT": publication_root,
    }
    for path in source_paths.values():
        path.mkdir()
    runtime = {
        "POSTGRES_DB": "fire_backend",
        "POSTGRES_HOST": str(local_postgres),
        "POSTGRES_USER": "database_owner",
        "POSTGRES_PASSWORD": "fixture",
        "DJANGO_SECRET_KEY": "fixture-secret",
        "FIREDASH_PUBLIC_ORIGIN": "https://fixture.test",
        "DJANGO_ALLOWED_HOSTS": "fixture.test",
        "PUBLICATION_ARTIFACT_TEMP_ROOT": str(publication_root / ".tmp"),
        **{key: str(path) for key, path in source_paths.items()},
    }
    source_env = instance.etc / "fire-backend.env"
    source_env.write_text("".join(f"{key}={value}\n" for key, value in runtime.items()))
    source_env.chmod(0o640)
    (instance.etc / "install.conf").touch(mode=0o640)
    credentials = instance.etc / "credentials"
    signer = ed25519.Ed25519PrivateKey.generate()
    (credentials / "publication-signing-key").write_bytes(signer.private_bytes_raw())
    public = signer.public_key().public_bytes_raw()
    (credentials / "publication-signing-public-key").write_bytes(public)
    (credentials / "publication-signing-public-key-ring.json").write_text(
        json.dumps({"keys": {"1": base64.b64encode(public).decode("ascii")}})
    )
    (credentials / "publication-kek").write_bytes(os.urandom(32))
    (credentials / "application-secret-kek-ring.json").write_bytes(
        generate_application_secret_keyring(initial_version="1")
    )
    recipient_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    (credentials / "report-transfer-keyring.json").write_text(
        json.dumps(
            {
                "keys": {
                    "1": recipient_key.private_bytes(
                        serialization.Encoding.PEM,
                        serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption(),
                    ).decode("ascii"),
                }
            }
        )
    )
    (credentials / "report-transfer-public-key.json").write_text(
        json.dumps({"kid": "1", "public_key_pem": public_key_pem(recipient_key.public_key())})
    )
    isolation = tmp_path / "work"
    isolation.mkdir()
    app_env = recovery.recovery_environment(
        runtime, runtime, source_paths, credentials, socket=local_postgres, workspace=isolation
    )
    recovery.manage(source_release, app_env, "migrate", "--noinput")
    backup.run(
        "Fixture privileges",
        "psql",
        *source_database,
        "-U",
        "database_owner",
        "-f",
        project / "deploy/postgresql/roles.sql",
    )
    recovery.manage(
        source_release,
        app_env,
        "shell",
        "-c",
        """
from hashlib import sha256
from django.conf import settings
from apps.accounts.models import User
from apps.organizations.models import Department
from apps.reference_data.models import FirePlan

actor = User.objects.create(email="fixture@fixture.test", display_name="Fixture")
department = Department.objects.create(name="Fixture", short_code="FD", created_by=actor)
content = b"fixture PDF bytes"
(settings.REFERENCE_DATA_ACCEPTED_ROOT / "fixture.pdf").write_bytes(content)
FirePlan.objects.create(
    department=department, external_identifier="fixture", document_key="fixture.pdf",
    file_size=len(content), page_count=1, sha256=sha256(content).hexdigest(),
    uploaded_by=actor,
)
""",
    )
    with instance.lock():
        instance.create()
    snapshot = instance.completed(own=True)[0]
    restored = tmp_path / "restored"
    restored.mkdir(mode=0o700)
    dump, source, recovered_credentials, paths = recovery.restore_selected(
        instance, snapshot, instance.metadata(snapshot), restored
    )
    backup.run(
        "Fixture target", "createdb", "-h", local_postgres, "-O", "database_owner", "recovered"
    )
    monkeypatch.setattr(recovery, "pg_postgres", backup.run)
    recovery.restore_db(dump, port="5432", database="recovered", host=local_postgres)
    backup.run(
        "Recovered database privileges",
        "psql",
        *source_connection,
        "-d",
        "recovered",
        "-U",
        "database_owner",
        "-f",
        project / "deploy/postgresql/verify-privileges.sql",
    )
    restored_env = recovery.recovery_environment(
        {**runtime, "POSTGRES_DB": "recovered", "POSTGRES_USER": "application_runtime"},
        source,
        paths,
        recovered_credentials,
        socket=local_postgres,
        workspace=isolation,
    )
    recovery.manage(source_release, restored_env, "verify_firedash_recovery")
    (paths["REFERENCE_DATA_ACCEPTED_ROOT"] / "fixture.pdf").unlink()
    with pytest.raises(backup.BackupError, match="verify_firedash_recovery"):
        recovery.manage(source_release, restored_env, "verify_firedash_recovery")
    (paths["REFERENCE_DATA_ACCEPTED_ROOT"] / "fixture.pdf").write_bytes(b"fixture PDF bytes")
    (recovered_credentials / "publication-signing-key").unlink()
    with pytest.raises(backup.BackupError, match="verify_firedash_recovery"):
        recovery.manage(source_release, restored_env, "verify_firedash_recovery")


@pytest.mark.parametrize(
    ("review", "release"),
    [
        ("", ""),
        ("REVIEW COMPLETE", ""),
        ("REVIEW COMPLETE", "RELEASE FIREDASH"),
    ],
)
def test_wizard_requires_separate_production_review_and_release(
    tmp_path, monkeypatch, review, release
):
    from contextlib import nullcontext

    instance = Mock(spec=backup.Backup)
    instance.release = tmp_path
    instance.host = "target-fixture"
    instance.lock.side_effect = nullcontext
    point = {
        "id": "a" * 64,
        "tags": [f"{backup.RELEASE_TAG}{tmp_path.name}", f"{backup.POSTGRES_TAG}17"],
    }
    metadata = {
        "installation": "source-fixture",
        "postgres_major": 17,
        "started_at": datetime.now(UTC).isoformat(),
        "release": tmp_path.name,
    }
    instance.metadata.return_value = metadata
    environment = {"FIREDASH_PUBLIC_ORIGIN": "https://fixture.test"}
    work = tmp_path / "work"
    work.mkdir()
    handlers = {
        "list_recovery_points": Mock(return_value=[point]),
        "target_config": Mock(return_value=(environment, "5432")),
        "validate_credential_metadata": Mock(),
        "check_capacity": Mock(),
        "isolated_files": Mock(side_effect=lambda: nullcontext(work)),
        "restore_selected": Mock(return_value=(tmp_path / "dump", environment, tmp_path, {})),
        "isolated_postgres": Mock(side_effect=lambda *args: nullcontext(tmp_path)),
        "restore_db": Mock(),
        "pg_postgres": Mock(),
        "recovery_environment": Mock(return_value=environment),
        "manage": Mock(),
        "verify_target_database": Mock(),
        "maintenance_pending": Mock(return_value=False),
        "enter_maintenance": Mock(),
        "restore_candidate": Mock(),
        "install_recovered_files": Mock(return_value=environment),
        "switch_database": Mock(),
        "privilege_check": Mock(),
        "verify_runtime_storage": Mock(),
        "run": Mock(),
        "release_services": Mock(),
    }
    for name, handler in handlers.items():
        monkeypatch.setattr(recovery, name, handler)
    answers = iter(("1", "VALIDATE", "TAKEOVER", "REPLACE PRODUCTION", review, release))
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    if not Path("/usr/lib/postgresql/17/bin/initdb").exists():
        pytest.skip("Debian PostgreSQL server tools are unavailable.")
    recovery.wizard(instance)
    handlers["enter_maintenance"].assert_called_once()
    handlers["restore_candidate"].assert_called_once()
    handlers["manage"].assert_any_call(
        tmp_path, environment, "prepare_firedash_recovery", "--quiesced"
    )
    if release:
        handlers["release_services"].assert_called_once()
    else:
        handlers["release_services"].assert_not_called()


def test_isolated_postgres_and_atomic_database_switch(monkeypatch):
    import pwd
    import tempfile

    if os.getuid() == 0 or not Path("/usr/lib/postgresql/17/bin/initdb").exists():
        pytest.skip("Debian PostgreSQL 17 tools and an unprivileged test user are required.")
    with tempfile.TemporaryDirectory(prefix="fd-switch-", dir="/tmp") as name:
        workspace = Path(name) / "isolated"
        tester = pwd.getpwuid(os.getuid())
        monkeypatch.setattr(recovery, "ISOLATED_ROOT", workspace)
        monkeypatch.setattr(recovery.pwd, "getpwnam", lambda user: tester)

        def as_disposable_postgres(label, *args, **kwargs):
            env = {name: value for name, value in os.environ.items() if not name.startswith("PG")}
            return backup.run(label, *args, env={**env, "PGHOST": str(workspace)}, **kwargs)

        monkeypatch.setattr(recovery, "pg_postgres", as_disposable_postgres)
        with recovery.isolated_postgres(17):
            recovery.pg_sql("5432", "postgres", "CREATE DATABASE firedash_recovery_candidate")
            recovery.pg_sql(
                "5432",
                recovery.CANDIDATE_DB,
                "CREATE TABLE recovered_marker (value text); "
                "INSERT INTO recovered_marker VALUES ('validated')",
            )
            recovery.switch_database("5432")
            assert (
                recovery.pg_sql(
                    "5432", recovery.PRODUCTION_DB, "SELECT value FROM recovered_marker"
                )
                == "validated"
            )
            assert (
                recovery.pg_sql(
                    "5432",
                    "postgres",
                    "SELECT 1 FROM pg_database "
                    "WHERE datname IN ('firedash_recovery_candidate', 'firedash_recovery_retired')",
                )
                == ""
            )
        assert not workspace.exists()


def test_recovery_inventory_uses_encrypted_snapshot_tags_without_reading_each_dump(tmp_path):
    instance = Mock(spec=backup.Backup)
    release = "a" * 40
    instance.completed.return_value = [
        {
            "id": "b" * 64,
            "hostname": "fixture",
            "time": datetime.now(UTC).isoformat(),
            "tags": [backup.COMPLETE, f"{backup.RELEASE_TAG}{release}", f"{backup.POSTGRES_TAG}17"],
        }
    ]
    assert (
        recovery.list_recovery_points(instance, tmp_path / release)
        == instance.completed.return_value
    )
    instance.metadata.assert_not_called()
