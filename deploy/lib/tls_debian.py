# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Offline Debian 13 evidence for the managed HTTP-01 recovery profile."""

import hashlib
import os
import re
import selectors
import subprocess  # nosec B404
import tempfile
import time
from email.utils import parsedate_to_datetime
from itertools import chain, islice
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from . import tls
else:
    import tls

RUNTIME = Path("/run")
INFO = Path("/var/lib/dpkg/info")
STATUS = INFO.parent / "status"
TOOLS = {"/usr/bin/restic": "restic", "/usr/bin/openssl": "openssl"}
SYSTEM = Path("/usr/lib/os-release")
LISTS = Path("/var/lib/apt/lists")
KEYRING = Path("/usr/share/keyrings/debian-archive-keyring.gpg")
MODULES = Path("/usr/lib/python3/dist-packages")
CURRENT = Path("/srv/firedash/current")
CERTBOT = Path("/usr/bin/certbot")
PYTHON = Path("/usr/bin/python3")
LOCAL_PYTHON = (Path("/usr/local/lib"), Path("/root/.local/lib"))
INCOMPLETE = (
    "Incomplete or ambiguous Debian dependency metadata. "
    "Review installed Certbot, ACME and Python packages before retrying."
)
LIST_ERROR = (
    "Check the system clock and refresh signed Debian lists separately, "
    "or supply independently reviewed evidence."
)
FORMAT = "firedash-debian-13-v1"
UNAVAILABLE = (
    "Cannot verify Debian packages offline. Check installed files and signed Debian 13 "
    "main APT lists for the exact versions, or provision independently reviewed evidence."
)


def interpreter(binary):
    tls.protected_acme_file(binary)
    with binary.open("rb") as file:
        first = file.readline(256)
    match = re.fullmatch(
        rb"#![ \t]*(/(?:[A-Za-z0-9_.-]+/)+python(?:[0-9]+(?:\.[0-9]+)*)?)\n?", first
    )
    if not match or len(first) == 256 or b".." in match[1].split(b"/"):
        raise tls.TLSError("reviewed Python Certbot entrypoint required for version verification")
    python = Path(match[1].decode())
    tls.protected_acme_file(python)
    return python


def chunks(args, limit=1048576):
    """Bound even decompressed index output, without buffering a host inventory."""
    tls.protected_acme_file(Path(args[0]))
    with (
        subprocess.Popen(  # nosec B603
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            cwd="/",
        ) as process,
        selectors.DefaultSelector() as selector,
    ):
        try:
            deadline = time.monotonic() + 45
            if process.stdout is None:
                raise tls.TLSError(UNAVAILABLE)
            key = selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                left = deadline - time.monotonic()
                tls.require(left > 0 and selector.select(left), UNAVAILABLE)
                block = os.read(key.fd, 65536)
                if not block:
                    break
                limit -= len(block)
                tls.require(limit >= 0, UNAVAILABLE)
                yield block
            tls.require(process.wait(timeout=3) == 0, UNAVAILABLE)
        finally:
            if process.poll() is None:
                process.kill()


def query(*args):
    try:
        return b"".join(chunks(args)).decode("ascii").splitlines()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if args[0] == "/usr/bin/dpkg-query":
            raise tls.TLSError(INCOMPLETE) from error
        raise


def owners(paths):
    rows = query("/usr/bin/dpkg-query", "-S", *sorted(paths))
    tls.require(
        sorted(rows) == sorted(f"{owner}: {path}" for path, owner in paths.items()),
        "Unexpected Debian file owner or diversion. Review Certbot and Python packages.",
    )


def installed(names):
    result = {}
    rows = query(
        "/usr/bin/dpkg-query",
        "-W",
        "-f=${Package} ${Architecture} ${Version} ${Status}\\n",
        *sorted(names),
    )
    for row in rows:
        name, arch, version, status = row.split(" ", 3)
        tls.require(
            name in names
            and name not in result
            and status in {"install ok installed", "hold ok installed"}
            and re.fullmatch("[a-z0-9-]{1,32}", arch)
            and re.fullmatch("[0-9][a-zA-Z0-9.+:~-]{0,127}", version),
            UNAVAILABLE,
        )
        result[name] = {"architecture": arch, "version": version}
    tls.require(result.keys() == names, INCOMPLETE)
    return result


