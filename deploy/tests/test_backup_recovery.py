# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import json
import os
import pwd
import shutil
import socket
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from deploy.lib import backup, recovery
from deploy.lib import backup_setup as setup
from deploy.lib.recovery_validation import FAILURE_MESSAGES, UNKNOWN_FAILURE, RecoveryCheck


@pytest.fixture
def local_postgres(tmp_path, request):
    """Actual source/restore server using an unprivileged private Unix socket."""
    binary_dir = Path(backup.run("PostgreSQL tools", "pg_config", "--bindir").strip())
    if not (binary_dir / "initdb").is_file() or os.getuid() == 0:
        pytest.skip("Disposable unprivileged PostgreSQL server tools are unavailable.")
    data = tmp_path / "postgres-data"
    tcp = getattr(request, "param", False)
    port = "5432"
    if tcp:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = str(listener.getsockname()[1])
    address = "127.0.0.1" if tcp else ""
    # pytest workspace paths can exceed Unix socket sockaddr_un.sun_path.
    with pytest.MonkeyPatch.context() as monkeypatch:
        import tempfile

        with tempfile.TemporaryDirectory(prefix="fd-pg-", dir="/tmp") as name:
            socket_dir = Path(name)
            monkeypatch.setenv("LC_ALL", "C.utf8")
            backup.run(
                "Fixture init",
                binary_dir / "initdb",
                "-D",
                data,
                "--auth-local=trust",
                "--auth-host=scram-sha-256",
            )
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
                f"-k {socket_dir} -p {port} -c listen_addresses='{address}'",
            )
            try:
                yield socket_dir, port
            finally:
                backup.run("Fixture stop", binary_dir / "pg_ctl", "stop", "-w", "-D", data)


@pytest.fixture
def prepared_backup(tmp_path, monkeypatch):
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
    return backup.Backup(etc=etc, staging=backup.STAGING, release=release)


@pytest.fixture
def encrypted_repository(prepared_backup):
    if not shutil.which("restic"):
        pytest.skip("Restic is unavailable for disposable encrypted repository tests.")
    prepared_backup.restic("Fixture repository", "init")
    return prepared_backup


@pytest.mark.skipif(shutil.which("pg_config") is None, reason="PostgreSQL client tools unavailable")
def test_combined_backup_restores_files_and_database(
    local_postgres, encrypted_repository, tmp_path, monkeypatch
):
    instance = encrypted_repository
    local_postgres, port = local_postgres
    user = pwd.getpwuid(os.getuid()).pw_name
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
    for path in (
        accepted / "spool" / ".download-receipts",
        accepted / "imports",
        accepted / "quarantine",
        accepted / "sanitizer",
        publications / ".tmp",
    ):
        path.mkdir(parents=True)
        (path / "excluded").write_text("temporary files are never backed up")
    for path in ("tls-backup.conf", "tls-private-key.pem", "restic-repository"):
        (instance.etc / path).write_text("independent fixture data")
    for name in ("restic-password", "backup-pgpass"):
        configured_secret = accepted / name
        configured_secret.write_bytes((instance.etc / "credentials" / name).read_bytes())
        configured_secret.chmod(0o600)
        key = "PGPASSFILE" if name == "backup-pgpass" else "RESTIC_PASSWORD_FILE"
        instance.env[key] = str(configured_secret)
    for key, path in (
        ("RESTIC_REPOSITORY_FILE", accepted / "repository-location"),
        ("RESTIC_REST_PASSWORD_FILE", publications / "rest-backend"),
    ):
        path.write_text("independent fixture data")
        path.chmod(0o600)
        instance.config[key] = str(path)
    tls_password = accepted / "tls-backup-password"
    tls_password.write_text("independent fixture data")
    tls_password.chmod(0o600)
    instance.tls_settings["RESTIC_PASSWORD_FILE"] = str(tls_password)
    env = instance.etc / "fire-backend.env"
    env.write_text(
        f"REFERENCE_DATA_ACCEPTED_ROOT={accepted}\nPUBLICATION_ARTIFACT_ROOT={publications}\n"
        f"REPORT_TRANSFER_ROOT={accepted / 'spool'}\n"
        f"INGESTION_STAGING_ROOT={accepted / 'imports'}\n"
        f"REFERENCE_DATA_QUARANTINE_ROOT={accepted / 'quarantine'}\n"
        f"REFERENCE_DATA_SANITIZER_OUTPUT_ROOT={accepted / 'sanitizer'}\n"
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
    with instance.lock():
        snapshot = instance.create(recovery=True)
    assert snapshot is not None and previous is not None
    assert snapshot["id"] != previous["id"]
    assert snapshot["parent"] == previous["id"]
    inventory = json.loads(
        instance.restic("Read combined inventory", "ls", "--json", snapshot["id"]).splitlines()[0]
    )
    assert set(inventory["paths"]) == {
        str(instance.staging / "database.dump"),
        str(instance.staging / "recovery.json"),
        str(env),
        str(install),
        str(accepted),
        str(publications),
        *(str(instance.etc / "credentials" / name) for name in backup.CREDENTIALS),
    }
    nodes = {
        row["path"]
        for line in instance.restic(
            "Read combined files", "ls", "--json", snapshot["id"]
        ).splitlines()
        if (row := json.loads(line)).get("struct_type") == "node"
    }
    assert nodes == {
        str(instance.staging / "database.dump"),
        str(instance.staging / "recovery.json"),
        str(env),
        str(install),
        str(accepted),
        str(accepted / "durable"),
        str(publications),
        str(publications / "durable"),
        *(str(instance.etc / "credentials" / name) for name in backup.CREDENTIALS),
        *map(
            str, (instance.staging, instance.etc, instance.etc / "credentials", *env.parents[1:-1])
        ),
    }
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
    recovery.restore_db(dump, port=port, database="restored", host=local_postgres)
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
            assert len(instance.completed(own=True)) == 3
            assert len(instance.snapshots("--tag", backup.PENDING)) == 1
            assert not (instance.staging / "database.dump").exists()
    finally:
        unreadable.unlink()
    instance.env["PGPASSFILE"] = str(instance.etc / "credentials" / "backup-pgpass")
    instance.env["RESTIC_PASSWORD_FILE"] = str(instance.etc / "credentials" / "restic-password")
    accepted.rename(accepted.with_suffix(".missing"))
    with instance.lock(), pytest.raises(backup.BackupError, match="storage root is missing"):
        instance.create()
    assert len(instance.completed(own=True)) == 3


ASSESSMENT = datetime(2027, 1, 4, 0, 0, tzinfo=UTC)


def retention_point(key, when, tag=backup.COMPLETE):
    return {"id": key * 64, "hostname": "source-fixture", "time": when.isoformat(), "tags": [tag]}


@pytest.fixture
def retention(prepared_backup, monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = ASSESSMENT
    monkeypatch.setattr(backup, "datetime", clock)
    repository = Mock()
    monkeypatch.setattr(prepared_backup, "restic", repository)
    return prepared_backup, repository, clock


def operations(repository):
    return [call.args[1] for call in repository.call_args_list]


@pytest.mark.parametrize(
    ("historical", "hourly", "daily"),
    [
        ("2026-12-18T04:15:15.945436", "2026-12-25T04:15:11.593799", "2026-12-25T04:45:13"),
        ("2026-12-20T04:15:31.913653", "2026-12-27T04:15:18.349330", "2026-12-27T04:45:25"),
    ],
)
def test_prune_between_hourly_decisions(retention, historical, hourly, daily):
    instance, repo, clock = retention
    old, created, prune_time = [
        datetime.fromisoformat(t + "+00:00") for t in (historical, hourly, daily)
    ]
    fresh = retention_point("a", created)
    inventory = json.dumps([retention_point("b", old), fresh])
    clock.now.return_value = created
    repo.side_effect = [inventory, "[]"]
    instance.forget_expired()
    assert operations(repo) == ["snapshots"] * 2
    repo.reset_mock()
    clock.now.return_value = prune_time
    repo.side_effect = [inventory, "[]", "", json.dumps([fresh]), ""]
    instance.prune()
    assert operations(repo) == ["snapshots", "snapshots", "forget", "snapshots", "prune"]
    assert repo.call_args_list[2].args[2:] == ("b" * 64,)


def test_fixed_cutoff_and_pending_batch(retention):
    instance, repo, clock = retention
    cutoff = ASSESSMENT - timedelta(days=7)
    kept = [
        retention_point("a", ASSESSMENT),
        retention_point("b", cutoff + timedelta(microseconds=1)),
        retention_point("c", cutoff + timedelta(seconds=3)),
    ]
    expired = [
        retention_point("d", cutoff.astimezone(timezone(timedelta(hours=3)))),
        retention_point("e", cutoff - timedelta(microseconds=1)),
    ]
    pending = retention_point("f", cutoff - timedelta(seconds=3), backup.PENDING)
    clock.now.side_effect = [ASSESSMENT, ASSESSMENT, ASSESSMENT + timedelta(minutes=1)]
    repo.side_effect = [
        json.dumps(kept + expired),
        json.dumps([pending]),
        "",
        json.dumps(kept),
        "[]",
        "",
    ]
    instance.prune()
    assert operations(repo) == [
        "snapshots",
        "snapshots",
        "forget",
        "snapshots",
        "snapshots",
        "prune",
    ]
    assert repo.call_args_list[2].args[2:] == tuple(c * 64 for c in "def")


@pytest.mark.parametrize("age", [0, 7200])
def test_daily_no_changes(retention, age, capsys):
    instance, repo, _ = retention
    repo.side_effect = [
        json.dumps([retention_point("a", ASSESSMENT - timedelta(seconds=age))]),
        "[]",
        "",
    ]
    instance.prune()
    assert operations(repo) == ["snapshots", "snapshots", "prune"]
    assert "Daily encrypted repository pruning complete." in capsys.readouterr().out


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [retention_point("a", ASSESSMENT - timedelta(seconds=7200, microseconds=1))],
        [retention_point("a", ASSESSMENT - timedelta(days=8))],
        [retention_point("a", ASSESSMENT)] * 2,
        [dict(retention_point("a", ASSESSMENT), hostname="foreign")],
        [retention_point("a", ASSESSMENT, "legacy")],
        [retention_point("bad", ASSESSMENT)],
        [retention_point("a", ASSESSMENT.replace(tzinfo=None))],
    ],
)
def test_invalid_or_stale_inventory(retention, rows):
    instance, repo, _ = retention
    repo.return_value = json.dumps(rows)
    with pytest.raises(backup.BackupError):
        instance.prune()
    assert operations(repo) == ["snapshots"]


