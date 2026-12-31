# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Filesystem tests use only the disposable pytest workspace."""

import os
import subprocess
from pathlib import Path

import pytest

from config.staticfiles import EXCLUDED
from deploy.lib import static_activation as activation


@pytest.fixture
def layout(tmp_path, mount_evidence):
    root = tmp_path / "static"
    root.mkdir()
    for name in (*EXCLUDED, "vendor", "rest_framework_old", "portal/rest_framework"):
        path = root / name
        path.mkdir(parents=True)
        (path / "obsolete").write_text("prior")
    old = tmp_path / "old"
    old.mkdir()
    (tmp_path / "current").symlink_to(old)
    (tmp_path / "new").mkdir()
    for item in [root, *root.rglob("*")]:
        item.chmod(0o755 if item.is_dir() else 0o644)
    return root


def switch(root):
    activation.activate(
        root, str(root), EXCLUDED, os.getuid(), root.parent / "current", root.parent / "new"
    )


def test_interrupted_retry_and_repeat(layout):
    pending = layout.parent / ".static-activation-new"
    pending.mkdir(mode=0o700)
    (layout / EXCLUDED[0]).rename(pending / EXCLUDED[0])
    for _ in range(2):
        switch(layout)
        assert not pending.exists()
        assert (layout.parent / "current").readlink() == layout.parent / "new"
        assert not set(os.listdir(layout)).intersection(EXCLUDED)
        for name in ("vendor", "rest_framework_old", "portal/rest_framework"):
            assert (layout / name / "obsolete").read_text() == "prior"


@pytest.mark.parametrize("stage", ["partial", "switch", "cleanup"])
def test_failed_switch_or_cleanup(layout, monkeypatch, stage):
    def fail(*args):
        raise OSError("fixture")

    rename = Path.rename
    with monkeypatch.context() as patch:
        if stage == "partial":

            def move(path, target):
                if path == layout / EXCLUDED[1]:
                    fail()
                return rename(path, target)

            patch.setattr(Path, "rename", move)
        elif stage == "switch":
            patch.setattr(Path, "replace", fail)
        else:
            patch.setattr(activation.shutil, "rmtree", fail)
            patch.setattr(fail, "avoids_symlink_attacks", True, raising=False)
        with pytest.raises(OSError):
            switch(layout)
    if stage == "cleanup":
        assert (layout.parent / "current").readlink() == layout.parent / "new"
        assert (layout.parent / ".static-activation-new" / EXCLUDED[0] / "obsolete").is_file()
    else:
        assert (layout.parent / "current").readlink() == layout.parent / "old"
        assert all((layout / name / "obsolete").read_text() == "prior" for name in EXCLUDED)
    switch(layout)


@pytest.mark.parametrize(
    "bad",
    [
        "owner",
        "foreign",
        "link",
        "root",
        "nested",
        "fifo",
        "hardlink",
        "mode",
        "pending",
        "conflict",
        "ordinary",
    ],
)
def test_unsafe_layout(layout, bad):
    target = layout / EXCLUDED[0]
    pending = layout.parent / ".static-activation-new"
    if bad == "owner":
        with pytest.raises(ValueError):
            activation.validate(
                layout, str(layout), EXCLUDED, os.getuid() + 1, layout.parent / "new"
            )
        return
    if bad == "foreign":
        (layout.parent / ".static-activation-other").mkdir(mode=0o700)
    elif bad in ("link", "root"):
        path = target if bad == "link" else layout
        path.rename(layout.parent / "other")
        path.symlink_to(layout.parent / "other")
    elif bad == "nested":
        (target / "nested").symlink_to(layout / "vendor")
    elif bad == "fifo":
        os.mkfifo(target / "pipe")
    elif bad == "hardlink":
        (target / "duplicate").hardlink_to(layout / "vendor/obsolete")
    elif bad == "mode":
        target.chmod(0o772)
    elif bad == "pending":
        pending.symlink_to(layout)
    elif bad == "ordinary":
        target.rename(layout.parent / "other")
        target.touch()
    else:
        (pending / EXCLUDED[0]).mkdir(parents=True)
        pending.chmod(0o700)
    with pytest.raises(ValueError):
        switch(layout)
    assert (layout / "vendor/obsolete").read_text() == "prior"
    assert (layout.parent / "current").readlink() == layout.parent / "old"


