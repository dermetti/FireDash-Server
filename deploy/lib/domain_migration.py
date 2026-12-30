# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Move an established HTTP-01 installation between public HTTPS origins."""

import argparse
import ipaddress
import json
import os
import re
import shutil
import signal
import subprocess  # nosec B404
import sys
import time
from contextlib import contextmanager
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING or __package__:
    from . import configuration as config
    from . import tls, tls_backup
else:
    import configuration as config
    import tls
    import tls_backup

RELEASE = Path("/srv/firedash/current")
TEMPLATE = RELEASE / "deploy/nginx/fire-backend.conf"
READINESS_TIMEOUT = 5.0
RUNTIME = "fire-backend.env"
ARCHIVE_FILE = re.compile(r"(?:cert|chain|fullchain|privkey)([1-9][0-9]*)\.pem")


def journal_path():
    return tls.ETC / "tls" / config.MIGRATION_JOURNAL


def announcement_path():
    return tls.ETC / config.MIGRATION_ANNOUNCEMENT


def announcement(values):
    if "FIREDASH_MIGRATION_ID" not in values:
        return None
    return {
        "migration_id": values["FIREDASH_MIGRATION_ID"],
        "previous_origin": values["FIREDASH_PREVIOUS_ORIGIN"],
        "new_origin": values["FIREDASH_BASE_URL"],
    }


def publish(values):
    path = announcement_path()
    record = announcement(values)
    if record:
        tls.protected_acme_file(path.parent / "install.conf")
        tls.atomic(path, json.dumps(record).encode(), 0o644)
        check_announcement(values)
    else:
        path.unlink(missing_ok=True)
        tls.sync_directory(path.parent)


def managed(values):
    tls.require(
        tls.mode(values) == "letsencrypt-http01"
        and not tls.adopted(values)
        and tls.cert_name(values) == "firedash"
        and tuple(map(str, tls.paths()))
        == (values["FIREDASH_TLS_CERT_PATH"], values["FIREDASH_TLS_KEY_PATH"]),
        "domain migration requires an established FireDash-managed HTTP-01 installation",
    )


def check_configuration(values):
    runtime = config.read(tls.ETC / RUNTIME)
    tls.require(bool(runtime), "established runtime configuration is missing")
    config.prepare(runtime, values, config.read(tls.ETC / "overrides.env"))
    tls.require(
        not os.path.lexists(tls.ETC / "install.conf.pending"),
        "resolve pending installer configuration before migration",
    )


def announcement_access(*args):
    try:
        return tls.run(["runuser", "-u", "fire_backend", "-g", "fire_backend", "--", *args])
    except (tls.TLSError, OSError, subprocess.SubprocessError) as error:
        raise tls.TLSError(
            "fire_backend cannot access the domain announcement; "
            "check /etc/fire-backend ownership and permissions"
        ) from error


def check_announcement(values):
    path = announcement_path()
    record = None
    if os.path.lexists(path):
        tls.protected_acme_file(path)
        tls.require(not path.is_symlink(), "invalid domain announcement file")
        record = json.loads(announcement_access("/usr/bin/cat", "--", str(path)))
    tls.require(record == announcement(values), "domain announcement and installation differ")


def privacy(values, operation, *, target_origin=None):
    identity = values.get("FIREDASH_MIGRATION_ID")
    args = [identity] if identity and operation != "impact" else []
    if target_origin is not None:
        tls.require(operation == "impact", "unexpected target origin")
        args.extend(["--target-origin", target_origin])
    output = tls.run(
        [
            "systemd-run",
            "--quiet",
            "--wait",
            "--pipe",
            "--collect",
            "--property=User=fire_backend",
            "--property=Group=fire_backend",
            "--property=NoNewPrivileges=yes",
            "--property=ProtectSystem=strict",
            f"--property=EnvironmentFile={tls.ETC / RUNTIME}",
            "--setenv=DJANGO_SETTINGS_MODULE=config.settings.production",
            f"--working-directory={RELEASE}",
            str(RELEASE / "venv/bin/python"),
            str(RELEASE / "manage.py"),
            "domain_privacy",
            operation,
            *args,
        ]
    )
    result = json.loads(output)
    tls.require(
        isinstance(result, dict)
        and all(
            re.fullmatch(r"[a-zA-Z_]+", key) and type(n) is int and n >= 0
            for key, n in result.items()
        ),
        "invalid impact counts",
    )
    print("Privacy", operation, " ".join(f"{key}={n}" for key, n in result.items()))
    return result


