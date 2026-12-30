# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Root-only, selected-lineage encrypted backup and isolated restore validation.

No application/database credentials, pruning, live restoration or service starts.
Restic transport is restricted to HTTPS REST or a dedicated local directory.
No user-selected commands,
SSH configuration, cloud credential discovery or arbitrary environment injection.
"""

import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess  # nosec B404
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING or __package__:
    from . import configuration as config
    from . import dns_auth, tls, tls_debian
else:  # Installed standalone alongside these helpers.
    import configuration as config
    import dns_auth
    import tls
    import tls_debian

RESTIC = "/usr/bin/restic"
LOCAL = Path("/var/backups/firedash-domain-tls")
RESTORE_ROOT = Path("/var/lib/fire-backend-tls-restore")
TAG = "firedash-tls"


def metadata(path):
    return path.lstat()


def state():
    return tls.ETC / "tls-backup"


def private(path, *, directory=False):
    config.validate_credential_metadata(path, directory=directory)
    for parent in path.parents:
        info = parent.lstat()
        tls.require(
            not parent.is_symlink() and info.st_uid == 0 and info.st_mode & 0o022 == 0,
            "TLS backup parents must be root-controlled",
        )


def installation_file(path):
    """Non-secret installer metadata uses the installer's root:root 0640 mode."""
    tls.protected_acme_file(path)
    info = metadata(path)
    tls.require(
        stat.S_ISREG(info.st_mode)
        and info.st_gid == 0
        and stat.S_IMODE(info.st_mode) in {0o600, 0o640},
        "TLS installation metadata requires root:root 0640 or 0600",
    )


@contextlib.contextmanager
def operation_lock(inherited=False):
    """Borrow only the installer's already-held exclusive open-file description.

    No environment flag bypasses locking. A separate open must be excluded, and
    fd 9 must itself own the lock. Never unlock the parent's description.
    """
    if not inherited:
        with tls.renewal_lock():
            yield
        return
    import fcntl

    info = os.fstat(9)
    expected = tls.LOCK.stat()
    tls.require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == 0
        and (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino),
        "invalid inherited installer lock",
    )
    with tls.LOCK.open("r") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise tls.TLSError("inherited installer lock is not held")
        # Fails if another open-file description owns the lock instead of fd 9.
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def preflight(values, *, checked=None, preview=False):
    """Read-only repository/dependency gate before certificate or app changes."""
    repository()
    proof = provenance(values)
    dependencies(values, proof, checked)
    private(state() / "dependency-lock.txt")
    check_repository(preview=preview)


def check_repository(*, preview=False):
    record = json.loads(restic(["--no-lock", "cat", "config"] if preview else ["cat", "config"]))
    tls.require(
        isinstance(record, dict)
        and record.get("version") in {1, 2}
        and bool(re.fullmatch(r"[a-f0-9]{64}", record.get("id", ""))),
        "TLS encrypted repository is unavailable or invalid",
    )


def repository():
    path = config.tls_repository_config(tls.ETC)
    private(path)
    values = config.read(path)
    if path.name == "domain-tls-backup.conf":
        password = state() / "repository-password"
        tls.require(
            values == {"RESTIC_REPOSITORY": str(LOCAL), "RESTIC_PASSWORD_FILE": str(password)},
            "unexpected local TLS configuration",
        )
        private(LOCAL, directory=True)
        private(state(), directory=True)
        private(password)
        tls.require(
            password.lstat().st_nlink == 1 and password.stat().st_size > 0,
            "invalid TLS password file",
        )
        check_local_separation()
        return values
    tls.require(
        set(values)
        == {
            "RESTIC_REPOSITORY",
            "RESTIC_PASSWORD_FILE",
            "RESTIC_REST_USERNAME",
            "RESTIC_REST_PASSWORD_FILE",
        },
        "TLS backup configuration requires the four documented repository settings",
    )
    url = urlsplit(values["RESTIC_REPOSITORY"].removeprefix("rest:"))
    tls.require(
        values["RESTIC_REPOSITORY"].startswith("rest:https://")
        and url.hostname
        and not url.username
        and not url.password
        and not url.query
        and not url.fragment,
        "TLS backup requires a dedicated HTTPS REST repository without URL credentials",
    )
    tls.require(
        bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", values["RESTIC_REST_USERNAME"])),
        "invalid TLS backup repository identity",
    )
    for key in ("RESTIC_PASSWORD_FILE", "RESTIC_REST_PASSWORD_FILE"):
        private(Path(values[key]))
    # Never place TLS snapshots in the application's pruning domain.
    application = config.read(tls.ETC / "backup.env")
    tls.require(
        application.get("RESTIC_REPOSITORY") != values["RESTIC_REPOSITORY"],
        "TLS backup requires a separate repository from application retention",
    )
    return values


def restic(args):
    values = repository()
    tls.protected_acme_file(Path(RESTIC))
    environment = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/root",
        "LANG": "C.UTF-8",
        "RESTIC_REPOSITORY": values["RESTIC_REPOSITORY"],
        "RESTIC_PASSWORD_FILE": values["RESTIC_PASSWORD_FILE"],
    }
    if "RESTIC_REST_USERNAME" in values:
        environment.update(
            {
                "RESTIC_REST_USERNAME": values["RESTIC_REST_USERNAME"],
                # restic has no REST-password-file setting. Read only here;
                # the root child environment is private to this service.
                "RESTIC_REST_PASSWORD": Path(values["RESTIC_REST_PASSWORD_FILE"])
                .read_text()
                .strip(),
            }
        )
    result = subprocess.run(  # nosec B603
        [RESTIC, "--no-cache", *args],
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=1800,
        check=False,
    )
    tls.require(
        result.returncode == 0,
        "TLS encrypted backup/restore failed; inspect repository access privately and retry",
    )
    return result.stdout


