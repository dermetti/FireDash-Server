# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from deploy.lib import backup, configuration, release_layout
from deploy.lib import release_cleanup as cleanup

A, B, C, D, E, F = (letter * 40 for letter in "abcdef")


def settings():
    return dict(
        FIREDASH_INSTALL_SCHEMA_VERSION="2",
        FIREDASH_BASE_URL="https://example.test",
        FIREDASH_REQUESTED_REF="main",
        FIREDASH_TLS_CERT_PATH="/cert",
        FIREDASH_TLS_KEY_PATH="/key",
    )


def test_success_history():
    values = settings()
    for ref, sha, expected in [
        ("stable", A, [A]),
        ("v2", B, [B, A]),
        (B, B, [B, A]),
        ("dev", C, [C, B, A]),
        ("main", A, [A, C, B]),
        ("beta", D, [D, A, C]),
    ]:
        values["FIREDASH_REQUESTED_REF"] = ref
        values = configuration.record_success(values, sha)
        assert configuration.successful_releases(values) == expected
        assert values["FIREDASH_LAST_SUCCESSFUL_SHA"] == sha


@pytest.mark.parametrize("history", [B, A + "," + A, A + ",bad", "", ",".join([A, B, C, D])])
def test_corrupt_history(history):
    values = dict(settings(), FIREDASH_LAST_SUCCESSFUL_SHA=A, FIREDASH_SUCCESS_HISTORY=history)
    with pytest.raises(configuration.ConfigurationError):
        configuration.record_success(values, C)


def write_history(*history):
    values = dict(settings(), FIREDASH_LAST_SUCCESSFUL_SHA=history[0])
    if len(history) > 1:
        values["FIREDASH_SUCCESS_HISTORY"] = ",".join(history)
    (cleanup.ETC / "install.conf").write_text(
        "".join(f"{key}={value}\n" for key, value in values.items())
    )


def build(sha):
    path = cleanup.ROOT / sha
    (path / "deploy").mkdir(parents=True)
    (path / "manage.py").touch()
    (path / "venv/bin").mkdir(parents=True)
    (path / "venv/bin/gunicorn").touch(mode=0o755)
    (path / cleanup.COMPLETE).touch()
    return path


@pytest.fixture
def release_tree(tmp_path, monkeypatch):
    root = tmp_path / "releases"
    etc = tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setattr(cleanup, "ROOT", root)
    monkeypatch.setattr(cleanup, "ETC", etc)
    monkeypatch.setattr(cleanup, "OWNER", (os.getuid(), os.getgid()))
    monkeypatch.setattr(cleanup.recovery, "maintenance_pending", lambda: False)
    monkeypatch.setattr(cleanup, "EvidenceStore", Mock(return_value=Mock(historical_releases=set)))
    write_history(A, B, C)
    for sha in (A, B, C, D):
        build(sha)
    (tmp_path / "current").symlink_to(root / A)

    @contextmanager
    def locked():
        with cleanup.directory(root) as fd:
            cleanup.exclusive(fd)
            yield fd, None

    monkeypatch.setattr(cleanup, "maintenance", locked)
    return root


@pytest.fixture
def tree(release_tree, monkeypatch):
    monkeypatch.setattr(cleanup, "process_releases", lambda inspection=None: set())
    return release_tree


def preview(capsys, *args):
    assert cleanup.main(list(args)) == 0
    output = capsys.readouterr().out
    assert "PREVIEW" in output
    return output.split("Review: ")[1].strip()


def apply(review, *args):
    return cleanup.main(["--apply", "--review", review, *args])