def valid_until(data):
    # Debian stable may omit Valid-Until. Respect every published expiry.
    try:
        (date,) = re.findall(r"^Date: (.+)$", data, re.M)
        issued = parsedate_to_datetime(date)
        tls.require(
            issued.tzinfo and issued.timestamp() <= time.time() + 10,
            "Debian release date is invalid or in the future. " + LIST_ERROR,
        )
        if not re.search(r"^Valid-Until:", data, re.M | re.I):
            return float("inf")
        (expiry,) = re.findall(r"^Valid-Until: (.+)$", data, re.M | re.I)
        end = parsedate_to_datetime(expiry)
        tls.require(
            end.tzinfo and end.timestamp() > time.time() and end > issued,
            "Signed Debian metadata has expired. " + LIST_ERROR,
        )
        return end.timestamp()
    except tls.TLSError:
        raise
    except (ValueError, TypeError, OverflowError) as error:
        raise tls.TLSError("Invalid Debian release dates. " + LIST_ERROR) from error


def signed_index(release, arch):
    tls.require(release.is_file(), "Missing Debian InRelease metadata. " + LIST_ERROR)
    tls.protected_acme_file(release)
    try:
        tls.protected_acme_file(KEYRING)
        tls.require(release.stat().st_size <= 2**20, UNAVAILABLE)
        with tempfile.TemporaryDirectory(dir=RUNTIME) as temp:
            output = Path(temp) / "release"
            query(
                "/usr/bin/sqv",
                "--keyring",
                str(KEYRING),
                "--cleartext",
                "--output",
                str(output),
                str(release),
            )
            data = output.read_text()
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        raise tls.TLSError(
            "Cannot authenticate Debian InRelease. Check sqv and the Debian archive keyring. "
            + LIST_ERROR
        ) from error
    tls.require(
        "Origin: Debian" in data.splitlines()
        and re.search(r"^Codename: trixie(?:-security|-updates)?$", data, re.M),
        UNAVAILABLE,
    )
    expires = valid_until(data)
    target = f"main/binary-{arch}/Packages"
    match = re.search(
        r"^ +([a-f0-9]{64}) +([0-9]+) " + re.escape(target) + "$",
        data.partition("\nSHA256:\n")[2],
        re.M,
    )
    if not match:
        raise tls.TLSError(UNAVAILABLE)
    return (match[1], int(match[2])), expires


def scan(blocks, expected, packages, hashes):
    """Stream signed Packages data, retaining only an unfinished stanza and selected hashes."""
    digest = hashlib.sha256()
    size = 0
    pending = b""
    wanted = {b"Package: " + name.encode(): name for name in packages}
    for block in chain(blocks, (b"",)):
        digest.update(block)
        size += len(block)
        if not block:
            block = b"\n\n"
        *records, pending = (pending + block).split(b"\n\n")
        tls.require(len(pending) <= 1048576, UNAVAILABLE)
        for record in records:
            name = wanted.get(record[: record.find(b"\n")])
            if not name:
                continue
            fields = dict(
                line.split(b": ", 1)
                for line in record.splitlines()
                if not line.startswith(b" ") and b": " in line
            )
            if (
                fields[b"Version"].decode() == packages[name]["version"]
                and fields[b"Architecture"].decode() == packages[name]["architecture"]
            ):
                sha = fields[b"SHA256"].decode()
                tls.require(
                    re.fullmatch("[0-9a-f]{64}", sha) and hashes.setdefault(name, sha) == sha,
                    "Conflicting or incomplete Debian archive hashes. Investigate package sources.",
                )
    tls.require(
        (digest.hexdigest(), size) == expected,
        "Cached Packages index differs from signed metadata. " + LIST_ERROR,
    )