@pytest.mark.parametrize(
    "failure", ["initial", "pending", "forget", "refresh", "unchanged", "missing", "empty", "prune"]
)
def test_failed_daily_reconciliation_and_retry(retention, failure):
    instance, repo, _ = retention
    fresh = retention_point("a", ASSESSMENT)
    current = json.dumps([fresh])
    before = json.dumps([fresh, retention_point("b", ASSESSMENT - timedelta(days=8))])
    replies: list[str | backup.BackupError] = [before, "[]", "", current, ""]
    commands = ["snapshots", "snapshots", "forget", "snapshots", "prune"]
    if failure in ("unchanged", "missing", "empty"):
        replies[3] = {
            "unchanged": before,
            "missing": json.dumps([retention_point("c", ASSESSMENT)]),
            "empty": "[]",
        }[failure]
        index = 3
    else:
        index = ["initial", "pending", "forget", "refresh", "prune"].index(failure)
        replies[index] = backup.BackupError("Repository operation failed.")
    repo.side_effect = replies
    with pytest.raises(backup.BackupError):
        instance.prune()
    assert operations(repo) == commands[: index + 1]
    repo.reset_mock()
    repo.side_effect = [current, "[]", ""]
    instance.prune()
    assert operations(repo) == ["snapshots", "snapshots", "prune"]


def test_pending_removal_must_be_verified(retention):
    instance, repo, _ = retention
    current = json.dumps([retention_point("a", ASSESSMENT)])
    pending = json.dumps([retention_point("b", ASSESSMENT - timedelta(days=8), backup.PENDING)])
    repo.side_effect = [current, pending, "", current, pending]
    with pytest.raises(backup.BackupError, match="Pending backup retention"):
        instance.prune()
    assert operations(repo) == ["snapshots", "snapshots", "forget", "snapshots", "snapshots"]


@pytest.mark.parametrize("command", ["status", "prune"])
@pytest.mark.parametrize("ahead", [timedelta(microseconds=1), timedelta(days=1)])
def test_future_backup_blocks_retention(retention, command, ahead):
    instance, repo, _ = retention
    repo.return_value = json.dumps(
        [
            retention_point("a", ASSESSMENT),
            retention_point("b", ASSESSMENT - timedelta(days=8)),
            retention_point("c", ASSESSMENT + ahead),
        ]
    )
    with pytest.raises(backup.BackupError, match="timestamp is in the future"):
        getattr(instance, command)()
    assert operations(repo) == ["snapshots"]


@pytest.mark.parametrize(
    ("clock_shift", "error"),
    [
        (timedelta(seconds=1), "Backup is stale"),
        (-timedelta(hours=2, microseconds=1), "timestamp is in the future"),
    ],
)
def test_recheck_freshness_after_forget(retention, clock_shift, error):
    instance, repo, clock = retention
    fresh = retention_point("a", ASSESSMENT - timedelta(hours=2))
    expired = retention_point("b", ASSESSMENT - timedelta(days=7))
    clock.now.side_effect = [ASSESSMENT, ASSESSMENT, ASSESSMENT + clock_shift]
    repo.side_effect = [json.dumps([fresh, expired]), "[]", "", json.dumps([fresh])]
    with pytest.raises(backup.BackupError, match=error):
        instance.prune()
    assert operations(repo) == ["snapshots", "snapshots", "forget", "snapshots"]


def test_status_is_strict_and_read_only(retention, capsys):
    instance, repo, _ = retention
    repo.return_value = json.dumps(
        [retention_point("a", ASSESSMENT), retention_point("b", ASSESSMENT - timedelta(days=7))]
    )
    with pytest.raises(backup.BackupError, match="Logical retention overrun"):
        instance.status()
    assert "Last complete backup" in capsys.readouterr().out
    assert operations(repo) == ["snapshots"]
    with (
        instance.lock(),
        pytest.raises(backup.BackupError, match="holds the lock"),
        instance.lock(),
    ):
        instance.prune()
    assert operations(repo) == ["snapshots"]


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
    instance.prune()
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


def test_systemd_hold_survives_takeover_failure_until_explicit_release(
    tmp_path, recovery_unit_state
):
    guards, actions, runner = recovery_unit_state
    runner.side_effect = backup.BackupError("quiesce failed")
    with pytest.raises(backup.BackupError, match="quiesce failed"):
        recovery.enter_maintenance(tmp_path)
    assert all(not activation_allowed(path) for path in guards)
    assert recovery.maintenance_pending()
    assert ("stop", "nginx.service") in [call.args for call in actions.call_args_list]
    assert ("start", "nginx.service") not in [call.args for call in actions.call_args_list]
    runner.side_effect = None
    recovery.enter_maintenance(tmp_path)
    recovery.release_services(
        tmp_path, {"FIREDASH_PUBLIC_ORIGIN": "https://fixture.test"}, backup_configured=True
    )
    assert not recovery.maintenance_pending()
    actions.assert_any_call("start", "nginx.service")
    actions.assert_called_with("daemon-reload")


def test_missing_or_symlinked_restored_files_are_blocked(tmp_path):
    with pytest.raises(FileNotFoundError):
        recovery.check_tree(tmp_path / "missing")
    (tmp_path / "escape").symlink_to("/etc")
    with pytest.raises(backup.BackupError, match="symbolic link"):
        recovery.check_tree(tmp_path)


@pytest.mark.parametrize(
    ("check", "routine", "args"),
    [
        (RecoveryCheck.SCHEMA, "verify_schema", []),
        (RecoveryCheck.CREDENTIALS, "verify_keys", []),
        (RecoveryCheck.ASSETS, "verify_assets", []),
        (RecoveryCheck.RUNTIME, "verify_web_runtime", ["--runtime"]),
    ],
)
def test_recovery_command_reports_only_fixed_group(check, routine, args, monkeypatch, capsys):
    from apps.privacy.management.commands import verify_firedash_recovery as verifier

    for name in ("verify_schema", "verify_keys", "verify_assets", "verify_web_runtime"):
        monkeypatch.setattr(verifier, name, Mock())
    getattr(verifier, routine).side_effect = ValueError("private fixture path or data")
    with pytest.raises(SystemExit) as failure:
        verifier.Command().run_from_argv(["manage.py", "verify_firedash_recovery", *args])
    assert failure.value.code == check
    assert capsys.readouterr() == ("", f"CommandError: {FAILURE_MESSAGES[check]}\n")


