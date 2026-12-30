# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Offline Debian 13 evidence for the managed HTTP-01 recovery profile."""

import hashlib
import os
import re
import selectors
import subprocess  # nosec B404
import sys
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
    try:
        tls.protected_acme_file(Path(args[0]))
    except (OSError, tls.TLSError) as error:
        raise tls.TLSError(f"Check availability and ownership of {Path(args[0]).name}.") from error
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
            code = process.wait(timeout=3)
            tls.require(code >= 0, UNAVAILABLE)
            if code:
                raise tls.TLSCommandError(UNAVAILABLE, code)
        finally:
            if process.poll() is None:
                process.kill()


def query(*args):
    try:
        return b"".join(chunks(args)).decode("ascii").splitlines()
    except tls.TLSError:
        raise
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


VERSION = r"[0-9][a-zA-Z0-9.+:~-]{0,127}"
PACKAGE = r"[a-z0-9][a-z0-9.+-]{1,86}"
RELATION = re.compile(rf"({PACKAGE})(?::any)?(?: *\((<<|<=|=|>=|>>) *({VERSION})\))?")


def relationships(rows):
    """Only direct Python relationships of the two reviewed Debian packages."""
    tls.require(len(rows) == 2, INCOMPLETE)
    groups: list[list[tuple[str, str | None, str | None]]] = []
    for row in rows:
        tls.require(len(row) <= 16384, INCOMPLETE)
        before = len(groups)
        for group in row.split(","):
            if "python3" not in group:
                continue
            alternatives = []
            for item in group.split("|"):
                match = RELATION.fullmatch(item.strip())
                if not match:
                    raise tls.TLSError(INCOMPLETE)
                alternatives.append((match[1], match[2], match[3]))
            groups.append(alternatives)
        tls.require(len(groups) > before, INCOMPLETE)
    tls.require(sum(map(len, groups)) <= 128, INCOMPLETE)
    return groups


def installed_rows():
    # dpkg-query has no reverse Provides filter. Stream its compact status
    # projection once, retaining only relevant concrete packages.
    fields = "-f=${Package}\\t${Architecture}\\t${Version}\\t${Status}\\t${Provides}\\n"
    pending = b""
    for block in chunks(["/usr/bin/dpkg-query", "-W", fields]):
        *lines, pending = (pending + block).split(b"\n")
        for line in lines:
            fields = line.decode("ascii").split("\t")
            tls.require(len(fields) == 5, INCOMPLETE)
            yield fields
    tls.require(not pending, INCOMPLETE)


def satisfies(advertised, operator, required, comparisons):
    if not operator:
        return True
    if not advertised:  # Unversioned Provides cannot meet a version constraint.
        return False
    key = (advertised, operator, required)
    if key not in comparisons:
        tls.require(len(comparisons) < 64, INCOMPLETE)
        try:
            query("/usr/bin/dpkg", "--compare-versions", *key)
            comparisons[key] = True
        except tls.TLSCommandError as error:
            tls.require(error.returncode == 1, INCOMPLETE)
            comparisons[key] = False
    return comparisons[key]


def installed(names):
    groups = relationships(
        query("/usr/bin/dpkg-query", "-W", "-f=${Depends}\\n", "python3-acme", "python3-certbot")
    )
    providers: dict[str, list[tuple[str, str | None]]] = {
        name: [] for group in groups for name, _, _ in group
    }
    result: dict[str, dict[str, str]] = {}
    for name, arch, version, status, provides in installed_rows():
        if status not in {"install ok installed", "hold ok installed"}:
            continue
        offers = {name: version} if name in providers else {}
        for item in provides.split(","):
            item = item.strip()
            if not item or re.split(r"[: (]", item, maxsplit=1)[0] not in providers:
                continue
            match = RELATION.fullmatch(item)
            if not match or match[2] not in (None, "=") or match[1] in offers:
                raise tls.TLSError(INCOMPLETE)
            offers[match[1]] = match[3]
        if name not in names and not offers:
            continue
        tls.require(
            re.fullmatch(PACKAGE, name)
            and name not in result
            and len(result) < 64
            and re.fullmatch("[a-z0-9-]{1,32}", arch)
            and re.fullmatch(VERSION, version),
            INCOMPLETE,
        )
        result[name] = {"architecture": arch, "version": version}
        for capability, advertised in offers.items():
            providers[capability].append((name, advertised))

    tls.require(names <= result.keys(), INCOMPLETE)
    native = result["python3"]["architecture"]
    selected = names.copy()
    comparisons: dict[tuple[str, str, str], bool] = {}
    for group in groups:
        matches = {
            name
            for capability, operator, required in group
            for name, advertised in providers[capability]
            if satisfies(advertised, operator, required, comparisons)
        }
        tls.require(matches, f"No suitable installed provider for {group[0][0]}. " + INCOMPLETE)
        selected.update(matches)
    tls.require(
        native != "all" and all(result[n]["architecture"] in {native, "all"} for n in selected),
        INCOMPLETE,
    )
    return {name: result[name] for name in sorted(selected)}