def archives(inventory):
    arch = inventory["architecture"]
    packages = inventory["packages"]
    hashes: dict[str, str] = {}
    suffix = f"_main_binary-{arch}_Packages"
    indexes = sorted(
        islice(
            (
                p
                for p in LISTS.glob("*" + suffix + "*")
                if re.search(r"_dists_(trixie|stable)(-updates|-security)?_main_binary-", p.name)
            ),
            9,
        )
    )
    tls.require(indexes, "Missing local Debian 13 main package indexes. " + LIST_ERROR)
    tls.require(len(indexes) <= 8, "Too many Debian main indexes. Review configured mirrors.")
    seen = set()
    deadline = float("inf")
    for index in indexes:
        tls.protected_acme_file(index)
        release = LISTS / (index.name.rsplit(suffix, 1)[0] + "_InRelease")
        expected, expires = signed_index(release, arch)
        deadline = min(deadline, expires)
        # Multiple mirrors can authenticate the very same uncompressed index.
        if expected not in seen:
            blocks = chunks(["/usr/lib/apt/apt-helper", "cat-file", str(index)], 256 * 1024 * 1024)
            scan(blocks, expected, packages, hashes)
            seen.add(expected)
    missing = sorted(packages.keys() - hashes.keys())
    if missing:
        detail = ", ".join(f"{name} {packages[name]['version']}" for name in missing[:4])
        raise tls.TLSError(
            "Installed revisions absent from signed Debian indexes: "
            + detail
            + ". A different candidate cannot establish origin. Review package maintenance "
            "or supply independent evidence."
        )
    return hashes, deadline


def release_sha(values):
    release = CURRENT.resolve(strict=True)
    marker = release / ".firedash-release-complete"
    tls.protected_acme_file(marker)
    tls.require(
        CURRENT.is_symlink()
        and release.parent == CURRENT.parent / "releases"
        and re.fullmatch("[0-9a-f]{40}", release.name)
        and release.name == values.get("FIREDASH_LAST_SUCCESSFUL_SHA")
        and not marker.is_symlink()
        and not marker.stat().st_size
        and not os.path.lexists(release / ".firedash-release-building"),
        "Check active FireDash release and successful installation history.",
    )
    return release.name


def profile(values):
    tls.require(
        tls.mode(values) == "letsencrypt-http01"
        and not tls.adopted(values)
        and tls.cert_name(values) == "firedash"
        and tuple(map(str, tls.paths()))
        == (values["FIREDASH_TLS_CERT_PATH"], values["FIREDASH_TLS_KEY_PATH"])
        and Path(tls.certbot_args(values)[0]) == CERTBOT
        and not CERTBOT.is_symlink()
        and interpreter(CERTBOT) == PYTHON,
        "Automatic approval requires Debian-managed HTTP-01 and system Certbot.",
    )
    tls.protected_acme_file(SYSTEM)
    tls.require(SYSTEM.stat().st_size <= 65536, UNAVAILABLE)
    lines = SYSTEM.read_text().splitlines()
    tls.require("ID=debian" in lines and 'VERSION_ID="13"' in lines, UNAVAILABLE)


def database_stamp():
    return tuple(
        (info.st_ino, info.st_ctime_ns)
        for info in (STATUS.stat(), Path("/var/lib/dpkg/updates").stat())
    )