@pytest.mark.parametrize(
    ("code", "message"),
    [
        *FAILURE_MESSAGES.items(),
        (1, UNKNOWN_FAILURE),
        (None, UNKNOWN_FAILURE),
    ],
)
def test_recovery_wrapper_reports_only_fixed_group(tmp_path, capsys, code, message):
    if code is not None:
        interpreter = tmp_path / "venv/bin/python"
        interpreter.parent.mkdir(parents=True)
        interpreter.symlink_to(sys.executable)
        (tmp_path / "manage.py").write_text(
            "import sys\n"
            "print('private fixture output')\n"
            "print('private fixture diagnostics', file=sys.stderr)\n"
            f"sys.exit({int(code)})\n",
            encoding="utf-8",
        )
    with pytest.raises(backup.BackupError) as failure:
        recovery.manage(tmp_path, {}, "verify_firedash_recovery")
    assert str(failure.value) == message
    assert failure.value.__suppress_context__
    assert capsys.readouterr() == ("", "")


@pytest.mark.skipif(shutil.which("pg_config") is None, reason="PostgreSQL client tools unavailable")
@pytest.mark.parametrize("local_postgres", [True], indirect=True)
def test_restored_application_schema_privileges_and_active_file(
    local_postgres, encrypted_repository, tmp_path, monkeypatch, capsys
):
    """Validate an exact rollback point and exercise the real restored application."""
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

    from apps.application_secrets.crypto import generate_application_secret_keyring
    from apps.report_transfer.contract import public_key_pem

    instance = encrypted_repository
    local_postgres, port = local_postgres
    source_release = instance.release
    project = Path(__file__).resolve().parents[2]
    (source_release / "venv").symlink_to(Path(sys.executable).parent.parent)
    (source_release / "manage.py").symlink_to(project / "manage.py")
    (source_release / "deploy").symlink_to(project / "deploy")
    with (instance.etc / "backup.env").open("a") as configuration:
        configuration.write(
            f"BACKUP_PG_HOST=127.0.0.1\nBACKUP_PG_PORT={port}\nBACKUP_PG_USER=backup_role\n"
            "BACKUP_PG_DATABASE=fire_backend\n"
        )
    instance.config = backup.read(instance.etc / "backup.env")
    source_connection = ("-Xw", "-h", local_postgres, "-p", port)
    backup.run(
        "Fixture roles",
        "psql",
        *source_connection,
        "-d",
        "postgres",
        "-c",
        "CREATE ROLE database_owner LOGIN; CREATE ROLE application_runtime LOGIN; "
        "CREATE ROLE backup_role LOGIN PASSWORD 'rollback-fixture'",
    )
    Path(instance.env["PGPASSFILE"]).write_text(
        f"127.0.0.1:{port}:fire_backend:backup_role:rollback-fixture\n"
    )
    backup.run(
        "Fixture database",
        "createdb",
        "-h",
        local_postgres,
        "-p",
        port,
        "-O",
        "database_owner",
        "fire_backend",
    )
    source_database = (*source_connection, "-d", "fire_backend")
    backup.run("Fixture PostGIS", "psql", *source_database, "-c", "CREATE EXTENSION postgis")
    with monkeypatch.context() as context:
        context.setattr(
            recovery,
            "pg_postgres",
            lambda label, *args, **kwargs: backup.run(
                label, *args, env={**os.environ, "PGHOST": str(local_postgres)}, **kwargs
            ),
        )
        recovery.verify_target_database(
            port,
            int(Path(backup.run("PostgreSQL tools", "pg_config", "--bindir").strip()).parent.name),
        )
    publication_root = tmp_path / "source-publications"
    source_paths = {
        "REFERENCE_DATA_ACCEPTED_ROOT": tmp_path / "accepted",
        "PUBLICATION_ARTIFACT_ROOT": publication_root,
    }
    for path in source_paths.values():
        path.mkdir()
    runtime = {
        "POSTGRES_DB": "fire_backend",
        "POSTGRES_HOST": "127.0.0.1",
        "POSTGRES_PORT": port,
        "POSTGRES_USER": "database_owner",
        "POSTGRES_PASSWORD": "fixture",
        "DJANGO_SECRET_KEY": "fixture-secret",
        "FIREDASH_PUBLIC_ORIGIN": "https://fixture.test",
        "DJANGO_ALLOWED_HOSTS": "fixture.test",
        "PUBLICATION_ARTIFACT_TEMP_ROOT": str(publication_root / ".tmp"),
        **{key: str(path) for key, path in source_paths.items()},
    }
    spool = source_paths["REFERENCE_DATA_ACCEPTED_ROOT"] / "excluded-spool"
    spool.mkdir()
    (spool / "excluded.jwe").write_bytes(b"fixture payload")
    runtime["REPORT_TRANSFER_ROOT"] = str(spool)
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
    recipient_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    (credentials / "feedback-keyring.json").write_text(
        json.dumps(
            {
                "keys": {
                    "feedback-1": recipient_key.private_bytes(
                        serialization.Encoding.PEM,
                        serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption(),
                    ).decode("ascii"),
                }
            }
        )
    )
    (credentials / "feedback-public-key.json").write_text(
        json.dumps(
            {"kid": "feedback-1", "public_key_pem": public_key_pem(recipient_key.public_key())}
        )
    )
    isolation = tmp_path / "work"
    isolation.mkdir()
    app_env = recovery.recovery_environment(
        runtime, runtime, source_paths, credentials, socket=local_postgres, workspace=isolation
    )
    app_env["POSTGRES_PORT"] = port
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
from os import getgid
from unittest.mock import patch
from django.conf import settings
from apps.accounts.models import User
from datetime import timedelta
from uuid import uuid4
from django.utils import timezone
from apps.authorization.models import DepartmentMembership
from apps.organizations.models import Department, Station
from apps.privacy.models import PrivacyInvitation, PrivacySubject
from apps.privacy.tests.test_consent_engine import DECLINED, PERSONNEL, _publish, _submit, _version
from apps.publications.models import DatasetScopeState
from apps.publications.tests.test_fire_plan_v2_delivery import build_recovery_fire_plan_fixture
from apps.reference_data.models import FirePlan
from apps.report_transfer.models import ReportSubmission, ReportTransfer
from apps.report_transfer.tests.fixtures import request_context

actor = User.objects.create(email="fixture@fixture.test", display_name="Fixture")
department = Department.objects.create(name="Fixture", short_code="FD", created_by=actor)
content = b"fixture PDF bytes"
(settings.REFERENCE_DATA_ACCEPTED_ROOT / "fixture.pdf").write_bytes(content)
FirePlan.objects.create(
    department=department, external_identifier="fixture", document_key="fixture.pdf",
    file_size=len(content), page_count=1, sha256=sha256(content).hexdigest(),
    uploaded_by=actor,
)
scope = DatasetScopeState.objects.create(
    department=department, dataset_type_code="department_fire_plans",
)
with patch("apps.publications.artifacts._fire_nginx_gid", return_value=getgid()):
    build_recovery_fire_plan_fixture(department, scope, legacy_path=True, obsolete_field=True)
    build_recovery_fire_plan_fixture(department, scope, version=2)
DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
station = Station.objects.create(department=department, name="Station", short_code="STA")
subject = PrivacySubject.objects.create(
    department=department, email="subject@fixture.test", first_name="Confirmed",
    last_name="Name", station=station,
)
tenant = actor, department, subject
purpose = _version(tenant, PERSONNEL)
portal = _publish(tenant, purpose)
from apps.privacy.models import PrivacyPolicy
PrivacyPolicy.objects.create(department=department, updated_by=actor, portal_enabled=True)
_submit(tenant, portal, {purpose.definition_id: DECLINED})
PrivacyInvitation.objects.create(
    department=department, subject=subject, actor=actor, requested_version=portal,
    queued_at=timezone.now(), batch_id=uuid4(), delivery="SENDING",
)
installation, person, _ = request_context.__wrapped__(None)
station = Station.objects.create(
    department=person.department, name="Report location", short_code="REP",
)
now = timezone.now()
from apps.feedback import services as feedback
import json
vector=json.loads((settings.BASE_DIR/"apps/feedback/vector.json").read_bytes())
ticket=feedback.FeedbackTicket(department=person.department, station_id=station.pk,
    installation_id=installation.pk, count=0)