def provenance(values):
    path = state() / "plugin-provenance.json"
    record = json.loads(protected_bytes(path))
    tls.require(
        isinstance(record, dict)
        and set(record) == {"packages", "source", "plugin_package"}
        and isinstance(record["source"], str)
        and 0 < len(record["source"]) <= 2000,
        "TLS plugin provenance missing or invalid",
    )
    packages = record["packages"]
    tls.require(
        isinstance(packages, dict)
        and 2 <= len(packages) <= 50
        and {"certbot", "acme"}.issubset(packages)
        and all(
            re.fullmatch(r"[a-z][a-z0-9-]{0,79}", k)
            and isinstance(v, str)
            and re.fullmatch(r"[0-9][A-Za-z0-9.+!-]{0,79}", v)
            for k, v in packages.items()
        ),
        "invalid reviewed TLS dependency versions",
    )
    if tls.mode(values) == "letsencrypt-dns01":
        tls.require(record["plugin_package"] in packages, "DNS plugin provenance missing")
        if dns_auth.authenticator(values) == "dns-multi":
            tls.require(
                record["plugin_package"] == "certbot-dns-multi"
                and packages["certbot-dns-multi"] == dns_auth.MULTI_VERSION
                and packages["certbot"] == dns_auth.CERTBOT_VERSION,
                "reviewed dns-multi versions required",
            )
    else:
        tls.require(record["plugin_package"] == "", "unexpected HTTP plugin provenance")
    return record


def check_versions(values, expected):
    binary = Path(tls.certbot_args(values)[0])
    python = tls_debian.interpreter(binary)
    script = (
        "import json,sys; from importlib.metadata import version; "
        "print(json.dumps({p:version(p) for p in json.load(sys.stdin)}))"
    )
    found = json.loads(
        tls.run([str(python), "-I", "-c", script], input=json.dumps(list(expected)).encode())
    )
    tls.require(
        found == expected, "restoration requires the recorded Certbot/plugin dependency versions"
    )


ACCOUNT_MODES = {
    "private_key.json": (0o400, 0o600),
    "meta.json": (0o600, 0o644),
    "regr.json": (0o600, 0o644),
}


def account_directory(values, params, *, destination=None, files=None):
    account = params.get("account", "")
    tls.require(
        bool(re.fullmatch(r"[a-f0-9]{32}", account)) and params.get("server") == tls.SERVER,
        "Selected ACME account or server is invalid.",
    )
    path = (
        tls.acme_root(values)
        / "accounts"
        / str(urlsplit(tls.SERVER).hostname)
        / "directory"
        / account
    )
    directory = restored_path(destination, path) if destination else path
    if files is not None:
        tls.require(
            files.get(str(path), {}).get("kind") == "directory",
            "Restored account directory missing.",
        )
    private(directory, directory=True)
    for name, modes in ACCOUNT_MODES.items():
        if files is not None:
            tls.require(
                files.get(str(path / name), {}).get("kind") == "file",
                "Restored account metadata missing.",
            )
        candidate = directory / name
        message = (
            f"Certbot {name} must be a regular root:root file "
            f"with mode {modes[0]:04o} or {modes[1]:04o}."
        )
        try:
            info = metadata(candidate)
        except OSError as error:
            raise tls.TLSError(message) from error
        tls.require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == info.st_gid == 0
            and stat.S_IMODE(info.st_mode) in modes,
            message,
        )
        tls.require(
            isinstance(json.loads(candidate.read_text()), dict), "Invalid ACME account metadata."
        )
    return path


def inventory(values, installation=None):
    """Select only the configured lineage/account, never all of /etc/letsencrypt."""
    tls.require(
        tls.mode(values) != "manual", "automatic TLS backup applies to managed certificates"
    )
    params = tls.check_lineage(values)
    root = tls.acme_root(values)
    account = account_directory(values, params)
    selected = [
        installation or tls.ETC / "install.conf",
        root / "renewal" / (tls.cert_name(values) + ".conf"),
        root / "live" / tls.cert_name(values),
        root / "archive" / tls.cert_name(values),
        account,
        state() / "plugin-provenance.json",
        state() / "dependency-lock.txt",
    ]
    private(state() / "dependency-lock.txt")
    if values.get("FIREDASH_MIGRATION_ID"):
        selected.append(tls.ETC / config.MIGRATION_ANNOUNCEMENT)
    if (tls.ETC / "tls").exists():
        selected.append(tls.ETC / "tls")
    if tls.mode(values) == "letsencrypt-dns01":
        selected.append(
            dns_auth.credentials(values, params, tls.protected_dns_credentials, tls.require)
        )
    records = {}

    def visit(path):
        tls.require(
            path.is_absolute() and not path.is_relative_to(Path("/var/spool")),
            "TLS backup input outside approved scope",
        )
        info = metadata(path)
        tls.require(
            info.st_uid == 0
            and info.st_gid == 0
            and (path.is_symlink() or info.st_mode & 0o022 == 0),
            "TLS backup input must remain root-controlled",
        )
        record = {"mode": stat.S_IMODE(info.st_mode), "uid": info.st_uid, "gid": info.st_gid}
        if path.is_symlink():
            record.update(kind="link", target=os.readlink(path))
        elif path.is_file():
            record.update(kind="file", sha256=hashlib.sha256(path.read_bytes()).hexdigest())
            if (
                "privkey" in path.name
                or path.name == "dns-recovery.json"
                or (path.name == "private_key.json" and path.parent != account)
            ):
                private(path)
            if path.name in {"install.conf", "install.conf.pending"}:
                installation_file(path)
        else:
            tls.require(path.is_dir(), "unsupported TLS backup file type")
            record.update(kind="directory")
        records[str(path)] = record
        if record["kind"] == "directory":
            for child in sorted(path.iterdir()):
                visit(child)

    for path in selected:
        visit(path)
    for name, entry in records.items():
        if entry["kind"] == "link":
            target = Path(name).parent / entry["target"]
            tls.require(
                not Path(entry["target"]).is_absolute()
                and str(target.resolve(strict=True)) in records,
                "TLS backup symlink escapes selected inventory",
            )
    return records