def file_hashes(paths):
    result = {}
    for name in paths:
        path = Path(name)
        tls.protected_acme_file(path)
        # python3-minimal owns the link. A runtime security update can change
        # the target binary without changing the package that owns the link.
        if path == PYTHON:
            target = os.readlink(path)
            tls.require(target in {path.resolve().name, str(path.resolve())}, UNAVAILABLE)
            result[name] = hashlib.sha256(os.fsencode(target)).hexdigest()
        else:
            tls.require(
                not path.is_symlink() and path.stat().st_size <= 128 * 1024 * 1024, UNAVAILABLE
            )
            with path.open("rb") as stream:
                result[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return result


def revalidate(values, checked):
    inventory, stamp = checked
    profile(values)
    tls.require(
        stamp == database_stamp()
        and str(PYTHON.resolve(strict=True)) in inventory["owners"]
        and inventory["files"] == file_hashes(inventory["owners"]),
        "Debian files changed during backup. Retry after package maintenance.",
    )


def discover(values):
    try:
        return inventory(values)
    except tls.TLSError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise tls.TLSError(INCOMPLETE) from error


def inventory(values):
    stamp = database_stamp()
    profile(values)
    runtime = PYTHON.resolve(strict=True)
    tls.require(
        runtime.parent == PYTHON.parent and re.fullmatch(r"python3\.[0-9]+", runtime.name),
        UNAVAILABLE,
    )
    paths = {
        **TOOLS,
        str(CERTBOT): "certbot",
        str(PYTHON): "python3-minimal",
        str(runtime): runtime.name + "-minimal",
    }
    versions = {}
    for name in ("certbot", "acme"):
        # Do not execute site hooks or import a possibly shadowed Certbot module.
        for parent in (
            CERTBOT.parent,
            LOCAL_PYTHON[0] / runtime.name / "dist-packages",
            LOCAL_PYTHON[1] / runtime.name / "site-packages",
        ):
            tls.require(
                not any(parent.glob(name + "-*.dist-info"))
                and (parent / name == CERTBOT or not os.path.lexists(parent / name))
                and not os.path.lexists(parent / (name + ".py")),
                UNAVAILABLE,
            )
        candidates = [
            *MODULES.glob(name + "-*.dist-info/METADATA"),
            *MODULES.glob(name + "-*.egg-info/PKG-INFO"),
        ]
        tls.require(len(candidates) == 1, INCOMPLETE)
        metadata = candidates[0]
        for path in (metadata, MODULES / name / "__init__.py"):
            tls.protected_acme_file(path)
            tls.require(path.resolve() == path and path.stat().st_size <= 1048576, UNAVAILABLE)
            paths[str(path)] = "python3-" + name
        header = metadata.read_bytes().split(b"\n\n", 1)[0].decode()
        tls.require(f"Name: {name}" in header.splitlines(), UNAVAILABLE)
        versions_found = re.findall(r"^Version: ([0-9][A-Za-z0-9.+!-]{0,79})$", header, re.M)
        tls.require(len(versions_found) == 1, INCOMPLETE)
        versions[name] = versions_found[0]
    owners(paths)
    for name, owner in paths.items():
        if name == str(PYTHON):
            continue
        sums = INFO / (owner + ".md5sums")
        tls.protected_acme_file(sums)
        tls.require(
            sums.stat().st_size <= 4194304
            and any(row.endswith("  " + name.lstrip("/")) for row in sums.read_text().splitlines()),
            UNAVAILABLE,
        )
    names = set(paths.values()) | {
        "python3",
        runtime.name,
        "lib" + runtime.name + "-stdlib",
        "python3-cryptography",
        "python3-openssl",
        "python3-josepy",
        "python3-requests",
        "openssl",
        "restic",
    }
    # Direct Python dependencies only. Never pass arbitrary dpkg field values as options.
    rows = query("/usr/bin/dpkg-query", "-W", "-f=${Depends}\\n", "python3-acme", "python3-certbot")
    tls.require(len(rows) == 2 and all("python3" in row for row in rows), INCOMPLETE)
    for dependency in ",".join(rows).split(","):
        if "python3-" in dependency:
            match = re.fullmatch(
                r" *(python3-[a-z0-9.+-]{1,80})(?::any)?(?: \([^)]+\))? *", dependency
            )
            if not match:
                raise tls.TLSError(INCOMPLETE)
            names.add(match[1])
    tls.require(len(names) <= 64, UNAVAILABLE)
    packages = installed(names)
    tls.require(
        not query("/usr/bin/dpkg", "--verify", *sorted(names)),
        "Debian package files changed. Review package integrity before backup.",
    )
    tls.require(database_stamp() == stamp, UNAVAILABLE)
    return {
        "format": FORMAT,
        "architecture": packages["python3"]["architecture"],
        "packages": packages,
        "python": versions,
        "owners": paths,
        "files": file_hashes(paths),
    }, stamp