ticket.subject=feedback.seal(ticket,"subject","Plan")
payload=feedback.seal(ticket,"payload",json.dumps(vector["package"]))
ticket.size=len(ticket.subject)+len(payload)
ticket.save()
feedback.FeedbackPolicy.objects.create(department=ticket.department,used=ticket.size)
feedback.FeedbackPayload.objects.create(ticket=ticket,ciphertext=payload)
digest=feedback.fingerprint("submission",installation.pk,uuid4())
feedback.FeedbackReplay.objects.create(ticket=ticket,digest=digest,upload="b"*64,
    scope=feedback.scope_digest(ticket.department_id,station.pk,digest,"b"*64))
feedback.FeedbackNotification.objects.create(ticket=ticket,recipient=actor,due=now)
report = ReportSubmission.objects.create(
    installation=installation, recipient=person, department=person.department,
    station=station, submission_id=uuid4(), report_id=uuid4(),
    expires_at=now + timedelta(hours=48), payload_digest="a" * 64, payload_key="excluded.jwe",
)
transfer = ReportTransfer.objects.create(
    installation=installation, recipient=person, transfer_request_id=uuid4(),
    request_digest="b" * 64, recipient_email_digest="c" * 64, token_digest="d" * 64,
    issued_at=now, token_expires_at=now + timedelta(hours=1),
)
transfer.submissions.add(report)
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
        "Fixture target",
        "createdb",
        "-h",
        local_postgres,
        "-p",
        port,
        "-O",
        "database_owner",
        "recovered",
    )
    monkeypatch.setattr(recovery, "pg_postgres", backup.run)
    recovery.restore_db(dump, port=port, database="recovered", host=local_postgres)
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
    restored_env["POSTGRES_PORT"] = port
    recovery.manage(source_release, restored_env, "verify_firedash_recovery")
    (paths["REFERENCE_DATA_ACCEPTED_ROOT"] / "fixture.pdf").unlink()
    with pytest.raises(backup.BackupError, match="accepted sources or publication references"):
        recovery.manage(source_release, restored_env, "verify_firedash_recovery")
    (paths["REFERENCE_DATA_ACCEPTED_ROOT"] / "fixture.pdf").write_bytes(b"fixture PDF bytes")
    (recovered_credentials / "publication-signing-key").unlink()
    with pytest.raises(backup.BackupError, match="required credentials or key versions"):
        recovery.manage(source_release, restored_env, "verify_firedash_recovery")

    # The source and restored fixture initially share a disposable cluster.
    # Rollback validation itself must restore into a separate private cluster.
    import tempfile

    tester = pwd.getpwuid(os.getuid())
    monkeypatch.setattr(recovery.pwd, "getpwnam", lambda user: tester)
    monkeypatch.setattr(recovery, "pg_postgres", backup.run)
    monkeypatch.setattr(recovery, "check_capacity", Mock())
    manage = recovery.manage

    def exercise_running_app(release, env, command, *args):
        result = manage(release, env, command, *args)
        if command != "verify_firedash_recovery":
            return result
        with pytest.raises(backup.BackupError, match="web runtime identity or service credentials"):
            manage(
                release,
                {**env, "POSTGRES_USER": "database_owner"},
                "verify_firedash_recovery",
                "--runtime",
            )
        manage(release, env, "verify_firedash_recovery", "--runtime")
        Path(env["INGESTION_STAGING_ROOT"]).mkdir(exist_ok=True)
        manage(
            release,
            env,
            "shell",
            "-c",
            "from apps.privacy.models import PrivacyPolicy; "
            "assert PrivacyPolicy.objects.filter(portal_enabled=True).count()==1",
        )
        for count in (1, 0):
            summary = manage(release, env, "prepare_firedash_recovery", "--quiesced")
            assert f"Member portals disabled: {count}." in summary
        manage(
            release,
            env,
            "shell",
            "-c",
            """
from apps.privacy.models import PrivacyDeclaration, PrivacyInvitation, PrivacySubject, PrivacyPolicy
assert not PrivacyPolicy.objects.filter(portal_enabled=True).exists()
from apps.privacy.tests.test_consent_engine import DECLINED, PERSONNEL, _state
from apps.report_transfer.models import ReportSubmission, ReportTransfer
subject = PrivacySubject.objects.get()
invitation = PrivacyInvitation.objects.get()
assert _state((invitation.actor, subject.department, subject), PERSONNEL) == DECLINED
assert PrivacyDeclaration.objects.count() == 1
assert invitation.delivery == "UNKNOWN"
from apps.feedback import services as feedback
assert feedback.FeedbackNotification.objects.get().state=="retired"
assert feedback.read(feedback.FeedbackTicket.objects.get(),"subject")==b"Plan"
report = ReportSubmission.objects.get()
assert (report.state, report.payload_key, report.deletion_reason) == ("EXPIRED", "", "")
assert report.payload_digest == "a" * 64
transfer = ReportTransfer.objects.get()
assert transfer.revoked_at and transfer.mail_state == "UNKNOWN"
assert not transfer.submissions.exists()
""",
        )
        process = subprocess.Popen(
            [
                release / "venv/bin/gunicorn",
                "--workers",
                "1",
                "--bind",
                f"unix:{web_socket}",
                "config.wsgi:application",
            ],
            env={**env, "DJANGO_SETTINGS_MODULE": "config.settings.production"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            recovery.systemd_helper(
                release,
                "Real local application health",
                "health_probe",
                "fixture.test",
                str(web_socket),
            )
        finally:
            process.terminate()
            process.wait(timeout=15)

        return result

    with tempfile.TemporaryDirectory(prefix="fd-r48-", dir="/tmp") as name:
        monkeypatch.setattr(recovery, "ISOLATED_ROOT", Path(name) / "database")
        web_socket = Path(name) / "web.sock"
        runtime["POSTGRES_USER"] = "application_runtime"
        with instance.lock(), monkeypatch.context() as context:
            context.setattr(recovery, "manage", exercise_running_app)
            recovery.validate_rollback(instance, source_release, runtime, port, isolation)
        rollback = instance.completed(own=True)[0]
        assert rollback["id"] != snapshot["id"]
        assert f"Validated rollback snapshot {rollback['id']}." in capsys.readouterr().out
        assert snapshot["id"] in {point["id"] for point in instance.completed(own=True)}
        (source_paths["REFERENCE_DATA_ACCEPTED_ROOT"] / "fixture.pdf").unlink()
        with (
            instance.lock(),
            pytest.raises(backup.BackupError, match="accepted sources or publication references"),
        ):
            recovery.validate_rollback(instance, source_release, runtime, port, isolation)
        assert "Validated rollback snapshot" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("takeover", "rollback_failure", "bypass", "review", "release"),
    [
        ("", False, "", False, ""),
        ("TAKEOVER", False, "", False, ""),
        ("TAKEOVER", False, "", True, ""),
        ("TAKEOVER", False, "", True, "RELEASE FIREDASH"),
        ("TAKEOVER", True, "", False, ""),
        ("TAKEOVER", True, "CONTINUE WITHOUT VALIDATED ROLLBACK", True, "RELEASE FIREDASH"),
    ],
)
def test_wizard_requires_separate_production_review_and_release(
    tmp_path, monkeypatch, capsys, takeover, rollback_failure, bypass, review, release
):
    from contextlib import nullcontext

    instance = Mock(spec=backup.Backup)
    instance.release = tmp_path
    instance.etc = tmp_path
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
    environment = {
        "FIREDASH_PUBLIC_ORIGIN": "https://fixture.test",
        "POSTGRES_HOST": "127.0.0.1",
        "POSTGRES_DB": "fire_backend",
    }
    instance.database_connection.return_value = backup.DatabaseConnection(
        "127.0.0.1", "5433", "fire_backend", "backup_role"
    )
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
        "manage": Mock(return_value="Member portals disabled: 1."),
        "verify_target_database": Mock(),
        "maintenance_pending": Mock(return_value=False),
        "enter_maintenance": Mock(),
        "restore_candidate": Mock(),
        "install_recovered_files": Mock(return_value=environment),
        "switch_database": Mock(),
        "privilege_check": Mock(),
        "verify_runtime_storage": Mock(),
        "validate_rollback": Mock(wraps=recovery.validate_rollback if rollback_failure else None),
        "verify_running_application": Mock(),
        "review_authorizations": Mock(return_value=bool(review)),
        "run": Mock(),
        "release_services": Mock(),
    }

    def review_after_health(*args):
        handlers["verify_running_application"].assert_called_once()
        return review

    handlers["verify_target_database"].side_effect = lambda *args: handlers[
        "enter_maintenance"
    ].assert_called_once()
    handlers["review_authorizations"].side_effect = review_after_health
    for name, handler in handlers.items():
        monkeypatch.setattr(recovery, name, handler)
    answers = iter(
        ("1", "VALIDATE", takeover, "REPLACE PRODUCTION")
        + ((bypass,) if rollback_failure else ())
        + (release,)
    )
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    original_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda path: path.name == "initdb" or original_is_file(path),
    )
    recovery.wizard(instance)
    if not takeover:
        handlers["enter_maintenance"].assert_not_called()
        handlers["restore_candidate"].assert_not_called()
        handlers["release_services"].assert_not_called()
        return
    handlers["enter_maintenance"].assert_called_once()
    handlers["validate_rollback"].assert_called_once()
    if rollback_failure:
        assert "does not match the prepared production rollback source" in capsys.readouterr().out
        instance.create.assert_not_called()
    if rollback_failure and not bypass:
        handlers["restore_candidate"].assert_not_called()
        handlers["install_recovered_files"].assert_not_called()
        handlers["release_services"].assert_not_called()
        return
    handlers["restore_candidate"].assert_called_once()
    handlers["manage"].assert_any_call(
        tmp_path, environment, "prepare_firedash_recovery", "--quiesced"
    )
    if release:
        handlers["release_services"].assert_called_once()
    else:
        handlers["release_services"].assert_not_called()