def manifest(values, installation=None, *, checked=None):
    proof = provenance(values)
    dependencies(values, proof, checked)
    record = {
        "version": 1,
        "hostname": tls.hostname(values["FIREDASH_BASE_URL"]),
        "cert": values["FIREDASH_TLS_CERT_PATH"],
        "key": values["FIREDASH_TLS_KEY_PATH"],
        "provenance": proof,
        "files": inventory(values, installation),
    }
    if installation is not None:
        record["configuration"] = str(installation)
    return record


def backup(values, installation=None, *, checked=None):
    repository_config = repository()
    tls.secure_directory(state(), 0o700)
    record = manifest(values, installation, checked=checked)
    path = state() / "manifest.json"
    data = json.dumps(record, sort_keys=True).encode()
    tls.atomic(path, data, 0o600)
    # Exact selected files and symlinks; Restic saves their parent metadata.
    inputs = [name for name, item in record["files"].items() if item["kind"] != "directory"]
    output = restic(["backup", "--json", "--tag", TAG, "--", *sorted(inputs), str(path)])
    summaries = [json.loads(line) for line in output.splitlines() if line.strip()]
    snapshots = [
        item.get("snapshot_id") for item in summaries if item.get("message_type") == "summary"
    ]
    tls.require(
        len(snapshots) == 1 and re.fullmatch(r"[a-f0-9]{64}", snapshots[0] or ""),
        "TLS backup did not confirm an encrypted snapshot",
    )
    tls.atomic(
        state() / "last-success.json",
        json.dumps(
            {
                "time": time.time(),
                "snapshot": snapshots[0],
                "manifest": hashlib.sha256(data).hexdigest(),
                "repository": hashlib.sha256(
                    json.dumps(repository_config, sort_keys=True).encode()
                ).hexdigest(),
            }
        ).encode(),
        0o600,
    )
    print("firedash: selected TLS state encrypted successfully")


def verify_snapshot(record):
    data = restic(["--no-lock", "dump", record["snapshot"], str(state() / "manifest.json")])
    tls.require(
        hashlib.sha256(data).hexdigest() == record["manifest"],
        "TLS snapshot unavailable or changed",
    )


def verify(values, *, migration=False, checked=None, pending=None, planning=False):
    """Only migration planning can return a refresh request. All other callers fail closed."""
    if planning and not os.path.lexists(config.tls_repository_config(tls.ETC)):
        return "local setup and operator approval required", None
    repository_config = repository()
    local = "RESTIC_REST_USERNAME" not in repository_config
    migration = migration or local
    path = state() / "last-success.json"
    proof = state() / "restore-verified.json"
    manifest_path = state() / "manifest.json"
    changed = False
    if planning:
        old = approved(provenance(values)) if local else None
        if old:
            checked = tls_debian.discover(values)
            changed = old != checked[0]
        if not os.path.lexists(path):
            tls.require(
                not os.path.lexists(proof), "Orphan TLS restore proof. Review repository records."
            )
            if os.path.lexists(manifest_path):
                private(manifest_path)
                tls.require(
                    json.loads(manifest_path.read_bytes()) == manifest(values, checked=checked),
                    "Unconfirmed TLS manifest. Review before retrying firedash domain backup.",
                )
            return (
                "package approval required" if changed else "initial verified snapshot required"
            ), checked
    record = json.loads(protected_bytes(path))
    tls.require(
        isinstance(record, dict)
        and set(record) == {"repository", "snapshot", "manifest", "time"}
        and record["repository"]
        == hashlib.sha256(json.dumps(repository_config, sort_keys=True).encode()).hexdigest()
        and bool(re.fullmatch(r"[a-f0-9]{64}", record["snapshot"])),
        "TLS backup confirmation belongs to another repository or is invalid",
    )
    now = time.time()
    tls.require(
        type(record["time"]) in (int, float) and 0 < record["time"] <= now,
        "Invalid TLS backup timestamp.",
    )
    private(manifest_path)
    raw = manifest_path.read_bytes()
    tls.require(
        record["manifest"] == hashlib.sha256(raw).hexdigest(),
        "TLS backup confirmation does not match manifest",
    )
    saved = json.loads(raw)
    previous_restore = None
    if migration:
        print("TLS snapshot UTC", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record["time"])))
        if pending is None and (not planning or os.path.lexists(proof)):
            pending = json.loads(protected_bytes(proof))
            tls.require(isinstance(pending, dict), "Invalid TLS restoration proof.")
        # A scheduled HTTPS REST snapshot advances last-success independently
        # of the last isolated restore. Authenticate both before requesting a refresh.
        if planning and not local and pending is not None and pending != record:
            tls.require(
                pending.keys() == record.keys()
                and pending["repository"] == record["repository"]
                and type(pending["time"]) in (int, float)
                and 0 < pending["time"] < record["time"]
                and re.fullmatch(r"[a-f0-9]{64}", pending["snapshot"])
                and pending["snapshot"] != record["snapshot"],
                "Inconsistent scheduled TLS restore proof. Review before retrying.",
            )
            previous_restore = pending
            pending = None
        tls.require(
            pending == record or (planning and pending is None),
            "run firedash domain backup to verify restoration",
        )
        if changed:
            verify_snapshot(record)
            return "package approval required", checked
    current = manifest(values, checked=checked)
    if migration:
        if previous_restore is not None:
            verify_snapshot(previous_restore)
        verify_snapshot(record)
    fresh = 0 <= time.time() - record["time"] <= 48 * 3600
    if planning and (not fresh or saved != current or pending is None):
        return "new snapshot and isolated restoration required", checked
    tls.require(fresh, "TLS encrypted backup missing or older than 48 hours")
    tls.require(
        saved == current,
        "TLS state changed since encrypted backup. "
        + ("Run firedash domain backup." if migration else "Run fire-tls-backup.service."),
    )
    if migration:
        return
    for unit in ("fire-tls-backup.service", "fire-tls-backup.timer"):
        tls.verify_owned_file(
            tls.UNITS / unit, (Path(__file__).parent.parent / "systemd" / unit).read_bytes()
        )
        tls.require(
            ".d/" not in tls.run(["systemctl", "cat", unit]).decode(),
            "unreviewed TLS backup unit override",
        )
    tls.run(["systemctl", "is-enabled", "--quiet", "fire-tls-backup.timer"])
    tls.run(["systemctl", "is-active", "--quiet", "fire-tls-backup.timer"])
    print("firedash: selected encrypted TLS backup coverage verified")