def test_review_and_apply(tree, capsys):
    sentinel = tree.parent / "external"
    sentinel.write_text("outside")
    (tree / D / "venv/bin/python").symlink_to(sentinel)
    (tree / D / "venv/bin/missing").symlink_to("broken")
    (tree / "unknown").mkdir()
    (tree / D.upper()).mkdir()
    (tree / E).symlink_to(tree / D)
    (tree / F).symlink_to("missing")
    before = (cleanup.ETC / "install.conf").read_bytes()
    review = preview(capsys)
    assert (tree / D).exists() and before == (cleanup.ETC / "install.conf").read_bytes()
    assert apply(review) == 0
    out = capsys.readouterr().out
    assert "eligible: 1" in out and "2 unknown" in out and "Deleted 1." in out
    assert "Actual filesystem" in out and "Estimated reclaimable" in out
    assert sentinel.read_text() == "outside" and not (tree / D).exists()
    assert set(os.listdir(tree)) == {A, B, C, E, F, "unknown", D.upper()}
    assert apply(preview(capsys)) == 0
    assert "Deleted 0." in capsys.readouterr().out


@pytest.mark.parametrize(
    "issue",
    ["missing", "building", "marker-link", "mutable", "foreign", "unknown", "hardlink", "fifo"],
)
def test_unsafe_release(tree, issue, monkeypatch, capsys):
    path = tree / D
    marker = path / cleanup.COMPLETE
    if issue == "missing":
        marker.unlink()
    elif issue == "building":
        (path / ".firedash-release-building").touch()
    elif issue == "marker-link":
        marker.unlink()
        marker.symlink_to("manage.py")
    elif issue == "mutable":
        (path / "deploy").chmod(0o775)
    elif issue == "foreign":
        original = cleanup.entry

        def foreign(fd, name):
            info = original(fd, name)
            if name == "manage.py":
                attrs = list(info)
                attrs[4] += 1
                return os.stat_result(attrs)
            return info

        monkeypatch.setattr(cleanup, "entry", foreign)
    elif issue == "unknown":
        (path / "local-data").mkdir()
    elif issue == "hardlink":
        os.link(path / "manage.py", tree.parent / "external")
    else:
        os.mkfifo(path / "deploy/pipe")
    assert apply(preview(capsys)) == 0
    assert path.exists()


def test_historical_review(tree, capsys):
    write_history(A)
    for number in range(140):
        build(f"{number:040x}")
    assert apply(preview(capsys)) == 0
    assert len(os.listdir(tree)) == 144
    args = ("--keep", B, "--keep", C)
    digest = preview(capsys, *args)
    assert apply(digest, "--keep", B, "--keep", D) == 1
    assert apply(digest, *args) == 0
    assert set(os.listdir(tree)) == {A, B, C}
    assert configuration.successful_releases(configuration.read(cleanup.ETC / "install.conf")) == [
        A
    ]


def test_changed_target_and_active(tree, capsys):
    digest = preview(capsys)
    (tree / D).rename(tree.parent / "old")
    build(D)
    assert apply(digest) == 1
    digest = preview(capsys)
    current = tree.parent / "current"
    current.unlink()
    current.symlink_to(tree / D)
    assert apply(digest) == 1
    assert apply(preview(capsys)) == 0
    assert set(os.listdir(tree)) == {A, B, C, D}


def test_in_use_and_evidence(tree, capsys, monkeypatch):
    build(E)
    digest = preview(capsys)
    monkeypatch.setattr(cleanup, "process_releases", lambda: {D})
    monkeypatch.setattr(
        cleanup, "EvidenceStore", Mock(return_value=Mock(historical_releases=lambda: {E}))
    )
    assert apply(digest) == 1
    assert apply(preview(capsys)) == 0
    assert (tree / D).exists() and (tree / E).exists()


def test_mount_lock_recovery_and_retry(tree, capsys, monkeypatch):
    digest = preview(capsys)
    with cleanup.maintenance():
        assert apply(digest) == 1
    with monkeypatch.context() as patch:
        patch.setattr(cleanup.static_activation, "mount_points", lambda: [tree / D / "deploy"])
        assert apply(digest) == 1
    with monkeypatch.context() as patch:
        patch.setattr(cleanup.recovery, "maintenance_pending", lambda: True)
        assert apply(digest) == 1
    assert (tree / D).exists()
    with monkeypatch.context() as patch:
        patch.setattr(cleanup, "remove_contents", Mock(side_effect=PermissionError("private")))
        assert apply(digest) == 1
        assert "private" not in capsys.readouterr().err
    assert apply(digest) == 1
    assert apply(preview(capsys)) == 0
    assert (tree / (".retiring-" + D)).exists()