def test_alias_and_effective_root(layout):
    template = Path("deploy/nginx/fire-backend.conf").read_text()
    activation.verify_alias(template, activation.ROOT)
    with pytest.raises(ValueError):
        activation.verify_alias(template, layout)
    for value in ("", "/", str(layout) + "/../static", str(layout.parent)):
        with pytest.raises(ValueError):
            activation.validate(layout, value, EXCLUDED, os.getuid(), layout.parent / "new")


def test_upgrade_and_regenerate_prior_profile(tmp_path, mount_evidence, settings):
    from django.core.management import call_command
    from django.test import override_settings

    root = tmp_path / "static"
    previous = tmp_path / "previous"
    previous.mkdir()
    (tmp_path / "current").symlink_to(previous)

    def collect():
        call_command("collectstatic", interactive=False, verbosity=0)
        return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    # Historical releases collected Sidecar alongside DRF.
    legacy = tmp_path / "legacy"
    asset = legacy / "drf_spectacular_sidecar" / "swagger-ui-dist" / "swagger-ui-bundle.js"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"previous release")
    with override_settings(
        STATIC_ROOT=str(root), STATICFILES_DIRS=[*settings.STATICFILES_DIRS, legacy]
    ):
        prior = collect()
        assert {p.parts[0] for p in prior} >= set(EXCLUDED)
        for name in EXCLUDED:
            (root / name / "obsolete").touch(mode=0o644)
        with override_settings(
            STATICFILES_FINDERS=[
                "config.staticfiles.ProductionFiles",
                "config.staticfiles.ProductionApps",
            ]
        ):
            assert all(Path(name, "obsolete") in collect() for name in EXCLUDED)
            switch(root)
            assert collect() == {p: v for p, v in prior.items() if p.parts[0] not in EXCLUDED}
        assert collect() == prior


MOUNT_ROOT = "1 0 8:1 / / rw - ext4 /dev/root rw\n"


@pytest.fixture
def mount_evidence(tmp_path, monkeypatch):
    evidence = tmp_path / "mountinfo"
    evidence.write_text(MOUNT_ROOT)
    original = Path.open

    def opened(path, *args, **kwargs):
        if str(path) == "/proc/self/mountinfo":
            path = evidence
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", opened)
    return evidence


@pytest.fixture
def bootstrap(tmp_path, monkeypatch, mount_evidence):
    # The disposable workspace substitutes for the trusted host ancestry.
    directory = activation.directory

    def trusted(path, owner):
        if path in tmp_path.parents:
            return path.lstat()
        return directory(path, owner)

    monkeypatch.setattr(activation, "directory", trusted)
    return tmp_path / "lib/fire-backend/static", mount_evidence


def provision(root):
    activation.converge(root, os.getuid(), os.getgid())


def snapshot(base):
    result = {}
    for path in [base, *base.rglob("*")]:
        info = path.lstat()
        data = (
            path.readlink() if path.is_symlink() else path.read_bytes() if path.is_file() else None
        )
        result[path] = (info.st_ino, info.st_uid, info.st_gid, info.st_mode, data)
    return result


@pytest.mark.parametrize("existing", [0, 1, 2])
def test_bootstrap_convergence(bootstrap, existing):
    root, evidence = bootstrap
    root.parent.parent.mkdir()
    if existing:
        root.parent.mkdir(mode=0o700)
    if existing == 2:
        root.mkdir(mode=0o700)
    evidence.write_text(
        MOUNT_ROOT + f"2 1 8:2 / {root.parent.parent} rw - ext4 disk rw\n"
        f"3 2 8:3 / {root.parent} rw shared:1 - ext4 storage rw\n"
        f"4 3 8:3 /data {root}_old rw - ext4 storage rw\n"
    )
    for _ in range(2):
        provision(root)
        for path, mode in ((root.parent, 0o711), (root, 0o755)):
            info = path.stat()
            assert (info.st_uid, info.st_gid, info.st_mode & 0o7777) == (
                os.getuid(),
                os.getgid(),
                mode,
            )