def isolated(destination, *, empty=False):
    destination = Path(destination)
    tls.require(
        destination.is_absolute()
        and destination.parent == RESTORE_ROOT
        and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", destination.name),
        "restore requires a named isolated destination under /var/lib/fire-backend-tls-restore",
    )
    private(RESTORE_ROOT, directory=True)
    private(destination, directory=True)
    if empty:
        tls.require(not any(destination.iterdir()), "restore destination must be empty")
    return destination


def restored_path(destination, original):
    path = Path(original)
    tls.require(path.is_absolute() and ".." not in path.parts, "invalid restored inventory path")
    candidate = destination / path.relative_to(path.anchor)
    tls.require(
        candidate.resolve().is_relative_to(destination.resolve()),
        "restored symlink escapes isolation",
    )
    return candidate


def restore_check(values, destination, *, checked=None):
    destination = isolated(destination)
    path = restored_path(destination, str(state() / "manifest.json"))
    private(path)
    record = json.loads(path.read_text())
    tls.require(
        record["version"] == 1 and record["hostname"] == tls.hostname(values["FIREDASH_BASE_URL"]),
        "restored TLS identity differs from reviewed replacement-host configuration",
    )
    files = record["files"]
    tls.require(
        isinstance(files, dict) and 0 < len(files) <= 10000, "invalid restored TLS inventory"
    )
    account_keys = []
    for name, expected in files.items():
        candidate = restored_path(destination, name)
        info = metadata(candidate)
        tls.require(
            info.st_uid == expected["uid"] == 0
            and info.st_gid == expected["gid"] == 0
            and stat.S_IMODE(info.st_mode) == expected["mode"],
            "restored TLS ownership/permissions differ",
        )
        kind = expected["kind"]
        if kind == "file":
            tls.require(
                stat.S_ISREG(info.st_mode)
                and hashlib.sha256(candidate.read_bytes()).hexdigest() == expected["sha256"],
                "restored TLS file missing or inconsistent",
            )
            if candidate.name == "private_key.json":
                # Only renewal metadata can identify the selected key.
                account_keys.append(Path(name))
            elif "privkey" in candidate.name or candidate.name == "dns-recovery.json":
                private(candidate)
            if candidate.name in {"install.conf", "install.conf.pending"}:
                installation_file(candidate)
        elif kind == "link":
            tls.require(
                candidate.is_symlink()
                and os.readlink(candidate) == expected["target"]
                and not Path(expected["target"]).is_absolute()
                and os.path.normpath(Path(name).parent / expected["target"]) in files,
                "restored TLS symlink inconsistent",
            )
        else:
            tls.require(
                kind == "directory" and stat.S_ISDIR(info.st_mode), "invalid restored TLS file type"
            )
    for key in ("cert", "key"):
        tls.require(
            record[key]
            == values["FIREDASH_TLS_CERT_PATH" if key == "cert" else "FIREDASH_TLS_KEY_PATH"],
            "restored certificate paths differ from reviewed configuration",
        )
        target = str(
            Path(Path(record[key]).anchor)
            / restored_path(destination, record[key]).resolve().relative_to(destination.resolve())
        )
        tls.require(
            target in files and files[target]["kind"] == "file",
            "restored certificate missing from inventory",
        )
    # Revalidate semantic requirements independently of recorded hashes/modes.
    installation = record.get("configuration", str(tls.ETC / "install.conf"))
    tls.require(
        installation in {str(tls.ETC / "install.conf"), str(tls.ETC / "install.conf.pending")}
        and installation in files,
        "invalid restored installation metadata path",
    )
    installed = config.read(restored_path(destination, installation))
    for key in (
        "FIREDASH_BASE_URL",
        "FIREDASH_TLS_MODE",
        "FIREDASH_TLS_CERT_PATH",
        "FIREDASH_TLS_KEY_PATH",
        "FIREDASH_TLS_ADOPT_DNS01",
        "FIREDASH_TLS_LINEAGE",
        *config.MIGRATION_KEYS,
        *dns_auth.KEYS,
    ):
        tls.require(
            installed.get(key) == values.get(key),
            "restored TLS configuration differs from reviewed host",
        )
    renewal = restored_path(
        destination, str(tls.acme_root(values) / "renewal" / (tls.cert_name(values) + ".conf"))
    )
    tls.require(
        str(tls.acme_root(values) / "renewal" / (tls.cert_name(values) + ".conf")) in files,
        "restored renewal metadata missing",
    )
    if values.get("FIREDASH_MIGRATION_ID"):
        name = str(tls.ETC / config.MIGRATION_ANNOUNCEMENT)
        tls.require(
            name in files
            and json.loads(restored_path(destination, name).read_bytes())
            == {
                "migration_id": values["FIREDASH_MIGRATION_ID"],
                "previous_origin": values["FIREDASH_PREVIOUS_ORIGIN"],
                "new_origin": values["FIREDASH_BASE_URL"],
            },
            "restored announcement does not match the dual-origin configuration",
        )
    section = ""
    params = {}
    for line in renewal.read_text().splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[renewalparams]" and "=" in line:
            key, value = (item.strip() for item in line.split("=", 1))
            tls.require(key not in params, "duplicate restored renewal parameter")
            params[key] = value
    auth = dns_auth.authenticator(values) if tls.mode(values) == "letsencrypt-dns01" else "webroot"
    tls.require(
        params.get("server") == tls.SERVER
        and params.get("authenticator") == auth
        and params.get("installer", "None") in {"None", "none", ""}
        and not any(
            v
            for k, v in params.items()
            if ("hook" in k and k not in {"renew_hook", "deploy_hook"}) or k.endswith("_command")
        )
        and all(
            params.get(k, "") in {"", f"/usr/bin/python3 {tls.HELPER} hook"}
            for k in ("renew_hook", "deploy_hook")
        ),
        "unsafe restored renewal configuration",
    )
    account = account_directory(values, params, destination=destination, files=files)
    for key_path in account_keys:
        if key_path.parent != account:
            private(restored_path(destination, key_path))
    if tls.mode(values) == "letsencrypt-dns01":
        tls.require(
            not any(
                v
                for k, v in params.items()
                if k.endswith("_credentials") and k != dns_auth.credential_parameter(values)
            ),
            "unexpected restored credential mechanism",
        )
        original = str(Path(params.get(dns_auth.credential_parameter(values), "")))
        tls.require(
            original in files
            and (
                not values.get("FIREDASH_TLS_DNS_CREDENTIALS")
                or original == values["FIREDASH_TLS_DNS_CREDENTIALS"]
            ),
            "restored DNS credentials missing",
        )
        candidate = restored_path(destination, original)
        private(candidate)
        if auth == "dns-multi":
            dns_auth.multi_credentials(candidate, values, tls.require)
    else:
        tls.require(
            params.get("webroot_path", "").rstrip(",").strip() == str(tls.WEBROOT),
            "restored webroot differs from reviewed host",
        )
    tls.validate_pair(
        values,
        restored_path(destination, record["cert"]),
        restored_path(destination, record["key"]),
    )
    tls.require(
        record["provenance"] == provenance(values),
        "restored plugin provenance differs from reviewed host",
    )
    for filename in EVIDENCE:
        original = state() / filename
        tls.require(
            str(original) in files
            and restored_path(destination, str(original)).read_bytes() == protected_bytes(original),
            "Restored dependency evidence differs from independent host approval.",
        )
    dependencies(values, record["provenance"], checked)
    print("firedash: isolated TLS restore validated; no files activated or services started")


