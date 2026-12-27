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
from contextlib import ExitStack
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


class UnsafeMount(ValueError):
    """Only fixed diagnostic categories may be passed to this exception."""


def mount_points():
    # Fields 1-6 precede optional tags. Field 4 is filesystem-specific
    # (e.g. nsfs), and superblock options can contain literal spaces.
    escapes = {b"040": b" ", b"011": b"\t", b"012": b"\n", b"134": b"\\"}
    seen_root = False
    with Path("/proc/self/mountinfo").open("rb") as stream:
        for line in stream:
            fields = line.removesuffix(b"\n").split(b" ")
            try:
                separator = fields.index(b"-", 6)
            except ValueError:
                raise UnsafeMount("malformed mountinfo") from None
            suffix = fields[separator + 1 :]
            if not (
                line.endswith(b"\n")
                and all(fields[:separator])
                and fields[0].isdigit()
                and fields[1].isdigit()
                and re.fullmatch(rb"\d+:\d+", fields[2])
                # A literal space in a path would shift the mount options.
                and fields[5].split(b",", 1)[0] in (b"ro", b"rw")
                and len(suffix) >= 3
                and all(suffix[:3])
                and b"\x00" not in line
            ):
                raise UnsafeMount("malformed mountinfo")
            # Only field 5 identifies the attachment, including same-device binds.
            raw = fields[4]
            if not raw.startswith(b"/") or re.search(rb"\\(?!040|011|012|134)|\t", raw):
                raise UnsafeMount("invalid attachment")
            decoded = re.sub(rb"\\(\d{3})", lambda m: escapes[m[1]], raw)
            if decoded != b"/" and {b"", b".", b".."}.intersection(decoded[1:].split(b"/")):
                raise UnsafeMount("invalid attachment")
            seen_root |= decoded == b"/"
            yield Path(os.fsdecode(decoded))
    if not seen_root:
        raise UnsafeMount("missing root mount")


def check_mounts(*protected):
    try:
        for mount in mount_points():
            if any(mount.is_relative_to(path) for path in protected):
                raise UnsafeMount("protected mount")
    except OSError as error:
        raise UnsafeMount("unreadable mountinfo") from error


def inspect_layout(root, owner, group):
    # The parent can host dedicated durable storage. Only static must share
    # its filesystem. Never descend into sibling application data.
    check_mounts(root)
    parent = root.parent
    ancestors = [(path, directory(path, owner)) for path in reversed(parent.parents)]

    def existing(path):
        try:
            info = directory(path, owner)
        except FileNotFoundError:
            return None
        require(info.st_gid == group)
        return info

    parent_info = existing(parent)
    root_info = existing(root) if parent_info else None
    if root_info:
        validate_tree(root, owner, parent_info.st_dev)

    return ancestors, parent_info, root_info


def converge(root, owner, group):
    ancestors, parent_info, root_info = inspect_layout(root, owner, group)
    parent = root.parent

    def pin(base, path, prior):
        if prior is None:
            os.mkdir(path.name, 0o700, dir_fd=base)
        fd = os.open(path.name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=base)
        try:
            info = os.fstat(fd)
            require(info.st_uid == owner and info.st_gid == group and not info.st_mode & 0o022)
            require(prior is None or os.path.samestat(info, prior))
            return fd
        except BaseException:
            os.close(fd)
            raise

    # Pin both before changing either mode. All ancestors are trusted and
    # non-writable by services. A substituted directory must not be adopted.
    with ExitStack() as stack:
        base = None
        for path, prior in ancestors:
            base = os.open(path.name or "/", os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=base)
            stack.callback(os.close, base)
            require(os.path.samestat(os.fstat(base), prior))
        parent_fd = pin(base, parent, parent_info)
        stack.callback(os.close, parent_fd)
        root_fd = pin(parent_fd, root, root_info)
        stack.callback(os.close, root_fd)
        require(os.fstat(root_fd).st_dev == os.fstat(parent_fd).st_dev)
        # Public static assets require Nginx read/traverse. The private
        # siblings' parent permits traversal only, never service writes.
        os.fchmod(root_fd, 0o755)  # nosec B103
        os.fchmod(parent_fd, 0o711)  # nosec B103


def validate(root, effective, namespaces, owner, release):
    require(effective == str(root))
    device = directory(root.parent, owner).st_dev
    require(directory(root, owner).st_dev == device)
    pending = root.parent / (".static-activation-" + release.name)
    require(all(p == pending for p in root.parent.glob(".static-activation-*")))
    check_mounts(root, pending)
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
    if sys.argv[1:] in (["inspect"], ["converge"]):
        try:
            if sys.argv[1] == "inspect":
                inspect_layout(ROOT, 0, 0)
            else:
                converge(ROOT, 0, 0)
        except UnsafeMount as error:
            sys.exit(f"firedash error: static bootstrap failed. {error}.")
        except Exception:
            sys.exit(
                "firedash error: static bootstrap failed. Check directory ownership, "
                "modes and links before retry."
            )
        sys.exit(0)
    try:
        main()
    except UnsafeMount as error:
        sys.exit(f"firedash error: static activation failed. {error}. Keep maintenance.")
    except Exception:
        sys.exit(
            "firedash error: static activation failed. Keep maintenance, inspect current, "
            "release dependencies, static root, Nginx alias and .static-activation-* before retry."
        )
