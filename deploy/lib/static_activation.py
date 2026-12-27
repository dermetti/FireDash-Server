# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Reconcile only the two retired static trees under the installer lock on Linux."""

import fcntl
import os
import re
import shutil
import stat
import sys
from importlib import metadata, util
from pathlib import Path

ROOT = Path("/var/lib/fire-backend/static")
CURRENT = Path("/srv/firedash/current")
SITE = Path("/etc/nginx/sites-available/fire-backend")
ENABLED = Path("/etc/nginx/sites-enabled/fire-backend")


def require(ok):
    if not ok:
        raise ValueError("Unsafe static activation state")


def directory(path, owner):
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == owner and not info.st_mode & 0o022)
    return info


def validate_tree(path, owner, device):
    require(directory(path, owner).st_dev == device)
    for entry in path.iterdir():
        info = entry.lstat()
        if stat.S_ISDIR(info.st_mode):
            validate_tree(entry, owner, device)
        else:
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and info.st_uid == owner
                and info.st_dev == device
                and not info.st_mode & 0o022
            )


def validate(root, effective, namespaces, owner, release):
    require(effective == str(root))
    device = directory(root.parent, owner).st_dev
    require(directory(root, owner).st_dev == device)
    pending = root.parent / (".static-activation-" + release.name)
    require(all(p == pending for p in root.parent.glob(".static-activation-*")))
    # Also reject same-device bind mounts. Managed paths have no mountinfo escapes.
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        mount = Path(line.split()[4])
        require(not any(mount.is_relative_to(p) for p in (root, pending)))
    if os.path.lexists(pending):
        require(stat.S_IMODE(directory(pending, owner).st_mode) == 0o700)
        require(pending.stat().st_dev == device and set(os.listdir(pending)) <= set(namespaces))
    validate_tree(root, owner, device)
    for name in namespaces:
        require(not (os.path.lexists(root / name) and os.path.lexists(pending / name)))
        if os.path.lexists(root / name):
            directory(root / name, owner)
        if os.path.lexists(pending / name):
            validate_tree(pending / name, owner, device)
    return pending


def activate(root, effective, namespaces, owner, current, release):
    # All ancestors and both parents are trusted and non-writable by services.
    # No copy fallback across filesystems. Resume interrupted moves on retry.
    pending = validate(root, effective, namespaces, owner, release)
    pending.mkdir(mode=0o700, exist_ok=True)
    link = current.with_name(current.name + ".new")
    if link.is_symlink():
        link.unlink()
    try:
        link.symlink_to(release)
        for name in namespaces:
            if os.path.lexists(root / name):
                (root / name).rename(pending / name)
        validate(root, effective, namespaces, owner, release)
        require(not set(os.listdir(root)).intersection(namespaces))
        link.replace(current)
    except BaseException:
        if link.is_symlink():
            link.unlink()
        # Never roll back shared files after a successful switch.
        if not current.is_symlink() or current.readlink() != release:
            validate(root, effective, namespaces, owner, release)
            for entry in list(pending.iterdir()):
                entry.rename(root / entry.name)
            pending.rmdir()
        raise
    require(current.readlink() == release)
    validate(root, effective, namespaces, owner, release)
    require(not set(os.listdir(root)).intersection(namespaces))
    # Linux fd-based rmtree only on validated, private, retired subtrees.
    require(shutil.rmtree.avoids_symlink_attacks)
    for name in namespaces:
        if os.path.lexists(pending / name):
            shutil.rmtree(pending / name)
    pending.rmdir()


def verify_alias(text, root):
    require(
        re.findall(r"(?m)^[ \t]*location\s+/static/\s*\{\s*alias\s+([^;]+);", text) == [f"{root}/"]
    )


def main():
    release = Path(__file__).resolve().parents[2]
    require(
        release.parent == CURRENT.parent / "releases" and re.fullmatch("[0-9a-f]{40}", release.name)
    )
    require(util.find_spec("drf_spectacular_sidecar") is None)
    try:
        metadata.distribution("drf-spectacular-sidecar")
    except metadata.PackageNotFoundError:
        pass
    else:
        raise ValueError("Unexpected production sidecar")
    require(sys.argv[2:] == [str(CURRENT), str(release)])
    require(os.path.samestat(os.fstat(9), os.stat("/run/lock/firedash-install.lock")))
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
    for path in (ROOT, CURRENT.parent):
        for ancestor in reversed(path.parents):
            directory(ancestor, 0)
        directory(path, 0)
    require(ENABLED.is_symlink() and ENABLED.resolve() == SITE and not SITE.is_symlink())
    verify_alias(SITE.read_text(), ROOT)
    sys.path.insert(0, str(release))
    from django.conf import settings

    from config.staticfiles import EXCLUDED

    require(settings.SETTINGS_MODULE == "config.settings.production")
    if sys.argv[1] == "preflight":
        validate(ROOT, settings.STATIC_ROOT, EXCLUDED, 0, release)
    else:
        require(sys.argv[1] == "switch")
        activate(ROOT, settings.STATIC_ROOT, EXCLUDED, 0, CURRENT, release)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(
            "firedash error: static activation failed. Keep maintenance, inspect current, "
            "release dependencies, static root, Nginx alias and .static-activation-* before retry."
        )