def restore(values, snapshot, destination, *, checked=None):
    tls.require(
        bool(re.fullmatch(r"[a-f0-9]{64}", snapshot)),
        "restore requires a full reviewed snapshot ID",
    )
    destination = isolated(destination, empty=True)
    # Require explicit snapshot identity and tag; never implicit latest/subpaths.
    snapshots = json.loads(restic(["snapshots", "--json", "--tag", TAG, snapshot]))
    tls.require(
        len(snapshots) == 1
        and snapshots[0]["id"] == snapshot
        and TAG in snapshots[0].get("tags", []),
        "snapshot is not a selected FireDash TLS backup",
    )
    restic(["restore", snapshot, "--target", str(destination), "--verify"])
    restore_check(values, destination, checked=checked)


def check_local_separation():
    application = config.read(tls.ETC / "backup.env")
    repository_name = application.get("RESTIC_REPOSITORY", "")
    if source := application.get("RESTIC_REPOSITORY_FILE"):
        private(Path(source))
        repository_name = Path(source).read_text().strip()
    tls.require(bool(repository_name), "configure application backup first")
    if repository_name.startswith("local:") or ":" not in repository_name:
        app = Path(repository_name.removeprefix("local:"))
        tls.require(
            app.is_absolute()
            and not app.resolve().is_relative_to(LOCAL)
            and not LOCAL.is_relative_to(app.resolve()),
            "application and TLS repositories overlap",
        )


EVIDENCE = ("plugin-provenance.json", "dependency-lock.txt")
PREFIX = "Debian 13 HTTP-01 operator approval v1 "