def snapshot(tree, number, host, sha, major=17):
    return dict(
        id=f"{number:064x}",
        hostname=host,
        time="2000-01-01T00:00:00Z",
        tags=[backup.COMPLETE, backup.RELEASE_TAG + sha, backup.POSTGRES_TAG + str(major)],
        paths=[str(tree.parent / "recovery.json")],
    )


@pytest.fixture
def repository(tree, monkeypatch):
    repo = Mock(host="own", config={"BACKUP_LEGACY_HOST": "old"}, staging=tree.parent)
    repo.independent_paths.return_value = []
    repo.local_repository_path.return_value = None
    repo.snapshots.return_value = [
        snapshot(tree, 1, "own", D),
        snapshot(tree, 2, "old", E),
        snapshot(tree, 3, "other", F, 15),
        snapshot(tree, 4, "replacement", "9" * 40),
    ]
    metadata = {
        row["id"]: dict(
            format=backup.COMPLETE,
            installation=row["hostname"],
            started_at=row["time"],
            database_bytes=100,
            release=row["tags"][1].removeprefix(backup.RELEASE_TAG),
            postgres_major=int(row["tags"][2].removeprefix(backup.POSTGRES_TAG)),
        )
        for row in repo.snapshots.return_value
    }
    repo.restic.side_effect = lambda label, command, key, path: json.dumps(metadata[key])
    repo.metadata.side_effect = lambda row: backup.Backup.metadata(repo, row)
    original = cleanup.maintenance

    @contextmanager
    def locked():
        with original() as (fd, _):
            yield fd, repo

    monkeypatch.setattr(cleanup, "maintenance", locked)
    return repo, metadata


def test_recovery_points(tree, repository, capsys):
    repo, metadata = repository
    build(E)
    build(F)
    candidate = build("8" * 40)
    with cleanup.directory(tree) as root:
        rows, candidates, _, digest = cleanup.inventory(root, repo, [])
        assert all(rows[sha] == ["backup"] for sha in (D, E, F))
        assert list(candidates) == [candidate.name]
    repo.snapshots.assert_called_once()
    assert repo.restic.call_count == 4
    # Another snapshot of the same release still changes the reviewed references.
    duplicate = snapshot(tree, 5, "other", F, 15)
    metadata[duplicate["id"]] = metadata[repo.snapshots.return_value[2]["id"]]
    repo.snapshots.return_value.append(duplicate)
    assert apply(digest) == 1
    assert candidate.exists()
    assert apply(preview(capsys)) == 0
    assert not candidate.exists()
    assert all((tree / sha).is_dir() for sha in (D, E, F))
    assert f"{F} backup\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    "issue",
    [
        "release",
        "installation",
        "major",
        "missing",
        "unreadable",
        "ambiguous",
        "legacy",
        "pending",
        "inventory",
        "foreign-only",
    ],
)
def test_invalid_recovery_points(tree, repository, issue, capsys):
    repo, metadata = repository
    digest = preview(capsys)
    rows = repo.snapshots.return_value
    foreign = rows[2]
    meta = metadata[foreign["id"]]
    if issue == "release":
        meta["release"] = E
    elif issue == "installation":
        meta["installation"] = "own"
    elif issue == "major":
        meta["postgres_major"] = 16
    elif issue == "missing":
        del meta["release"]
    elif issue == "unreadable":
        repo.restic.side_effect = backup.BackupError("confidential")
    elif issue == "ambiguous":
        foreign["tags"].append(backup.RELEASE_TAG + E)
    elif issue == "legacy":
        rows[1]["tags"] = ["firedash", "database"]
    elif issue == "pending":
        rows[0]["tags"] = [backup.PENDING]
    elif issue == "inventory":
        repo.snapshots.side_effect = backup.BackupError("confidential")
    else:
        del rows[:2]
    assert apply(digest) == 1
    assert cleanup.main([]) == 1
    assert "confidential" not in capsys.readouterr().err