@pytest.mark.parametrize(
    "bad",
    [
        "mount",
        "bind",
        "nested",
        "missing",
        "unreadable",
        "empty",
        "truncated",
        "malformed",
        "escape",
        "symlink",
        "dangling",
        "parent-link",
        "ancestor-link",
        "file",
        "parent-file",
        "fifo",
        "owner",
        "group",
        "writable",
        "parent-writable",
        "ancestor-writable",
        "nested-link",
    ],
)
def test_bootstrap_rejection_preserves_layout(bootstrap, bad, monkeypatch):
    root, evidence = bootstrap
    root.mkdir(parents=True, mode=0o700)
    root.parent.chmod(0o700)
    (root / "sentinel").write_text("unchanged")
    (root.parent / "static_other").write_text("unrelated")
    if bad in ("mount", "bind", "nested", "escape"):
        device = "8:2" if bad == "mount" else "8:1"
        suffix = {"nested": r"/old\040dir\011name\012x\134tail", "escape": r"\123"}.get(bad, "")
        evidence.write_text(MOUNT_ROOT + f"2 1 {device} /source {root}{suffix} rw - ext4 disk rw\n")
    elif bad == "missing":
        evidence.unlink()
    elif bad == "unreadable":
        evidence.unlink()
        evidence.mkdir()
    elif bad == "empty":
        evidence.write_bytes(b"")
    elif bad == "truncated":
        evidence.write_text(MOUNT_ROOT.rstrip())
    elif bad == "malformed":
        evidence.write_text(MOUNT_ROOT + "wrong fields\n")
    elif bad in ("owner", "group"):
        original = Path.lstat

        def fake_stat(path):
            info = original(path)
            if path == root:
                fields = list(info)
                fields[4 if bad == "owner" else 5] += 1
                return os.stat_result(fields)
            return info

        monkeypatch.setattr(Path, "lstat", fake_stat)
    elif bad.endswith("writable"):
        {"writable": root, "parent-writable": root.parent, "ancestor-writable": root.parent.parent}[
            bad
        ].chmod(0o722)
    elif bad == "nested-link":
        (root / "link").symlink_to(root.parent)
    else:
        path = (
            root.parent
            if bad.startswith("parent")
            else root.parent.parent
            if bad.startswith("ancestor")
            else root
        )
        saved = path.rename(evidence.parent / "saved")
        if bad.endswith("file"):
            path.touch()
        elif bad == "fifo":
            os.mkfifo(path)
        else:
            path.symlink_to(saved if bad != "dangling" else saved / "missing")
    before = snapshot(evidence.parent)
    with pytest.raises((ValueError, OSError)):
        provision(root)
    assert snapshot(evidence.parent) == before
    if bad in ("mount", "bind"):
        assert root.stat().st_mode & 0o777 == 0o700
        assert (root / "sentinel").read_text() == "unchanged"
        # Demonstrate the old install -d behavior without ownership options.
        control = evidence.parent / "control"
        control.mkdir(mode=0o700)
        subprocess.run(["install", "-d", "-m", "0755", control], check=True)
        assert control.stat().st_mode & 0o777 == 0o755


def test_bootstrap_substitution_before_open(bootstrap, monkeypatch):
    root, _ = bootstrap
    root.mkdir(parents=True, mode=0o700)
    root.parent.chmod(0o700)
    original = os.open

    def substitute(path, *args, **kwargs):
        if path == root.name:
            root.rename(root.with_name("prior"))
            root.mkdir(mode=0o700)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", substitute)
    with pytest.raises(ValueError):
        provision(root)
    for path in (root, root.parent, root.with_name("prior")):
        assert path.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("legacy", [True, False])