def protected_bytes(path, limit=1048576):
    private(path)
    info = path.lstat()
    tls.require(
        info.st_nlink == 1 and 0 < info.st_size <= limit, "Invalid protected TLS evidence file."
    )
    return path.read_bytes()


def encode(record):
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode()


def approval(inventory, sha, archives):
    data = encode(dict(inventory, release=sha, archive_sha256=archives))
    source = PREFIX + sha + " SHA256 " + hashlib.sha256(data).hexdigest()
    return encode(dict(source=source, plugin_package="", packages=inventory["python"])), data


def approved(proof):
    if not proof["source"].startswith(PREFIX):
        return None
    data = protected_bytes(state() / EVIDENCE[1])
    record = json.loads(data)
    tls.require(
        isinstance(record, dict)
        and set(record)
        == {
            "format",
            "architecture",
            "packages",
            "python",
            "owners",
            "files",
            "release",
            "archive_sha256",
        }
        and all(
            isinstance(record[k], dict)
            for k in ("packages", "python", "owners", "files", "archive_sha256")
        ),
        "Malformed Debian evidence.",
    )
    sha = record.pop("release")
    hashes = record.pop("archive_sha256")
    tls.require(
        record["format"] == tls_debian.FORMAT
        and re.fullmatch("[0-9a-f]{40}", sha)
        and set(record["python"]) == {"certbot", "acme"}
        and 0 < len(record["packages"]) <= 64
        and all(
            isinstance(item, dict)
            and set(item) == {"version", "architecture"}
            and re.fullmatch("[0-9][a-zA-Z0-9.+:~-]{0,127}", item["version"])
            for item in record["packages"].values()
        )
        and hashes.keys() == record["packages"].keys()
        and all(re.fullmatch("[a-f0-9]{64}", v) for v in hashes.values())
        and approval(record, sha, hashes) == (encode(proof), data),
        "Incomplete Debian approval. Recover the matching independent evidence pair.",
    )
    return record


def dependencies(values, proof, checked):
    expected = approved(proof)
    if expected is None:
        check_versions(values, proof["packages"])
    else:
        actual, _ = checked if checked is not None else tls_debian.discover(values)
        tls.require(
            actual == expected,
            "Debian dependencies changed. Run firedash domain backup for review.",
        )


def confirm(prompt):
    tls.require(
        sys.stdin.isatty() and input(prompt + " [y/N] ").strip().lower() in {"yes", "y"},
        "Cancelled. No approval granted.",
    )


def review(values, old, detected, *, preview=False):
    sha = tls_debian.release_sha(values)
    archives, expires = tls_debian.archives(detected)
    print(
        f"Debian 13 main archive metadata verified offline. Local dpkg checks passed.\n"
        f"Operator approval for FireDash {sha} ({detected['architecture']}).\n"
        "Installed files have not been independently authenticated against downloaded packages."
    )
    previous = old["packages"] if old else {}
    changed = set()
    for name, item in sorted(detected["packages"].items()):
        if item != previous.get(name):
            changed.add(name)
            before = previous[name]["version"] + " -> " if name in previous else ""
            print(f"  {name}: {before}{item['version']}")
    if old:
        tls.require(
            changed
            and previous.keys() == detected["packages"].keys()
            and all(
                previous[k]["architecture"] == detected["packages"][k]["architecture"]
                for k in previous
            )
            and old["architecture"] == detected["architecture"]
            and all(
                owner in changed or detected["owners"].get(path) == owner
                for path, owner in old["owners"].items()
            )
            and all(
                old["files"].get(p) == digest or detected["owners"][p] in changed
                for p, digest in detected["files"].items()
            ),
            "Unexpected executable or dependency replacement. Review independently.",
        )
    print("Python distributions: Certbot {certbot}, ACME {acme}".format(**detected["python"]))
    if preview:
        return None, expires
    confirm(
        "Approve this Debian recovery inventory?"
        if old
        else "Approve this Debian inventory, set up local TLS backup and verify restoration?"
    )
    return approval(detected, sha, archives), expires


def publish(pair, previous=None):
    if previous:
        archive = state() / ("approval-" + hashlib.sha256(previous[1]).hexdigest() + ".json")
        payload = encode(
            {name: json.loads(data) for name, data in zip(EVIDENCE, previous, strict=True)}
        )
        if os.path.lexists(archive):
            tls.require(protected_bytes(archive) == payload, "Previous approval archive conflict.")
        else:
            tls.atomic(archive, payload, 0o600, exclusive=True)
    # The provenance digest is the commit record. A torn pair cannot be accepted.
    proof, lock = (state() / name for name in EVIDENCE)
    try:
        tls.atomic(lock, pair[1], 0o600, exclusive=previous is None)
        tls.atomic(proof, pair[0], 0o600, exclusive=previous is None)
    except (OSError, KeyboardInterrupt):
        if previous and protected_bytes(proof) == previous[0] and protected_bytes(lock) == pair[1]:
            tls.atomic(lock, previous[1], 0o600)
        raise


def target():
    check_local_separation()
    for parent in LOCAL.parents:
        info = metadata(parent)
        tls.require(
            stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
            "Unsafe local repository parent.",
        )
    tls.require(
        not os.path.lexists(LOCAL), "existing TLS directory requires private operator review"
    )
    tls.require(
        not os.path.lexists(config.tls_repository_config(tls.ETC)),
        "Review existing TLS configuration.",
    )
    if os.path.lexists(state()):
        private(state(), directory=True)
        tls.require(
            all(p.name in EVIDENCE for p in state().iterdir()),
            "Partial TLS setup. Preserve credentials and repository for private review.",
        )
    tls.protected_acme_file(Path(RESTIC))