def test_legacy_inventory_and_unrelated_snapshot(tree, repository):
    repo, _ = repository
    legacy = repo.snapshots.return_value[1]
    repo.snapshots.return_value = [legacy, dict(hostname="another", tags=["unrelated"])]
    assert cleanup.recovery_points(repo) == {legacy["id"]: E}
    repo.metadata.assert_called_once_with(legacy)


def test_normal_release_resources(tree, capsys):
    for name in (
        ".env.example",
        "config/.env.production.example",
        "apps/models.py",
        "deploy/postgresql/roles.sql",
        "legal/public.key",
        "tools/tests/fixture.json",
        "venv/lib/certifi/cacert.pem",
        "venv/lib/auth/common-passwords.txt.gz",
        "venv/lib/data.zip",
    ):
        path = tree / D / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    (tree / D / "venv/bin/python").symlink_to("python3")
    assert apply(preview(capsys)) == 0
    assert not (tree / D).exists()


@pytest.mark.parametrize(
    "name",
    [
        ".env",
        ".env.local",
        "db.sqlite3",
        "database.dump",
        "backup-2025.tar.gz",
        "db.sql.gz",
        "settings.bak",
        "privkey.pem",
        "credentials.json",
        "id_ed25519",
    ],
)
def test_operational_files(tree, name, capsys):
    candidate = build(E)
    digest = preview(capsys)
    path = tree / D / "venv/lib/resources/local" / name
    path.parent.mkdir(parents=True)
    path.write_text("synthetic-confidential")
    assert apply(digest) == 1
    assert candidate.exists()
    assert cleanup.main([]) == 0
    output = capsys.readouterr()
    assert f"{D} unexpected operational file" in output.out
    assert name not in output.out + output.err
    assert "synthetic-confidential" not in output.out + output.err
    assert apply(output.out.split("Review: ")[1].strip()) == 0
    assert path.read_text() == "synthetic-confidential"
    assert not candidate.exists()


def test_process_inventory(tmp_path, monkeypatch):
    proc = tmp_path / "proc/1"
    (proc / "fd").mkdir(parents=True)
    (proc / "status").touch()
    root = tmp_path / "releases"
    monkeypatch.setattr(cleanup, "PROC", proc.parent)
    monkeypatch.setattr(cleanup, "ROOT", root)
    for name, sha in [("fd/2", A), ("cwd", B), ("exe", C)]:
        (proc / name).symlink_to(root / sha / "file")
    (proc / "cmdline").write_bytes(os.fsencode(root / D / "manage.py") + b"\x00")
    (proc / "maps").write_bytes(os.fsencode(root / E / "lib.so"))
    assert cleanup.process_releases() == {A, B, C, D, E}
    (proc / "cmdline").write_bytes(
        b"sh\0/srv/firedash/current/deploy/scripts/fire-restore\0--files-only"
    )
    with pytest.raises(cleanup.Blocked):
        cleanup.process_releases()


def test_no_review_or_missing_history(tree, capsys):
    with pytest.raises(SystemExit):
        cleanup.main(["--apply"])
    (cleanup.ETC / "install.conf").unlink()
    assert cleanup.main([]) == 1
    assert "no verified deployment history" in capsys.readouterr().err
    assert (tree / D).exists()


def test_changed_after_locked_calculation(tree, monkeypatch, capsys):
    digest = preview(capsys)
    original = cleanup.retire

    def changed(root, sha, expected, current):
        (tree / sha / "manage.py").write_text("changed")
        original(root, sha, expected, current)

    monkeypatch.setattr(cleanup, "retire", changed)
    assert apply(digest) == 1
    assert (tree / D).exists()