def handoff(values):
    tls.require(
        privacy(values, "schedule").get("scheduled") == 1,
        "notification scheduling incomplete; run firedash domain recover",
    )


@contextmanager
def backup_lock():
    # Order matches recovery. The backup reader runs under this lock and must
    # never acquire the staging lock a second time.
    import fcntl

    staging = Path("/var/lib/fire-backend/backup-staging")
    config.validate_credential_metadata(staging, directory=True)
    with os.fdopen(os.open(staging / ".lock", os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def application_backup(*, create=False):
    tls.require(
        os.path.lexists(tls.ETC / "backup.env"),
        "Configure application backups with firedash backup setup.",
    )
    tls.protected_acme_file(RELEASE / "deploy/lib/backup.py")
    result = subprocess.run(  # nosec B603
        [
            "/usr/bin/python3",
            "-ESB",
            "-m",
            "deploy.lib.backup",
            "backup" if create else "domain-readiness",
        ],
        cwd=RELEASE,
        env={"PATH": "/usr/bin:/bin", "HOME": "/root"},
        timeout=None if create else 300,
        check=False,
    )
    if not create and result.returncode == 3:
        return True
    tls.require(result.returncode == 0, "Check application credentials and firedash backup status.")
    return False


class PreparationPending(tls.TLSError):
    """The read-only check left backup work for the guided migration."""


def backups(values, *, preview=False, locked=False):
    # The combined backup takes its own staging lock. Never create under backup_lock.
    refresh = application_backup()
    if locked:
        tls.require(not refresh, "Application backup changed. Reassess before migration.")
        tls_backup.verify(values, migration=True)
        return
    print("Application backup:", "automatic refresh required" if refresh else "Verified")
    needed = tls_backup.verify(values, migration=True, planning=True)
    if needed:
        reason, checked = needed
        print("TLS backup: automatic preparation required;", reason)
        tls_backup.prepare_migration(values, checked=checked, preview=preview)
    else:
        print("TLS backup: Verified, isolated restoration passed")
    if preview:
        if refresh or needed:
            raise PreparationPending(
                "Backup preparation pending. Resolve any blockers before firedash domain migrate."
            )
        return
    if refresh:
        print("Creating combined application backup...")
        application_backup(create=True)
    if refresh or needed:
        tls.require(not application_backup(), "Application backup requires reassessment.")
        return True
    return False


def technical_checks(values, candidate):
    print(
        "Installation:",
        values["FIREDASH_BASE_URL"],
        "->",
        candidate["FIREDASH_BASE_URL"],
        "managed HTTP-01; transition",
        bool(announcement(values)),
    )
    blocked = []

    def check(label, operation):
        try:
            operation()
            print("PASS", label)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            print("BLOCKED", label)
            blocked.append(label)

    def storage():
        for path in (tls.ETC, RELEASE, Path("/var/lib")):
            free = shutil.disk_usage(path).free
            print(path, free, "bytes free")
            tls.require(free > 0, "storage full")

    check("storage availability", storage)
    check("configuration, certificate, Nginx and renewal units", lambda: verify_managed(values))
    check("worker journal guard", verify_worker)
    check("current HTTPS readiness", lambda: verify_live(values))
    print("Network: all A and AAAA records must point directly to local public interfaces")
    for host in sorted(set(tls.hostnames(values)) | set(tls.hostnames(candidate))):
        check(
            "DNS A/AAAA direct hosting " + host,
            lambda host=host: print(host, *sorted(map(str, tls.dns_addresses(host)))),
        )
    print(
        "NOT YET VERIFIABLE: future certificate and HTTP-01 challenge. "
        "Check inbound TCP 80/443, IPv6 and CAA letsencrypt.org."
    )
    print("Backups: application 0–2 hours, verified TLS recovery up to 48 hours")
    counts = {}

    def impact():
        counts.update(privacy(values, "impact", target_origin=candidate["FIREDASH_BASE_URL"]))
        tls.require("eligible" in counts and "enabled" in counts, "incomplete recipient assessment")
        print("Estimated automatic migration notices:", counts["eligible"])
        if counts.get("review_templates") or counts.get("review_public_texts"):
            print(
                "WARNING review authored links in templates, drafts and legal text. "
                "Correct invalid templates for the target host and review pending mail."
            )
        print(
            "WARNING review bookmarks, external integrations, report links and stale tablets. "
            "Keep both DNS records. Updates blocked until finalization."
        )

    check("application impact and estimated automatic mail", impact)
    return counts, blocked


def assessment(values, candidate, *, preview=False, locked=False):
    impact, blocked = technical_checks(values, candidate)
    if preview or not blocked:
        try:
            prepared = backups(values, preview=preview, locked=locked)
        except PreparationPending:
            if not (preview and blocked):
                raise
            prepared = False
        if prepared:
            # Operator review and backup creation can take time. Reassess
            # before requesting consent without starting another preparation.
            tls.require(tls.settings() == values, "installation changed; reassess")
            check_configuration(values)
            check_announcement(values)
            impact, blocked = technical_checks(values, candidate)
    tls.require(not blocked, "resolve BLOCKED checks before migration")
    return impact


def verify_worker():
    unit = "fire-privacy-delivery.service"
    tls.verify_owned_file(tls.UNITS / unit, (RELEASE / "deploy/systemd" / unit).read_bytes())
    tls.require(
        ".d/" not in tls.run(["systemctl", "cat", unit]).decode(), "review mail unit overrides"
    )
    tls.require(
        tls.run(["systemctl", "show", "--property=NeedDaemonReload", "--value", unit]).strip()
        == b"no",
        "reload managed systemd units before migration",
    )


def drain_mail():
    # systemd evaluates the journal condition before starting a new oneshot.
    unit = "fire-privacy-delivery.service"
    state = tls.run(["systemctl", "show", "--property=ActiveState", "--value", unit]).strip()
    tls.require(
        state in {b"inactive", b"failed"}, "privacy mail still running; retry after completion"
    )


def counts(values):
    # Read with the normal runtime role and environment. No secret is passed as an argument.
    output = tls.run(
        [
            "systemd-run",
            "--quiet",
            "--wait",
            "--pipe",
            "--collect",
            "--property=User=fire_backend",
            "--property=Group=fire_backend",
            f"--property=EnvironmentFile={tls.ETC / RUNTIME}",
            "--setenv=DJANGO_SETTINGS_MODULE=config.settings.production",
            f"--working-directory={RELEASE}",
            str(RELEASE / "venv/bin/python"),
            str(RELEASE / "manage.py"),
            "domain_transition_counts",
            values["FIREDASH_MIGRATION_ID"],
        ]
    )
    result = json.loads(output)
    tls.require(
        isinstance(result, list)
        and len(result) == 2
        and all(type(value) is int and value >= 0 for value in result),
        "invalid tablet acknowledgement counts",
    )
    return result


def curl(host, scheme, port, address, path):
    address = f"[{address}]" if ":" in address else address
    return tls.run(
        [
            "curl",
            "-q",
            "--noproxy",
            "*",
            "--fail",
            "--silent",
            "--max-time",
            "15",
            "--resolve",
            f"{host}:{port}:{address}",
            f"{scheme}://{host}{path}",
        ]
    )


def verify_live(values, *, addresses=None, recovery=False):
    phase = "Recovery HTTPS" if recovery else "Post-activation HTTPS"
    deadline = time.monotonic() + READINESS_TIMEOUT if recovery or addresses is not None else None

    def active(service):
        command = ["systemctl", "is-active", "--quiet", service]
        if deadline is None:
            tls.run(command)
            return
        remaining = deadline - time.monotonic()
        tls.require(remaining > 0, f"{phase} readiness timed out checking {service}")
        try:
            tls.run(command, timeout=remaining)
        except (
            tls.TLSCommandError,
            subprocess.SubprocessError,
            FileNotFoundError,
            PermissionError,
        ):
            raise tls.TLSError(f"{phase} readiness could not confirm active {service}") from None

    active("nginx")
    active("fire-backend.socket")
    paths = ("/health/live", "/health/ready")
    if deadline is None:
        # Keep ordinary read-only assessment a single observation per endpoint.
        for host in tls.hostnames(values):
            for path in paths:
                tls.require(
                    json.loads(curl(host, "https", 443, "127.0.0.1", path)) == {"status": "ok"},
                    "HTTPS application health verification failed",
                )
    else:
        targets = {
            host: addresses[host] if addresses is not None else (ipaddress.ip_address("127.0.0.1"),)
            for host in tls.hostnames(values)
        }
        tls.wait_readiness(targets, paths, deadline=deadline, phase=phase, migration=True)
    active("fire-backend.service")


def verify_managed(values):
    tls.certbot_args(values)
    tls.check_lineage(values)
    check_lineage_paths(values)
    tls.check_schedules(values)
    tls.validate_pair(values)
    tls.require(
        tls.SITE.read_text() == tls.nginx_text(values, template=TEMPLATE)
        and tls.ENABLED.is_symlink()
        and tls.ENABLED.resolve() == tls.SITE
        and tls.nginx_ownership_preflight() is None,
        "migration requires the installed FireDash Nginx site without local modifications",
    )
    target = tls.ETC / "tls"
    identity = tls.certificate_identity(values)
    tls.require(
        (target / "current").is_symlink()
        and os.readlink(target / "current") == identity
        and (target / "deployed").read_text() == identity,
        "deployed certificate generation and renewal lineage differ; reconcile TLS first",
    )
    tls.run(["nginx", "-t"])
    tls.verify_renewal_units(RELEASE / "deploy/systemd")


def renewal_file(values):
    return tls.acme_root(values) / "renewal/firedash.conf"


def check_lineage_paths(values):
    source = tls.lineage(values)
    top = {}
    for line in renewal_file(values).read_text().splitlines():
        if line.strip().startswith("["):
            break
        key, separator, value = line.partition("=")
        if separator:
            tls.require(key.strip() not in top, "duplicate Certbot lineage path setting")
            top[key.strip()] = value.strip()
    expected = {"archive_dir": tls.acme_root(values) / "archive/firedash"}
    expected.update(
        {name: source / f"{name}.pem" for name in ("cert", "chain", "fullchain", "privkey")}
    )
    tls.require(
        all(top.get(key) == str(path) for key, path in expected.items()),
        "renewal metadata does not point to the isolated FireDash lineage",
    )


def newer_archive_files(values, snapshot):
    fullchain = Path(snapshot["links"]["fullchain.pem"]).name
    generation = int(fullchain.removeprefix("fullchain").removesuffix(".pem"))
    archive = tls.acme_root(values) / "archive/firedash"
    for path in archive.iterdir():
        match = ARCHIVE_FILE.fullmatch(path.name)
        if match and int(match[1]) > generation:
            yield path


def save_snapshot(values):
    snapshot = tls.lineage_snapshot(values)
    tls.require(
        not list(newer_archive_files(values, snapshot))
        and not any(tls.lineage(values).glob("previous_*.pem")),
        "Certbot lineage has an incomplete deployment; reconcile it before migrating",
    )
    record = {
        "phase": "preparation",
        "install": (tls.ETC / "install.conf").read_text(),
        "runtime": (tls.ETC / RUNTIME).read_text(),
        "site": tls.SITE.read_text(),
        "renewal": renewal_file(values).read_text(),
        "lineage": snapshot,
    }
    tls.atomic(journal_path(), json.dumps(record).encode(), 0o600, exclusive=True)
    return record


def runtime_write(data):
    import grp

    tls.atomic(tls.ETC / RUNTIME, data.encode(), 0o640, group=grp.getgrnam("fire_backend").gr_gid)


def promote(values, old_runtime):
    origins = config.origins(values)
    replacements = {
        "FIREDASH_PUBLIC_ORIGIN": origins[0],
        "DJANGO_ALLOWED_HOSTS": ",".join(tls.hostnames(values)),
        "DJANGO_CSRF_TRUSTED_ORIGINS": ",".join(origins),
    }
    runtime = "".join(
        f"{key}={replacements[key]}\n" if (key := line.partition("=")[0]) in replacements else line
        for line in old_runtime.splitlines(keepends=True)
    )
    config.prepare(config.parse(runtime), values, config.read(tls.ETC / "overrides.env"))
    pending = tls.ETC / "install.conf.pending"
    data = "".join(f"{key}={value}\n" for key, value in values.items()).encode()
    tls.atomic(pending, data, 0o640, exclusive=True)
    runtime_write(runtime)
    os.replace(pending, tls.ETC / "install.conf")
    tls.sync_directory(tls.ETC)


def start_backend():
    tls.run(["systemctl", "start", "fire-backend.socket"])
    tls.run(["systemctl", "restart", "fire-backend.service"])


class Recovery(Enum):
    NO_JOURNAL = auto()
    ROLLED_BACK = auto()
    ROLLED_FORWARD = auto()


def recover(*, intended=None):
    path = journal_path()
    if not os.path.lexists(path):
        return Recovery.NO_JOURNAL
    config.validate_credential_metadata(path)
    record = json.loads(path.read_bytes())
    phase = record["phase"]
    if phase == "publish":
        # A durable commit precedes visibility to any tablet. Roll forward from here.
        values = tls.settings()
        managed(values)
        active = announcement(values)
        tls.require(
            active is not None
            and active == record["announcement"]
            and (intended is None or active == announcement(intended)),
            "committed domain transition differs from the installation; preserve both origins",
        )
        check_configuration(values)
        verify_managed(values)
        start_backend()
        verify_live(values, recovery=True)
        publish(values)
        handoff(values)
    else:
        tls.require(phase in {"preparation", "activation"}, "invalid migration journal phase")
        values = config.parse(record["install"])
        config.validate_install(values)
        managed(values)
        snapshot = record["lineage"]
        links = tls.dns_recovery_record(values, snapshot)
        tls.restore_live_links(values, links, interrupted_issuance=True)
        for name in links:
            (tls.lineage(values) / ("previous_" + name)).unlink(missing_ok=True)
        tls.sync_directory(tls.lineage(values))
        # Certbot can automatically relink a newer complete archive on renewal.
        # Remove only versions created by this uncommitted operation.
        for candidate in newer_archive_files(values, snapshot):
            candidate.unlink()
        tls.sync_directory(tls.acme_root(values) / "archive/firedash")
        tls.atomic(renewal_file(values), record["renewal"].encode(), 0o600)
        tls.check_lineage(values)
        if phase == "activation":
            runtime_write(record["runtime"])
            tls.atomic(tls.ETC / "install.conf", record["install"].encode(), 0o640)
            (tls.ETC / "install.conf.pending").unlink(missing_ok=True)
            tls.sync_directory(tls.ETC)
            tls.deploy(values, reload=False)
        tls.nginx_apply(record["site"])
        if phase == "activation":
            tls.atomic(tls.ETC / "tls/deployed", snapshot["identity"].encode(), 0o600)
            start_backend()
        verify_managed(values)
        verify_live(values, recovery=True)
        publish(values)
    path.unlink()
    tls.sync_directory(path.parent)
    return Recovery.ROLLED_FORWARD if phase == "publish" else Recovery.ROLLED_BACK


def probe_http(addresses):
    deadline = time.monotonic() + READINESS_TIMEOUT
    well_known = tls.WEBROOT / ".well-known"
    challenge = well_known / "acme-challenge"
    for directory in (tls.WEBROOT, well_known, challenge):
        tls.secure_directory(directory, 0o755)
    token = uuid4().hex
    probe = challenge / ("firedash-" + token)
    tls.atomic(probe, token.encode(), 0o644, exclusive=True)
    try:
        tls.wait_readiness(
            addresses,
            (f"/.well-known/acme-challenge/{probe.name}",),
            deadline=deadline,
            phase="HTTP-01 migration",
            expected=token.encode(),
            migration=True,
        )
    finally:
        probe.unlink(missing_ok=True)


def issue(values, lock_fd):
    account = tls.check_lineage(values).get("account", "")
    tls.require(
        bool(re.fullmatch(r"[a-f0-9]{32}", account)), "managed ACME account identifier is invalid"
    )
    args = tls.certbot_args(values) + [
        "certonly",
        "--webroot",
        "-w",
        str(tls.WEBROOT),
        "--cert-name",
        "firedash",
        "--account",
        account,
        "--renew-with-new-domains",
        "--email",
        values["FIREDASH_ACME_EMAIL"],
        "--agree-tos",
        "--server",
        tls.SERVER,
    ]
    for host in tls.hostnames(values):
        args += ["-d", host]
    try:
        tls.run(args, pass_fds=(lock_fd,))
    except (subprocess.SubprocessError, FileNotFoundError, PermissionError):
        raise tls.TLSError("ACME issuance failed; check Certbot and protected ACME logs") from None
    tls.require(tls.check_lineage(values).get("account") == account, "managed ACME account changed")
    check_lineage_paths(values)
    source = tls.lineage(values)
    tls.validate_pair(values, source / "fullchain.pem", source / "privkey.pem")
    snapshot = tls.lineage_snapshot(values)
    tls.require(
        not list(newer_archive_files(values, snapshot)),
        "Certbot did not activate its latest archive generation",
    )
    for path in (renewal_file(values), *(source / link for link in snapshot["links"].values())):
        with path.open("rb") as file:
            os.fsync(file.fileno())
        tls.sync_directory(path.resolve().parent)
    tls.sync_directory(source)


def migrate(values, candidate, *, finalizing, lock_fd):
    if not finalizing:
        announcement_access("/usr/bin/test", "-x", str(announcement_path().parent))
    addresses = {host: tls.dns_addresses(host) for host in tls.hostnames(candidate)}
    tls.protected_acme_file(tls.SITE)
    tls.protected_acme_file(TEMPLATE)
    record = save_snapshot(values)
    try:
        drain_mail()
        if not finalizing:
            # Add the second name on port 80 while leaving HTTPS on its original certificate.
            try:
                tls.nginx_apply(
                    tls.nginx_text(values, http_hosts=tls.hostnames(candidate), template=TEMPLATE)
                )
            except InterruptedError:
                raise
            except (tls.TLSError, OSError, subprocess.SubprocessError):
                raise tls.TLSError(
                    "Temporary HTTP configuration activation failed; "
                    "check nginx -t and the Nginx service journal"
                ) from None
        probe_http(addresses)
        issue(candidate, lock_fd)
        record["phase"] = "activation"
        tls.atomic(journal_path(), json.dumps(record).encode(), 0o600)
        if finalizing:
            # Drain old-origin traffic before the final count. With the socket
            # stopped there can be no old-origin adoption or stale recovery
            # between the count and starting the one-origin application.
            tls.run(["systemctl", "stop", "fire-backend.socket"])
            tls.run(["systemctl", "stop", "fire-backend.service"])
            require_acknowledged(values)
        tls.deploy(candidate, reload=False)
        promote(candidate, record["runtime"])
        tls.activate_nginx(candidate, template=TEMPLATE)
        start_backend()
        check_configuration(candidate)
        verify_managed(candidate)
        verify_live(candidate, addresses=addresses)
        if not finalizing:
            record["phase"] = "publish"
            record["announcement"] = announcement(candidate)
            tls.atomic(journal_path(), json.dumps(record).encode(), 0o600)
        publish(candidate)
        if not finalizing:
            handoff(candidate)
        journal_path().unlink()
        tls.sync_directory(journal_path().parent)
    except BaseException as failure:
        try:
            outcome = recover(intended=candidate)
        except Exception as error:
            raise tls.TLSError(
                "migration recovery incomplete; preserve both DNS records and the private "
                "journal, then run firedash-migrate-domain recover"
            ) from error
        if (
            outcome is Recovery.ROLLED_FORWARD
            and not finalizing
            and isinstance(
                failure, tls.TLSError | OSError | subprocess.SubprocessError | json.JSONDecodeError
            )
            and not isinstance(failure, InterruptedError)
        ):
            print("Automatic recovery completed the committed domain transition.")
            return
        raise


def require_acknowledged(values):
    pending, _ = counts(values)
    tls.require(pending == 0, "active tablet installations still await acknowledgement")


def status(values):
    active = announcement(values)
    certificate_valid = False
    coverage = "invalid or unavailable"
    validity = "invalid or unavailable"
    try:
        start, end = tls.certificate_dates(values["FIREDASH_TLS_CERT_PATH"])
        validity = f"{start.isoformat()} through {end.isoformat()}"
        tls.require_http01_names(values, values["FIREDASH_TLS_CERT_PATH"])
        coverage = ", ".join(tls.hostnames(values))
        tls.validate_pair(values)
        certificate_valid = True
    except (tls.TLSError, OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    pending, acknowledged = counts(values) if active else (0, 0)
    print(f"Transition active: {'yes' if active else 'no'}")
    print(f"Migration ID: {active['migration_id'] if active else '-'}")
    print(f"Previous origin: {active['previous_origin'] if active else '-'}")
    print(f"Canonical origin: {values['FIREDASH_BASE_URL']}")
    print(f"Certificate currently valid: {'yes' if certificate_valid else 'no'} ({validity})")
    print(f"Certificate hostname coverage: {coverage}")
    tls_backup.summary(values)
    print(f"Active installations awaiting acknowledgement: {pending}")
    print(f"Active installations acknowledged: {acknowledged}")
    permitted = active is not None and pending == 0 and certificate_valid
    print(
        "Finalization permitted: subject to backup and handoff checks"
        if permitted
        else "Finalization permitted: no"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(prog="firedash-migrate-domain")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "migrate", "begin"):
        action = commands.add_parser(name, allow_abbrev=False)
        action.add_argument(
            "--to", "--base-url", action="append", required=True, metavar="HTTPS_ORIGIN"
        )
        if name != "check":
            action.add_argument("--confirm-origin")
    commands.add_parser("backup")
    commands.add_parser("status")
    commands.add_parser("finalize", allow_abbrev=False).add_argument(
        "--confirm", action="store_true"
    )
    commands.add_parser("recover")
    args = parser.parse_args(argv)
    if hasattr(args, "to") and (len(args.to) != 1 or not args.to[0]):
        parser.error("specify one HTTPS origin")
    tls.require(os.geteuid() == 0, "domain migration requires root")
    if args.command == "status" and os.path.lexists(journal_path()):
        print(
            "BLOCKED recovery or notification handoff pending; "
            "retain both DNS records and run firedash domain recover"
        )
        return
    with (
        tls.renewal_lock(read_only=True)
        if args.command in {"check", "status"}
        else tls.renewal_lock() as lock
    ):
        if args.command == "recover":
            recover()
            return
        tls.require_migration_reconciled()
        values = tls.settings()
        managed(values)
        check_configuration(values)
        check_announcement(values)
        active = announcement(values)
        if args.command == "status":
            status(values)
            privacy(values, "status")
            privacy(values, "impact")
            return
        if args.command == "backup":
            os.umask(0o077)
            verify_managed(values)
            tls_backup.prepare_migration(values)
            return
        finalizing = args.command == "finalize"
        if finalizing:
            tls.require(active is not None, "no active domain transition")
            status(values)
            require_acknowledged(values)
            tls.require(
                privacy(values, "status").get("scheduled") == 1,
                "notification handoff incomplete; retain both domains",
            )
            candidate = {
                key: value for key, value in values.items() if key not in config.MIGRATION_KEYS
            }
        else:
            tls.require(not active, "a domain transition is already active")
            origin = config.normalize_origin(args.to[0])
            tls.require(
                origin != values["FIREDASH_BASE_URL"], "proposed origin is already canonical"
            )
            candidate = dict(
                values,
                FIREDASH_BASE_URL=origin,
                FIREDASH_PREVIOUS_ORIGIN=values["FIREDASH_BASE_URL"],
                FIREDASH_MIGRATION_ID=str(uuid4()),
            )
        config.validate_install(candidate)
        if args.command == "check":
            assessment(values, candidate, preview=True)
            return
        previous_mask = os.umask(0o077)
        try:
            impact = assessment(values, candidate)
        finally:
            os.umask(previous_mask)
        print("FireDash - Domain Migration")
        print("Current domain:", values["FIREDASH_BASE_URL"])
        print(
            "Application backup: Verified\nTLS backup: Verified\n"
            "Isolated restoration: Passed\nDNS configuration: Passed"
        )
        print("Active tablets:", impact.get("active_tablets", "unavailable"))
        if finalizing:
            print(
                "Finalization removes the previous domain from FireDash:",
                values["FIREDASH_PREVIOUS_ORIGIN"],
            )
            tls.require(
                args.confirm
                or (sys.stdin.isatty() and input("Type finalize to proceed: ") == "finalize"),
                "explicit confirmation required",
            )
        else:
            print("New domain:", origin)
            print("Estimated email notifications:", impact["eligible"])
            print("The new domain becomes primary. The old domain stays until finalization.")
            confirm = args.confirm_origin or (
                input("Type the new HTTPS origin to begin: ") if sys.stdin.isatty() else ""
            )
            tls.require(confirm == origin, "explicit confirmation of the target origin required")
        with backup_lock():
            tls.require_migration_reconciled()
            tls.require(tls.settings() == values, "installation changed; reassess")
            check_configuration(values)
            check_announcement(values)
            if finalizing:
                require_acknowledged(values)
                tls.require(
                    privacy(values, "status").get("scheduled") == 1,
                    "notification handoff incomplete",
                )
            assessment(values, candidate, locked=True)
            migrate(values, candidate, finalizing=finalizing, lock_fd=lock.fileno())
        print(f"Canonical origin: {candidate['FIREDASH_BASE_URL']}")
        print(f"Transition active: {'no' if finalizing else 'yes'}")


def interrupted(signum, frame):
    raise InterruptedError("domain migration interrupted")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    try:
        main()
    except PreparationPending as error:
        sys.exit(str(error))
    except (tls.TLSError, config.ConfigurationError) as error:
        sys.exit(f"BLOCKED firedash error: {error}")
    except BlockingIOError:
        sys.exit("BLOCKED installer or backup lock held; retry after completion")
    except (
        OSError,
        EOFError,
        ValueError,
        KeyError,
        TypeError,
        Warning,
        subprocess.SubprocessError,
        KeyboardInterrupt,
    ):
        sys.exit(
            "firedash error: migration operation failed; check status and protected service logs"
        )