class UnusableIndex(tls.TLSError):
    """Only source-local failures may be ignored with complete coverage."""


def source_check(condition, message):
    if not condition:
        raise UnusableIndex(message)


def valid_until(data):
    # Debian stable may omit Valid-Until. Respect every published expiry.
    try:
        (date,) = re.findall(r"^Date: (.+)$", data, re.M)
        issued = parsedate_to_datetime(date)
        source_check(
            issued.tzinfo and issued.timestamp() <= time.time() + 10,
            "Debian release date is invalid or in the future.",
        )
        if not re.search(r"^Valid-Until:", data, re.M | re.I):
            return float("inf")
        (expiry,) = re.findall(r"^Valid-Until: (.+)$", data, re.M | re.I)
        end = parsedate_to_datetime(expiry)
        source_check(
            end.tzinfo and end.timestamp() > time.time() and end > issued,
            "Signed Debian metadata has expired.",
        )
        return end.timestamp()
    except tls.TLSError:
        raise
    except (ValueError, TypeError, OverflowError) as error:
        raise UnusableIndex("Invalid Debian release dates.") from error


def signed_index(release, arch):
    try:
        release.lstat()
    except FileNotFoundError as error:
        raise UnusableIndex("Missing Debian InRelease metadata.") from error
    tls.require(not release.is_symlink(), "Unsafe Debian release path.")
    tls.protected_acme_file(release)
    tls.require(release.stat().st_size <= 2**20, UNAVAILABLE)
    with tempfile.TemporaryDirectory(dir=RUNTIME) as temp:
        output = Path(temp) / "release"
        try:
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
        except (tls.TLSCommandError, UnicodeError) as error:
            raise UnusableIndex("Cannot authenticate Debian InRelease.") from error
    source_check(
        re.findall(r"^Origin: (.*)$", data, re.M) == ["Debian"]
        and re.findall(r"^Codename: (.*)$", data, re.M)
        in (["trixie"], ["trixie-security"], ["trixie-updates"]),
        "Unsupported Debian release.",
    )
    expires = valid_until(data)
    target = f"main/binary-{arch}/Packages"
    matches = re.findall(
        r"^ +([a-f0-9]{64}) +([0-9]+) " + re.escape(target) + "$",
        data.partition("\nSHA256:\n")[2],
        re.M,
    )
    source_check(len(matches) == 1, "Missing or ambiguous authenticated index metadata.")
    digest, size = matches[0]
    tls.require(len(size) <= 10 and int(size) <= 256 * 1024 * 1024, UNAVAILABLE)
    return (digest, int(size)), expires


def scan(blocks, expected, packages):
    """Stream signed Packages data, retaining only an unfinished stanza and selected hashes."""
    hashes: dict[str, str] = {}
    conflict = False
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
            fields = {}
            for line in record.splitlines():
                key, _, value = line.partition(b": ")
                if key in (b"Package", b"Architecture", b"Version", b"SHA256"):
                    source_check(value and key not in fields, "Invalid Debian package metadata.")
                    fields[key] = value
            source_check(
                len(fields) == 4 and re.fullmatch(rb"[0-9a-f]{64}", fields[b"SHA256"]),
                "Incomplete Debian package metadata.",
            )
            if (
                fields[b"Version"] == packages[name]["version"].encode()
                and fields[b"Architecture"] == packages[name]["architecture"].encode()
            ):
                sha = fields[b"SHA256"].decode()
                if hashes.setdefault(name, sha) != sha:
                    conflict = True
    source_check(
        (digest.hexdigest(), size) == expected,
        "Cached Packages index differs from signed metadata.",
    )
    tls.require(not conflict, CONFLICT)
    return hashes