def test_unconfigured_and_incomplete_backup(tree, monkeypatch):
    monkeypatch.setattr(backup, "STAGING", tree.parent / "staging")
    monkeypatch.setattr(cleanup, "TIMERS", tree.parent / "timers")
    with cleanup.backup_inventory() as repository:
        assert repository is None
    credentials = cleanup.ETC / "credentials"
    credentials.mkdir()
    (credentials / "restic-password").touch()
    with pytest.raises(cleanup.Blocked), cleanup.backup_inventory():
        pytest.fail("partial setup treated as unconfigured")
    (cleanup.ETC / "backup.env").symlink_to("missing")
    with pytest.raises(backup.BackupError), cleanup.backup_inventory():
        pytest.fail("unavailable configuration treated as unconfigured")


def test_active_switch_during_apply(tree, monkeypatch, capsys):
    digest = preview(capsys)
    calls = 0

    def changing():
        nonlocal calls
        calls += 1
        return A if calls == 1 else B

    monkeypatch.setattr(cleanup, "active", changing)
    assert apply(digest) == 1
    assert (tree / D).exists()


def test_linux_retirement(release_tree, monkeypatch, capsys):
    tree = release_tree
    # Limit enumeration to controlled PIDs. Read all evidence from real procfs.
    pids = {os.getpid()}
    original = Path.iterdir

    def controlled(path):
        if path == cleanup.PROC:
            return iter(path / str(pid) for pid in pids)
        return original(path)

    monkeypatch.setattr(Path, "iterdir", controlled)
    candidate = tree / D
    sentinel = tree.parent / "sentinel"
    sentinel.touch()
    (candidate / "venv/bin/python").symlink_to(sentinel)
    assert D not in cleanup.process_releases()
    digest = preview(capsys)
    with cleanup.directory(candidate) as target:
        assert D in cleanup.process_releases()
        assert D not in cleanup.process_releases((target, D))
        with pytest.raises(cleanup.Blocked):
            cleanup.process_releases((target, A))
        with cleanup.directory(candidate):
            assert D in cleanup.process_releases((target, D))
        assert apply(digest) == 1
        # Inherit the same descriptor number in a different process.
        with subprocess.Popen(["sleep", "60"], pass_fds=(target,)) as proc:
            try:
                pids.add(proc.pid)
                assert D in cleanup.process_releases((target, D))
            finally:
                pids.remove(proc.pid)
                proc.terminate()

    with subprocess.Popen(["sleep", "60"], cwd=candidate) as proc:
        try:
            pids.add(proc.pid)
            assert D in cleanup.process_releases()
            assert apply(digest) == 1
        finally:
            pids.remove(proc.pid)
            proc.terminate()
    assert candidate.exists()
    assert apply(preview(capsys)) == 0
    assert not candidate.exists()
    assert sentinel.exists() and set(os.listdir(tree)) == {A, B, C}
    assert apply(preview(capsys)) == 0


@pytest.fixture
def historical(tree, monkeypatch):
    # Independent Git vectors for "hello\\n" and one 100644 entry named state.json.
    blob = "ce013625030ba8dba906f756967f9e9ca394464a"
    directory = "760401c671cdbc6f1c716ddee8691587a0d53710"
    for name in cleanup.HISTORICAL:
        doc = name == "API_documentation.md"
        monkeypatch.setitem(cleanup.HISTORICAL, name, ({blob if doc else directory}, 128, 3))
        path = tree / D / name
        if not doc:
            path.mkdir()
            path = path / "state.json"
        path.write_bytes(b"hello\n")
        path.chmod(0o644)
    return tree / D


def test_historical_vectors_and_retirement(historical, capsys):
    assert apply(preview(capsys)) == 0
    assert not historical.exists()


@pytest.mark.parametrize(
    "issue", ["doc", "state", "missing", "extra", "link", "hardlink", "mode", "type", "building"]
)
def test_historical_rejection(historical, issue, capsys):
    digest = preview(capsys)
    state = historical / ".firedash-fake-ipad/state.json"
    if issue == "doc":
        (historical / "API_documentation.md").write_bytes(b"other\n")
    elif issue == "state":
        state.write_bytes(b"other\n")
    elif issue == "missing":
        state.unlink()
    elif issue == "extra":
        (historical / ".audit-cache/extra").touch()
    elif issue == "link":
        state.unlink()
        state.symlink_to(historical / "API_documentation.md")
    elif issue == "hardlink":
        os.link(state, historical.parent.parent / "extra")
    elif issue == "mode":
        state.chmod(0o666)
    elif issue == "type":
        state.unlink()
        state.mkdir()
    else:
        (historical / ".firedash-release-building").touch()
    assert apply(digest) == 1
    assert apply(preview(capsys)) == 0
    assert historical.exists()