def test_bootstrap_stops_before_tmpfiles(tmp_path, legacy):
    scripts = tmp_path / "deploy/scripts"
    scripts.mkdir(parents=True)
    lib = tmp_path / "deploy/lib"
    lib.mkdir()
    root = tmp_path / "static"
    root.mkdir(mode=0o700)
    evidence = tmp_path / "mountinfo"
    evidence.write_text(MOUNT_ROOT + f"2 1 8:1 /bind {root} rw - ext4 disk rw\n")
    helper = (
        Path(activation.__file__)
        .read_text()
        .replace(str(activation.ROOT), str(root))
        .replace("/proc/self/mountinfo", str(evidence))
    )
    (lib / "static_activation.py").write_text(helper)
    users = Path("deploy/scripts/create-service-users.sh").read_text()
    script = scripts / "create-service-users.sh"
    script.write_text(users[: users.index("if ! getent")] + "echo unexpected-convergence\n")
    script.chmod(0o700)
    bootstrap = Path("deploy/bootstrap-lxc.sh").read_text()
    assert (
        bootstrap.index("create-service-users.sh")
        < bootstrap.index("fire-backend.tmpfiles.conf")
        < bootstrap.index("systemd-tmpfiles --create")
    )
    phase = bootstrap[
        bootstrap.index("# Package hooks") : bootstrap.index('log "installing packages"')
    ]
    phase = phase.replace("/etc/tmpfiles.d/fire-backend.conf", str(tmp_path / "legacy"))
    if legacy:
        (tmp_path / "legacy").touch()
    call = next(line for line in bootstrap.splitlines() if "create-service-users.sh" in line)
    result = subprocess.run(
        [
            "bash",
            "-ec",
            "ROOT=$1; SELF_DIR=$1/deploy\n"
            + phase
            + "echo packages\n"
            + call
            + "\necho tmpfiles activation collectstatic",
            "fixture",
            tmp_path,
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "static bootstrap failed" in result.stderr
    assert result.stdout == ("" if legacy else "packages\n")
    assert root.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("target", ["static", ".static-activation-new"])
def test_late_mount_check_after_successful_bootstrap(bootstrap, target):
    root, evidence = bootstrap
    root.parent.parent.mkdir()
    provision(root)
    mount = root.parent / target / "nested"
    evidence.write_text(MOUNT_ROOT + f"2 1 8:1 /bind {mount} rw - ext4 disk rw\n")
    before = snapshot(root.parent)
    with pytest.raises(activation.UnsafeMount):
        activation.validate(root, str(root), EXCLUDED, os.getuid(), root.parent / "new")
    assert snapshot(root.parent) == before


def test_linux_mountinfo_compatibility():
    # Exercise the actual kernel interface separately from the recovery fixtures.
    assert Path("/") in set(activation.mount_points())


def test_filesystem_specific_roots(mount_evidence):
    mount_evidence.write_text(
        MOUNT_ROOT + "2 1 0:4 net:[4026533000] /run/example rw - nsfs nsfs rw\n"
        "3 1 8:2 / /var ro,nosuid shared:1 master:2 - ext4 /dev/example rw\n"
        "4 3 8:3 / /var/lib/fire-backend rw - ext4 disk rw\n"
        "5 4 0:4 mnt:[123] /var/lib/fire-backend/static_old rw - nsfs nsfs rw\n"
        r"6 1 0:5 other /a\040b\011c\012d\134e rw - example - rw,label=a b"
        "\n"
    )
    activation.check_mounts(activation.ROOT)
    assert Path("/a b\tc\nd\\e") in set(activation.mount_points())


@pytest.mark.parametrize(
    "target", ["static", "static/sub", ".static-activation-new", ".static-activation-new/sub"]
)
def test_namespace_mount_protected(layout, mount_evidence, target):
    mount_evidence.write_text(
        MOUNT_ROOT + f"2 1 0:4 net:[777] {layout.parent / target} rw - nsfs nsfs rw\n"
    )
    before = snapshot(layout.parent)
    with pytest.raises(activation.UnsafeMount, match="protected mount"):
        switch(layout)
    assert snapshot(layout.parent) == before


@pytest.mark.parametrize(
    "record",
    [
        "x 1 8:1 / /tmp rw - ext4 disk rw",
        "2 x 8:1 / /tmp rw - ext4 disk rw",
        "2 1 8:x / /tmp rw - ext4 disk rw",
        "2 1 8:1 / /tmp rw ext4 disk rw",
        "2 1 8:1 / /tmp rw - ext4 disk",
        "2 1 8:1 /  rw - ext4 disk rw",
        "2 1 8:1 / /tmp/invalid path rw - ext4 disk rw",
        "2 1 8:1 / relative rw - ext4 disk rw",
        "2 1 8:1 / /tmp/../other rw - ext4 disk rw",
        "2 1 8:1 / /tmp//other rw - ext4 disk rw",
        "2 1 8:1 / /tmp/./other rw - ext4 disk rw",
        r"2 1 8:1 / /tmp\057other rw - ext4 disk rw",
    ],
)
def test_bad_record_among_valid_mounts(mount_evidence, record):
    mount_evidence.write_text(
        MOUNT_ROOT + record + "\n3 1 0:4 net:[88] /run/test rw - nsfs nsfs rw\n"
    )
    with pytest.raises(activation.UnsafeMount, match="malformed mountinfo|invalid attachment"):
        activation.check_mounts(activation.ROOT)


def test_missing_root(mount_evidence):
    mount_evidence.write_text("2 1 0:4 net:[88] /run/test rw - nsfs nsfs rw\n")
    with pytest.raises(activation.UnsafeMount, match="missing root mount"):
        activation.check_mounts(activation.ROOT)