def test_isolated_postgres_and_atomic_database_switch(monkeypatch):
    import tempfile

    binary_dir = Path(backup.run("PostgreSQL tools", "pg_config", "--bindir").strip())
    if os.getuid() == 0 or not (binary_dir / "initdb").exists():
        pytest.skip("Debian PostgreSQL server tools and an unprivileged test user are required.")
    major = int(binary_dir.parent.name)
    with tempfile.TemporaryDirectory(prefix="fd-switch-", dir="/tmp") as name:
        workspace = Path(name) / "isolated"
        tester = pwd.getpwuid(os.getuid())
        monkeypatch.setattr(recovery, "ISOLATED_ROOT", workspace)
        monkeypatch.setattr(recovery.pwd, "getpwnam", lambda user: tester)

        def as_disposable_postgres(label, *args, **kwargs):
            env = {name: value for name, value in os.environ.items() if not name.startswith("PG")}
            return backup.run(label, *args, env={**env, "PGHOST": str(workspace)}, **kwargs)

        monkeypatch.setattr(recovery, "pg_postgres", as_disposable_postgres)
        with recovery.isolated_postgres(major):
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


def activation_allowed(path):
    if not path.exists():
        return True
    triggers = []
    for line in path.read_text().splitlines()[1:]:
        value = line.removeprefix("ConditionPathExists=")
        condition = value.removeprefix("|")
        matches = Path(condition.removeprefix("!")).exists() != condition.startswith("!")
        if value.startswith("|"):
            triggers.append(matches)
        elif not matches:
            return False
    return not triggers or any(triggers)


@pytest.fixture
def recovery_unit_state(tmp_path, monkeypatch):
    guards = [tmp_path / f"{name}.d" / recovery.GUARD_NAME for name in recovery.UNITS]
    monkeypatch.setattr(recovery, "guard_paths", lambda: guards)
    for name in ("APPLICATION_PERMISSION", "RELEASE_PERMISSION", "PRIVATE_PERMISSION"):
        monkeypatch.setattr(recovery, name, tmp_path / "run" / name)
    monkeypatch.setattr(recovery, "RUNTIME_PROBE", tmp_path / "run" / "web-preflight.conf")
    (tmp_path / "run").mkdir()
    monkeypatch.setattr(
        recovery,
        "regular_file",
        lambda path, **kwargs: backup.regular_file(path, owner=os.getuid(), **kwargs),
    )
    runner = Mock()

    def control(*args):
        if args[0] == "cat":
            return "\n".join(path.read_text() for path in guards)
        return ""

    services = Mock(side_effect=control)
    monkeypatch.setattr(recovery, "systemctl", services)
    monkeypatch.setattr(recovery, "run", runner)
    recovery.enter_maintenance(tmp_path)
    services.reset_mock()
    runner.reset_mock()
    return guards, services, runner


@pytest.mark.parametrize("failure", ("start", "readiness", "none"))
def test_private_probe_runs_only_the_web_service(tmp_path, recovery_unit_state, failure):
    guards, services, runner = recovery_unit_state
    inspect_units = services.side_effect

    def control(*args):
        if args == ("start", *recovery.BACKEND_UNITS):
            assert all(path.is_file() for path in guards)
            assert [
                unit
                for unit, path in zip(recovery.UNITS, guards, strict=True)
                if activation_allowed(path)
            ] == list(recovery.BACKEND_UNITS)
            assert recovery.RUNTIME_PROBE.read_bytes() == recovery.RUNTIME_PROBE_CONTENT
            if failure == "start":
                raise backup.BackupError("web startup failed")
        return inspect_units(*args)

    services.side_effect = control
    if failure == "readiness":
        runner.side_effect = backup.BackupError("readiness failed")
    runtime = {"FIREDASH_PUBLIC_ORIGIN": "https://fixture.test"}
    if failure == "none":
        recovery.verify_running_application(tmp_path, runtime)
    else:
        with pytest.raises(backup.BackupError, match="failed"):
            recovery.verify_running_application(tmp_path, runtime)
    assert all(not activation_allowed(path) for path in guards)
    assert not recovery.RUNTIME_PROBE.exists() and not recovery.PRIVATE_PERMISSION.exists()
    assert [call.args for call in services.call_args_list if call.args[0] == "start"] == [
        ("start", *recovery.BACKEND_UNITS)
    ]
    services.assert_any_call("stop", *recovery.BACKEND_UNITS)


@pytest.mark.parametrize("failure", ("socket", "service", "timer", "https", "interrupt"))
def test_incomplete_release_reinstates_public_hold(tmp_path, recovery_unit_state, failure):
    guards, services, runner = recovery_unit_state
    inspect_units = services.side_effect

    def command(label, *args):
        if label == "Installer service quiescence":
            return
        assert all(path.is_file() for path in guards)
        assert activation_allowed(guards[0]) == (label == "HTTPS liveness/readiness")
        assert recovery.APPLICATION_PERMISSION.is_file()
        if label == "Installer socket activation" and failure == "socket":
            raise backup.BackupError("socket activation failed")
        if label == "HTTPS liveness/readiness":
            if failure == "https":
                raise backup.BackupError("HTTPS readiness failed")
            if failure == "interrupt":
                raise KeyboardInterrupt

    def control(*args):
        failed_unit = {
            "service": "fire-publication-delivery.service",
            "timer": "fire-report-expiry.timer",
        }.get(failure)
        if args == ("is-active", "--quiet", failed_unit):
            raise backup.BackupError("required unit failed")
        return inspect_units(*args)

    runner.side_effect = command
    services.side_effect = control
    with pytest.raises((backup.BackupError, KeyboardInterrupt)):
        recovery.release_services(
            tmp_path, {"FIREDASH_PUBLIC_ORIGIN": "https://fixture.test"}, backup_configured=True
        )
    assert all(path.is_file() and not activation_allowed(path) for path in guards)
    services.assert_any_call("stop", "nginx.service")
    if failure in ("socket", "service", "timer"):
        assert ("start", "nginx.service") not in [call.args for call in services.call_args_list]
    assert runner.call_args.args[0] == "Installer service quiescence"


@pytest.mark.parametrize("reboot", (False, True))
def test_restart_reconciles_abandoned_release(tmp_path, recovery_unit_state, reboot):
    guards, services, runner = recovery_unit_state
    # Durable state left by abrupt termination after HTTPS was permitted.
    recovery.APPLICATION_PERMISSION.touch()
    recovery.RELEASE_PERMISSION.touch()
    assert activation_allowed(guards[0])
    if reboot:
        shutil.rmtree(recovery.RELEASE_PERMISSION.parent)
        recovery.RELEASE_PERMISSION.parent.mkdir()
        assert all(not activation_allowed(path) for path in guards)
    recovery.reconcile_maintenance(tmp_path)
    assert all(path.is_file() and not activation_allowed(path) for path in guards)
    services.assert_any_call("stop", "nginx.service")
    assert all(call.args[0] != "start" for call in services.call_args_list)
    assert runner.call_args.args[0] == "Installer service quiescence"


