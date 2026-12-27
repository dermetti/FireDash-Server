# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import os
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from deploy.lib import backup, configuration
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
def tree(tmp_path, monkeypatch):
    root = tmp_path / "releases"
    etc = tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setattr(cleanup, "ROOT", root)
    monkeypatch.setattr(cleanup, "ETC", etc)
    monkeypatch.setattr(cleanup, "OWNER", (os.getuid(), os.getgid()))
    monkeypatch.setattr(cleanup, "process_releases", set)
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


def test_recovery_points(tree, monkeypatch):
    repo = Mock(host="own", config={"BACKUP_LEGACY_HOST": "old"}, staging=tree.parent)
    repo.independent_paths.return_value = []
    repo.local_repository_path.return_value = None
    row = dict(
        id="0" * 64,
        hostname="old",
        time="2000-01-01T00:00:00Z",
        tags=[backup.COMPLETE, backup.RELEASE_TAG + D, backup.POSTGRES_TAG + "17"],
        paths=[str(tree.parent / "recovery.json")],
    )
    repo.snapshots.return_value = [row, dict(row, hostname="other", id="1" * 64)]
    repo.metadata.return_value = {"release": D, "postgres_major": 17}
    with cleanup.directory(tree) as root:
        rows, candidates, _, _ = cleanup.inventory(root, repo, [])
        assert rows[D] == ["backup"] and not candidates
    repo.snapshots.assert_called_once()
    repo.metadata.assert_called_once_with(row)
    repo.metadata.return_value["release"] = E
    with pytest.raises(cleanup.Blocked):
        cleanup.recovery_points(repo)
    row["tags"] = ["firedash", "database"]
    with pytest.raises(cleanup.Blocked):
        cleanup.recovery_points(repo)
    repo.snapshots.side_effect = backup.BackupError("unavailable")
    with pytest.raises(backup.BackupError):
        cleanup.recovery_points(repo)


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