def test_historical_pins(historical, tree, repository, capsys):
    for sha in (A, B):
        (tree / sha / "API_documentation.md").write_bytes(b"hello\n")
    assert apply(preview(capsys)) == 0
    output = capsys.readouterr().out
    assert f"{A} active" in output and f"{B} previous" in output and f"{D} backup" in output
    assert set(os.listdir(tree)) == {A, B, C, D}


@pytest.fixture
def future(tree):
    path = tree / D
    (path / "future.md").touch()
    (path / "new_module").mkdir()
    with cleanup.directory(path) as fd:
        data = release_layout.record(fd, D, ["future.md", "new_module", "deploy", "manage.py"])
    layout = path / release_layout.LAYOUT
    layout.write_bytes(data)
    layout.chmod(0o600)
    (path / "__pycache__").mkdir()
    return layout


def test_mixed_layouts(future, capsys):
    other = build(E)
    assert apply(preview(capsys)) == 0
    assert not future.parent.exists() and not other.exists()


@pytest.mark.parametrize(
    "issue",
    [
        "corrupt",
        "large",
        "sha",
        "duplicate",
        "traversal",
        "absolute",
        "mode",
        "link",
        "hardlink",
        "added",
        "sensitive",
        "type",
        "missing",
        "incomplete",
        "owner",
    ],
)
def test_layout_rejection(tree, future, issue, capsys, monkeypatch):
    digest = preview(capsys)
    path = future.parent
    data = future.read_text()
    if issue == "corrupt":
        future.write_text("{")
    elif issue == "large":
        future.write_bytes(b"x" * (release_layout.LIMIT + 1))
    elif issue == "sha":
        future.write_text(data.replace(D, A))
    elif issue == "duplicate":
        future.write_text(data.replace('"entries": {', '"entries": {"deploy": "dir", '))
    elif issue in ("traversal", "absolute"):
        future.write_text(
            data.replace("future.md", "../local" if issue == "traversal" else "/local")
        )
    elif issue == "mode":
        future.chmod(0o666)
    elif issue == "link":
        external = tree.parent / "layout"
        future.rename(external)
        future.symlink_to(external)
    elif issue == "hardlink":
        os.link(future, tree.parent / "extra")
    elif issue == "added":
        (path / "unexpected").touch()
    elif issue == "sensitive":
        (path / "new_module/.env").touch()
    elif issue == "type":
        (path / "future.md").unlink()
        (path / "future.md").mkdir()
    elif issue == "missing":
        (path / "manage.py").unlink()
    elif issue == "owner":
        original = cleanup.entry

        def foreign(fd, name):
            info = original(fd, name)
            if name == release_layout.LAYOUT:
                fields = list(info)
                fields[4] += 1
                return os.stat_result(fields)
            return info

        monkeypatch.setattr(cleanup, "entry", foreign)
    else:
        (path / cleanup.COMPLETE).unlink()
        (path / release_layout.BUILDING).touch()
    assert apply(digest) == 1
    assert apply(preview(capsys)) == 0
    assert path.exists()


@pytest.mark.parametrize(
    "reserved", [release_layout.LAYOUT, release_layout.BUILDING, cleanup.COMPLETE, "venv"]
)
def test_reserved_source_layout(tmp_path, reserved):
    (tmp_path / "deploy").mkdir()
    (tmp_path / "manage.py").touch()
    source = tmp_path / reserved
    source.write_bytes(b"untrusted")
    with pytest.raises(ValueError):
        release_layout.install("stage", tmp_path, D)
    assert source.read_bytes() == b"untrusted"