def setup_local(values, *, preview=False):
    tls.require(
        preview or sys.stdin.isatty(), "Use a foreground terminal for TLS repository preparation."
    )
    target()
    account_directory(values, tls.check_lineage(values))
    print("FireDash - TLS Backup Setup")
    print(f"{tls.mode(values)}: {tls.hostname(values['FIREDASH_BASE_URL'])}")
    print(
        f"Dedicated local repository {LOCAL}, separate from application backup.\n"
        "FireDash generates and stores the TLS password locally. "
        "Host or disk loss can destroy local backups."
    )
    paths = [state() / name for name in EVIDENCE]
    candidate = checked = None
    existing = None
    if any(map(os.path.lexists, paths)):
        tls.require(
            all(map(os.path.lexists, paths)),
            "Incomplete evidence. Review both protected approval files.",
        )
        dependencies(values, provenance(values), None)
        existing = tuple(map(protected_bytes, paths))
        print("Using independently reviewed dependency records.")
    else:
        print("Checking managed Debian installation...")
        tls.validate_pair(values)
        print(
            "Certificate valid until",
            tls.certificate_dates(values["FIREDASH_TLS_CERT_PATH"])[1].isoformat(),
        )
        checked = tls_debian.discover(values)
        candidate, expires = review(values, None, checked[0], preview=preview)
    if preview:
        protected_bytes(tls.ETC / "credentials/restic-password")
        return
    if existing:
        confirm("Initialize local TLS backup and verify restoration?")
    target()
    if candidate:
        tls.require(
            not any(map(os.path.lexists, paths)),
            "Evidence appeared during setup. Review before retrying.",
        )
        recheck(values, checked, expires)
    else:
        tls.require(
            tuple(map(protected_bytes, paths)) == existing, "Evidence changed during setup."
        )
        dependencies(values, provenance(values), None)
    secret = secrets.token_urlsafe(32)
    tls.require(
        secret.encode() != protected_bytes(tls.ETC / "credentials/restic-password").strip(),
        "Could not generate an independent TLS password.",
    )
    print("Preparing encrypted repository...")
    tls.secure_directory(state(), 0o700)
    private(state(), directory=True)
    password = state() / "repository-password"
    tls.atomic(password, secret.encode(), 0o600, exclusive=True)
    LOCAL.mkdir(mode=0o700)
    tls.sync_directory(LOCAL.parent)
    private(LOCAL, directory=True)
    tls.require(not any(LOCAL.iterdir()), "TLS repository must be empty")
    tls.run(
        [RESTIC, "--no-cache", "--repo", str(LOCAL), "--password-file", str(password), "init"],
        timeout=120,
    )
    if candidate:
        publish(candidate)
    tls.atomic(
        tls.ETC / "domain-tls-backup.conf",
        f"RESTIC_REPOSITORY={LOCAL}\nRESTIC_PASSWORD_FILE={password}\n".encode(),
        0o600,
        exclusive=True,
    )
    return checked


def recheck(values, checked, expires=float("inf")):
    tls.require(
        time.time() < expires, "Debian metadata expired during approval. " + tls_debian.LIST_ERROR
    )
    tls_debian.revalidate(values, checked)
    tls.check_lineage(values)
    tls.require(
        config.read(tls.ETC / "install.conf") == values and tls_debian.release_sha(values),
        "Installation changed during approval. Retry after package maintenance.",
    )


def prepare_migration(values, *, checked=None, preview=False):
    import tempfile

    phase = "configuration"
    try:
        path = config.tls_repository_config(tls.ETC)
        if not os.path.lexists(path):
            phase = "setup or repository initialization"
            checked = setup_local(values, preview=preview)
            if preview:
                return
        elif path.name == "domain-tls-backup.conf":
            repository()
            old = approved(provenance(values))
            if old:
                if checked is None:
                    checked = tls_debian.discover(values)
                else:
                    tls_debian.revalidate(values, checked)
                if old != checked[0]:
                    previous = tuple(protected_bytes(state() / name) for name in EVIDENCE)
                    candidate, expires = review(values, old, checked[0], preview=preview)
                    if preview:
                        check_repository(preview=True)
                        return
                    recheck(values, checked, expires)
                    tls.require(
                        previous == tuple(protected_bytes(state() / name) for name in EVIDENCE),
                        "Approval files changed. Review before retrying.",
                    )
                    phase = "evidence publication"
                    publish(candidate, previous)
        phase = "repository preflight"
        preflight(values, checked=checked, preview=preview)
        if preview:
            inventory(values)
            return
        phase = "snapshot creation"
        print("Creating TLS backup...")
        backup(values, checked=checked)
        record = json.loads((state() / "last-success.json").read_bytes())
        phase = "isolated restoration"
        print("Verifying isolated restoration...")
        tls.secure_directory(RESTORE_ROOT, 0o700)
        private(RESTORE_ROOT, directory=True)
        with tempfile.TemporaryDirectory(dir=RESTORE_ROOT) as directory:
            restore(values, record["snapshot"], Path(directory), checked=checked)
            restored = restored_path(Path(directory), str(state() / "manifest.json"))
            tls.require(
                hashlib.sha256(restored.read_bytes()).hexdigest() == record["manifest"],
                "Restored manifest differs.",
            )
        if checked:
            recheck(values, checked)
        phase = "final proof verification and publication"
        verify(values, migration=True, checked=checked, pending=record)
        tls.atomic(state() / "restore-verified.json", json.dumps(record).encode(), 0o600)
        print("TLS backup and isolated restoration verified.")
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.SubprocessError,
        Warning,
        EOFError,
        KeyboardInterrupt,
    ) as error:
        detail = (
            str(error)
            if isinstance(error, tls.TLSError)
            else "Check protected files and installed tools."
        )
        raise tls.TLSError(
            f"TLS {phase} stopped. {detail} Preserve existing files and credentials. "
            "Retry complete setups only. Review partial state privately."
        ) from error