CONFLICT = "Conflicting authenticated Debian archive hashes. Investigate package sources."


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
    try:
        tls.protected_acme_file(KEYRING)
    except (OSError, tls.TLSError) as error:
        raise tls.TLSError("Check the protected Debian archive keyring.") from error
    seen: dict[tuple[str, int], dict[str, str]] = {}
    rejected = []
    deadline = float("inf")
    for index in indexes:
        tls.require(not index.is_symlink(), "Unsafe Debian index path.")
        tls.protected_acme_file(index)
        release = LISTS / (index.name.rsplit(suffix, 1)[0] + "_InRelease")
        try:
            expected, expires = signed_index(release, arch)
            if expected not in seen:
                blocks = chunks(
                    ["/usr/lib/apt/apt-helper", "cat-file", str(index)], 256 * 1024 * 1024
                )
                seen[expected] = scan(blocks, expected, packages)
        except UnusableIndex as error:
            rejected.append(str(error))
            continue
        except tls.TLSCommandError:
            rejected.append("Cannot decompress cached Debian index.")
            continue
        verified = seen[expected]
        if verified:
            deadline = min(deadline, expires)
        for name, sha in verified.items():
            tls.require(hashes.setdefault(name, sha) == sha, CONFLICT)
    reasons = " ".join(sorted(set(rejected)))
    missing = sorted(packages.keys() - hashes.keys())
    if missing:
        detail = ", ".join(f"{name} {packages[name]['version']}" for name in missing[:4])
        raise tls.TLSError(
            (reasons + " " + LIST_ERROR + " " if rejected else "")
            + "Installed revisions absent from signed Debian indexes: "
            + detail
            + ". A different candidate cannot establish origin. Review package maintenance "
            "or supply independent evidence."
        )
    if rejected:
        print(
            f"Warning: ignored {len(rejected)} unusable Debian index(es). {reasons} "
            "All installed revisions verified from authenticated sources.",
            file=sys.stderr,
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


def verify_files(packages):
    """Any output blocks approval. Parse only to diagnose known dpkg RPM records."""
    try:
        rows = query("/usr/bin/dpkg", "--verify", "--verify-format=rpm", *sorted(packages))
    except (tls.TLSError, OSError, ValueError, subprocess.SubprocessError) as error:
        raise tls.TLSError(
            "Debian file verification failed. Check dpkg and package integrity before backup."
        ) from error
    if not rows:
        return

    # Only report simple system paths independently attributed to a selected package.
    findings = {}
    for row in rows[:3]:
        match = re.fullmatch(
            r"(missing  |[?.][?M.][?5.][?.]{6}) ([c ]) (/(?:usr|etc)/[a-zA-Z0-9_+./@~-]{1,150})",
            row,
        )
        if match and ".." not in match[3].split("/") and "//" not in match[3]:
            reason = (
                "missing or inaccessible"
                if match[1].startswith("missing")
                else "verification mismatch"
            )
            if match[1][2] == "5":
                reason = "checksum mismatch"
            kind = ", configuration file" if match[2] == "c" else ""
            findings[match[3]] = f"{reason}{kind}, {match[1].rstrip()}"
    details = []
    if findings:
        try:
            owners_found = query("/usr/bin/dpkg-query", "-S", *findings)
        except (tls.TLSError, OSError, ValueError, subprocess.SubprocessError):
            owners_found = []
        for record in owners_found:
            owner, _, path = record.partition(": ")
            package = owner.partition(":")[0]
            if path in findings and package in packages:
                details.append(f"{package} ({findings[path]}) {path}")
                if len(details) == 3:
                    break
    summary = "; ".join(details) or "Unrecognized result or unconfirmed file owner"
    raise tls.TLSError(
        f"Debian package files changed (reported paths: {len(rows)}). {summary}. "
        "Review dpkg --verify results and package integrity before backup."
    )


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
    packages = installed(names)
    verify_files(packages)
    tls.require(database_stamp() == stamp, UNAVAILABLE)
    return {
        "format": FORMAT,
        "architecture": packages["python3"]["architecture"],
        "packages": packages,
        "python": versions,
        "owners": paths,
        "files": file_hashes(paths),
    }, stamp
