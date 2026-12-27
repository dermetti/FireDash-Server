# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Filesystem tests use only the disposable pytest workspace."""

import os
from pathlib import Path

import pytest

from config.staticfiles import EXCLUDED
from deploy.lib import static_activation as activation


@pytest.fixture
def layout(tmp_path):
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


def test_upgrade_and_regenerate_prior_profile(tmp_path):
    from django.core.management import call_command
    from django.test import override_settings

    root = tmp_path / "static"
    previous = tmp_path / "previous"
    previous.mkdir()
    (tmp_path / "current").symlink_to(previous)

    def collect():
        call_command("collectstatic", interactive=False, verbosity=0)
        return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    with override_settings(STATIC_ROOT=str(root)):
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