def test_cleanup_after_durable_release_cannot_reinstate_partial_hold(
    tmp_path, recovery_unit_state, monkeypatch
):
    guards, services, _ = recovery_unit_state
    remove = recovery.remove_guard

    def interrupt_cleanup(path, marker):
        if path == guards[2]:
            raise KeyboardInterrupt
        remove(path, marker)

    with monkeypatch.context() as context:
        context.setattr(recovery, "remove_guard", interrupt_cleanup)
        with pytest.raises(KeyboardInterrupt):
            recovery.release_services(
                tmp_path, {"FIREDASH_PUBLIC_ORIGIN": "https://fixture.test"}, backup_configured=True
            )
    assert not recovery.maintenance_pending()
    assert guards[2].is_file()
    assert all(activation_allowed(path) for path in guards)
    assert not list(recovery.RELEASE_PERMISSION.parent.iterdir())
    services.reset_mock()
    recovery.reconcile_maintenance(tmp_path)
    assert not any(path.exists() for path in guards)
    services.assert_called_once_with("daemon-reload")


def test_legacy_and_conflicting_recovery_drop_ins(tmp_path, recovery_unit_state):
    guards, services, _ = recovery_unit_state
    guards[0].write_bytes(recovery.LEGACY_INGRESS_GUARD)
    guards[1].write_bytes(recovery.LEGACY_GUARD)
    recovery.reconcile_maintenance(tmp_path)
    assert all(path.read_bytes() == recovery.guard_content(path, guards[0]) for path in guards)
    guards[-1].write_text("[Unit]\n# administrator-owned\n")
    services.reset_mock()
    with pytest.raises(backup.BackupError, match="conflicting recovery unit drop-in"):
        recovery.reconcile_maintenance(tmp_path)
    services.assert_not_called()
    assert "administrator-owned" in guards[-1].read_text()


@pytest.mark.parametrize("overrides", ("ConditionPathExists=|/dev/null", "ConditionUser=\n"))
def test_guard_rejects_trigger_and_reset_from_other_drop_ins(recovery_unit_state, overrides):
    guards, services, _ = recovery_unit_state
    text = services.side_effect("cat")
    services.side_effect = None
    services.return_value = f"{text}\n# administrator.conf\n[Unit]\n{overrides}"
    with pytest.raises(backup.BackupError, match="Conflicting systemd unit conditions"):
        recovery.verify_guard_configuration(guards)


@pytest.mark.parametrize(
    ("changes", "matches"),
    [
        ({}, True),
        ({"BACKUP_PG_PORT": "5432"}, True),
        ({"BACKUP_PG_PORT": "05432"}, True),
        ({"BACKUP_PG_PORT": "5433"}, False),
        ({"BACKUP_PG_PORT": "5432,5433"}, False),
        ({"BACKUP_PG_PORT": ""}, False),
        ({"BACKUP_PG_DATABASE": "different"}, False),
        ({"BACKUP_PG_DATABASE": "postgresql://127.0.0.1/fire_backend"}, False),
        ({"BACKUP_PG_DATABASE": "dbname=fire_backend"}, False),
        ({"BACKUP_PG_HOST": "127.0.0.2"}, False),
        ({"BACKUP_PG_HOST": "localhost"}, False),
        ({"BACKUP_PG_HOST": "/run/postgresql"}, False),
        ({"BACKUP_PG_HOST": "127.0.0.1,127.0.0.2"}, False),
        ({"BACKUP_PG_USER": "application_runtime"}, False),
    ],
)
def test_rollback_requires_exact_effective_database_source(
    tmp_path, monkeypatch, prepared_backup, changes, matches
):
    prepared_backup.config.update(
        BACKUP_PG_HOST="127.0.0.1", BACKUP_PG_DATABASE="fire_backend", BACKUP_PG_USER="backup_role"
    )
    prepared_backup.config.update(changes)
    runtime = {"POSTGRES_HOST": "127.0.0.1", "POSTGRES_DB": "fire_backend"}
    create = Mock(return_value=None)
    monkeypatch.setattr(prepared_backup, "create", create)
    with pytest.raises(
        backup.BackupError, match="No rollback snapshot" if matches else r"rollback source|port"
    ):
        recovery.validate_rollback(prepared_backup, tmp_path, runtime, "5432", tmp_path)
    if matches:
        create.assert_called_once_with(
            recovery=True,
            connection=backup.DatabaseConnection(
                "127.0.0.1", "5432", "fire_backend", "backup_role"
            ),
        )
    else:
        create.assert_not_called()


@pytest.mark.parametrize(
    ("setting", "tree"),
    [
        ("RESTIC_REPOSITORY_FILE", "accepted"),
        ("RESTIC_PASSWORD_FILE", "publications"),
        ("RESTIC_REST_PASSWORD_FILE", "reports"),
        ("PGPASSFILE", "imports"),
        ("TLS_PASSWORD", "publications"),
        ("REPOSITORY", "imports"),
        ("CREDENTIAL_LINK", "accepted"),
        ("INTERMEDIATE_LINK", "accepted"),
        ("RESTIC_REPOSITORY_FILE", "separate"),
    ],
)
def test_takeover_preflight_protects_independent_paths(
    tmp_path, monkeypatch, prepared_backup, setting, tree
):
    paths = {
        "REFERENCE_DATA_ACCEPTED_ROOT": "accepted",
        "PUBLICATION_ARTIFACT_ROOT": "publications",
        "REPORT_TRANSFER_ROOT": "reports",
        "INGESTION_STAGING_ROOT": "imports",
    }
    for dirname in (*paths.values(), "separate"):
        (tmp_path / dirname).mkdir(mode=0o700)
    etc = prepared_backup.etc
    for name in ("database-owner-password", "backup-role-password"):
        (etc / "credentials" / name).touch(mode=0o600)
    (etc / "install.conf").touch(mode=0o640)
    (etc / "fire-backend.env").write_text(
        "POSTGRES_DB=fire_backend\nPOSTGRES_HOST=127.0.0.1\nPOSTGRES_USER=application_runtime\n"
        + "".join(f"{key}={tmp_path / dirname}\n" for key, dirname in paths.items())
    )
    (etc / "fire-backend.env").chmod(0o640)
    credential = tmp_path / tree / "independent"
    if setting == "REPOSITORY":
        credential.mkdir()
        prepared_backup.repository = f"local:{credential}"
    else:
        credential.touch(mode=0o600)
        if setting == "TLS_PASSWORD":
            prepared_backup.tls_settings["RESTIC_REST_PASSWORD_FILE"] = str(credential)
        elif setting == "CREDENTIAL_LINK":
            link = tmp_path / "separate" / "link"
            link.symlink_to(credential)
            prepared_backup.config["RESTIC_PASSWORD_FILE"] = str(link)
        elif setting == "INTERMEDIATE_LINK":
            credential.unlink()
            credential.symlink_to(tmp_path / "separate" / "restic-secret")
            credential.resolve().touch(mode=0o600)
            link = tmp_path / "separate" / "link"
            link.symlink_to(credential)
            prepared_backup.config["RESTIC_PASSWORD_FILE"] = str(link)
        else:
            prepared_backup.config[setting] = str(credential)
    monkeypatch.setattr(recovery.pwd, "getpwnam", lambda user: pwd.getpwuid(os.getuid()))
    maintenance = Mock()
    monkeypatch.setattr(recovery, "enter_maintenance", maintenance)
    monkeypatch.setattr(recovery, "list_recovery_points", lambda *args: [{"id": "a" * 64}])
    monkeypatch.setattr(prepared_backup, "metadata", Mock(return_value={}))
    monkeypatch.setattr("builtins.input", lambda prompt: "1")
    if tree == "separate":
        assert recovery.target_config(prepared_backup)[1] == "5432"
    else:
        with pytest.raises(backup.BackupError, match="overlaps a recovery tree"):
            recovery.wizard(prepared_backup)
        maintenance.assert_not_called()
        assert credential.exists()


