# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Canonical top-level inventory shared by the installer and manual cleanup."""

import json
import os
import re
import stat
import sys

LAYOUT = ".firedash-release-layout.json"
BUILDING = ".firedash-release-building"
COMPLETE = ".firedash-release-complete"
LIMIT = 32768


def record(fd, sha, names):
    if not re.fullmatch("[0-9a-f]{40}", sha) or len(names) > 256:
        raise ValueError
    entries = {}
    for name in names:
        if not re.fullmatch(r"[.A-Za-z0-9_-]{1,128}", name) or name in {
            ".",
            "..",
            LAYOUT,
            BUILDING,
            COMPLETE,
            "venv",
            "__pycache__",
        }:
            raise ValueError
        mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
        if stat.S_ISDIR(mode):
            entries[name] = "dir"
        elif stat.S_ISREG(mode):
            entries[name] = "file"
        else:
            raise ValueError
    if entries.get("deploy") != "dir" or entries.get("manage.py") != "file":
        raise ValueError
    entries["venv"] = "dir"
    data = json.dumps(dict(version=1, sha=sha, entries=entries), sort_keys=True).encode()
    if len(data) > LIMIT:
        raise ValueError
    return data


def verify(fd, sha, names, owner, marker=COMPLETE):
    # Compare canonical bytes instead of parsing untrusted JSON (including duplicate keys).
    source = set(names) - {LAYOUT, marker, "venv", "__pycache__"}
    for name in ("venv", "__pycache__"):
        if name == "venv" or name in names:
            if not stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                raise ValueError
    expected = record(fd, sha, source)
    info = os.stat(LAYOUT, dir_fd=fd, follow_symlinks=False)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_mode & 0o6022
        or (info.st_uid, info.st_gid) != owner
        or info.st_size != len(expected)
    ):
        raise ValueError
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(LAYOUT, flags, dir_fd=fd), "rb") as stream:
        if (
            not os.path.samestat(info, os.fstat(stream.fileno()))
            or stream.read(LIMIT + 1) != expected
        ):
            raise ValueError


def install(phase, path, sha):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        names = os.listdir(fd)
        if phase == "stage":
            data = record(fd, sha, names)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(LAYOUT, flags, 0o600, dir_fd=fd), "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        elif phase == "verify" and BUILDING in names:
            verify(fd, sha, names, (os.geteuid(), os.getegid()), BUILDING)
        else:
            raise ValueError
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        install(*sys.argv[1:])
    except (OSError, ValueError):
        sys.exit("Invalid or unavailable release layout")