def summary(values):
    try:
        try:
            path = config.tls_repository_config(tls.ETC)
        except config.ConfigurationError:
            print("TLS backup: Conflicting local and scheduled configurations. Review both files.")
            return
        if not os.path.lexists(path):
            print(
                "TLS backup: Incomplete setup"
                if os.path.lexists(state()) or os.path.lexists(LOCAL)
                else "TLS backup: Not configured"
            )
            return
        settings = repository()
        local = path.name == "domain-tls-backup.conf"
        print("TLS backup:", "Local encrypted (on demand)" if local else "Scheduled HTTPS REST")
        if not os.path.lexists(state() / "last-success.json"):
            print("Last TLS backup: Unavailable. Run firedash domain backup before migration.")
            return
        expected = approved(provenance(values))
        dependency = "Fresh check required"
        if expected and tls_debian.STATUS.stat().st_mtime > (state() / EVIDENCE[1]).stat().st_mtime:
            dependency = "Package database changed, fresh check required"
        print("Dependency state:", dependency)
        record = json.loads(protected_bytes(state() / "last-success.json"))
        tls.require(
            record["repository"]
            == hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
            and re.fullmatch("[a-f0-9]{64}", record["snapshot"])
            and 0 < record["time"] <= time.time(),
            "Invalid receipt.",
        )
        print("Last TLS backup:", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record["time"])))
        manifest_data = protected_bytes(state() / "manifest.json", 8388608)
        files = json.loads(manifest_data)["files"]
        tls.require(isinstance(files, dict), "Invalid TLS manifest.")
        install = tls.ETC / "install.conf"
        installation_file(install)
        outdated = (
            install.stat().st_size > 1048576
            or not isinstance(files.get(str(install)), dict)
            or files[str(install)]["sha256"] != hashlib.sha256(install.read_bytes()).hexdigest()
            or (tls.ETC / "tls/current").lstat().st_mtime > record["time"]
            or time.time() - record["time"] > 48 * 3600
            or hashlib.sha256(manifest_data).hexdigest() != record["manifest"]
            or any(
                files[str(p)]["sha256"] != hashlib.sha256(protected_bytes(p)).hexdigest()
                for p in (
                    state() / EVIDENCE[0],
                    state() / EVIDENCE[1],
                )
            )
        )

        proof = state() / "restore-verified.json"
        passed = os.path.lexists(proof) and json.loads(protected_bytes(proof)) == record
        print(
            "Restore verification (last recorded only):",
            "Passed" if passed else "Missing or outdated",
        )
        if outdated or (local and not passed):
            print("Recovery evidence outdated. Run firedash domain backup before migration.")
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        print(
            "TLS backup configuration or evidence invalid, incomplete or unavailable. "
            "Review protected files before migration."
        )


def main():
    tls.require(os.geteuid() == 0, "TLS backup requires root")
    args = sys.argv[1:]
    inherited = args[:1] == ["--installer-lock-fd=9"]
    if inherited:
        args = args[1:]
        tls.require(
            args in [["preflight"], ["initial"], ["backup"], ["verify"], ["summary"]],
            "installer lock delegation restricted to backup gates",
        )
    candidate = args == ["initial"]
    installation = tls.ETC / ("install.conf.pending" if candidate else "install.conf")
    # Preflight uses validated candidate settings, before a fresh install.conf exists.
    if args == ["preflight"]:
        values = {k: os.environ[k] for k in config.INSTALL_KEYS if k in os.environ}
    else:
        installation_file(installation)
        values = config.read(installation)
    config.validate_install(values)
    tls.hostname(values["FIREDASH_BASE_URL"])
    with operation_lock(inherited):
        if args in (["preflight"], ["initial"], ["backup"], ["verify"], ["summary"]):
            tls.require_migration_reconciled()
        if not candidate and args != ["preflight"]:
            values = config.read(installation)
            config.validate_install(values)
        if args == ["preflight"]:
            preflight(values)
        elif candidate:
            backup(values, installation)
        elif args == ["backup"]:
            backup(values)
        elif args == ["summary"]:
            summary(values)
        elif args == ["verify"]:
            verify(values)
        elif len(args) == 2 and args[0] == "restore-check":
            restore_check(values, args[1])
        elif len(args) == 3 and args[0] == "restore":
            restore(values, args[1], args[2])
        else:
            raise tls.TLSError(
                "expected backup, verify, restore SNAPSHOT DESTINATION or restore-check DESTINATION"
            )


if __name__ == "__main__":
    try:
        main()
    except tls.TLSError as error:
        # These messages are fixed classifications; no child diagnostics or
        # configuration/JSON exception payloads are included.
        print("firedash error: " + str(error), file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        # Never print exception data from restored JSON, providers or transports.
        print(
            "firedash error: TLS backup/recovery validation failed; "
            "inspect protected configuration, "
            "isolated inventory and repository access; no live state restored",
            file=sys.stderr,
        )
        sys.exit(1)