@pytest.fixture
def onboarding(prepared_backup, monkeypatch, tmp_path):
    instance = prepared_backup
    etc = instance.etc
    credentials = etc / "credentials"
    for path in (
        etc / "backup.env",
        credentials / "backup-pgpass",
        credentials / "restic-password",
    ):
        path.unlink()
    instance.staging = tmp_path / "state/staging"
    instance.staging.mkdir(mode=0o700, parents=True)
    monkeypatch.setattr(backup, "STAGING", instance.staging)
    instance.release = tmp_path / "releases" / instance.release.name
    instance.release.mkdir(parents=True)
    repo = tmp_path / "repository"
    roots = {k: str(tmp_path / k) for k in backup.ROOTS}
    for path in roots.values():
        Path(path).mkdir()
        (Path(path) / "sample").write_text("synthetic")
    for path, content in (
        (credentials / "backup-role-password", "fixture:role\\test"),
        (
            etc / "install.conf",
            "FIREDASH_INSTALL_SCHEMA_VERSION=2\nFIREDASH_BASE_URL=https://test.invalid\n"
            "FIREDASH_TLS_CERT_PATH=/etc/cert\nFIREDASH_TLS_KEY_PATH=/etc/key\nFIREDASH_REQUESTED_REF=main",
        ),
        (
            etc / "fire-backend.env",
            "POSTGRES_DB=fire_backend\nPOSTGRES_HOST=127.0.0.1\nPOSTGRES_USER=application_runtime\n"
            "POSTGRES_PORT=5543\n" + "\n".join(f"{k}={v}" for k, v in roots.items()),
        ),
    ):
        path.write_text(content + "\n")
        path.chmod(0o600)
    monkeypatch.setattr(backup, "RELEASE", instance.release)
    monkeypatch.setattr(setup, "DEFAULT", str(repo))
    monkeypatch.setattr(setup, "SYSTEM_PATHS", ())
    monkeypatch.setattr(
        setup.configuration, "validate_credential_metadata", backup.validate_credential_metadata
    )
    monkeypatch.setattr(setup.release_cleanup, "validate_maintenance", Mock())
    monkeypatch.setattr(setup.tls, "LOCK", tmp_path / "installer.lock")
    monkeypatch.setattr(setup.release_cleanup, "OWNER", (os.getuid(), os.getgid()))
    trusted = setup.release_cleanup.trusted_directory

    def fixture_directory(path):
        if path.is_relative_to(tmp_path):
            trusted(path)

    monkeypatch.setattr(setup.release_cleanup, "trusted_directory", fixture_directory)
    monkeypatch.setattr(setup.admin_cli, "active", lambda: instance.release)
    monkeypatch.setattr(socket, "gethostname", lambda: "fixture-host")
    real_restic = shutil.which("restic")
    monkeypatch.setattr(shutil, "which", lambda tool: tool)
    events = []

    def units():
        active = "enable" in events
        return {
            job + suffix: dict(
                LoadState="loaded",
                ActiveState="active" if active else "inactive",
                UnitFileState="enabled" if active else "disabled",
            )
            for job in setup.admin_cli.JOBS
            for suffix in (".timer", ".service")
        }

    monkeypatch.setattr(setup.admin_cli, "units", units)
    original_run = backup.run

    def run(label, tool, *args, **kwargs):
        if tool == "findmnt":
            return "ext4 / /"
        if tool == "du":
            return "1000"
        if tool == "psql":
            assert "backup_role" in args and "5543" in args
            assert Path(kwargs["env"]["PGPASSFILE"]).read_text() == (
                "127.0.0.1:5543:fire_backend:backup_role:fixture\\:role\\\\test\n"
            )
            return "160000"
        if tool == "pg_dump":
            Path(args[2]).write_text("fixture dump")
            return ""
        if tool == "systemctl":
            assert args == ("enable", "--now", *setup.TIMERS)
            with backup.Backup(etc=etc, staging=instance.staging).lock():
                events.append("enable")
            return ""
        assert tool == "restic" and real_restic
        return original_run(label, real_restic, *args, **kwargs)

    monkeypatch.setattr(backup, "run", run)
    return instance, repo, events, real_restic


SECRET = "Synthetic secret : !"


def prompts(monkeypatch, *values):
    replies = iter(values)

    def answer(tty, prompt, *, hidden=False):
        assert hidden == ("password" in prompt)
        return next(replies)

    monkeypatch.setattr(setup, "ask", answer)


@pytest.mark.parametrize("writer", ["", "yes", "n", "restic"])
def test_guided_backup(onboarding, writer, monkeypatch, capsys):
    instance, repo, events, real_restic = onboarding
    if writer == "restic" and not real_restic:
        pytest.skip("Restic is unavailable for disposable setup.")
    if writer != "restic":

        def restic(job, label, *args):
            events.append(args)
            if args == ("init",):
                (repo / "config").touch()

        monkeypatch.setattr(backup.Backup, "restic", restic)
        monkeypatch.setattr(backup.Backup, "create", lambda job: events.append("backup"))
        monkeypatch.setattr(backup.Backup, "status", lambda job: events.append("status"))
        monkeypatch.setattr(
            backup.Backup,
            "completed",
            lambda job, own: [
                dict(hostname=job.host, tags=[backup.RELEASE_TAG + instance.release.name])
            ],
        )
        monkeypatch.setattr(
            backup.Backup, "metadata", lambda job, row: dict(release=instance.release.name)
        )
    prompts(monkeypatch, "", SECRET, SECRET, "" if writer == "restic" else writer, "")
    setup.setup(None)
    if writer != "restic":
        assert events == [("init",), "backup", ("check", "--read-data"), "status", "enable"]
    assert stat.S_IMODE(repo.stat().st_mode) == 0o700
    config = instance.etc / "backup.env"
    values = backup.read(config)
    assert values["BACKUP_INSTALLATION_ID"] == "fixture-host"
    assert values["BACKUP_EXCLUSIVE_WRITER"] == str(writer == "yes").lower()
    assert values["RESTIC_REPOSITORY"] == str(repo)
    assert SECRET not in config.read_text() and "fixture:role" not in config.read_text()
    files = [
        config,
        *(instance.etc / "credentials" / n for n in backup.BACKUP_CREDENTIAL_FILES.values()),
    ]
    for path in files:
        setup.private(path)
    before = [p.stat() for p in files]
    setup.setup(None)
    assert before == [p.stat() for p in files] and events.count("enable") == 1
    out, err = capsys.readouterr()
    assert (
        "already configured" in out and SECRET not in out + err and "fixture:role" not in out + err
    )


@pytest.mark.parametrize(
    "failure", ["access", "init", "backup", "interrupt", "integrity", "metadata", "timer"]
)
def test_incomplete_setup(onboarding, failure, monkeypatch, capsys):
    instance, repo, events, _ = onboarding

    def fail(*args, **kwargs):
        raise ValueError(SECRET)

    def restic(job, label, *args):
        if args[0] == "init":
            (repo / "config").touch()
            if failure == "init":
                fail()
        elif failure == "integrity":
            fail()

    def create(job):
        if failure == "backup":
            fail()
        if failure == "interrupt":
            raise KeyboardInterrupt

    if failure == "access":
        monkeypatch.setattr(
            backup, "run", lambda label, tool, *args, **kw: "ext4 / /" if tool == "findmnt" else ""
        )
    monkeypatch.setattr(backup.Backup, "restic", restic)
    monkeypatch.setattr(backup.Backup, "create", create)
    monkeypatch.setattr(backup.Backup, "status", Mock())
    monkeypatch.setattr(
        backup.Backup,
        "completed",
        lambda job, own: [
            dict(hostname=job.host, tags=[backup.RELEASE_TAG + instance.release.name])
        ],
    )
    monkeypatch.setattr(
        backup.Backup,
        "metadata",
        lambda job, row: dict(release="wrong" if failure == "metadata" else instance.release.name),
    )
    monkeypatch.setattr(setup, "activate", fail)
    prompts(monkeypatch, "", SECRET, SECRET, "", "")
    with pytest.raises(setup.SetupError) as error:
        setup.setup(None)
    assert SECRET not in str(error.value) + "".join(capsys.readouterr())
    assert (instance.etc / "backup.env").exists() == (failure == "timer")
    assert not events
    if failure == "access":
        assert not repo.exists() and not setup.existing()
    else:
        assert (repo / "config").exists()
        assert (instance.etc / "credentials/restic-password").read_text() == SECRET + "\n"
        if failure == "timer":
            assert setup.existing()
        else:
            with pytest.raises(setup.SetupError, match="Incomplete"):
                setup.setup(None)


@pytest.mark.parametrize(
    "answers",
    [(SECRET, SECRET, "", "n"), ("short",), (" " * 16,), ("a" * 16 + "\t",), (SECRET, "different")],
)
def test_setup_cancel_or_invalid(onboarding, answers, monkeypatch):
    instance, repo, events, _ = onboarding
    prompts(monkeypatch, "", *answers)
    if len(answers) == 4:
        setup.setup(None)
    else:
        with pytest.raises(setup.SetupError):
            setup.setup(None)
    assert not repo.exists() and not events and not setup.existing()
    assert not (instance.staging / ".lock").exists()


def test_setup_storage(onboarding, tmp_path):
    instance, repo, _, _ = onboarding
    runtime = backup.read(instance.etc / "fire-backend.env")
    assert setup.repository(str(repo), {}, runtime) == (repo, False)
    repo.mkdir(mode=0o700)
    assert setup.repository(str(repo), {}, runtime) == (repo, True)
    link = tmp_path / "link"
    link.symlink_to(repo)
    (repo / "data").touch()
    for path in (
        repo,
        repo / "data",
        link,
        link / "child",
        repo / ".." / "other",
        instance.etc / "new",
        instance.release / "new",
        instance.staging / "new",
        tmp_path / "PUBLICATION_ARTIFACT_ROOT" / "new",
    ):
        with pytest.raises((setup.SetupError, backup.BackupError, setup.release_cleanup.Blocked)):
            setup.repository(str(path), {}, runtime)
    repo.chmod(0o777)
    with pytest.raises(setup.release_cleanup.Blocked):
        setup.repository(str(repo / "child"), {}, runtime)


def test_setup_external_unchanged(prepared_backup, monkeypatch):
    monkeypatch.setattr(
        setup.configuration, "validate_credential_metadata", backup.validate_credential_metadata
    )
    config = prepared_backup.etc / "backup.env"
    value = (
        "RESTIC_REPOSITORY=rest:https://example.invalid/repo\nBACKUP_PG_HOST=db\n"
        "BACKUP_PG_DATABASE=fixture\nBACKUP_PG_USER=reader\nBACKUP_LEGACY_HOST=previous\n"
    )
    config.write_text(value)
    assert setup.existing() and config.read_text() == value


def test_setup_busy_and_missing_tool(onboarding, monkeypatch):
    with setup.tls.renewal_lock(), pytest.raises(BlockingIOError):
        setup.setup(None)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(setup.SetupError, match="Missing required tool"):
        setup.setup(None)


def test_setup_no_terminal(monkeypatch, capsys):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "umask", Mock())
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(setup.signal, "signal", Mock())
    monkeypatch.setattr(setup, "open", Mock(side_effect=OSError), raising=False)
    assert setup.main() == 1
    assert "controlling terminal" in capsys.readouterr().err


def test_setup_rejects_ambiguous_database(onboarding):
    instance, *_ = onboarding
    with (instance.etc / "fire-backend.env").open("a") as stream:
        stream.write("DATABASE_URL=unsupported\n")
    with pytest.raises(setup.SetupError, match="managed local"):
        setup.installation()


def test_setup_rejects_tls_overlap_and_unconfirmed_directory(onboarding, monkeypatch):
    instance, repo, events, _ = onboarding
    repo.mkdir(mode=0o700)
    prompts(monkeypatch, "", "")
    setup.setup(None)
    assert not events and not setup.existing()
    setup.prepare(instance.etc / "tls-backup.conf", f"RESTIC_REPOSITORY={repo}/tls")
    with pytest.raises(setup.SetupError, match="separate"):
        setup.repository(str(repo), {}, {})


def test_setup_never_replaces_files(onboarding):
    instance, repo, *_ = onboarding
    existing = instance.etc / "credentials/backup-role-password"
    before = existing.read_bytes()
    setup.prepare(repo, "synthetic")
    with pytest.raises(FileExistsError):
        setup.publish(repo, existing)
    assert existing.read_bytes() == before
    os.link(existing, instance.etc / "credentials/restic-password")
    with pytest.raises(setup.SetupError, match="linked"):
        setup.private(existing)


def test_setup_backup_lock_and_retry(onboarding, monkeypatch):
    instance, repo, events, _ = onboarding
    prompts(monkeypatch, "", SECRET, SECRET, "", "")
    with instance.lock(), pytest.raises(setup.SetupError, match="lock"):
        setup.setup(None)
    assert not events and not repo.exists() and not setup.existing()
    prompts(monkeypatch, "", SECRET, SECRET, "", "n")
    setup.setup(None)
    assert not setup.existing()


def test_setup_requires_active_timers(onboarding, monkeypatch):
    monkeypatch.setattr(backup, "run", Mock())
    with pytest.raises(setup.SetupError, match="fire-backup.timer"):
        setup.activate()


def test_hidden_setup_input_restores_terminal():
    master, slave = os.openpty()
    with os.fdopen(master, "rb", buffering=0), os.fdopen(slave, "r") as terminal:
        saved = setup.termios.tcgetattr(slave)

        def enter():
            assert not setup.termios.tcgetattr(slave)[3] & setup.termios.ECHO
            os.write(master, SECRET.encode() + b"\n")
            return terminal.readline()

        tty = Mock()
        tty.fileno.return_value = slave
        tty.readline.side_effect = enter
        assert setup.ask(tty, "Password: ", hidden=True) == SECRET
        assert setup.termios.tcgetattr(slave) == saved
        tty.readline.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            setup.ask(tty, "Password: ", hidden=True)
        assert setup.termios.tcgetattr(slave) == saved


@pytest.mark.parametrize(
    "age,optional",
    [(age, "absent") for age in (0, 7200, 7201, -1)]
    + [
        (0, case)
        for case in (
            "same",
            "empty",
            "created",
            "removed",
            "changed",
            "symlink",
            "directory",
            "failed",
        )
    ],
)
def test_domain_readiness_matches_runtime_and_freshness(retention, age, optional):
    job, repo, _ = retention
    for name in backup.CONFIGS:
        path = job.etc / name
        path.write_text("SETTING=current\n")
        path.chmod(0o600)
    when = ASSESSMENT - timedelta(seconds=age)
    point = retention_point("a", when)
    point["tags"] += [backup.RELEASE_TAG + job.release.name, backup.POSTGRES_TAG + "16"]
    point["paths"] = (
        [str(job.etc / name) for name in backup.CONFIGS]
        + [str(job.etc / "credentials" / name) for name in backup.CREDENTIALS]
        + [str(job.staging / name) for name in ("database.dump", "recovery.json")]
        + list(backup.ROOTS.values())
    )
    metadata = dict(
        format=backup.COMPLETE,
        installation=job.host,
        release=job.release.name,
        postgres_major=16,
        database_bytes=1,
        started_at=when.isoformat(),
    )

    path = job.etc / backup.OPTIONAL_CONFIG
    extra: list[str | backup.BackupCommandError] = []
    if optional not in ("absent", "created"):
        point["paths"].append(str(path))
        extra.append("" if optional == "empty" else "SETTING=current\n")
    if optional == "symlink":
        path.symlink_to("missing")
    elif optional == "directory":
        path.mkdir()
    elif optional not in ("absent", "removed"):
        path.write_text(
            ""
            if optional == "empty"
            else f"SETTING={'changed' if optional == 'changed' else 'current'}\n"
        )
        path.chmod(0o640)
    if optional == "failed":
        extra = [backup.BackupCommandError("Configuration coverage", 1)]

    def inventory():
        return [
            json.dumps([point]),
            json.dumps(metadata),
            "SETTING=current\n",
            "SETTING=current\n",
            *extra,
        ]

    repo.side_effect = inventory()
    if not 0 <= age <= 7200 or optional not in ("absent", "same", "empty"):
        with pytest.raises(backup.BackupError) as error:
            job.domain_readiness()
        assert isinstance(error.value, backup.RefreshRequired) == (
            age >= 0 and optional not in ("symlink", "directory", "failed")
        )
        return
    job.domain_readiness()
    assert operations(repo) == ["snapshots", "dump", "dump", "dump"] + ["dump"] * len(extra)
    if extra:
        assert repo.call_args.args[-2:] == (point["id"], str(path))
    repo.side_effect = inventory()
    previous = job.release
    job.release = previous.parent / ("b" * 40)
    job.release.mkdir()
    with pytest.raises(backup.RefreshRequired, match="Release changed"):
        job.domain_readiness()
    job.release = previous
    repo.side_effect = inventory()
    (job.etc / "install.conf").write_text("SETTING=changed\n")
    with pytest.raises(backup.RefreshRequired, match="Configuration changed"):
        job.domain_readiness()
    point["tags"].remove(backup.POSTGRES_TAG + "16")
    repo.side_effect = inventory()
    with pytest.raises(backup.BackupError) as invalid:
        job.domain_readiness()
    assert not isinstance(invalid.value, backup.RefreshRequired)


def test_domain_empty_repository_and_missing_credential(retention):
    job, repo, _ = retention
    repo.return_value = "[]"
    with pytest.raises(backup.RefreshRequired):
        job.domain_readiness()
    Path(job.env["PGPASSFILE"]).unlink()
    with pytest.raises(FileNotFoundError):
        job.domain_readiness()
