# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Disposable Installer B tests. No network, ACME account, host files or database.

Real OpenSSL checks use synthetic keys only. Native symlink/Nginx/systemd checks
are explicit Linux gates; mocked issuance is never evidence of ACME integration.
"""

import hashlib
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import time
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from deploy.lib import configuration, tls, tls_backup, tls_debian
from deploy.lib import domain_migration as migration

ROOT = Path(__file__).resolve().parents[2]
CHECK_SCHEDULES = tls.check_schedules
PROTECT_DNS_CREDENTIALS = tls.protected_dns_credentials
CHECK_BACKUP_VERSIONS = tls_backup.check_versions
LINUX = pytest.mark.skipif(sys.platform != "linux", reason="native Linux symlinks/permissions")


@pytest.fixture
def backup_module():
    return tls_backup


OLD = "https://firedash.example.org"
NEW = "https://department.example.org"


def transition_values(values):
    return dict(
        values,
        FIREDASH_BASE_URL=NEW,
        FIREDASH_PREVIOUS_ORIGIN=OLD,
        FIREDASH_MIGRATION_ID=str(uuid4()),
    )


@pytest.mark.parametrize(
    "origin",
    [
        "http://department.example.org",
        "https://*.example.org",
        "https://127.0.0.1",
        "https://department.example.org:443",
        "https://admin@department.example.org",
        "https://department.example.org/path",
        "https://department.example.org/?",
        " https://department.example.org",
        "https://department.example.org.",
    ],
)
def test_domain_migration_rejects_invalid_origins(origin):
    with pytest.raises(configuration.ConfigurationError):
        configuration.normalize_origin(origin)


def test_domain_migration_root_and_unsupported_modes(tree, monkeypatch):
    monkeypatch.setattr(migration.tls.os, "geteuid", lambda: 1000, raising=False)
    with pytest.raises(tls.TLSError, match="requires root"):
        migration.main(["status"])
    monkeypatch.setattr(migration.tls.os, "geteuid", lambda: 0)
    monkeypatch.setattr(tls, "renewal_lock", nullcontext)
    monkeypatch.setattr(tls, "settings", lambda: tree)
    for mode in ("manual", "letsencrypt-dns01"):
        tree["FIREDASH_TLS_MODE"] = mode
        with pytest.raises(tls.TLSError, match="managed HTTP-01"):
            migration.main(["begin", "--base-url", NEW, "--confirm-origin", NEW])


@LINUX
def test_domain_migration_cannot_bypass_shared_installer_lock(tree, monkeypatch):
    monkeypatch.setattr(migration.tls.os, "geteuid", lambda: 0)
    with tls.renewal_lock(), pytest.raises(BlockingIOError):
        migration.main(["status"])


def test_domain_migration_requires_acknowledgements_even_with_confirmation(tree, monkeypatch):
    values = transition_values(tree)
    monkeypatch.setattr(migration.tls.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(tls, "renewal_lock", nullcontext)
    monkeypatch.setattr(tls, "settings", lambda: values)
    for check in ("managed", "check_configuration", "check_announcement"):
        monkeypatch.setattr(migration, check, lambda values: None)
    monkeypatch.setattr(migration, "counts", lambda values: (1, 2))
    with pytest.raises(tls.TLSError, match="await acknowledgement"):
        migration.main(["finalize", "--confirm"])
    assert not migration.journal_path().exists()


def test_domain_migration_refuses_unreadable_announcement_directory(tree, monkeypatch):
    def deny_traversal(args):
        assert args == [
            "runuser",
            "-u",
            "fire_backend",
            "-g",
            "fire_backend",
            "--",
            "/usr/bin/test",
            "-x",
            str(tls.ETC),
        ]
        raise tls.TLSError("permission denied")

    monkeypatch.setattr(tls, "run", deny_traversal)
    with pytest.raises(tls.TLSError, match="fire_backend cannot access the domain announcement"):
        migration.migrate(tree, transition_values(tree), finalizing=False, lock_fd=9)
    assert not migration.journal_path().exists()


def test_domain_migration_requires_exact_certificate_names(tree, certificate, openssl):
    values = transition_values(tree)
    assert configuration.normalize_origin("HTTPS://Department.Example.org/") == NEW
    expected = tls.hostnames(values)
    pair = certificate(host=expected[0], hosts=expected)
    assert tls.validate_pair(values, *pair) > 0
    for index, names in enumerate(
        [expected[:1], ("*.example.org", expected[1]), (*expected, "unrelated.example.org")]
    ):
        pair = certificate(f"invalid-{index}", host=expected[0], hosts=names)
        with pytest.raises(tls.TLSError, match="hostname set"):
            tls.validate_pair(values, *pair)


@pytest.mark.parametrize(
    "failure,finalizing,expected_origins",
    [
        (None, False, (NEW, OLD)),
        (None, True, (NEW,)),
        ("challenge", False, (OLD,)),
        ("health", False, (OLD,)),
        ("publication", False, (NEW, OLD)),
        ("unreadable", False, (NEW, OLD)),
        ("health", True, (NEW, OLD)),
    ],
)
def test_domain_migration_recovery_commit_boundary(
    tree, monkeypatch, failure, finalizing, expected_origins
):
    # Mock systemd, Nginx and the platform-specific certificate symlink operations.
    # Use real protected journal, announcement, runtime and installation file promotion.
    dual = transition_values(tree)
    values, candidate = (dual, dict(tree, FIREDASH_BASE_URL=NEW)) if finalizing else (tree, dual)
    monkeypatch.setattr(migration, "drain_mail", lambda: None)
    monkeypatch.setattr(migration, "handoff", lambda values: None)
    runtime = tls.ETC / migration.RUNTIME
    install = tls.ETC / "install.conf"
    runtime_values = configuration.prepare({}, values, {}, password="fixture-db", secret="fixture")
    runtime.write_text("".join(f"{key}={value}\n" for key, value in runtime_values.items()))
    install.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
    (tls.ETC / "tls").mkdir()
    tls.SITE.parent.mkdir(parents=True)
    tls.SITE.write_text("working configuration")
    tls.lineage(values).mkdir(parents=True)
    (tls.acme_root(values) / "archive/firedash").mkdir(parents=True)
    renewal = migration.renewal_file(values)
    renewal.parent.mkdir()
    renewal.write_text("working renewal")
    monkeypatch.setattr(migration, "TEMPLATE", ROOT / "deploy/nginx/fire-backend.conf")
    monkeypatch.setattr(migration, "runtime_write", runtime.write_text)
    monkeypatch.setattr(migration, "managed", lambda values: None)
    monkeypatch.setattr(migration, "verify_managed", lambda values: None)
    monkeypatch.setattr(migration, "probe_http", lambda addresses: None)
    monkeypatch.setattr(migration, "start_backend", lambda: None)
    monkeypatch.setattr(migration, "counts", lambda values: (0, 0))
    monkeypatch.setattr(migration, "newer_archive_files", lambda values, snapshot: [])
    monkeypatch.setattr(migration, "issue", lambda values, lock_fd: renewal.write_text("candidate"))
    monkeypatch.setattr(configuration, "validate_files", lambda path: None)
    monkeypatch.setattr(configuration, "validate_credential_metadata", lambda path: None)
    monkeypatch.setattr(tls, "dns_addresses", lambda host: {"192.0.2.1"})
    monkeypatch.setattr(tls, "deploy", lambda values, **kwargs: None)
    monkeypatch.setattr(
        tls, "activate_nginx", lambda values, **kwargs: tls.SITE.write_text("candidate")
    )
    monkeypatch.setattr(tls, "nginx_apply", tls.SITE.write_text)
    monkeypatch.setattr(tls, "lineage_snapshot", lambda values: {"identity": "fixture-generation"})
    monkeypatch.setattr(tls, "dns_recovery_record", lambda values, snapshot: {})
    monkeypatch.setattr(tls, "restore_live_links", lambda *args, **kwargs: None)
    monkeypatch.setattr(tls, "check_lineage", lambda values: None)

    def run(args):
        if args[0] == "runuser" and args[6] == "/usr/bin/cat":
            if failure == "unreadable":
                raise tls.TLSError("permission denied")
            return Path(args[-1]).read_bytes()
        return b""

    monkeypatch.setattr(tls, "run", run)
    migration.publish(values)
    publish = migration.publish

    def interrupt_publication(values):
        publish(values)
        monkeypatch.setattr(migration, "publish", publish)
        raise InterruptedError("publication")

    def interrupt_health(values, **kwargs):
        monkeypatch.setattr(migration, "verify_live", lambda values, **kwargs: None)
        raise InterruptedError("health")

    def interrupt_probe(addresses):
        raise InterruptedError("challenge")

    if failure == "publication":
        monkeypatch.setattr(migration, "publish", interrupt_publication)
    if failure == "challenge":
        monkeypatch.setattr(migration, "probe_http", interrupt_probe)
    if failure == "health":
        monkeypatch.setattr(migration, "verify_live", interrupt_health)
    else:
        monkeypatch.setattr(migration, "verify_live", lambda values, **kwargs: None)
    if failure == "unreadable":
        with pytest.raises(tls.TLSError, match="migration recovery incomplete"):
            migration.migrate(values, candidate, finalizing=finalizing, lock_fd=9)
        assert migration.journal_path().exists()
        assert configuration.origins(tls.settings()) == expected_origins
        failure = None
        migration.recover()
    elif failure:
        with pytest.raises(InterruptedError, match=failure):
            migration.migrate(values, candidate, finalizing=finalizing, lock_fd=9)
    else:
        migration.migrate(values, candidate, finalizing=finalizing, lock_fd=9)
    restored = tls.settings()
    assert configuration.origins(restored) == expected_origins
    assert runtime_values["DJANGO_SECRET_KEY"] == configuration.read(runtime)["DJANGO_SECRET_KEY"]
    assert not migration.journal_path().exists()
    assert not (tls.ETC / "install.conf.pending").exists()
    migration.check_announcement(restored)
    if failure in {"challenge", "health"}:
        assert tls.SITE.read_text() == "working configuration"
        assert renewal.read_text() == "working renewal"


@pytest.fixture
def migration_install(tree, certificate, initial_tls_key, openssl, monkeypatch):
    values = tree
    runtime = configuration.prepare({}, values, {}, password="fixture-db", secret="fixture-django")
    runtime["PUBLICATION_SIGNING_KEY_VERSION"] = "9"
    runtime["REPORT_TRANSFER_ACTIVE_KEY"] = "3"
    runtime_text = "".join(f"{key}={value}\n" for key, value in runtime.items())
    install = tls.ETC / "install.conf"
    install.write_text("".join(f"{key}={value}\n" for key, value in tree.items()))
    (tls.ETC / migration.RUNTIME).write_text(runtime_text)
    monkeypatch.setattr(configuration, "validate_files", lambda path: None)
    monkeypatch.setattr(configuration, "validate_credential_metadata", lambda path: None)
    monkeypatch.setattr(migration, "TEMPLATE", ROOT / "deploy/nginx/fire-backend.conf")
    monkeypatch.setattr(tls, "verify_renewal_units", lambda source: None)
    monkeypatch.setattr(
        migration, "runtime_write", lambda data: (tls.ETC / migration.RUNTIME).write_text(data)
    )
    monkeypatch.setattr(tls.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(tls, "dns_addresses", lambda host: {ipaddress.ip_address("192.0.2.1")})
    monkeypatch.setattr(
        tls, "secure_directory", lambda path, mode: path.mkdir(parents=True, exist_ok=True)
    )
    tls.SITE.parent.mkdir(parents=True)
    tls.ENABLED.parent.mkdir(parents=True)
    tls.ENABLED.symlink_to(tls.SITE)
    monkeypatch.setattr(tls, "nginx_apply", lambda text: tls.SITE.write_text(text))
    acme = tls.acme_root(values)
    archive = acme / "archive/firedash"
    archive.mkdir(parents=True)
    source = tls.lineage(values)
    source.mkdir(parents=True)
    renewal = migration.renewal_file(values)
    renewal.parent.mkdir()
    versions = []
    calls: list[list[str]] = []

    def issue(hosts, key=None):
        versions.append(hosts)
        version = len(versions)
        cert, key = certificate(f"issuance-{version}", host=hosts[0], hosts=hosts, key=key)
        lines = [f"archive_dir = {archive}"]
        for kind in ("cert", "chain", "fullchain", "privkey"):
            target = archive / f"{kind}{version}.pem"
            target.write_bytes((key if kind == "privkey" else cert).read_bytes())
            target.chmod(0o600 if kind == "privkey" else 0o644)
            live = source / f"{kind}.pem"
            live.unlink(missing_ok=True)
            live.symlink_to(Path("../../archive/firedash") / target.name)
            lines.append(f"{kind} = {live}")
        renewal.write_text(
            "\n".join(lines)
            + f"\n[renewalparams]\nauthenticator = webroot\nserver = {tls.SERVER}\n"
            "account = 0123456789abcdef0123456789abcdef\n"
            f"webroot_path = {tls.WEBROOT},\n"
        )

    issue(tls.hostnames(values), initial_tls_key)
    run_openssl = tls.run
    monkeypatch.setattr(migration, "drain_mail", lambda: None)
    monkeypatch.setattr(migration, "backup_lock", nullcontext)
    monkeypatch.setattr(migration, "verify_worker", lambda: None)
    monkeypatch.setattr(migration, "application_backup", lambda: None)
    monkeypatch.setattr(migration.tls_backup, "verify", lambda *a, **kw: None)
    monkeypatch.setattr(
        migration.shutil, "disk_usage", lambda path: SimpleNamespace(free=100000000)
    )
    state = SimpleNamespace(versions=versions, calls=calls, pending=0, failed_health=None)

    def run(args, **kwargs):
        if args[0] == "openssl":
            return run_openssl(args, **kwargs)
        calls.append(args)
        if args[0] == tls.CERTBOT:
            if "certonly" in args:
                assert kwargs["pass_fds"]
                assert "--renew-with-new-domains" in args and "--no-directory-hooks" in args
                issue(tuple(args[i + 1] for i, arg in enumerate(args) if arg == "-d"))
            return b""
        if args[0] == "curl":
            if args[-1].startswith("http:"):
                return (
                    tls.WEBROOT / ".well-known/acme-challenge" / args[-1].split("/")[-1]
                ).read_bytes() + b"\n200"
            if state.failed_health and state.failed_health in args[-1]:
                state.failed_health = None
                raise tls.TLSError("simulated HTTPS health failure")
            return b'{"status":"ok"}' + (b"\n200" if "--write-out" in args else b"")
        if args[0] == "systemd-run":
            if "domain_privacy" in args:
                return json.dumps(
                    {"scheduled": 1, "eligible": 0, "enabled": 0, "review_templates": 1}
                ).encode()
            return json.dumps([state.pending, 1]).encode()
        if args[0] == "runuser":
            if args[6:8] == ["/usr/bin/cat", "--"]:
                return Path(args[-1]).read_bytes()
            assert args[6:] == ["/usr/bin/test", "-x", str(tls.ETC)]
            return b""
        assert args[0] in {"systemctl", "nginx"}
        return b""

    monkeypatch.setattr(tls, "run", run)
    tls.deploy(values, reload=False)
    tls.activate_nginx(values, template=migration.TEMPLATE)
    state.runtime = runtime
    state.install = install
    state.renewal = renewal
    state.archive = archive
    return state


@pytest.fixture
def readiness_clock(monkeypatch):
    clock = SimpleNamespace(now=0.0)

    def sleep(delay):
        assert 0 < delay <= 0.25
        clock.now += delay

    clock.sleep = sleep
    clock.monotonic = lambda: clock.now
    for module in (migration, tls):
        monkeypatch.setattr(module, "time", clock)
    return clock


@LINUX
def test_domain_migration_lifecycle_and_renewal(
    migration_install, monkeypatch, capsys, readiness_clock
):
    state = migration_install
    run = tls.run
    probes = []
    health = []
    records = {ipaddress.ip_address(ip) for ip in ("192.0.2.1", "2001:db8::1")}
    monkeypatch.setattr(tls, "dns_addresses", lambda host: records)

    def old_worker(args, **kwargs):
        if args[0] == "curl" and "--write-out" in args:
            assert args[1:4] == ["--disable", "--noproxy", "*"]
            assert not {"--fail", "-k", "--insecure", "--location", "-L"}.intersection(args)
            if args[-1].startswith("http:"):
                probes.append(args[-2])
                if len(probes) == 1:
                    assert readiness_clock.now == 0
                    return b"old worker\n421"
            else:
                health.append((args[-2], args[-1]))
                if len(health) == 1:
                    raise tls.TLSCommandError("private diagnostic", 7)
                if len(health) == 2:
                    return b"starting\n503"
        if "certonly" in args and len(state.versions) == 1:
            assert len(probes) == 5
        return run(args, **kwargs)

    monkeypatch.setattr(tls, "run", old_worker)
    migration.main(["begin", "--base-url", NEW, "--confirm-origin", NEW])
    assert probes == [
        "department.example.org:80:192.0.2.1",
        "department.example.org:80:[2001:db8::1]",
        "firedash.example.org:80:192.0.2.1",
        "firedash.example.org:80:[2001:db8::1]",
        "department.example.org:80:192.0.2.1",
    ]
    assert len(set(health)) == 8 and len(health) == 10 and health[-2:] == health[:2]
    assert readiness_clock.now == 0.5
    assert sum("certonly" in args for args in state.calls) == 1
    assert not list((tls.WEBROOT / ".well-known/acme-challenge").iterdir())
    values = tls.settings()
    assert configuration.origins(values) == (NEW, OLD)
    announce = json.loads(migration.announcement_path().read_bytes())
    assert announce == migration.announcement(values)
    assert (
        tls.SITE.read_text().count("server_name department.example.org firedash.example.org;") == 2
    )
    assert "$ssl_server_name != $host" in tls.SITE.read_text()
    runtime = configuration.read(tls.ETC / migration.RUNTIME)
    assert runtime == dict(
        state.runtime,
        FIREDASH_PUBLIC_ORIGIN=NEW,
        DJANGO_ALLOWED_HOSTS="department.example.org,firedash.example.org",
        DJANGO_CSRF_TRUSTED_ORIGINS=f"{NEW},{OLD}",
    )
    with pytest.raises(tls.TLSError, match="already active"):
        migration.main(["begin", "--base-url", "https://third.example.org"])
    monkeypatch.setenv("FIREDASH_ETC", str(tls.ETC))
    monkeypatch.setattr(sys, "argv", ["configuration.py", "check-installer"])
    with pytest.raises(configuration.ConfigurationError, match="finalize"):
        configuration.main()
    tls.renew(values)
    tls.dry_run(values)
    state.pending = 1
    migration.main(["status"])
    assert "Finalization permitted: no" in capsys.readouterr().out
    with pytest.raises(tls.TLSError, match="await acknowledgement"):
        migration.main(["finalize", "--confirm"])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    with pytest.raises(tls.TLSError, match="await acknowledgement"):
        migration.main(["finalize"])
    state.pending = 0
    with pytest.raises(tls.TLSError, match="confirmation"):
        migration.main(["finalize"])
    assert len(state.versions) == 2
    state.pending = 0
    migration.main(["finalize", "--confirm"])
    assert readiness_clock.now == 0.5 and len(probes) == 7 and len(health) == 14
    assert configuration.origins(tls.settings()) == (NEW,)
    assert not migration.announcement_path().exists()
    assert tls.SITE.read_text().count("server_name department.example.org;") == 2
    assert "firedash.example.org" not in tls.SITE.read_text()
    assert state.versions == [
        ("firedash.example.org",),
        ("department.example.org", "firedash.example.org"),
        ("department.example.org",),
    ]
    tls.renew(tls.settings())
    tls.dry_run(tls.settings())
    assert len([args for args in state.calls if "renew" in args]) == 4
    assert configuration.read(tls.ETC / migration.RUNTIME) == dict(
        state.runtime,
        FIREDASH_PUBLIC_ORIGIN=NEW,
        DJANGO_ALLOWED_HOSTS="department.example.org",
        DJANGO_CSRF_TRUSTED_ORIGINS=NEW,
    )


@LINUX
def test_migration_probe_failure_boundaries(migration_install, monkeypatch, readiness_clock):
    challenge = tls.WEBROOT / ".well-known/acme-challenge"
    run = tls.run
    token = ""
    attempts = []

    def request(args, **kwargs):
        nonlocal token
        if args[0] != "curl" or "--write-out" not in args:
            return run(args, **kwargs)
        attempts.append(args[-2])
        timeout = kwargs["timeout"]
        assert (
            0
            < float(args[args.index("--max-time") + 1])
            <= timeout
            <= min(2, 5 - readiness_clock.now)
        )
        if args[-1].startswith("http:"):
            token = args[-1].split("/")[-1].removeprefix("firedash-")
        if isinstance(_response, Exception):
            raise _response
        return _response

    monkeypatch.setattr(tls, "run", request)
    host = "department.example.org"
    addresses = {host: {ipaddress.ip_address("192.0.2.1")}}
    for _response, message in (
        (b"private\n403", "HTTP 403"),
        (b"private\n301", "HTTP 301"),
        (b"private\n200", "unexpected content"),
        (b"private\n20x", "no HTTP status"),
        (tls.TLSCommandError("private", 63), "oversized"),
        (FileNotFoundError("private"), "start curl"),
        (InterruptedError(), None),
    ):
        attempts.clear()
        with pytest.raises(tls.TLSError if message else InterruptedError, match=message) as error:
            migration.probe_http(addresses)
        assert len(attempts) == 1 and readiness_clock.now == 0
        assert token and token not in str(error.value) and "private" not in str(error.value)
        assert not list(challenge.iterdir())

    for _response, message in (
        (tls.TLSCommandError("private", 60), "certificate verification"),
        (b'{"status":"private"}\n200', "unexpected content"),
    ):
        attempts.clear()
        with pytest.raises(tls.TLSError, match=message) as error:
            migration.verify_live(tls.settings(), recovery=True)
        assert "Recovery HTTPS" in str(error.value) and "private" not in str(error.value)
        assert len(attempts) == 1 and readiness_clock.now == 0


@LINUX
def test_domain_migration_activation_and_finalization_rollback(
    migration_install, monkeypatch, readiness_clock
):
    state = migration_install
    old_site = tls.SITE.read_bytes()
    old_renewal = state.renewal.read_bytes()
    run = tls.run
    requests = []

    def stale(args, **kwargs):
        if args[0] == "curl" and args[-1].startswith("http:"):
            requests.append(args[-2])
            if args[-2].startswith("department."):
                return b"private\n421"
            timeout = kwargs["timeout"]
            assert float(args[args.index("--max-time") + 1]) == timeout
            readiness_clock.now += timeout
            raise subprocess.TimeoutExpired("private", timeout)
        return run(args, **kwargs)

    monkeypatch.setattr(tls, "run", stale)
    with pytest.raises(
        tls.TLSError,
        match=r"HTTP-01 migration readiness timed out.*department.example.org.*192.0.2.1.*HTTP 421",
    ) as error:
        migration.main(["migrate", "--to", NEW, "--confirm-origin", NEW])
    assert "private" not in str(error.value) and "acme-challenge/" not in str(error.value)
    assert readiness_clock.now == 5 and len(requests) == 6
    assert len(state.versions) == 1 and not migration.journal_path().exists()
    assert configuration.origins(tls.settings()) == (OLD,) and tls.SITE.read_bytes() == old_site
    assert not list((tls.WEBROOT / ".well-known/acme-challenge").iterdir())
    monkeypatch.setattr(tls, "run", run)
    state.failed_health = "department.example.org"
    with pytest.raises(tls.TLSError, match="HTTPS health"):
        migration.main(["begin", "--base-url", NEW, "--confirm-origin", NEW])
    assert configuration.origins(tls.settings()) == (OLD,)
    assert tls.SITE.read_bytes() == old_site and state.renewal.read_bytes() == old_renewal
    assert not list(state.archive.glob("*2.pem"))
    assert not migration.announcement_path().exists()
    migration.main(["begin", "--base-url", NEW, "--confirm-origin", NEW])
    saved_announcement = migration.announcement_path().read_bytes()
    recovery = migration.recover
    monkeypatch.setattr(migration, "recover", lambda: (_ for _ in ()).throw(InterruptedError()))
    previous_runtime = (tls.ETC / migration.RUNTIME).read_bytes()
    original_promote = migration.promote

    def interrupted_promote(values, runtime):
        original_promote(values, runtime)
        raise InterruptedError()

    monkeypatch.setattr(migration, "promote", interrupted_promote)
    with pytest.raises(tls.TLSError, match="recovery incomplete"):
        migration.main(["finalize", "--confirm"])
    with pytest.raises(tls.TLSError, match="recovery pending"):
        tls.dry_run(tls.settings())
    monkeypatch.setattr(migration, "recover", recovery)
    migration.main(["recover"])
    assert configuration.origins(tls.settings()) == (NEW, OLD)
    assert (tls.ETC / migration.RUNTIME).read_bytes() == previous_runtime
    assert migration.announcement_path().read_bytes() == saved_announcement
    assert not list(state.archive.glob("*4.pem"))
    assert not migration.journal_path().exists()
    tls.dry_run(tls.settings())


@LINUX
def test_domain_migration_preserves_both_names_after_publication(migration_install, monkeypatch):
    publish = migration.publish

    def interrupted_publish(values):
        publish(values)
        monkeypatch.setattr(migration, "publish", publish)
        raise InterruptedError()

    monkeypatch.setattr(migration, "publish", interrupted_publish)
    with pytest.raises(InterruptedError):
        migration.main(["begin", "--base-url", NEW, "--confirm-origin", NEW])
    values = tls.settings()
    assert configuration.origins(values) == (NEW, OLD)
    assert json.loads(migration.announcement_path().read_bytes()) == migration.announcement(values)
    assert not migration.journal_path().exists()
    tls.dry_run(values)


@pytest.fixture
def tree(tmp_path, monkeypatch):
    for name, value in {
        "ETC": tmp_path / "etc",
        "WEBROOT": tmp_path / "webroot",
        "WORK": tmp_path / "work",
        "LOGS": tmp_path / "logs",
        "SITE": tmp_path / "nginx/available/fire-backend",
        "ENABLED": tmp_path / "nginx/enabled/fire-backend",
        "HELPER": tmp_path / "helpers/tls.py",
        "UNITS": tmp_path / "units",
        "LOCK": tmp_path / "lock",
    }.items():
        monkeypatch.setattr(tls, name, value)
    tls.ETC.mkdir()
    monkeypatch.setattr(tls, "protected_acme_file", lambda path: None)
    monkeypatch.setattr(tls, "SERVER", "https://acme-staging-v02.api.letsencrypt.org/directory")
    executable = tmp_path / "certbot"
    executable.touch(mode=0o755)
    monkeypatch.setattr(tls, "CERTBOT", str(executable))
    monkeypatch.setattr(tls, "check_schedules", lambda *a: None)
    return {
        "FIREDASH_INSTALL_SCHEMA_VERSION": "2",
        "FIREDASH_BASE_URL": "https://firedash.example.org",
        "FIREDASH_TLS_MODE": "letsencrypt-http01",
        "FIREDASH_TLS_CERT_PATH": tls.paths()[0].as_posix(),
        "FIREDASH_TLS_KEY_PATH": tls.paths()[1].as_posix(),
        "FIREDASH_ACME_EMAIL": "acme@example.org",
        "FIREDASH_ACME_AGREE_TOS": "yes",
        "FIREDASH_REQUESTED_REF": "main",
    }


@pytest.fixture
def openssl(monkeypatch):
    executable = shutil.which("openssl")
    if os.name == "nt":
        executable = "C:/Program Files/Git/mingw64/bin/openssl.exe"
    assert executable and Path(executable).is_file(), "OpenSSL required for certificate tests"
    original = tls.run

    def run(args, **kwargs):
        assert args[0] == "openssl", "certificate fixture must not invoke host/network commands"
        return original([executable, *args[1:]], **kwargs)

    monkeypatch.setattr(tls, "run", run)


@pytest.fixture(scope="module")
def initial_tls_key():
    # Only the synthetic starting key is shared. Each tree gets fresh certificates
    # and files, and renewals and mismatched pairs still generate distinct keys.
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def certificate(tmp_path):
    def make(
        name="valid", *, days=90, host="firedash.example.org", hosts=None, key=None
    ) -> tuple[Path, Path]:
        if key is None:
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic test CA")]))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=10))
            .not_valid_after(now + timedelta(days=days))
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(item) for item in hosts or [host]]),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        directory = tmp_path / name
        directory.mkdir()
        cert_path, key_path = directory / "fullchain.pem", directory / "privkey.pem"
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        return cert_path, key_path

    return make


def put_lineage(pair, *, authenticator="webroot", extra=""):
    tls.lineage().mkdir(parents=True, exist_ok=True)
    for source in pair:
        shutil.copyfile(source, tls.lineage() / source.name)
    renewal = tls.ETC / "acme/renewal"
    renewal.mkdir(parents=True, exist_ok=True)
    (renewal / "firedash.conf").write_text(
        f"[renewalparams]\nauthenticator = {authenticator}\nserver = {tls.SERVER}\n"
        f"webroot_path = {tls.WEBROOT},\n{extra}"
    )


@pytest.mark.parametrize(
    "origin",
    [
        "http://valid.example.org",
        "https://-bad.example.org",
        "https://bad..org",
        "https://good.example.org:443",
        "https://127.0.0.1",
        "https://host.example.org/path",
        "https://host.example.org;bad",
        "https://host.example.org#x",
    ],
)
def test_hostname_rejected(origin):
    with pytest.raises(tls.TLSError):
        tls.hostname(origin)


def test_hostname_and_modes(tree):
    assert tls.hostname(tree["FIREDASH_BASE_URL"]) == "firedash.example.org"
    tls.config.validate_install(tree)
    for key, value in [
        ("FIREDASH_TLS_MODE", "dns"),
        ("FIREDASH_ACME_AGREE_TOS", "no"),
        ("FIREDASH_ACME_EMAIL", "bad"),
        ("FIREDASH_TLS_WARNING_DAYS", "0"),
        ("FIREDASH_TLS_WARNING_DAYS", "61"),
        ("FIREDASH_TLS_KEY_PATH", "/tmp/key;include"),
    ]:
        with pytest.raises(tls.config.ConfigurationError):
            tls.config.validate_install(dict(tree, **{key: value}))


def test_pair_hostname_expiration_and_warning(tree, certificate, openssl, capsys):
    cert, key = certificate()
    assert tls.validate(cert, key, "firedash.example.org") > 80 * 86400
    _, other = certificate("other")
    with pytest.raises(tls.TLSError, match="mismatch"):
        tls.validate(cert, other, "firedash.example.org")
    with pytest.raises(tls.TLSError):
        tls.validate(cert, key, "wrong.example.org")
    expired_cert, expired_key = certificate("expired", days=-1)
    with pytest.raises(tls.TLSError, match="expired"):
        tls.validate(expired_cert, expired_key, "firedash.example.org")
    near_cert, near_key = certificate("near", days=20)
    tls.validate(near_cert, near_key, "firedash.example.org", warning_days=30)
    assert "warning window" in capsys.readouterr().err


@pytest.mark.parametrize(
    "dns,local,success",
    [
        (["8.8.8.8"], ["8.8.8.8"], True),
        (["8.8.8.8", "2001:4860:4860::8888"], ["8.8.8.8"], False),
        (["9.9.9.9"], ["8.8.8.8"], False),
        (["127.0.0.1"], ["127.0.0.1"], False),
        ([], [], False),
    ],
)
def test_dns_all_a_aaaa_must_match_interfaces(monkeypatch, dns, local, success):
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", (ip, 80)) for ip in dns]
    )
    monkeypatch.setattr(
        tls,
        "run",
        lambda args: json.dumps([{"addr_info": [{"local": ip} for ip in local]}]).encode(),
    )
    if success:
        assert tls.dns_addresses("firedash.example.org") == {ipaddress.ip_address(ip) for ip in dns}
    else:
        with pytest.raises(tls.TLSError, match="DNS"):
            tls.dns_addresses("firedash.example.org")


@pytest.mark.parametrize(
    "auth,extra",
    [
        ("dns-netcup", "dns_netcup_credentials = /private/unchanged\n"),
        ("webroot", "deploy_hook = hostile\n"),
        ("webroot", "installer = nginx\n"),
        ("webroot", "server = https://other.invalid\n"),
    ],
)
def test_foreign_or_modified_lineage_is_never_adopted(tree, certificate, auth, extra):
    put_lineage(certificate(), authenticator=auth, extra=extra)
    before = {p: p.read_bytes() for p in (tls.ETC / "acme").rglob("*") if p.is_file()}
    with pytest.raises(tls.TLSError):
        tls.check_lineage()
    assert all(path.read_bytes() == contents for path, contents in before.items())


def test_missing_certbot_and_renewal_config_fail(tree, monkeypatch):
    monkeypatch.setattr(tls, "CERTBOT", str(tls.ETC / "missing"))
    with pytest.raises(tls.TLSError, match="Certbot missing"):
        tls.certbot_args()
    with pytest.raises(tls.TLSError, match="configuration missing"):
        tls.check_lineage()


def test_manual_and_external_dns01_are_read_only(tree, certificate, openssl, capsys):
    pair = certificate()
    external = tls.ETC / "netcup-renewal.conf"
    external.write_text("authenticator = dns-netcup\ndns_netcup_credentials = /root/private\n")
    before = external.read_bytes()
    tree.update(
        FIREDASH_TLS_MODE="manual",
        FIREDASH_TLS_CERT_PATH=str(pair[0]),
        FIREDASH_TLS_KEY_PATH=str(pair[1]),
    )
    tls.prepare(tree)
    assert external.read_bytes() == before
    assert not (tls.ETC / "acme").exists()
    assert "externally managed" in capsys.readouterr().out


@LINUX
@pytest.mark.parametrize("failure", ["dns", "port", "acme", "interrupt", None])
def test_first_install_bootstrap_retry_and_activation(
    tree, certificate, openssl, monkeypatch, failure
):
    pair = certificate()
    validate_run = tls.run
    calls = []

    def fake(args, **kwargs):
        calls.append(args)
        if args[0] == "openssl":
            return validate_run(args, **kwargs)
        if args[0] == "curl":
            if failure == "port":
                raise tls.TLSError("challenge unreachable")
            return b"firedash-acme-probe\n200"
        if args[0] == tls.CERTBOT:
            assert "certonly" in args and "--webroot" in args
            if failure in {"acme", "interrupt"}:
                raise tls.TLSError("staging rate/network/interruption fixture")
            put_lineage(pair)
        return b""

    monkeypatch.setattr(tls, "run", fake)

    def bootstrap(text):
        tls.SITE.parent.mkdir(parents=True, exist_ok=True)
        tls.SITE.write_text(text)

    monkeypatch.setattr(tls, "nginx_apply", bootstrap)

    def dns(host):
        if failure == "dns":
            raise tls.TLSError("incorrect DNS")
        return {ipaddress.ip_address("8.8.8.8")}

    monkeypatch.setattr(tls, "dns_addresses", dns)
    monkeypatch.setattr(
        tls,
        "secure_directory",
        lambda path, permissions: path.mkdir(parents=True, mode=permissions, exist_ok=True),
    )
    if failure:
        with pytest.raises(tls.TLSError):
            tls.prepare(tree)
        assert not tls.paths()[0].exists()
        assert not any(c[:2] == ["systemctl", "reload"] for c in calls)
        failure = None
    tls.prepare(tree)
    assert tls.paths()[0].read_bytes() == pair[0].read_bytes()
    assert "listen 443" not in tls.SITE.read_text()
    assert "location / { return 503; }" in tls.SITE.read_text()
    assert not list((tls.WEBROOT / ".well-known/acme-challenge").iterdir())
    final = (ROOT / "deploy/nginx/fire-backend.conf").read_text()
    final = (
        final.replace("__SERVER_NAME__", "firedash.example.org")
        .replace("__TLS_CERT_PATH__", str(tls.paths()[0]))
        .replace("__TLS_KEY_PATH__", str(tls.paths()[1]))
    )
    tls.nginx_apply(final)
    assert "listen 443 ssl" in tls.SITE.read_text()
    assert "location / {\n        return 301" in tls.SITE.read_text()


@LINUX
@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (None, None),
        ("not-ready", r"readiness timed out.*HTTP 404"),
        ("timeout", r"readiness timed out.*request timed out"),
        ("denied", r"local challenge probe.*HTTP 403"),
        ("wrong-body", r"unexpected content \(HTTP 200\)"),
        ("reload", r"Nginx reload failed"),
    ],
)
def test_http01_waits_for_reload_readiness_on_each_address(tree, monkeypatch, failure, message):
    ipv4 = ipaddress.ip_address("8.8.8.8")
    ipv6 = ipaddress.ip_address("2001:4860:4860::8888")
    challenge = tls.WEBROOT / ".well-known/acme-challenge"
    now = 0.0
    requests = []
    issued = []
    reloaded = False

    def sleep(seconds):
        nonlocal now
        assert 0 < seconds <= tls.HTTP01_RETRY_INTERVAL
        now += seconds

    monkeypatch.setattr(tls, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(tls, "HTTP01_READINESS_TIMEOUT", 1.0)
    monkeypatch.setattr(tls, "HTTP01_ATTEMPT_TIMEOUT", 0.5)
    monkeypatch.setattr(tls, "dns_addresses", lambda host: {ipv4, ipv6})
    monkeypatch.setattr(tls.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    monkeypatch.setattr(
        tls,
        "secure_directory",
        lambda path, permissions: path.mkdir(parents=True, mode=permissions, exist_ok=True),
    )
    for action in ("check_lineage", "deploy", "validate"):
        monkeypatch.setattr(tls, action, lambda *a, **k: None)

    def command(args, **kwargs):
        nonlocal now, reloaded
        if args == ["nginx", "-t"]:
            return b""
        if args == ["systemctl", "reload", "nginx"]:
            if not reloaded:
                # The probe is already in place when systemd signals Nginx.
                (probe,) = challenge.iterdir()
                assert probe.read_bytes() == tls.HTTP01_PROBE_BODY
            reloaded = True
            if failure == "reload":
                raise tls.TLSCommandError("synthetic private output", 1)
            return b""
        if args[0] == tls.CERTBOT:
            assert not list(challenge.iterdir())
            issued.append(args)
            return b""
        assert args[0] == "curl" and reloaded
        assert 0 < kwargs["timeout"] <= min(0.5, 1.0 - now)
        (probe,) = challenge.iterdir()
        assert args[-1].endswith(f"/.well-known/acme-challenge/{probe.name}")
        address = args[args.index("--resolve") + 1]
        requests.append(address)
        if address.endswith(str(ipv4)):
            if now == 0:
                raise tls.TLSCommandError("synthetic connection failure", 7)
            return probe.read_bytes() + b"\n200"
        assert address == f"firedash.example.org:80:[{ipv6}]"
        if failure == "timeout":
            now += kwargs["timeout"]
            raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])
        if failure == "denied":
            return b"private response\n403"
        if failure == "wrong-body":
            return b"private response\n200"
        if failure == "not-ready" or now == 0:
            return b"old Nginx worker\n404"
        return probe.read_bytes() + b"\n200"

    monkeypatch.setattr(tls, "run", command)
    if message:
        with pytest.raises(tls.TLSError, match=message) as error:
            tls.prepare(tree)
        assert "private" not in str(error.value)
        assert issued == []
        if failure == "not-ready":
            assert now == 1.0
            assert requests.count(f"firedash.example.org:80:[{ipv6}]") == 4
        elif failure == "timeout":
            assert now == 1.0
            assert requests.count(f"firedash.example.org:80:[{ipv6}]") == 2
        else:
            assert now == 0
    else:
        tls.prepare(tree)
        assert len(issued) == 1
        assert (
            requests == [f"firedash.example.org:80:{ipv4}", f"firedash.example.org:80:[{ipv6}]"] * 2
        )
        assert now == tls.HTTP01_RETRY_INTERVAL
    assert not list(challenge.iterdir())


@LINUX
@pytest.mark.parametrize("bad_command", [None, "nginx", "systemctl"])
def test_verified_copy_activation_rolls_back(tree, certificate, openssl, monkeypatch, bad_command):
    old = certificate("old")
    put_lineage(old)
    tls.deploy(tree, reload=False)
    previous = os.readlink(tls.ETC / "tls/current")
    new = certificate("new")
    put_lineage(new)
    validate_run = tls.run
    calls = []

    def fake(args, **kwargs):
        if args[0] == "openssl":
            return validate_run(args, **kwargs)
        calls.append(args)
        if args[0] == bad_command:
            raise tls.TLSError("failed validation/reload")
        return b""

    monkeypatch.setattr(tls, "run", fake)
    if bad_command:
        with pytest.raises(tls.TLSError):
            tls.deploy(tree)
        assert os.readlink(tls.ETC / "tls/current") == previous
        if bad_command == "nginx":
            assert not any(c[:2] == ["systemctl", "reload"] for c in calls)
    else:
        tls.deploy(tree)
        assert tls.paths()[0].read_bytes() == new[0].read_bytes()
        assert (tls.ETC / "tls/current/privkey.pem").stat().st_mode & 0o077 == 0


def test_failed_renewal_never_deploys_or_touches_application(
    tree, certificate, openssl, monkeypatch
):
    put_lineage(certificate())
    verify = tls.run
    calls = []

    def failed(args, **kwargs):
        if args[0] == "openssl":
            return verify(args, **kwargs)
        calls.append(args)
        raise tls.TLSError("network failure")

    monkeypatch.setattr(tls, "run", failed)
    monkeypatch.setattr(
        tls, "deploy", lambda *a, **k: pytest.fail("must not deploy failed renewal")
    )
    with pytest.raises(tls.TLSError):
        tls.renew(tree)
    assert len(calls) == 1
    assert calls[0][calls[0].index("--cert-name") + 1] == "firedash"
    assert "--no-directory-hooks" in calls[0]
    assert not any("gunicorn" in arg or "manage.py" in arg for arg in calls[0])


def test_dry_run_is_scoped_and_never_runs_deploy_hook(tree, certificate, openssl, monkeypatch):
    put_lineage(certificate())
    calls = []
    verify = tls.run
    monkeypatch.setattr(
        tls, "run", lambda args: verify(args) if args[0] == "openssl" else calls.append(args)
    )
    monkeypatch.setattr(tls, "deploy", lambda *a, **k: pytest.fail("dry run must not deploy"))
    tls.dry_run(tree)
    assert len(calls) == 1 and "--dry-run" in calls[0]
    assert "--cert-name" in calls[0] and "firedash" in calls[0]
    assert "--deploy-hook" not in calls[0] and "--run-deploy-hooks" not in calls[0]


@pytest.mark.parametrize("upload_override", [None, "536870912"])
def test_final_https_render_and_activation_marker(
    tree, certificate, openssl, monkeypatch, upload_override
):
    pair = certificate()
    tls.paths()[0].parent.mkdir(parents=True)
    for source, destination in zip(pair, tls.paths(), strict=True):
        shutil.copyfile(source, destination)
    monkeypatch.setattr(tls.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(tls.sys, "argv", ["tls.py", "nginx"])
    monkeypatch.setattr(tls, "settings", lambda: tree)
    rendered: list[str] = []
    monkeypatch.setattr(tls, "nginx_apply", rendered.append)
    if upload_override:
        (tls.ETC / "overrides.env").write_text(f"MAX_INGEST_UPLOAD_BYTES={upload_override}\n")
    tls.main()
    expected = (ROOT / "deploy/nginx/fire-backend.conf").read_text()
    expected = (
        expected.replace(
            "server_name __SERVER_NAME__;",
            "server_name firedash.example.org;\n"
            '    if ($host !~ "^(?:firedash[.]example[.]org)$") { return 421; }',
        )
        .replace("__TLS_CERT_PATH__", tree["FIREDASH_TLS_CERT_PATH"])
        .replace("__TLS_KEY_PATH__", tree["FIREDASH_TLS_KEY_PATH"])
    )
    if upload_override:
        expected = expected.replace("client_max_body_size 300m;", "client_max_body_size 600m;")
    assert rendered == [expected]
    assert (tls.ETC / "tls/deployed").read_text() == hashlib.sha256(
        pair[0].read_bytes() + pair[1].read_bytes()
    ).hexdigest()


@LINUX
def test_timer_and_installer_share_exclusive_lock(tree):
    with tls.renewal_lock():
        with pytest.raises(BlockingIOError), tls.renewal_lock():
            pytest.fail("concurrent renewal entered installer critical section")
    with tls.renewal_lock():
        pass


def test_command_errors_suppress_child_output(monkeypatch, capsys):
    class Process:
        returncode = 1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def communicate(self, **kwargs):
            return b"private-value", b"private-value"

    monkeypatch.setattr(tls.subprocess, "Popen", lambda *a, **k: Process())
    with pytest.raises(tls.TLSError) as error:
        tls.run(["fixture"])
    assert "private-value" not in str(error.value) + capsys.readouterr().out


def test_timed_out_certbot_kills_hook_session_before_unlock(monkeypatch):
    calls: list[object] = []
    monkeypatch.setattr(tls.signal, "SIGKILL", 9, raising=False)

    class Process:
        pid = 12345

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def communicate(self, **kwargs):
            raise subprocess.TimeoutExpired("fixture-certbot", 2400)

        def wait(self):
            calls.append("wait")

    def spawn(args, **kwargs):
        assert kwargs["start_new_session"] is True
        assert set(kwargs["env"]) == {"PATH", "HOME", "LANG", "LC_ALL"}
        assert "PYTHONPATH" not in kwargs["env"]
        assert "NETCUP_API_PASSWORD" not in kwargs["env"]
        return Process()

    monkeypatch.setattr(tls.subprocess, "Popen", spawn)
    monkeypatch.setattr(
        tls,
        "os",
        SimpleNamespace(name="posix", killpg=lambda pid, signal: calls.append((pid, signal))),
    )
    with pytest.raises(subprocess.TimeoutExpired):
        tls.run(["fixture-certbot"])
    assert calls == [(12345, tls.signal.SIGKILL), "wait"]


def test_unit_is_narrow_and_does_not_load_runtime_secrets():
    text = (ROOT / "deploy/systemd/fire-tls-renew.service").read_text()
    assert "ProtectSystem=strict" in text and "UMask=0077" in text
    assert "EnvironmentFile" not in text and "LoadCredential" not in text
    assert "manage.py" not in text and "fire-backend.service" not in text
    assert "RandomizedDelaySec=1h" in (ROOT / "deploy/systemd/fire-tls-renew.timer").read_text()
    # Backup errors must not propagate through a required/ordered dependency.
    assert "Requires=" not in text and "BindsTo=" not in text
    assert "ExecStartPost=" not in text and "tls_backup.py" not in text
    backup_unit = (ROOT / "deploy/systemd/fire-tls-backup.service").read_text()
    assert "ConditionPathExists=/etc/fire-backend/tls-backup.conf" in backup_unit


@pytest.fixture
def dns_tree(tree, tmp_path, monkeypatch):
    external = tmp_path / "external-letsencrypt"
    original_root = tls.acme_root
    monkeypatch.setattr(
        tls,
        "acme_root",
        lambda values=None: external if tls.adopted(values) else original_root(values),
    )
    tree.update(
        FIREDASH_TLS_MODE="letsencrypt-dns01",
        FIREDASH_TLS_ADOPT_DNS01="yes",
        FIREDASH_TLS_LINEAGE="firedash.example.org",
    )
    tree["FIREDASH_TLS_CERT_PATH"] = str(tls.lineage(tree) / "fullchain.pem")
    tree["FIREDASH_TLS_KEY_PATH"] = str(tls.lineage(tree) / "privkey.pem")
    credentials = tmp_path / "protected-netcup.ini"
    credentials.write_text("synthetic-never-log-this-password")
    credentials.chmod(0o600)
    tree["FIREDASH_TLS_DNS_CREDENTIALS"] = str(credentials)
    monkeypatch.setattr(
        tls,
        "protected_dns_credentials",
        lambda path: tls.require(
            path == credentials and path.read_text() == "synthetic-never-log-this-password",
            "credential changed",
        ),
    )
    monkeypatch.setattr(
        tls,
        "secure_directory",
        lambda path, permissions: path.mkdir(parents=True, mode=permissions, exist_ok=True),
    )
    monkeypatch.setattr(
        tls, "dns_addresses", lambda *a: pytest.fail("CGNAT must not check public addresses")
    )
    monkeypatch.setattr(
        tls, "nginx_apply", lambda *a: pytest.fail("adoption must not replace Nginx site")
    )
    return tree


def dns_lineage(values, pair, *, links=False, version=1):
    source = tls.lineage(values)
    source.mkdir(parents=True, exist_ok=True)
    archive = tls.acme_root(values) / "archive" / tls.cert_name(values)
    archive.mkdir(parents=True, exist_ok=True)
    for name in ("cert.pem", "chain.pem", "fullchain.pem", "privkey.pem"):
        contents = pair[1 if name == "privkey.pem" else 0].read_bytes()
        if links:
            target = archive / name.replace(".pem", f"{version}.pem")
            target.write_bytes(contents)
            if name == "privkey.pem":
                target.chmod(0o600)
            (source / name).unlink(missing_ok=True)
            (source / name).symlink_to(os.path.relpath(target, source))
        else:
            (source / name).write_bytes(contents)
    renewal = tls.acme_root(values) / "renewal"
    renewal.mkdir(parents=True, exist_ok=True)
    (renewal / (tls.cert_name(values) + ".conf")).write_text(
        f"[renewalparams]\nauthenticator = {tls.dns_auth.authenticator(values)}\n"
        f"server = {tls.SERVER}\n"
        f"{tls.dns_auth.credential_parameter(values)} = {values['FIREDASH_TLS_DNS_CREDENTIALS']}\n"
        "dns_netcup_propagation_seconds = 900\n"
    )


def configure_multi(values, monkeypatch, provider="cloudflare"):
    values.update(
        FIREDASH_TLS_DNS_BACKEND="certbot-multi",
        FIREDASH_TLS_DNS_PROVIDER=provider,
        FIREDASH_TLS_DNS_PLUGIN_APPROVED="yes",
    )
    credentials = Path(values["FIREDASH_TLS_DNS_CREDENTIALS"])
    credentials.write_text(
        f"dns_multi_provider = {provider}\n{provider.upper()}_API_TOKEN = synthetic-secret\n"
    )
    monkeypatch.setattr(
        tls,
        "protected_dns_credentials",
        lambda path: tls.require(path == credentials, "credential changed"),
    )
    Path(tls.CERTBOT).with_name("python").touch()


@pytest.mark.parametrize("provider", ["netcup", "cloudflare"])
@pytest.mark.parametrize("failure", [None, "authentication", "propagation", "acme"])
def test_multi_fresh_issuance_retry_and_no_inbound_checks(
    dns_tree, certificate, openssl, monkeypatch, provider, failure, capsys
):
    dns_tree["FIREDASH_TLS_ADOPT_DNS01"] = "no"
    dns_tree["FIREDASH_TLS_CERT_PATH"], dns_tree["FIREDASH_TLS_KEY_PATH"] = map(str, tls.paths())
    configure_multi(dns_tree, monkeypatch, provider)
    pair = certificate()
    original = tls.run
    calls = []

    def fake(args, **kwargs):
        if args[0] == "openssl":
            return original(args, **kwargs)
        if "plugins" in args:
            return b"* dns-multi\n"
        if "-I" in args:
            return b"5.7.0\n5.6.0\n"
        calls.append(args)
        assert "certonly" in args and "dns-multi" in args
        assert (
            args[args.index("--dns-multi-credentials") + 1]
            == dns_tree["FIREDASH_TLS_DNS_CREDENTIALS"]
        )
        assert "synthetic-secret" not in " ".join(args)
        if failure:
            raise tls.TLSError("sanitized " + failure + " failure")
        dns_lineage(dns_tree, pair)
        return b""

    def deploy(values, **kwargs):
        tls.paths()[0].parent.mkdir(parents=True, exist_ok=True)
        for target, source in zip(tls.paths(), pair, strict=True):
            target.write_bytes(source.read_bytes())

    monkeypatch.setattr(tls, "run", fake)
    monkeypatch.setattr(tls, "deploy", deploy)
    if failure:
        with pytest.raises(tls.TLSError, match="sanitized"):
            tls.prepare(dns_tree)
        assert not tls.paths()[0].exists()
        failure = None
    tls.prepare(dns_tree)
    assert tls.paths()[0].read_bytes() == pair[0].read_bytes()
    assert not tls.WEBROOT.exists()
    assert len(calls) in {1, 2}
    output = capsys.readouterr()
    assert "synthetic-secret" not in output.out + output.err


@pytest.mark.parametrize("auth", ["dns-netcup", "dns-cloudflare", "dns-multi"])
def test_generic_existing_adoption_preserves_lineage_and_unrelated_files(
    dns_tree, certificate, openssl, monkeypatch, auth
):
    if auth == "dns-multi":
        configure_multi(dns_tree, monkeypatch)
    dns_tree.update(
        FIREDASH_TLS_DNS_BACKEND="certbot-existing",
        FIREDASH_TLS_DNS_AUTHENTICATOR=auth,
        FIREDASH_TLS_DNS_PLUGIN_APPROVED="yes",
    )
    dns_lineage(dns_tree, certificate())
    unrelated = tls.acme_root(dns_tree) / "renewal/other.example.conf"
    unrelated.write_text("untouched foreign certificate bookkeeping")
    before = {
        p: (p.read_bytes(), p.stat().st_mtime_ns)
        for p in tls.acme_root(dns_tree).rglob("*")
        if p.is_file()
    }
    original = tls.run

    def fake(args, **kwargs):
        if args[0] == "openssl":
            return original(args, **kwargs)
        if "-I" in args:
            return b"5.7.0\n5.6.0\n"
        assert "plugins" in args, "healthy adoption must never issue or renew"
        return auth.encode()

    monkeypatch.setattr(tls, "run", fake)
    tls.prepare(dns_tree)
    tls.prepare(dns_tree)
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == value for p, value in before.items())


@pytest.mark.parametrize(
    "changes",
    [
        {"FIREDASH_TLS_DNS_PROVIDER": "exec"},
        {"FIREDASH_TLS_DNS_PROVIDER": "httpreq"},
        {"FIREDASH_TLS_DNS_PROVIDER": "manual"},
        {"FIREDASH_TLS_DNS_PROVIDER": "cloudflare;exec"},
        {"FIREDASH_TLS_DNS_PROVIDER": "unreviewedprovider"},
        {"FIREDASH_TLS_DNS_PLUGIN_APPROVED": "no"},
        {"FIREDASH_TLS_DNS_PROPAGATION_SECONDS": "0"},
        {"FIREDASH_TLS_DNS_PROPAGATION_SECONDS": "1801"},
        {"FIREDASH_TLS_DNS_BACKEND": "certbot-native"},
    ],
)
def test_multi_rejects_invalid_or_unsafe_adapter_settings(dns_tree, monkeypatch, changes):
    configure_multi(dns_tree, monkeypatch)
    dns_tree["FIREDASH_TLS_ADOPT_DNS01"] = "no"
    dns_tree.update(changes)
    with pytest.raises(tls.TLSError):
        tls.dns_auth.validate(dns_tree, tls.require)


@pytest.mark.parametrize(
    "contents",
    [
        "dns_multi_provider = netcup\nNETCUP_API_KEY = secret\n",
        "dns_multi_provider = cloudflare\nEXEC_PATH = /evil\n",
        "dns_multi_provider = cloudflare\nCLOUDFLARE_API_TOKEN_FILE = /private\n",
        "dns_multi_provider = cloudflare\nCLOUDFLARE_API_TOKEN = a\nCLOUDFLARE_API_TOKEN = b\n",
        "dns_multi_provider = cloudflare\n",
    ],
)
def test_multi_rejects_credential_indirection_and_provider_mismatch(
    dns_tree, monkeypatch, contents
):
    configure_multi(dns_tree, monkeypatch)
    path = Path(dns_tree["FIREDASH_TLS_DNS_CREDENTIALS"])
    path.write_text(contents)
    with pytest.raises(tls.TLSError):
        tls.dns_auth.multi_credentials(path, dns_tree, tls.require)


@pytest.mark.parametrize(
    "output", [b"dns-multi-evil", b"dns-netcup", b"", b"description mentions dns-multi only"]
)
def test_multi_plugin_exact_match(dns_tree, monkeypatch, output):
    configure_multi(dns_tree, monkeypatch)
    dns_tree["FIREDASH_TLS_ADOPT_DNS01"] = "no"
    with pytest.raises(tls.TLSError, match="plugin missing"):
        tls.dns_auth.check_plugin(dns_tree, [tls.CERTBOT], lambda args: output, tls.require)


@pytest.mark.parametrize("versions", [b"5.8.0\n5.6.0\n", b"5.7.0\n5.5.0\n"])
def test_multi_version_mismatch_fails_before_issuance(dns_tree, monkeypatch, versions):
    configure_multi(dns_tree, monkeypatch)
    dns_tree["FIREDASH_TLS_ADOPT_DNS01"] = "no"
    with pytest.raises(tls.TLSError, match="version mismatch"):
        tls.dns_auth.check_plugin(
            dns_tree,
            [tls.CERTBOT],
            lambda args: b"dns-multi" if "plugins" in args else versions,
            tls.require,
        )


def test_legacy_backend_cannot_authorize_new_issuance(dns_tree):
    with pytest.raises(tls.TLSError, match="explicit DNS backend"):
        tls.prepare(dns_tree)


@pytest.mark.parametrize(
    "defect", ["hook", "authenticator", "server", "approval", "adoption", "missing-plugin"]
)
def test_generic_adoption_rejects_unapproved_lineage_before_mutation(
    dns_tree, certificate, monkeypatch, defect
):
    dns_tree.update(
        FIREDASH_TLS_DNS_BACKEND="certbot-existing",
        FIREDASH_TLS_DNS_AUTHENTICATOR="dns-cloudflare",
        FIREDASH_TLS_DNS_PLUGIN_APPROVED="yes",
    )
    dns_lineage(dns_tree, certificate())
    path = tls.acme_root(dns_tree) / "renewal" / (tls.cert_name(dns_tree) + ".conf")
    if defect == "hook":
        path.write_text(path.read_text() + "manual_auth_hook = /unreviewed/program\n")
    elif defect == "authenticator":
        path.write_text(path.read_text().replace("dns-cloudflare", "manual"))
    elif defect == "server":
        path.write_text(path.read_text().replace(tls.SERVER, "https://unreviewed.invalid"))
    elif defect == "approval":
        dns_tree["FIREDASH_TLS_DNS_PLUGIN_APPROVED"] = "no"
    elif defect == "adoption":
        dns_tree["FIREDASH_TLS_ADOPT_DNS01"] = "no"
    before = path.read_bytes()
    monkeypatch.setattr(
        tls, "run", lambda args: b"" if defect == "missing-plugin" else b"dns-cloudflare"
    )
    with pytest.raises(tls.TLSError):
        tls.prepare(dns_tree)
    assert path.read_bytes() == before


@pytest.mark.parametrize("missing", [True, False])
def test_multi_requires_private_credentials_before_issuance(dns_tree, monkeypatch, missing):
    configure_multi(dns_tree, monkeypatch)
    monkeypatch.setattr(tls, "protected_dns_credentials", PROTECT_DNS_CREDENTIALS)
    path = Path(dns_tree["FIREDASH_TLS_DNS_CREDENTIALS"])
    if missing:
        path.unlink()
    else:
        path.chmod(0o666)
    with pytest.raises((OSError, tls.TLSError)):
        tls.dns_auth.issuance_args(dns_tree, tls.protected_dns_credentials, tls.require)


@pytest.mark.parametrize("uid,permissions", [(1, 0o644), (0, 0o666)])
def test_acme_executable_and_ini_reject_unprotected_metadata(uid, permissions):
    class MetadataPath:
        parents = ()

        def resolve(self, **kwargs):
            return self

        def stat(self):
            return SimpleNamespace(st_mode=stat.S_IFREG | permissions, st_uid=uid)

    with pytest.raises(tls.TLSError, match="protected root-owned"):
        tls.protected_acme_file(MetadataPath())


@pytest.mark.parametrize(
    "diagnostic,category",
    [
        (b"authentication failed synthetic-secret", "DNS provider authentication"),
        (b"incorrect TXT record synthetic-secret", "DNS propagation/validation"),
        (b"HTTP forbidden synthetic-secret", "ACME issuance/renewal"),
        (b"permission denied synthetic-secret", "ACME issuance/renewal"),
    ],
)
def test_sanitized_acme_failure_categories(monkeypatch, capsys, diagnostic, category):
    class Process:
        returncode = 1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def communicate(self, **kwargs):
            return b"", diagnostic

    monkeypatch.setattr(tls.subprocess, "Popen", lambda *a, **k: Process())
    with pytest.raises(tls.TLSError, match=category) as error:
        tls.run(["certbot", "renew", "--cert-name", "fixture"])
    output = capsys.readouterr()
    assert "synthetic-secret" not in str(error.value) + output.out + output.err


def test_cgnat_adoption_preserves_all_certificate_account_and_credential_bytes(
    dns_tree, certificate, openssl, monkeypatch, capsys
):
    dns_lineage(dns_tree, certificate())
    account = tls.acme_root(dns_tree) / "account-fixture"
    account.write_text("synthetic-account-state")
    before = {p: p.read_bytes() for p in tls.acme_root(dns_tree).rglob("*") if p.is_file()}
    original = tls.run
    calls = []

    def fake(args, **kwargs):
        if args[0] == "openssl":
            return original(args, **kwargs)
        calls.append(args)
        assert "plugins" in args, "healthy adoption must never renew or issue"
        return b"dns-netcup"

    monkeypatch.setattr(tls, "run", fake)
    tls.prepare(dns_tree)
    tls.prepare(dns_tree)
    assert all(path.read_bytes() == value for path, value in before.items())
    assert not tls.WEBROOT.exists()
    assert len(calls) == 2
    output = capsys.readouterr()
    assert "synthetic-never-log-this-password" not in output.out + output.err


def test_cgnat_expired_certificate_recovers_without_inbound_checks(
    dns_tree, certificate, openssl, monkeypatch
):
    dns_lineage(dns_tree, certificate("expired", days=-1))
    replacement = certificate("replacement")
    original = tls.run
    monkeypatch.setattr(
        tls,
        "run",
        lambda args, **kwargs: b"dns-netcup" if "plugins" in args else original(args, **kwargs),
    )
    calls = []

    def renewal(values, **kwargs):
        calls.append(kwargs)
        dns_lineage(values, replacement)

    monkeypatch.setattr(tls, "renew", renewal)
    tls.prepare(dns_tree)
    assert calls == [{"use_hook": False}]
    assert Path(dns_tree["FIREDASH_TLS_CERT_PATH"]).read_bytes() == replacement[0].read_bytes()


@pytest.mark.parametrize("backup_state", ["absent", "invalid"])
def test_repeated_dns_renewal_not_due_never_reloads_or_changes_files(
    dns_tree, certificate, openssl, monkeypatch, backup_state
):
    # Unavailable/misconfigured optional backup state is not a renewal dependency.
    backup_config = tls.ETC / "tls-backup.conf"
    if backup_state == "invalid":
        backup_config.write_text("invalid optional repository configuration")
    dns_lineage(dns_tree, certificate())
    (tls.ETC / "tls").mkdir()
    (tls.ETC / "tls/dns-deployed").write_text(tls.certificate_identity(dns_tree))
    monkeypatch.setattr(tls, "dns_snapshot", lambda values: None)
    original = tls.run
    calls = []

    def fake(args, **kwargs):
        if args[0] == "openssl":
            return original(args, **kwargs)
        if "plugins" in args:
            return b"dns-netcup"
        calls.append(args)
        assert "renew" in args
        return b""

    monkeypatch.setattr(tls, "run", fake)
    before = {
        p: (p.read_bytes(), p.stat().st_mtime_ns)
        for p in tls.acme_root(dns_tree).rglob("*")
        if p.is_file()
    }
    tls.renew(dns_tree)
    tls.renew(dns_tree)
    assert len(calls) == 2
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == value for p, value in before.items())
    if backup_state == "invalid":
        assert backup_config.read_text() == "invalid optional repository configuration"
    else:
        assert not backup_config.exists()


@pytest.mark.parametrize(
    "status,allowed",
    [(b"static", True), (b"disabled", True), (b"enabled", False), (b"active", False)],
)
def test_dns_adoption_scheduler_conflicts_fail_closed(tree, monkeypatch, status, allowed):
    tree["FIREDASH_TLS_ADOPT_DNS01"] = "yes"
    monkeypatch.setattr(
        tls.subprocess,
        "run",
        lambda *a, **k: type("Result", (), {"returncode": 0, "stdout": status})(),
    )
    monkeypatch.setattr(tls, "run", lambda args: b"")
    # Only scheduling discovery is mocked; production conflict policy executes.
    monkeypatch.setattr(tls.Path, "rglob", lambda *a, **k: iter(()))
    existing = Path.exists
    monkeypatch.setattr(
        tls.Path, "exists", lambda path: False if str(path) == "/etc/crontab" else existing(path)
    )
    if allowed:
        CHECK_SCHEDULES(tree)
    else:
        with pytest.raises(tls.TLSError, match="competing"):
            CHECK_SCHEDULES(tree)


@pytest.mark.parametrize(
    "uid,gid,permissions,kind",
    [
        (0, 0, 0o644, stat.S_IFREG),
        (1, 0, 0o600, stat.S_IFREG),
        (0, 1, 0o600, stat.S_IFREG),
        (0, 0, 0o600, stat.S_IFLNK),
    ],
)
def test_dns_credential_metadata_rejects_exposure_without_reading_contents(
    uid, gid, permissions, kind
):
    class MetadataPath:
        parents = ()

        def is_absolute(self):
            return True

        def lstat(self):
            return SimpleNamespace(st_mode=kind | permissions, st_uid=uid, st_gid=gid)

    with pytest.raises(tls.TLSError, match="root:root 0600"):
        tls.protected_dns_credentials(MetadataPath())


@pytest.mark.parametrize(
    "contents,permissions", [(b"broken-hook", 0o644), (b"approved-hook", 0o666)]
)
def test_broken_or_writable_hook_is_rejected(contents, permissions):
    class HookPath:
        def lstat(self):
            return SimpleNamespace(st_mode=stat.S_IFREG | permissions, st_uid=0, st_gid=0)

        def read_bytes(self):
            return contents

    with pytest.raises(tls.TLSError):
        tls.verify_owned_file(HookPath(), b"approved-hook")


@LINUX
@pytest.mark.parametrize("failure", [None, "challenge", "mismatch", "nginx", "interrupt"])
def test_dns01_renewal_and_rollback_preserve_authentication(
    dns_tree, certificate, openssl, monkeypatch, failure
):
    dns_lineage(dns_tree, certificate("old"), links=True)
    renewal = tls.acme_root(dns_tree) / "renewal" / (tls.cert_name(dns_tree) + ".conf")
    original_configuration = renewal.read_bytes()
    before = {p.name: os.readlink(p) for p in tls.lineage(dns_tree).iterdir()}
    tls.ETC.joinpath("tls").mkdir()
    next_pair = certificate("next")
    original = tls.run
    calls = []

    def fake(args, **kwargs):
        if args[0] == "openssl":
            return original(args, **kwargs)
        calls.append(args)
        if "plugins" in args:
            return b"dns-netcup"
        if "renew" in args:
            assert args[args.index("--cert-name") + 1] == "firedash.example.org"
            assert "--webroot-path" not in args and "--authenticator" not in args
            if failure == "challenge":
                raise tls.TLSError("failed DNS challenge")
            dns_lineage(dns_tree, next_pair, links=True, version=2)
            if failure == "mismatch":
                (tls.lineage(dns_tree) / "privkey.pem").unlink()
                (tls.lineage(dns_tree) / "privkey.pem").symlink_to(
                    "../../archive/firedash.example.org/privkey1.pem"
                )
            if failure == "interrupt":
                raise InterruptedError("interrupted renewal")
        if args[0] == "nginx" and failure == "nginx":
            raise tls.TLSError("invalid nginx")
        return b""

    monkeypatch.setattr(tls, "run", fake)
    if failure:
        with pytest.raises((tls.TLSError, InterruptedError)):
            tls.renew(dns_tree)
        assert {p.name: os.readlink(p) for p in tls.lineage(dns_tree).iterdir()} == before
        # Reload the old generation even if a candidate reload was interrupted.
        if failure == "nginx":
            assert not any(c[:2] == ["systemctl", "reload"] for c in calls)
            assert (tls.ETC / "tls/dns-recovery.json").exists()
        else:
            assert calls[-1] == ["systemctl", "reload", "nginx"]
    else:
        tls.renew(dns_tree)
        assert Path(dns_tree["FIREDASH_TLS_CERT_PATH"]).read_bytes() == next_pair[0].read_bytes()
        assert calls[-1] == ["systemctl", "reload", "nginx"]
    assert renewal.read_bytes() == original_configuration


@LINUX
@pytest.mark.parametrize("provider", ["netcup", "cloudflare"])
def test_fresh_dns01_uses_no_public_address_or_inbound_probe(
    dns_tree, certificate, openssl, monkeypatch, provider
):
    dns_tree["FIREDASH_TLS_ADOPT_DNS01"] = "no"
    configure_multi(dns_tree, monkeypatch, provider)
    dns_tree["FIREDASH_TLS_CERT_PATH"], dns_tree["FIREDASH_TLS_KEY_PATH"] = map(str, tls.paths())
    pair = certificate()
    original = tls.run

    def fake(args, **kwargs):
        if args[0] == "openssl":
            return original(args, **kwargs)
        if "plugins" in args:
            return b"dns-multi"
        if "-I" in args:
            return b"5.7.0\n5.6.0\n"
        assert "certonly" in args and "dns-multi" in args
        assert "--webroot" not in args
        dns_lineage(dns_tree, pair)
        return b""

    monkeypatch.setattr(tls, "run", fake)
    tls.prepare(dns_tree)
    assert tls.paths()[0].read_bytes() == pair[0].read_bytes()
    assert not tls.WEBROOT.exists()


def _isolated_nginx_routing_config(text, *, port, https_port, access_log):
    # Preserve listener options (especially default_server) from the real template.
    text = re.sub(
        r"(?m)^([ \t]*)listen (80|443)([^;\r\n]*);",
        lambda match: (
            f"{match[1]}listen 127.0.0.1:{port if match[2] == '80' else https_port}{match[3]};"
        ),
        text,
    )
    text = re.sub(r"(?m)^[ \t]*listen \[::\]:(?:80|443)[^;\r\n]*;", "", text)
    return text.replace("/var/log/nginx/fire-backend-access.log", access_log.as_posix())


@pytest.mark.parametrize("final", [False, True])
def test_native_nginx_routing_config_is_isolated(tree, tmp_path, final):
    text = (
        (ROOT / "deploy/nginx/fire-backend.conf").read_text()
        if final
        else tls.challenge_config("firedash.example.org")
    )
    access_log = tmp_path / "access.log"
    rendered = _isolated_nginx_routing_config(
        text, port=18080, https_port=18443, access_log=access_log
    )
    listeners = re.findall(r"\blisten ([^;]+);", rendered)
    assert listeners == (
        ["127.0.0.1:18080 default_server", "127.0.0.1:18443 ssl default_server"]
        if final
        else ["127.0.0.1:18080 default_server"]
    )
    assert "/var/log/" not in rendered
    assert rendered.count("error_log /dev/null crit;") == text.count("error_log /dev/null crit;")
    assert rendered.count("access_log off;") == text.count("access_log off;")
    if final:
        assert f"access_log {access_log.as_posix()} fire_backend_safe;" in rendered
        assert "location ^~ /accounts/setup" in rendered
        assert "location ^~ /reports/access/" in rendered


@pytest.fixture
def synthetic_nginx_upstream():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            result = json.dumps(
                {
                    "method": self.command,
                    "path": self.path,
                    "body": body.decode(),
                    "version": self.request_version,
                    "host": self.headers.get("Host"),
                    "real_ip": self.headers.get("X-Real-IP"),
                    "forwarded_for": self.headers.get("X-Forwarded-For"),
                    "forwarded_proto": self.headers.get("X-Forwarded-Proto"),
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

        do_POST = do_GET

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as upstream:
        thread = Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        try:
            yield upstream.server_port
        finally:
            upstream.shutdown()
            thread.join(timeout=5)


@LINUX
@pytest.mark.skipif(not shutil.which("nginx"), reason="native Nginx binary required")
@pytest.mark.parametrize("final", [False, True])
def test_native_nginx_generated_routing(
    tree, certificate, tmp_path, monkeypatch, final, synthetic_nginx_upstream
):
    """Run actual Nginx on disposable high ports, with the generated location rules."""
    cert, key = certificate()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        https_port = sock.getsockname()[1]
    challenge = tls.WEBROOT / ".well-known/acme-challenge/probe"
    challenge.parent.mkdir(parents=True)
    challenge.write_text("challenge-body")
    if final:
        text = (ROOT / "deploy/nginx/fire-backend.conf").read_text()
        text = (
            text.replace("__SERVER_NAME__", "firedash.example.org")
            .replace("__TLS_CERT_PATH__", str(cert))
            .replace("__TLS_KEY_PATH__", str(key))
            .replace("/var/lib/fire-backend/acme-webroot", str(tls.WEBROOT))
            .replace(
                "server unix:/run/fire-backend/gunicorn.sock;",
                f"server 127.0.0.1:{synthetic_nginx_upstream};",
            )
        )
    else:
        text = tls.challenge_config("firedash.example.org")
    text = _isolated_nginx_routing_config(
        text, port=port, https_port=https_port, access_log=tmp_path / "access.log"
    )
    conf = tmp_path / "nginx.conf"
    (tmp_path / "logs").mkdir()
    conf.write_text(
        f"pid {tmp_path}/nginx.pid;\nerror_log stderr;\nevents {{}}\n"
        "http { access_log off; client_body_temp_path client_body; proxy_temp_path proxy; "
        "fastcgi_temp_path fastcgi; uwsgi_temp_path uwsgi; scgi_temp_path scgi;\n"
        f"include {tls.ENABLED.parent}/*;\n}}\n"
    )
    # Disposable Debian-style enabled default: reconciliation must remove only
    # this link before the real routing configuration can validate.
    tls.SITE.parent.mkdir(parents=True)
    tls.ENABLED.parent.mkdir(parents=True)
    available = tls.SITE.parent / "default"
    available.write_text(f"server {{ listen 127.0.0.1:{port} default_server; }}")
    default = tls.ENABLED.parent / "default"
    default.symlink_to(available)
    digest = hashlib.md5(available.read_bytes(), usedforsecurity=False).hexdigest()
    original_run = subprocess.run
    nginx_binary = shutil.which("nginx")
    assert nginx_binary

    def lifecycle_run(args, **kwargs):
        if args[0] == "/usr/bin/dpkg-query":
            return f"installed\n {available} {digest}\n".encode()
        if args == ["nginx", "-t"]:
            result = original_run(
                [nginx_binary, "-p", str(tmp_path), "-c", str(conf), "-t"],
                capture_output=True,
            )
            assert result.returncode == 0, result.stderr.decode()
        else:
            assert args == ["systemctl", "reload", "nginx"]
        return b""

    def is_active(args, **kwargs):
        if args[:2] == ["/usr/bin/systemctl", "is-active"]:
            return SimpleNamespace(returncode=0)
        return original_run(args, **kwargs)

    monkeypatch.setattr(tls, "run", lifecycle_run)
    monkeypatch.setattr(tls.subprocess, "run", is_active)
    tls.nginx_apply(text)
    assert not default.is_symlink() and available.exists()
    nginx = shutil.which("nginx")
    assert nginx
    checked = subprocess.run(
        [nginx, "-p", str(tmp_path), "-c", str(conf), "-t"], capture_output=True, text=True
    )
    assert checked.returncode == 0, f"nginx -t failed:\n{checked.stdout}\n{checked.stderr}"
    process = subprocess.Popen(
        [nginx, "-p", str(tmp_path), "-c", str(conf), "-g", "daemon off;"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                if process.poll() is not None:
                    _, stderr = process.communicate(timeout=10)
                    pytest.fail(f"Nginx exited with {process.returncode}:\n{stderr.decode()}")
                time.sleep(0.05)
        else:
            process.terminate()
            _, stderr = process.communicate(timeout=10)
            pytest.fail(f"Nginx did not listen on disposable port {port}:\n{stderr.decode()}")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "GET", "/.well-known/acme-challenge/probe", headers={"Host": "firedash.example.org"}
        )
        response = conn.getresponse()
        assert response.status == 200 and response.read() == b"challenge-body"
        conn.request("GET", "/ordinary", headers={"Host": "firedash.example.org"})
        response = conn.getresponse()
        assert response.status == (301 if final else 503)
        if final:
            assert response.getheader("Location") == "https://firedash.example.org/ordinary"
        response.read()
        conn.close()
        if final:
            # Native admission checks use only headers and synthetic empty JSON.
            # An interim 100 proves acceptance without allocating a huge body.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE

            def admission(path, length):
                with socket.create_connection(("127.0.0.1", https_port), timeout=5) as raw:
                    with context.wrap_socket(raw, server_hostname="firedash.example.org") as sock:
                        sock.sendall(
                            (
                                f"POST {path} HTTP/1.1\r\nHost: firedash.example.org\r\n"
                                f"Content-Length: {length}\r\nExpect: 100-continue\r\n\r\n"
                            ).encode()
                        )
                        return int(sock.recv(4096).split(b" ")[1])

            department = "11111111-1111-1111-1111-111111111111"
            boundaries = [
                ("/ordinary", 3 * 1024**2),
                ("/api/v1/tablet/check-in", 64 * 1024),
                ("/api/v1/adoption/preview", 64 * 1024),
                ("/api/v1/adoption/complete", 64 * 1024),
                ("/api/v1/tablet/report-submissions", 96 * 1024**2),
                (f"/departments/{department}/imports/", 300 * 1024**2),
                (f"/departments/{department}/imports/fire-plans/", 300 * 1024**2),
                ("/system/data/dangerous-goods/edit/", 300 * 1024**2),
                (f"/files/{department}/", 300 * 1024**2),
                (f"/files/{department}/explorer/actions/upload/", 300 * 1024**2),
                (f"/files/{department}/explorer/actions/replace/", 300 * 1024**2),
                (f"/departments/{department}/fire-plans/", 101 * 1024**2),
                (f"/departments/{department}/klgv-plans/", 101 * 1024**2),
            ]
            # Actual delivery catches missing proxy content handlers, independently
            # of Nginx's preliminary Expect: 100-continue admission decision.
            for path, _ in boundaries:
                for method in ("GET", "POST"):
                    conn = http.client.HTTPSConnection(
                        "127.0.0.1", https_port, context=context, timeout=5
                    )
                    original_path = path + "?synthetic=original"
                    body = "{}" if method == "POST" else ""
                    conn.request(
                        method,
                        original_path,
                        body,
                        headers={
                            "Host": "firedash.example.org",
                            "X-Real-IP": "192.0.2.1",
                            "X-Forwarded-For": "192.0.2.2",
                            "X-Forwarded-Proto": "http",
                        },
                    )
                    response = conn.getresponse()
                    assert response.status == 200, (method, path)
                    delivered = json.loads(response.read())
                    conn.close()
                    assert delivered == {
                        "method": method,
                        "path": original_path,
                        "body": body,
                        "version": "HTTP/1.1",
                        "host": "firedash.example.org",
                        "real_ip": "127.0.0.1",
                        "forwarded_for": "127.0.0.1",
                        "forwarded_proto": "https",
                    }
            for path, limit in boundaries:
                assert admission(path, limit) == 100, path
                assert admission(path, limit + 1) == 413, path

            statuses = []
            for index in range(45):
                conn = http.client.HTTPSConnection(
                    "127.0.0.1", https_port, context=context, timeout=5
                )
                conn.request(
                    "POST",
                    "/accounts/login/",
                    "{}",
                    headers={"X-Forwarded-For": f"192.0.2.{index}"},
                )
                response = conn.getresponse()
                statuses.append(response.status)
                response.read()
                conn.close()
            assert statuses[0] == 200 and 429 in statuses
            for path in (
                "/accounts/setup/disposable-token/",
                "/api/v1/adoption/preview",
                "/api/v1/adoption/complete",
            ):
                conn = http.client.HTTPSConnection(
                    "127.0.0.1", https_port, context=context, timeout=5
                )
                conn.request("POST", path, "{}")
                response = conn.getresponse()
                assert response.status == 429, path
                response.read()
                conn.close()
            # The exhausted entry bucket never limits ordinary shared-NAT API traffic.
            assert admission("/api/v1/tablet/check-in", 2) == 100
    finally:
        process.terminate()
        process.communicate(timeout=10)


@LINUX
@pytest.mark.parametrize("failure", ["nginx", "reload"])
def test_nginx_site_transaction_restores_existing_site(tree, monkeypatch, failure):
    tls.SITE.parent.mkdir(parents=True)
    tls.ENABLED.parent.mkdir(parents=True)
    tls.SITE.write_text("previous-site")
    tls.ENABLED.symlink_to(tls.SITE)
    unrelated = tls.ENABLED.parent / "unrelated"
    unrelated.write_text("preserved")
    calls = []

    def fake(args, **kwargs):
        calls.append(args)
        if (
            args == ["nginx", "-t"]
            and failure == "nginx"
            or args[:2] == ["systemctl", "reload"]
            and failure == "reload"
        ):
            raise tls.TLSError("invalid candidate")
        return b""

    monkeypatch.setattr(tls, "run", fake)
    monkeypatch.setattr(
        tls.subprocess, "run", lambda *a, **k: type("Result", (), {"returncode": 0})()
    )
    with pytest.raises(tls.TLSError):
        tls.nginx_apply("candidate-site")
    assert tls.SITE.read_text() == "previous-site" and unrelated.read_text() == "preserved"
    if failure == "nginx":
        assert not any(c[:2] == ["systemctl", "reload"] for c in calls)


@pytest.mark.parametrize(
    "error",
    [
        OSError("symlink update failed"),
        InterruptedError("reload interrupted"),
        ValueError("bad journal"),
    ],
)
def test_dns_recovery_failure_always_retains_journal(tree, monkeypatch, error):
    journal = tls.ETC / "tls/dns-recovery.json"
    journal.parent.mkdir()
    journal.write_text("private-recovery-metadata")

    def fail(*args):
        raise error

    monkeypatch.setattr(tls, "restore_dns", fail)
    with pytest.raises(tls.TLSError, match="journal retained"):
        tls.recover_dns(tree)
    assert journal.read_text() == "private-recovery-metadata"
    with pytest.raises(tls.TLSError, match="unresolved"):
        tls.dns_snapshot(tree)
    assert journal.read_text() == "private-recovery-metadata"


@LINUX
@pytest.mark.parametrize("failure", ["one-link", "reload", "missing-archive", "manipulated"])
def test_dns_crash_recovery_is_durable_and_repeatable(
    dns_tree, certificate, openssl, monkeypatch, failure
):
    dns_lineage(dns_tree, certificate("before-crash"), links=True)
    (tls.ETC / "tls").mkdir()
    before = tls.certificate_identity(dns_tree)
    journal = tls.dns_snapshot(dns_tree)
    saved = journal.read_bytes()
    dns_lineage(dns_tree, certificate("after-crash"), links=True, version=2)
    original_run, original_replace = tls.run, os.replace
    restored = []
    broken = True

    def replace(source, destination):
        if str(source).endswith(".firedash-chain.pem") and failure == "one-link" and broken:
            raise OSError("synthetic interrupted symlink update")
        original_replace(source, destination)
        if Path(source).name.startswith(".firedash-"):
            restored.append(str(destination))

    def run(args, **kwargs):
        if args[0] == "openssl":
            return original_run(args, **kwargs)
        if failure == "reload" and broken and args[:2] == ["systemctl", "reload"]:
            raise InterruptedError("reload acknowledgement interrupted")
        assert args in (["nginx", "-t"], ["systemctl", "reload", "nginx"])
        return b""

    monkeypatch.setattr(tls.os, "replace", replace)
    monkeypatch.setattr(tls, "run", run)
    missing = tls.acme_root(dns_tree) / "archive" / tls.cert_name(dns_tree) / "privkey1.pem"
    contents = missing.read_bytes()
    if failure == "missing-archive":
        missing.unlink()
    if failure == "manipulated":
        record = json.loads(saved)
        record["links"]["privkey.pem"] = "../../unrelated/secret.pem"
        journal.write_text(json.dumps(record))
    with pytest.raises(tls.TLSError, match="journal retained"):
        tls.recover_dns(dns_tree)
    assert journal.exists()
    if failure in {"missing-archive", "manipulated"}:
        assert not restored
    if failure == "one-link":
        assert restored == [str(tls.lineage(dns_tree) / "cert.pem")]
    broken = False
    missing.write_bytes(contents)
    missing.chmod(0o600)
    journal.write_bytes(saved)
    journal.chmod(0o600)
    tls.recover_dns(dns_tree)
    assert not journal.exists() and tls.certificate_identity(dns_tree) == before
    assert (tls.ETC / "tls/dns-deployed").read_text() == before
    count = len(restored)
    tls.recover_dns(dns_tree)
    assert len(restored) == count


@pytest.fixture
def backup_tree(tree, certificate, initial_tls_key, backup_module, monkeypatch):
    b = backup_module
    pair = certificate("backup", key=initial_tls_key)
    put_lineage(pair)
    archive = tls.acme_root(tree) / "archive/firedash"
    archive.mkdir(parents=True)
    for source in pair:
        shutil.copyfile(source, archive / source.name)
    current = tls.ETC / "tls/current"
    current.mkdir(parents=True)
    for source in pair:
        shutil.copyfile(source, current / source.name)
    account = (
        tls.acme_root(tree)
        / "accounts"
        / "acme-staging-v02.api.letsencrypt.org/directory"
        / ("a" * 32)
    )
    account.mkdir(parents=True)
    for name in ("meta.json", "regr.json", "private_key.json"):
        (account / name).write_text('{"synthetic":"never-log-backup-secret"}')
    renewal = tls.acme_root(tree) / "renewal/firedash.conf"
    renewal.write_text(renewal.read_text() + "account = " + "a" * 32 + "\n")
    (tls.ETC / "install.conf").write_text("".join(f"{k}={v}\n" for k, v in tree.items()))
    b.state().mkdir()
    proof = {
        "packages": {"certbot": "5.7.0", "acme": "5.7.0"},
        "source": "synthetic reviewed fixture",
        "plugin_package": "",
    }
    (b.state() / "plugin-provenance.json").write_text(json.dumps(proof))
    (b.state() / "dependency-lock.txt").write_text("certbot==5.7.0\nacme==5.7.0\n")
    for name in ("repository-password", "repository-auth"):
        (tls.ETC / name).write_text("synthetic-backup-secret")
    (tls.ETC / "tls-backup.conf").write_text(
        "RESTIC_REPOSITORY=rest:https://backup.example.org/firedash-tls\n"
        f"RESTIC_PASSWORD_FILE={(tls.ETC / 'repository-password').as_posix()}\n"
        "RESTIC_REST_USERNAME=firedash-tls\n"
        f"RESTIC_REST_PASSWORD_FILE={(tls.ETC / 'repository-auth').as_posix()}\n"
    )
    modes: dict[str, int] = {}

    def metadata(path):
        actual = path.lstat()
        kind = stat.S_IFMT(actual.st_mode)
        mode = modes.get(
            str(path), 0o777 if path.is_symlink() else 0o700 if path.is_dir() else 0o600
        )
        return SimpleNamespace(st_mode=kind | mode, st_uid=0, st_gid=0)

    def private(path, *, directory=False):
        info = metadata(path)
        assert path.exists()
        tls.require(
            stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600),
            "private permissions invalid",
        )

    monkeypatch.setattr(b, "metadata", metadata)
    monkeypatch.setattr(b, "private", private)
    monkeypatch.setattr(b, "check_versions", lambda *args: None)
    monkeypatch.setattr(tls, "secure_directory", lambda path, mode: path.mkdir(exist_ok=True))
    return b, tree, modes


def test_tls_backup_exact_encrypted_inputs_exclude_unrelated_and_spool(
    backup_tree, monkeypatch, capsys
):
    b, values, _ = backup_tree
    unrelated = tls.acme_root(values) / "archive/unrelated"
    unrelated.mkdir()
    (unrelated / "privkey.pem").write_text("unrelated-never-backup")
    journal = tls.ETC / "tls/dns-recovery.json"
    journal.write_text('{"retained":"recovery"}')
    calls = []

    def restic(args):
        calls.append(args)
        return json.dumps({"message_type": "summary", "snapshot_id": "b" * 64}).encode()

    monkeypatch.setattr(b, "restic", restic)
    b.backup(values)
    args = calls[0]
    assert args[:4] == ["backup", "--json", "--tag", "firedash-tls"]
    assert str(journal) in args and str(tls.ETC / "install.conf") in args
    assert str(b.state() / "dependency-lock.txt") in args
    assert any("private_key.json" in p for p in args)
    assert not any(
        "unrelated" in p or "/var/spool" in p or "repository-password" in p for p in args
    )
    assert (b.state() / "last-success.json").exists()
    assert "synthetic-backup-secret" not in capsys.readouterr().out


def test_failed_tls_backup_preserves_previous_success(backup_tree, monkeypatch):
    b, values, _ = backup_tree
    previous = b.state() / "last-success.json"
    previous.write_text("previous-success")

    def fail(args):
        raise tls.TLSError("repository unavailable")

    monkeypatch.setattr(b, "restic", fail)
    with pytest.raises(tls.TLSError):
        b.backup(values)
    assert previous.read_text() == "previous-success"


@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "permissions",
        "mismatch",
        "account",
        "success",
        "certbot",
        "candidate",
        "dns-missing",
        "dns-permissions",
        "dns-success",
    ],
)
def test_isolated_tls_restore_validates_material_and_never_activates(
    backup_tree, openssl, certificate, monkeypatch, tmp_path, problem
):
    b, values, modes = backup_tree
    credential = tls.ETC / "dns.ini"
    if problem.startswith("dns-"):
        values.update(
            FIREDASH_TLS_MODE="letsencrypt-dns01",
            FIREDASH_TLS_DNS_BACKEND="certbot-multi",
            FIREDASH_TLS_DNS_PROVIDER="netcup",
            FIREDASH_TLS_DNS_PLUGIN_APPROVED="yes",
        )
        credential.write_text(
            "dns_multi_provider = netcup\nNETCUP_API_KEY = synthetic-dns-secret\n"
        )
        monkeypatch.setattr(tls, "protected_dns_credentials", b.private)
        renewal = tls.acme_root(values) / "renewal/firedash.conf"
        renewal.write_text(
            renewal.read_text().replace("authenticator = webroot", "authenticator = dns-multi")
            + f"dns_multi_credentials = {credential.as_posix()}\n"
        )
        proof = json.loads((b.state() / "plugin-provenance.json").read_text())
        proof["plugin_package"] = "certbot-dns-multi"
        proof["packages"]["certbot-dns-multi"] = "5.6.0"
        (b.state() / "plugin-provenance.json").write_text(json.dumps(proof))
        (tls.ETC / "install.conf").write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    if problem == "certbot":
        account = b.account_directory(values, tls.check_lineage(values))
        for name in b.ACCOUNT_MODES:
            modes[str(account / name)] = 0o400 if name == "private_key.json" else 0o644
    if problem == "candidate":
        pending = tls.ETC / "install.conf.pending"
        (tls.ETC / "install.conf").rename(pending)
        modes[str(pending)] = 0o640
        record = b.manifest(values, pending)
    else:
        record = b.manifest(values)
    root = tmp_path / "restore"
    destination = root / "exercise"
    destination.mkdir(parents=True)
    monkeypatch.setattr(b, "RESTORE_ROOT", root)
    for name, item in record["files"].items():
        source = Path(name)
        target = destination / source.relative_to(source.anchor)
        if item["kind"] == "directory":
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            modes[str(target)] = item["mode"]
    manifest_path = destination / (b.state() / "manifest.json").relative_to(tls.ETC.anchor)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(record))
    original = str(next(p for p in record["files"] if p.endswith("private_key.json")))
    if problem.startswith("dns-"):
        original = str(credential)
    target = b.restored_path(destination, original)
    if problem in {"missing", "dns-missing"}:
        target.unlink()
    elif problem in {"permissions", "dns-permissions"}:
        modes[str(target)] = 0o644
    elif problem == "account":
        target.write_text("[]")
        record["files"][str(Path(original))]["sha256"] = hashlib.sha256(
            target.read_bytes()
        ).hexdigest()
        manifest_path.write_text(json.dumps(record))
    elif problem == "mismatch":
        original = values["FIREDASH_TLS_KEY_PATH"]
        target = b.restored_path(destination, original)
        target.write_bytes(certificate("wrong-restored-key")[1].read_bytes())
        record["files"][str(Path(original))]["sha256"] = hashlib.sha256(
            target.read_bytes()
        ).hexdigest()
        manifest_path.write_text(json.dumps(record))
    before = Path(values["FIREDASH_TLS_CERT_PATH"]).read_bytes()
    if problem in {"success", "dns-success", "candidate", "certbot"}:
        b.restore_check(values, destination)
    else:
        with pytest.raises((tls.TLSError, OSError, AssertionError)):
            b.restore_check(values, destination)
    assert Path(values["FIREDASH_TLS_CERT_PATH"]).read_bytes() == before


def test_restic_transport_has_no_shell_hooks_or_inherited_credentials(backup_tree, monkeypatch):
    b, _, _ = backup_tree
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret")
    monkeypatch.setenv("RESTIC_PASSWORD_COMMAND", "unsafe-command")

    def run(args, **kwargs):
        assert args == [b.RESTIC, "--no-cache", "backup", "--", "/selected/file"]
        assert "unsafe-command" not in str(kwargs) and "ambient-secret" not in str(kwargs)
        assert kwargs["env"]["RESTIC_REST_PASSWORD"] == "synthetic-backup-secret"
        return SimpleNamespace(returncode=1, stdout=b"secret raw output", stderr=b"private failure")

    monkeypatch.setattr(b.subprocess, "run", run)
    with pytest.raises(tls.TLSError, match="inspect repository access privately") as error:
        b.restic(["backup", "--", "/selected/file"])
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    "destination",
    ["/etc/letsencrypt", "/etc/fire-backend", "/var/lib/fire-backend-tls-restore/../live"],
)
def test_restore_rejects_live_or_traversing_destination(backup_module, destination):
    with pytest.raises(tls.TLSError):
        backup_module.isolated(destination, empty=True)


@pytest.mark.parametrize("backend", ["netcup-existing", "multi"])
def test_tls_backup_includes_selected_dns_credentials_only(backup_tree, monkeypatch, backend):
    b, values, _ = backup_tree
    root = tls.acme_root(values)
    values["FIREDASH_TLS_MODE"] = "letsencrypt-dns01"
    values["FIREDASH_TLS_DNS_PLUGIN_APPROVED"] = "yes"
    if backend == "multi":
        values.update(FIREDASH_TLS_DNS_BACKEND="certbot-multi", FIREDASH_TLS_DNS_PROVIDER="netcup")
        package = "certbot-dns-multi"
        content = "dns_multi_provider = netcup\nNETCUP_API_KEY = synthetic-private-dns\n"
    else:
        values.update(
            FIREDASH_TLS_DNS_BACKEND="certbot-existing",
            FIREDASH_TLS_DNS_AUTHENTICATOR="dns-netcup",
            FIREDASH_TLS_ADOPT_DNS01="yes",
        )
        monkeypatch.setattr(tls, "acme_root", lambda values=None: root)
        package = "certbot-dns-netcup"
        content = "dns_netcup_api_key = synthetic-private-dns\n"
    credential = tls.ETC / "dns.ini"
    credential.write_text(content)
    values["FIREDASH_TLS_DNS_CREDENTIALS"] = str(credential)
    monkeypatch.setattr(tls, "protected_dns_credentials", b.private)
    renewal = root / "renewal/firedash.conf"
    renewal.write_text(
        f"[renewalparams]\nauthenticator = {tls.dns_auth.authenticator(values)}\n"
        f"server = {tls.SERVER}\naccount = "
        + "a" * 32
        + f"\n{tls.dns_auth.credential_parameter(values)} = {credential.as_posix()}\n"
    )
    proof = json.loads((b.state() / "plugin-provenance.json").read_text())
    proof["plugin_package"] = package
    proof["packages"][package] = "5.6.0" if backend == "multi" else "1.0.0"
    (b.state() / "plugin-provenance.json").write_text(json.dumps(proof))
    before = {path: path.read_bytes() for path in (credential, renewal)}
    files = b.inventory(values)
    assert str(credential) in files and b.provenance(values) == proof
    assert all(path.read_bytes() == contents for path, contents in before.items())


@pytest.mark.parametrize("problem", ["none", "stale", "changed", "repository"])
def test_tls_backup_coverage_verifier_detects_stale_or_changed_state(
    backup_tree, monkeypatch, problem
):
    b, values, _ = backup_tree
    monkeypatch.setattr(
        b,
        "restic",
        lambda args: json.dumps({"message_type": "summary", "snapshot_id": "c" * 64}).encode(),
    )
    b.backup(values)
    monkeypatch.setattr(tls, "verify_owned_file", lambda *args: None)
    monkeypatch.setattr(tls, "run", lambda *args, **kwargs: b"reviewed-unit")
    if problem == "stale":
        marker = b.state() / "last-success.json"
        record = json.loads(marker.read_text())
        record["time"] -= 49 * 3600
        marker.write_text(json.dumps(record))
    elif problem == "changed":
        (tls.ETC / "tls/new-recovery-metadata").write_text("new state")
    elif problem == "repository":
        path = tls.ETC / "tls-backup.conf"
        path.write_text(path.read_text().replace("backup.example.org", "other.example.org"))
    if problem == "none":
        b.verify(values)
    else:
        with pytest.raises(tls.TLSError):
            b.verify(values)


def test_tls_backup_dependency_versions_are_checked_without_plugin_import(backup_tree, monkeypatch):
    b, values, _ = backup_tree
    binary = Path(tls.certbot_args(values)[0])
    binary.write_text("#!/opt/reviewed/bin/python3\n")
    expected = {"certbot": "5.7.0", "acme": "5.7.0"}

    def run(args, **kwargs):
        assert args[:3] == [str(Path("/opt/reviewed/bin/python3")), "-I", "-c"]
        assert "import_module" not in args[3] and "json.load(sys.stdin)" in args[3]
        assert all(isinstance(name, str) for name in json.loads(kwargs["input"]))
        return json.dumps(expected).encode()

    monkeypatch.setattr(tls, "run", run)
    CHECK_BACKUP_VERSIONS(values, expected)
    with pytest.raises(tls.TLSError, match="recorded"):
        CHECK_BACKUP_VERSIONS(values, {"certbot": "old"})


@LINUX
@pytest.mark.skipif(shutil.which("restic") is None, reason="native Restic executable unavailable")
def test_native_restic_encrypted_roundtrip_preserves_relative_links(
    backup_tree, openssl, monkeypatch, tmp_path
):
    b, values, _ = backup_tree
    current = tls.ETC / "tls/current"
    generation = current.with_name("verified")
    current.rename(generation)
    current.symlink_to("verified")
    repository = tmp_path / "disposable-repository"
    password = tmp_path / "disposable-password"
    password.write_text("synthetic-restic-encryption-passphrase")
    environment = {
        "PATH": os.environ["PATH"],
        "RESTIC_REPOSITORY": str(repository),
        "RESTIC_PASSWORD_FILE": str(password),
    }
    executable = shutil.which("restic")
    assert executable

    def local_restic(args):
        return subprocess.run(
            [executable, "--no-cache", *args],
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=90,
        ).stdout

    local_restic(["init"])
    monkeypatch.setattr(b, "restic", local_restic)
    b.backup(values)
    snapshot = json.loads((b.state() / "last-success.json").read_text())["snapshot"]
    root = tmp_path / "native-restore"
    destination = root / "exercise"
    destination.mkdir(parents=True)
    monkeypatch.setattr(b, "RESTORE_ROOT", root)
    b.restore(values, snapshot, destination)
    restored = b.restored_path(destination, str(current))
    assert restored.is_symlink() and os.readlink(restored) == "verified"
    assert (
        b"PRIVATE KEY" in b.restored_path(destination, values["FIREDASH_TLS_KEY_PATH"]).read_bytes()
    )
    for path in repository.rglob("*"):
        if path.is_file():
            assert b"never-log-backup-secret" not in path.read_bytes()
            assert b"BEGIN PRIVATE KEY" not in path.read_bytes()
    with pytest.raises(tls.TLSError, match="empty"):
        b.restore(values, snapshot, destination)


@LINUX
def test_backup_private_boundary_rejects_actual_public_file(backup_module, tmp_path):
    path = tmp_path / "public-credential"
    path.write_text("synthetic")
    path.chmod(0o644)
    with pytest.raises(backup_module.config.ConfigurationError):
        backup_module.private(path)


def test_unresolved_journal_blocks_new_renewal_without_certbot(dns_tree, certificate, monkeypatch):
    dns_lineage(dns_tree, certificate())
    journal = tls.ETC / "tls/dns-recovery.json"
    journal.parent.mkdir()
    journal.write_text("unresolved-private-journal")
    monkeypatch.setattr(tls.dns_auth, "check_plugin", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        tls, "run", lambda *args, **kwargs: pytest.fail("unresolved recovery must prevent Certbot")
    )
    for _ in range(2):
        with pytest.raises(tls.TLSError, match="journal retained"):
            tls.renew(dns_tree)
        assert journal.read_text() == "unresolved-private-journal"


@pytest.mark.parametrize("problem", ["missing", "unavailable", "invalid", "none"])
def test_tls_backup_preflight_is_read_only_and_checks_repository(backup_tree, monkeypatch, problem):
    b, values, _ = backup_tree
    if problem == "missing":
        (tls.ETC / "tls-backup.conf").unlink()
    calls = []

    def restic(args):
        calls.append(args)
        if problem == "unavailable":
            raise tls.TLSError("TLS encrypted repository unavailable")
        return json.dumps(
            {"version": 2, "id": "a" * 64 if problem != "invalid" else "bad"}
        ).encode()

    monkeypatch.setattr(b, "restic", restic)
    before = {p: p.read_bytes() for p in tls.ETC.rglob("*") if p.is_file()}
    if problem == "none":
        b.preflight(values)
    else:
        with pytest.raises((tls.TLSError, FileNotFoundError)):
            b.preflight(values)
    assert before == {p: p.read_bytes() for p in tls.ETC.rglob("*") if p.is_file()}
    assert calls == ([] if problem == "missing" else [["cat", "config"]])


def test_initial_snapshot_covers_candidate_before_live_configuration(backup_tree, monkeypatch):
    b, values, modes = backup_tree
    installed = tls.ETC / "install.conf"
    pending = tls.ETC / "install.conf.pending"
    installed.rename(pending)
    modes[str(pending)] = 0o640
    calls = []

    def restic(args):
        calls.append(args)
        return json.dumps({"message_type": "summary", "snapshot_id": "c" * 64}).encode()

    monkeypatch.setattr(b, "restic", restic)
    b.backup(values, pending)
    saved = json.loads((b.state() / "manifest.json").read_text())
    assert saved["configuration"] == str(pending)
    assert str(pending) in calls[0] and str(installed) not in calls[0]
    assert not installed.exists()
    assert json.loads((b.state() / "last-success.json").read_text())["snapshot"] == "c" * 64


@pytest.mark.parametrize("mode", [0o600, 0o640, 0o644, 0o660])
def test_backup_installation_metadata_permission_contract(backup_tree, mode):
    b, _, modes = backup_tree
    path = tls.ETC / "install.conf"
    modes[str(path)] = mode
    if mode in {0o600, 0o640}:
        b.installation_file(path)
    else:
        with pytest.raises(tls.TLSError):
            b.installation_file(path)


@pytest.mark.parametrize("problem", ["wrong-inode", "unlocked", "other-owner", "none"])
def test_inherited_backup_lock_requires_installer_ownership(
    tree, backup_module, monkeypatch, problem
):
    b = backup_module
    tls.LOCK.touch()
    info = tls.LOCK.stat()
    monkeypatch.setattr(
        b.os,
        "fstat",
        lambda fd: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o600,
            st_uid=0,
            st_dev=info.st_dev,
            st_ino=info.st_ino + (problem == "wrong-inode"),
        ),
    )
    calls = []

    def flock(fd, operation):
        calls.append(fd)
        if len(calls) == 1 and problem != "unlocked":
            raise BlockingIOError("separate open excluded")
        if len(calls) == 2 and problem == "other-owner":
            raise BlockingIOError("fd 9 is not owner")

    monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=flock))
    entered = False
    if problem == "none":
        with b.operation_lock(True):
            entered = True
    else:
        with pytest.raises((tls.TLSError, BlockingIOError)), b.operation_lock(True):
            entered = True
    assert entered == (problem == "none")
    if problem == "none":
        assert calls[-1] == 9 and len(calls) == 2  # Never unlock parent's descriptor.


@LINUX
@pytest.mark.parametrize("failure", [None, "validate", "reload", "activate"])
def test_packaged_default_transaction(tree, monkeypatch, failure):
    tls.SITE.parent.mkdir(parents=True)
    tls.ENABLED.parent.mkdir(parents=True)
    available = tls.SITE.parent / "default"
    available.write_text("server { listen 80 default_server; listen [::]:80 default_server; }")
    default = tls.ENABLED.parent / "default"
    default.symlink_to("../available/default")
    unrelated = tls.ENABLED.parent / "other"
    unrelated.write_text("server { listen 8080 default_server; }")
    digest = hashlib.md5(available.read_bytes(), usedforsecurity=False).hexdigest()
    metadata = f"installed\n {available} {digest}\n".encode()
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if args[0] == "/usr/bin/dpkg-query":
            return metadata
        assert not default.exists() or tls.SITE.read_text() == "old"
        if args == ["nginx", "-t"] and failure == "validate":
            raise tls.TLSError("validation failed")
        if args[:2] == ["systemctl", "reload"] and failure == "reload":
            raise tls.TLSError("reload failed")
        if args[:2] == ["systemctl", "enable"] and failure == "activate":
            raise tls.TLSError("activation failed")
        return b""

    monkeypatch.setattr(tls, "run", run)
    monkeypatch.setattr(
        tls.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=3 if failure == "activate" else 0),
    )
    tls.SITE.write_text("old")
    if failure:
        with pytest.raises(tls.TLSError):
            tls.nginx_apply("candidate")
        assert tls.SITE.read_text() == "old"
        assert os.readlink(default) == "../available/default"
        assert not tls.ENABLED.exists()
    else:
        tls.nginx_apply("candidate")
        assert not default.is_symlink()
        tls.nginx_apply("candidate")
        assert tls.ENABLED.resolve() == tls.SITE
        assert tls.SITE.read_text() == "candidate"
    assert available.read_text().startswith("server { listen 80")
    assert unrelated.read_text() == "server { listen 8080 default_server; }"


@LINUX
@pytest.mark.parametrize("state", ["modified", "file", "foreign", "unowned", "removed", "custom"])
def test_default_site_ownership_rejects_custom_state(tree, monkeypatch, state):
    tls.SITE.parent.mkdir(parents=True)
    tls.ENABLED.parent.mkdir(parents=True)
    available = tls.SITE.parent / "default"
    available.write_text("packaged default")
    digest = hashlib.md5(available.read_bytes(), usedforsecurity=False).hexdigest()
    default = tls.ENABLED.parent / "default"
    if state == "file":
        default.write_text("administrator default")
    else:
        default.symlink_to(available if state != "foreign" else tls.SITE.parent / "foreign")
    if state == "modified":
        available.write_text("modified default")
    if state == "custom":
        (tls.ENABLED.parent / "custom").write_text("server { listen [::]:80 default_server; }")
    metadata = f"installed\n {available} {digest}\n".encode()
    if state == "unowned":
        metadata = b"installed\n"
    if state == "removed":
        metadata = metadata.replace(b"installed", b"config-files")
    monkeypatch.setattr(tls, "run", lambda args, **kw: metadata)
    with pytest.raises(tls.TLSError, match="manually"):
        tls.nginx_ownership_preflight()
    assert default.exists() or default.is_symlink()
    assert not tls.SITE.exists()


def test_optional_legacy_pdf_path():
    unit = (ROOT / "deploy/systemd/fire-pdf-sanitizer@.service").read_text()
    match = re.search(r"^InaccessiblePaths=(.*)$", unit, re.M)
    assert match
    paths = match.group(1).split()
    assert "-/var/lib/fire-backend/publications-tmp" in paths
    assert "/var/lib/fire-backend/publications-tmp" not in paths
    assert "/var/lib/fire-backend/publications" in paths
    assert "/var/lib/fire-backend/fire-plans" in paths
    assert "/etc/fire-backend" in paths and "/srv/firedash" in paths


@LINUX
@pytest.mark.skipif(
    not Path("/etc/nginx/sites-available/default").is_file(),
    reason="installed Debian nginx-common conffile required (read-only)",
)
def test_native_installed_package_identity_with_disposable_copy(tree, monkeypatch):
    source = Path("/etc/nginx/sites-available/default")
    metadata = tls.run(
        ["/usr/bin/dpkg-query", "-W", "-f=${db:Status-Status}\n${Conffiles}", "nginx-common"]
    )
    tls.SITE.parent.mkdir(parents=True)
    tls.ENABLED.parent.mkdir(parents=True)
    available = tls.SITE.parent / "default"
    available.write_bytes(source.read_bytes())
    enabled = tls.ENABLED.parent / "default"
    enabled.symlink_to(available)
    metadata = metadata.replace(str(source).encode(), str(available).encode())
    monkeypatch.setattr(tls, "run", lambda args: metadata)
    expected = re.search(rb" " + re.escape(str(available).encode()) + rb" ([a-f0-9]{32})", metadata)
    assert expected
    if hashlib.md5(source.read_bytes(), usedforsecurity=False).hexdigest().encode() == expected[1]:
        assert tls.packaged_default_site() == enabled
    else:
        with pytest.raises(tls.TLSError):
            tls.packaged_default_site()
    available.write_bytes(available.read_bytes() + b"\n# administrator modification\n")
    with pytest.raises(tls.TLSError):
        tls.packaged_default_site()
    assert enabled.is_symlink()


def test_disabled_default_needs_no_package_query(tree, monkeypatch):
    tls.SITE.parent.mkdir(parents=True)
    (tls.SITE.parent / "default").write_text("administrator-modified but disabled")
    monkeypatch.setattr(
        tls, "run", lambda *a, **k: pytest.fail("no enabled default needs ownership query")
    )
    assert tls.nginx_ownership_preflight() is None


@pytest.mark.parametrize(
    "listener",
    [
        "80 default_server",
        "[::]:80 default_server",
        "443 ssl default_server",
        "*:80 default_server",
    ],
)
def test_custom_default_listener_preflight_is_read_only(tree, listener):
    tls.ENABLED.parent.mkdir(parents=True)
    custom = tls.ENABLED.parent / "administrator"
    text = f"server {{ listen {listener}; }}"
    custom.write_text(text)
    with pytest.raises(tls.TLSError, match="manually"):
        tls.nginx_ownership_preflight()
    assert custom.read_text() == text
    assert not tls.SITE.exists()


@pytest.mark.parametrize("listener", ["8080 default_server", "192.0.2.5:80 default_server", "80"])
def test_nonconflicting_virtual_host_preflight_preserves_configuration(tree, listener):
    tls.ENABLED.parent.mkdir(parents=True)
    custom = tls.ENABLED.parent / "administrator"
    text = f"server {{ listen {listener}; }}"
    custom.write_text(text)
    assert tls.nginx_ownership_preflight() is None
    assert custom.read_text() == text


@LINUX
def test_domain_assessment_no_activation(migration_install, monkeypatch, capsys):
    state = migration_install
    tls.LOCK.touch()
    before = [p.read_bytes() for p in (state.install, tls.ETC / migration.RUNTIME, tls.SITE)]
    monkeypatch.setattr(migration, "migrate", pytest.fail)
    migration.main(["check", "--base-url", NEW])
    output = capsys.readouterr().out
    assert "NOT YET VERIFIABLE" in output and "Correct invalid templates" in output
    assert [args[-4:] for args in state.calls if "domain_privacy" in args] == [
        ["domain_privacy", "impact", "--target-origin", NEW]
    ]
    assert not migration.journal_path().exists()
    assert before == [
        p.read_bytes() for p in (state.install, tls.ETC / migration.RUNTIME, tls.SITE)
    ]
    with pytest.raises(tls.TLSError, match="confirmation"):
        migration.main(["begin", "--base-url", NEW, "--confirm-origin", OLD])
    monkeypatch.setattr(tls, "dns_addresses", lambda host: (_ for _ in ()).throw(OSError()))
    with pytest.raises(tls.TLSError, match="BLOCKED"):
        migration.main(["check", "--base-url", NEW])


@LINUX
def test_domain_published_queue_interruption(migration_install, monkeypatch):
    def offline(values, op, **kwargs):
        if op == "schedule":
            raise tls.TLSError("queue unavailable")
        return {"eligible": 0, "enabled": 0}

    monkeypatch.setattr(migration, "privacy", offline)
    with pytest.raises(tls.TLSError, match="recovery incomplete"):
        migration.main(["begin", "--base-url", NEW, "--confirm-origin", NEW])
    assert migration.journal_path().exists()
    assert configuration.origins(tls.settings()) == (NEW, OLD)
    called = []

    def online(values, op):
        called.append((values["FIREDASH_MIGRATION_ID"], op))
        return {"scheduled": 1}

    monkeypatch.setattr(migration, "privacy", online)
    migration.main(["recover"])
    migration.main(["recover"])
    assert called == [(tls.settings()["FIREDASH_MIGRATION_ID"], "schedule")]
    assert not migration.journal_path().exists()


def test_domain_tls_requires_verified_and_available_snapshot(backup_tree, monkeypatch):
    b, values, _ = backup_tree
    monkeypatch.setattr(
        b,
        "restic",
        lambda args: json.dumps({"message_type": "summary", "snapshot_id": "d" * 64}).encode(),
    )
    b.backup(values)
    shutil.copyfile(b.state() / "last-success.json", b.state() / "restore-verified.json")
    with pytest.raises(tls.TLSError, match="snapshot"):
        b.verify(values, migration=True)
    monkeypatch.setattr(b, "restic", lambda args: (b.state() / "manifest.json").read_bytes())
    b.verify(values, migration=True)
    (tls.ETC / "tls/changed").write_text("new state")
    with pytest.raises(tls.TLSError, match="changed"):
        b.verify(values, migration=True)


def test_local_domain_repository_isolated(backup_tree, monkeypatch, tmp_path):
    b, _, _ = backup_tree
    local = tmp_path / "tls-repo"
    local.mkdir()
    monkeypatch.setattr(b, "LOCAL", local)
    password = b.state() / "repository-password"
    password.write_text("synthetic")
    (tls.ETC / "tls-backup.conf").unlink()
    (tls.ETC / "domain-tls-backup.conf").write_text(
        f"RESTIC_REPOSITORY={local}\nRESTIC_PASSWORD_FILE={password}\n"
    )
    for other in (local, local.parent, local / "nested"):
        (tls.ETC / "backup.env").write_text(f"RESTIC_REPOSITORY={other}\n")
        with pytest.raises(tls.TLSError, match="overlap"):
            b.repository()
    (tls.ETC / "backup.env").write_text(f"RESTIC_REPOSITORY={tmp_path}/other\n")
    assert b.repository()["RESTIC_REPOSITORY"] == str(local)


def test_explicit_domain_repository_initialization(backup_tree, monkeypatch, tmp_path):
    import getpass

    b, values, _ = backup_tree
    local = tmp_path / "domain"
    (tls.ETC / "tls-backup.conf").unlink()
    (tls.ETC / "backup.env").write_text(f"RESTIC_REPOSITORY={tmp_path}/application\n")
    (tls.ETC / "credentials").mkdir()
    (tls.ETC / "credentials/restic-password").write_text("application-only")
    monkeypatch.setattr(b, "LOCAL", local)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    monkeypatch.setattr(getpass, "getpass", pytest.fail)
    calls = []
    monkeypatch.setattr(tls, "run", lambda args, **kw: calls.append(args))
    b.setup_local(values)
    assert len(calls) == 1 and calls[0][-1] == "init" and "--password-file" in calls[0]
    password = b.state() / "repository-password"
    secret = password.read_text()
    assert len(secret) >= 43 and secret != "application-only" and secret not in repr(calls)
    assert stat.S_IMODE(password.stat().st_mode) == 0o600
    assert b.repository()["RESTIC_REPOSITORY"] == str(local)
    with pytest.raises(tls.TLSError, match="existing TLS directory"):
        b.setup_local(values)
    assert len(calls) == 1


def test_running_worker_blocks_origin_promotion(monkeypatch):
    monkeypatch.setattr(tls, "run", lambda args: b"activating")
    with pytest.raises(tls.TLSError, match="still running"):
        migration.drain_mail()


@LINUX
def test_domain_automatic_handoff_recovery(migration_install, monkeypatch, capsys):
    run = tls.run
    schedules = []

    def interrupted(args, **kwargs):
        if "domain_privacy" in args and "schedule" in args:
            schedules.append(args[-1])
            if len(schedules) == 1:
                raise tls.TLSError("temporary handoff failure")
        return run(args, **kwargs)

    monkeypatch.setattr(tls, "run", interrupted)
    migration.main(["begin", "--base-url", NEW, "--confirm-origin", NEW])
    output = capsys.readouterr().out
    assert "Automatic recovery completed" in output and "Transition active: yes" in output
    assert [args[-3:] for args in migration_install.calls if "impact" in args] == [
        ["impact", "--target-origin", NEW]
    ] * 2
    assert configuration.origins(tls.settings()) == (NEW, OLD)
    assert not migration.journal_path().exists()
    assert migration.recover() is migration.Recovery.NO_JOURNAL
    assert schedules == [tls.settings()["FIREDASH_MIGRATION_ID"]] * 2


@LINUX
@pytest.mark.parametrize("damage", ["missing", "invalid", "mismatch", "bug", "interrupt"])
def test_domain_handoff_never_masks_failure(migration_install, monkeypatch, damage):
    def fail_once(values):
        monkeypatch.setattr(migration, "handoff", lambda values: None)
        path = migration.journal_path()
        if damage == "missing":
            path.unlink()
        elif damage == "invalid":
            path.write_text("{}")
        elif damage == "mismatch":
            data = json.loads(path.read_bytes())
            data["announcement"]["migration_id"] = str(uuid4())
            path.write_text(json.dumps(data))
        elif damage == "bug":
            raise AssertionError
        elif damage == "interrupt":
            raise KeyboardInterrupt
        raise tls.TLSError("lost response")

    monkeypatch.setattr(migration, "handoff", fail_once)
    expected = {"bug": AssertionError, "interrupt": KeyboardInterrupt}.get(damage, tls.TLSError)
    with pytest.raises(expected):
        migration.main(["begin", "--base-url", NEW, "--confirm-origin", NEW])
    assert configuration.origins(tls.settings()) == (NEW, OLD)
    assert migration.journal_path().exists() == (damage in ("invalid", "mismatch"))


@pytest.mark.parametrize(
    "line", ["#!/usr/bin/python3", "#! /usr/bin/python3", "#!\t/usr/bin/python3"]
)
def test_debian_interpreter(tree, line):
    path = Path(tls.CERTBOT)
    path.write_text(line + "\n")
    assert tls_debian.interpreter(path) == Path("/usr/bin/python3")


@pytest.mark.parametrize(
    "line",
    [
        "#!python3",
        "#! ",
        "#!/bin/sh",
        "#!/usr/bin/env python3",
        "#!/usr/bin/python3 -s",
        "#!/usr/bin/python3\r",
        "#!/usr/bin/python3\x00",
        "#!/usr/bin/python3x",
        "#!/usr/../python3",
    ],
)
def test_unreviewed_interpreter(tree, line):
    path = Path(tls.CERTBOT)
    path.write_bytes(line.encode() + b"\n")
    with pytest.raises(tls.TLSError):
        tls_debian.interpreter(path)


@pytest.fixture
def debian_tree(backup_tree, openssl, monkeypatch, tmp_path):
    b, values, _ = backup_tree
    d = tls_debian
    for name in ("INFO", "LISTS", "MODULES", "RUNTIME"):
        path = tmp_path / name
        path.mkdir()
        monkeypatch.setattr(d, name, path)
    monkeypatch.setattr(d, "SYSTEM", tmp_path / "os-release")
    d.SYSTEM.write_text('ID=debian\nVERSION_ID="13"\n')
    monkeypatch.setattr(d, "CURRENT", tmp_path / "current")
    sha = "a" * 40
    release = tmp_path / "releases" / sha
    release.mkdir(parents=True)
    (release / ".firedash-release-complete").touch()
    d.CURRENT.symlink_to(release)
    values["FIREDASH_LAST_SUCCESSFUL_SHA"] = sha
    with (tls.ETC / "install.conf").open("a") as out:
        out.write(f"FIREDASH_LAST_SUCCESSFUL_SHA={sha}\n")
    monkeypatch.setattr(d, "CERTBOT", Path(tls.CERTBOT))
    monkeypatch.setattr(d, "PYTHON", tmp_path / "python3")
    runtime = tmp_path / "python3.13"
    runtime.write_bytes(b"fixture")
    d.PYTHON.symlink_to(runtime)
    d.CERTBOT.write_text(f"#! {d.PYTHON}\n")
    owners = {d.PYTHON: "python3-minimal", runtime: "python3.13-minimal", d.CERTBOT: "certbot"}
    monkeypatch.setattr(d, "LOCAL_PYTHON", (tmp_path / "local-python", tmp_path / "user-python"))
    monkeypatch.setattr(d, "STATUS", d.SYSTEM)
    monkeypatch.setattr(d, "TOOLS", {str(tmp_path / name): name for name in ("openssl", "restic")})
    for tool, owner in d.TOOLS.items():
        Path(tool).touch()
        owners[Path(tool)] = owner
    for name in ("certbot", "acme"):
        module = d.MODULES / name / "__init__.py"
        meta = d.MODULES / (name + "-4.0.0.dist-info") / "METADATA"
        module.parent.mkdir()
        module.touch()
        meta.parent.mkdir()
        meta.write_text(f"Name: {name}\nVersion: 4.0.0\n")
        owners[module] = owners[meta] = "python3-" + name
    for path, owner in owners.items():
        with (d.INFO / (owner + ".md5sums")).open("a") as file:
            file.write("0" * 32 + "  " + str(path).lstrip("/") + "\n")
    monkeypatch.setattr(d, "database_stamp", lambda: 1)
    (d.LISTS / "mirror_dists_trixie_InRelease").touch()
    index = d.LISTS / "mirror_dists_trixie_main_binary-amd64_Packages.lz4"
    index.touch()
    state = SimpleNamespace(
        values=values,
        owners=owners,
        commands=[],
        restic=[],
        restic_args=[],
        version="4.0.0-2+deb13u1",
        fail="",
        password="independent synthetic passphrase",
    )

    def chunks(args, *limits):
        tool = Path(args[0]).name
        state.commands.append(tool)
        if args[1] == "-S":
            yield "".join(f"{o}: {p}\n" for p, o in owners.items()).encode()
        elif "Depends" in args[2]:
            if state.fail == "depends":
                return
            yield (
                b"python3:any, python3-distro (>= 1.0)\n"
                b"python3-acme, python3:any, python3-importlib-metadata | "
                b"python3-supported-min (>= 3.10), python3-acme-abi-4 (>= 4.0)\n"
            )
        elif args[1] == "--compare-versions":
            assert tuple(args[2:]) in {
                ("1.0-1", ">=", "1.0"),
                ("3.13", ">=", "3.10"),
                ("4.0", ">=", "4.0"),
            }
        elif args[1] == "-W":
            assert len(args) == 3 and "Provides" in args[2]
            names = set(owners.values()) | {
                "python3",
                "python3.13",
                "libpython3.13-stdlib",
                "python3-distro",
                "python3-cryptography",
                "python3-openssl",
                "python3-josepy",
                "python3-requests",
            }
            state.packages = {
                name: {
                    "certbot": state.version,
                    "python3-certbot": state.version,
                    "python3-acme": "4.0.0-1",
                    "python3.13-minimal": "1.0-2" if state.fail == "runtime-update" else "1.0-1",
                    "restic": "0.18.0-1+b4",
                }.get(name, "1.0-1")
                for name in sorted(names)
            }
            provides = {
                "python3": "python3-supported-min (= 3.13)",
                "python3-acme": "python3-acme-abi-4 (= 4.0)",
            }
            yield "".join(
                f"{name}\tamd64\t{v}\tinstall ok installed\t{provides.get(name, '')}\n"
                for name, v in state.packages.items()
            ).encode()
        elif args[1] == "--verify":
            assert list(args[2:]) == ["--verify-format=rpm", *sorted(state.packages)]
            if state.fail == "changed":
                yield b"changed"
        elif tool == "sqv":
            if state.fail == "signature":
                raise tls.TLSError(d.UNAVAILABLE)
            state.data = "".join(
                f"Package: {name}\nArchitecture: amd64\nVersion: {v}\nSHA256: {'b' * 64}\n\n"
                for name, v in state.packages.items()
            ).encode()
            if state.fail in {"superseded", "candidate"}:
                other = state.data.replace(state.version.encode(), b"5.0.0-1")
                state.data = other + (state.data if state.fail == "candidate" else b"")
            date = "Date: Wed, 01 Jan 2025 00:00:00 UTC\n"
            if state.fail == "expired":
                date += "Valid-Until: Thu, 02 Jan 2025 00:00:00 UTC\n"
            Path(args[-2]).write_text(
                date
                + "Origin: Debian\nCodename: trixie\nSHA256:\n "
                + hashlib.sha256(state.data).hexdigest()
                + f" {len(state.data)} main/binary-amd64/Packages\n"
            )
        else:
            assert tool == "apt-helper"
            yield state.data + (b"tamper" if state.fail == "index" else b"")

    monkeypatch.setattr(d, "chunks", chunks)
    (tls.ETC / "tls-backup.conf").unlink()
    shutil.rmtree(b.state())
    monkeypatch.setattr(b, "LOCAL", tmp_path / "local")
    monkeypatch.setattr(b, "RESTORE_ROOT", tmp_path / "isolated")
    (tls.ETC / "backup.env").write_text(f"RESTIC_REPOSITORY={tmp_path}/other\n")
    (tls.ETC / "credentials").mkdir()
    (tls.ETC / "credentials/restic-password").write_text("synthetic application password")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("getpass.getpass", pytest.fail)

    def generate(size):
        assert size == 32
        if state.fail == "random":
            raise OSError
        return state.password

    monkeypatch.setattr(b.secrets, "token_urlsafe", generate)
    answers = iter(["yes"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    run = tls.run

    def execute(args, **kw):
        if args[0] == b.RESTIC:
            state.restic.append(args[-1])
            if state.fail == "init":
                raise InterruptedError
            return b""
        return run(args, **kw)

    monkeypatch.setattr(tls, "run", execute)

    def restic(args):
        state.restic_args.append(args.copy())
        command = args[1] if args[0] == "--no-lock" else args[0]
        state.restic.append(command)
        if state.fail == command:
            raise tls.TLSError("Interrupted")
        snapshot = "1" * 64
        manifest = b.state() / "manifest.json"
        if command == "cat":
            return json.dumps(dict(id=snapshot, version=2)).encode()
        if command == "backup":
            return json.dumps(dict(message_type="summary", snapshot_id=snapshot)).encode()
        if command == "snapshots":
            return json.dumps([dict(id=snapshot, tags=[b.TAG])]).encode()
        if command == "restore":
            destination = Path(args[3])
            for name in [*json.loads(manifest.read_bytes())["files"], str(manifest)]:
                target = b.restored_path(destination, name)
                if Path(name).is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(name, target)
        else:
            assert command == "dump"
        return manifest.read_bytes()

    monkeypatch.setattr(b, "restic", restic)
    return state


def test_debian_roundtrip_and_approval(debian_tree, monkeypatch, capsys):
    t = debian_tree
    b = tls_backup
    b.prepare_migration(t.values)
    assert t.commands == ["dpkg-query"] * 3 + ["dpkg"] * 4 + ["sqv", "apt-helper"]
    assert "python3-distro" in t.packages
    assert t.restic == ["init", "cat", "backup", "snapshots", "restore", "dump"]
    proof = b.provenance(t.values)
    assert proof["packages"]["certbot"] == "4.0.0"
    assert b.approved(proof)["packages"]["certbot"]["version"] == t.version
    previous = tuple((b.state() / name).read_bytes() for name in b.EVIDENCE)
    t.commands.clear()
    t.restic.clear()
    b.prepare_migration(t.values)
    assert len(t.commands) == 7 and t.restic == ["cat", "backup", "snapshots", "restore", "dump"]
    t.commands.clear()
    t.restic.clear()
    b.summary(t.values)
    output = capsys.readouterr().out
    assert "Local encrypted" in output and "Passed" in output and t.password not in output
    assert not t.restic and not t.commands
    t.version = "4.0.0-2+deb13u2"
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    with pytest.raises(tls.TLSError, match="Cancelled"):
        b.prepare_migration(t.values)
    assert not t.restic and previous == tuple((b.state() / n).read_bytes() for n in b.EVIDENCE)
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    t.commands.clear()
    b.prepare_migration(t.values)
    assert len(t.commands) == 9 and len(t.restic) == 5
    assert "4.0.0-2+deb13u1 -> 4.0.0-2+deb13u2" in capsys.readouterr().out
    (archive,) = b.state().glob("approval-*.json")
    assert tuple(b.encode(json.loads(archive.read_bytes())[n]) for n in b.EVIDENCE) == previous
    (b.state() / b.EVIDENCE[0]).write_bytes(previous[0])
    with pytest.raises(tls.TLSError, match="Incomplete Debian"):
        b.prepare_migration(t.values)


@pytest.mark.parametrize(
    "failure",
    [
        "owner",
        "ambiguous",
        "signature",
        "changed",
        "index",
        "cancel",
        "reuse",
        "random",
        "unknown",
        "custom",
        "dns",
        "adopted",
        "eof",
    ],
)
def test_debian_preparation_rejected(debian_tree, failure, monkeypatch, capsys):
    t = debian_tree
    t.fail = failure
    if failure == "owner":
        t.owners[tls_debian.CERTBOT] = "other"
    if failure == "ambiguous":
        t.owners[Path("duplicate")] = "certbot"
    if failure == "cancel":
        answers = iter([""])
        monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    if failure == "eof":

        def eof(prompt):
            raise EOFError

        monkeypatch.setattr("builtins.input", eof)
    if failure == "reuse":
        t.password = "synthetic application password"
    if failure == "unknown":
        tls_backup.LOCAL.mkdir()
        (tls_backup.LOCAL / "unknown").touch()
    if failure == "custom":
        t.values["FIREDASH_TLS_CERTBOT_PATH"] = str(tls_debian.CERTBOT.parent / "custom/certbot")
    if failure == "dns":
        t.values["FIREDASH_TLS_MODE"] = "letsencrypt-dns01"
    if failure == "adopted":
        t.values["FIREDASH_TLS_ADOPT_DNS01"] = "yes"
    with pytest.raises(tls.TLSError) as exc:
        tls_backup.prepare_migration(t.values)
    assert not tls_backup.state().exists() and not t.restic
    assert tls_backup.LOCAL.exists() == (failure == "unknown")
    assert t.password not in str(exc.value) + capsys.readouterr().out


@pytest.mark.parametrize("failure", ["init", "backup", "restore", "dump"])
def test_interrupted_debian_setup(debian_tree, failure):
    t = debian_tree
    t.fail = failure
    with pytest.raises(tls.TLSError):
        tls_backup.prepare_migration(t.values)
    assert (tls_backup.state() / "repository-password").read_text() == t.password
    assert not (tls_backup.state() / "restore-verified.json").exists()
    t.fail = ""
    if failure == "init":
        with pytest.raises(tls.TLSError, match="existing TLS directory"):
            tls_backup.prepare_migration(t.values)
    else:
        tls_backup.prepare_migration(t.values)
    assert t.restic.count("init") == 1


@pytest.mark.parametrize("problem", ["missing", "stale", "conflict", "replaced", "historical"])
def test_debian_status_and_host_approval(debian_tree, problem, monkeypatch, capsys):
    t = debian_tree
    b = tls_backup
    b.prepare_migration(t.values)
    capsys.readouterr()
    proof = b.state() / "restore-verified.json"
    if problem == "missing":
        proof.unlink()
    elif problem == "stale":
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now + 49 * 3600)
    elif problem == "conflict":
        (tls.ETC / "tls-backup.conf").touch()
    elif problem == "replaced":
        tls_debian.CERTBOT.write_text(f"#! {tls_debian.PYTHON}\n# changed\n")
        with pytest.raises(tls.TLSError, match="replacement"):
            b.prepare_migration(t.values)
        return
    else:
        snapshot = "1" * 64
        destination = b.RESTORE_ROOT / "earlier"
        destination.mkdir()
        b.restore(t.values, snapshot, destination)
        previous = tuple((b.state() / name).read_bytes() for name in b.EVIDENCE)
        t.version = "4.0.0-2+deb13u2"
        monkeypatch.setattr("builtins.input", lambda prompt: "yes")
        b.prepare_migration(t.values)
        with pytest.raises(tls.TLSError, match="provenance"):
            b.restore_check(t.values, destination)
        for name, data in zip(b.EVIDENCE, previous, strict=True):
            (b.state() / name).write_bytes(data)
        with pytest.raises(tls.TLSError, match="dependencies changed"):
            b.restore_check(t.values, destination)
        t.version = "4.0.0-2+deb13u1"
        b.restore_check(t.values, destination)
        return
    t.restic.clear()
    t.commands.clear()
    before = {p: p.read_bytes() for p in b.state().iterdir()}
    b.summary(t.values)
    assert (
        not t.restic
        and not t.commands
        and before == {p: p.read_bytes() for p in b.state().iterdir()}
    )
    assert ("Conflicting" if problem == "conflict" else "outdated") in capsys.readouterr().out


def test_debian_interrupted_approval_publication(debian_tree, monkeypatch):
    t = debian_tree
    b = tls_backup
    b.prepare_migration(t.values)
    previous = {p: p.read_bytes() for p in b.state().iterdir()}
    t.version = "4.0.0-2+deb13u2"
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    atomic = tls.atomic

    def interrupt(path, *args, **kwargs):
        if path.name == b.EVIDENCE[0]:
            raise InterruptedError
        atomic(path, *args, **kwargs)

    monkeypatch.setattr(tls, "atomic", interrupt)
    with pytest.raises(tls.TLSError, match="evidence publication"):
        b.prepare_migration(t.values)
    assert all(p.read_bytes() == data for p, data in previous.items())
    assert len(list(b.state().glob("approval-*.json"))) == 1


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("missing", "Missing local Debian"),
        ("unsigned", "Missing Debian InRelease"),
        ("expired", "metadata has expired"),
        ("superseded", "Installed revisions absent"),
        ("depends", "dependency metadata"),
        ("changed", "package files changed"),
        ("index", "differs from signed metadata"),
    ],
)
def test_existing_debian_evidence_diagnostics(debian_tree, problem, message):
    t = debian_tree
    t.fail = problem
    if problem == "missing":
        next(tls_debian.LISTS.glob("*Packages*")).unlink()
    if problem == "unsigned":
        next(tls_debian.LISTS.glob("*InRelease")).unlink()
    with pytest.raises(tls.TLSError, match=message):
        tls_backup.prepare_migration(t.values)
    assert not t.restic and not tls_backup.state().exists()


def test_debian_multiple_mirrors_and_newer_candidate(debian_tree):
    t = debian_tree
    t.fail = "candidate"
    for path in list(tls_debian.LISTS.iterdir()):
        path.with_name(path.name.replace("mirror_dists_trixie", "second_dists_stable")).touch()
    tls_backup.prepare_migration(t.values)
    assert t.commands.count("sqv") == 2 and t.commands.count("apt-helper") == 1
    proof = tls_backup.provenance(t.values)
    assert tls_backup.approved(proof)["packages"]["certbot"]["version"] == t.version


def test_debian_runtime_revision_preserves_interpreter_identity(debian_tree, monkeypatch):
    t = debian_tree
    tls_backup.prepare_migration(t.values)
    t.fail = "runtime-update"
    tls_debian.PYTHON.resolve().write_bytes(b"updated runtime")
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    tls_backup.prepare_migration(t.values)
    record = tls_backup.approved(tls_backup.provenance(t.values))
    assert record["packages"]["python3.13-minimal"]["version"] == "1.0-2"
    assert record["packages"]["python3-minimal"]["version"] == "1.0-1"


@pytest.mark.parametrize(
    ("dependency", "offer", "selected"),
    [
        ("python3-extra:any | python3-missing", "", {"python3-extra"}),
        ("python3-missing | python3-feature", "python3-feature", {"python3-lib"}),
        ("python3-extra | python3-feature", "python3-feature", {"python3-extra", "python3-lib"}),
        ("python3-feature, python3-feature", "python3-feature (= 4.0)", {"python3-lib"}),
        ("python3-feature (>= 4.0)", "python3-feature (= 4.0~rc1)", None),
        ("python3-feature (>= 4.0)", "python3-feature", None),
        ("python3-feature", "python3-feature (>= 4.0)", None),
        ("python3-feature", "python3-feature, python3-feature", None),
        ("python3-feature", "", None),
        ("python3-missing | python3-absent", "", None),
        ("python3-extra |", "", None),
        ("python3-extra (=> 1)", "", None),
    ],
)
def test_installed_debian_alternatives(monkeypatch, dependency, offer, selected):
    rows = [
        ("python3", "amd64", "3.13-1", "install ok installed", ""),
        ("python3-extra", "all", "1.0-1", "install ok installed", ""),
        ("python3-lib", "all", "4.1-2", "hold ok installed", offer),
        ("python3-missing", "all", "9", "deinstall ok config-files", "python3-feature (= 9)"),
    ]

    def query(*args):
        if args[1] == "--compare-versions":
            assert args[2:] == ("4.0~rc1", ">=", "4.0")
            raise tls.TLSCommandError("insufficient", 1)
        return ["python3:any", dependency]

    monkeypatch.setattr(tls_debian, "query", query)
    monkeypatch.setattr(tls_debian, "installed_rows", lambda: iter(rows))
    if selected is None:
        with pytest.raises(tls.TLSError, match="dependency metadata"):
            tls_debian.installed({"python3"})
    else:
        packages = tls_debian.installed({"python3"})
        assert list(packages) == sorted(selected | {"python3"})
        rows.reverse()
        assert packages == tls_debian.installed({"python3"})


@pytest.fixture
def debian_indexes(tmp_path, monkeypatch):
    d = tls_debian
    monkeypatch.setattr(d, "LISTS", tmp_path)
    monkeypatch.setattr(d, "RUNTIME", tmp_path)
    monkeypatch.setattr(tls, "protected_acme_file", lambda path: None)
    packages = {
        name: dict(architecture=arch, version="1.0-1")
        for name, arch in [("python3", "amd64"), ("python3-acme", "all")]
    }
    sources = {}
    calls = []

    def add(label, names=packages, issue="", sha="a"):
        prefix = label + "_dists_trixie_"
        release = tmp_path / (prefix + "InRelease")
        index = tmp_path / (prefix + "main_binary-amd64_Packages")
        if issue != "missing":
            release.touch()
        index.touch()
        data = "".join(
            f"Package: {name}\nArchitecture: {packages[name]['architecture']}\n"
            f"Version: 1.0-1\nSHA256: {sha * 64}\n\n"
            for name in names
        ).encode()
        if issue == "metadata":
            data += b"Package: python3\nVersion: 1\n\n"
        if issue == "architecture":
            data = data.replace(b"Architecture: all", b"Architecture: amd64")
        sources[index] = sources[release] = (issue, data)
        return index

    def chunks(args, *limits):
        path = Path(args[-1])
        issue, data = sources[path]
        if args[0] == "/usr/bin/sqv":
            if issue == "signature":
                raise tls.TLSCommandError("rejected", 1)
            expiry = "Valid-Until: Thu, 02 Jan 2025 00:00:00 UTC\n" if issue == "expired" else ""
            size = len(data) + (issue == "size")
            Path(args[-2]).write_text(
                "Date: Wed, 01 Jan 2025 00:00:00 UTC\n"
                + expiry
                + "Origin: Debian\nCodename: trixie\nSHA256:\n "
                + hashlib.sha256(data).hexdigest()
                + f" {size} main/binary-amd64/Packages\n"
            )
        else:
            assert args[:2] == ["/usr/lib/apt/apt-helper", "cat-file"]
            calls.append(path)
            yield data[:13]
            yield data[13:]
            if issue == "digest":
                yield b"corrupt"
            if issue == "decompress":
                raise tls.TLSCommandError("failed", 1)
            if issue == "limit":
                raise tls.TLSError(d.UNAVAILABLE)

    monkeypatch.setattr(d, "chunks", chunks)
    return add, lambda: d.archives(dict(architecture="amd64", packages=packages)), calls


@pytest.mark.parametrize(
    "issue", ["expired", "missing", "signature", "digest", "size", "metadata", "decompress"]
)
@pytest.mark.parametrize("label", ["first", "zlast"])
def test_debian_rejected_source_isolation(debian_indexes, issue, label, capsys):
    add, verify, _ = debian_indexes
    add(label, issue=issue, sha="b")
    add("middle", ["python3"])
    with pytest.raises(tls.TLSError, match="python3-acme 1.0-1"):
        verify()
    add("other", ["python3-acme"])
    assert verify() == ({"python3": "a" * 64, "python3-acme": "a" * 64}, float("inf"))
    assert "ignored 1" in capsys.readouterr().err


def test_debian_conflict_and_architecture(debian_indexes):
    add, verify, _ = debian_indexes
    add("first", issue="architecture")
    with pytest.raises(tls.TLSError, match="python3-acme 1.0-1"):
        verify()
    add("second", sha="b")
    with pytest.raises(tls.TLSError, match="Conflicting authenticated"):
        verify()


def test_debian_mirror_retry_and_limits(debian_indexes):
    add, verify, calls = debian_indexes
    first = add("first", issue="digest")
    second = add("second")
    add("third")
    verify()
    assert calls == [first, second]
    add("fourth", ["python3"], issue="limit")
    with pytest.raises(tls.TLSError, match="Cannot verify"):
        verify()
    for i in range(5):
        add(str(i))
    with pytest.raises(tls.TLSError, match="Too many"):
        verify()


def test_debian_global_trust_and_deadline(debian_indexes, monkeypatch):
    add, verify, _ = debian_indexes
    add("first")
    unsafe = add("second")
    unsafe.unlink()
    unsafe.symlink_to("other")
    with pytest.raises(tls.TLSError, match="Unsafe"):
        verify()

    def trust(path):
        if path == tls_debian.KEYRING:
            raise tls.TLSError("unsafe")

    monkeypatch.setattr(tls, "protected_acme_file", trust)
    with pytest.raises(tls.TLSError, match="keyring"):
        verify()
    with pytest.raises(tls.TLSError, match="expired during approval"):
        tls_backup.recheck({}, None, time.time() - 1)


def test_debian_stream_limits_and_executable_trust(monkeypatch):
    def reject(path):
        raise tls.TLSError("untrusted")

    monkeypatch.setattr(tls, "protected_acme_file", reject)
    with pytest.raises(tls.TLSError, match="ownership of sqv"):
        list(tls_debian.chunks(["/usr/bin/sqv"]))
    with pytest.raises(tls.TLSError, match="Cannot verify"):
        tls_debian.scan([b"x" * (1048576 + 1)], None, {})


def test_debian_comparison_is_bounded_and_reused(monkeypatch):
    calls = []
    monkeypatch.setattr(tls_debian, "query", lambda *args: calls.append(args))
    cache: dict[tuple[str, str, str], bool] = {}
    for _ in range(2):
        assert tls_debian.satisfies("1:4.0-1", ">=", "4.0", cache)
    assert calls == [("/usr/bin/dpkg", "--compare-versions", "1:4.0-1", ">=", "4.0")]
    with pytest.raises(tls.TLSError, match="dependency metadata"):
        for n in range(64):
            tls_debian.satisfies(str(n), "=", "0", cache)
    assert len(calls) == 64


@pytest.mark.parametrize(
    ("record", "path", "reason"),
    [
        ("??5??????   ", "/usr/bin/certbot", "checksum mismatch"),
        (
            "missing     ",
            "/usr/lib/python3/dist-packages/acme/client.py",
            "missing or inaccessible",
        ),
        ("??5?????? c ", "/etc/letsencrypt/cli.ini", "configuration file"),
        ("missing     ", "/usr/share/doc/certbot/changelog.gz", "missing or inaccessible"),
    ],
)
def test_debian_file_diagnostics(monkeypatch, record, path, reason):
    package = "python3-acme" if path.endswith(".py") else "certbot"

    def query(*args):
        if args[0] == "/usr/bin/dpkg":
            assert args[1:] == ("--verify", "--verify-format=rpm", "certbot", "python3-acme")
            return [record + path]
        assert args == ("/usr/bin/dpkg-query", "-S", path)
        return [f"{package}:amd64: {path}"]

    monkeypatch.setattr(tls_debian, "query", query)
    with pytest.raises(tls.TLSError, match=reason) as caught:
        tls_debian.verify_files({"python3-acme", "certbot"})
    assert package + " (" in str(caught.value) and path in str(caught.value)


@pytest.mark.parametrize("failure", ["unknown", "unsafe", "many", "owner", "command", "encoding"])
def test_debian_file_diagnostics_fail_closed(monkeypatch, failure):
    def chunks(args):
        if args[1] == "-S":
            assert len(args) <= 5
            if failure == "owner":
                raise tls.TLSCommandError("private diagnostic", 1)
            for path in args[2:]:
                yield f"certbot: {path}\n".encode()
        elif failure == "command":
            raise tls.TLSCommandError("private diagnostic", 2)
        elif failure == "encoding":
            yield b"private\xff"
        elif failure == "unknown":
            yield b"unexpected private diagnostic\n"
        elif failure == "unsafe":
            yield b"missing     /usr/../private\n??5??????   /usr/bin/\x1bprivate\n"
        else:
            for number in range(100):
                yield f"missing     /usr/bin/file{number}\n".encode()

    monkeypatch.setattr(tls_debian, "chunks", chunks)
    with pytest.raises(tls.TLSError) as caught:
        tls_debian.verify_files({"certbot"})
    message = str(caught.value)
    assert "private" not in message and message.isprintable() and len(message) < 900
    assert message.count("/usr/bin/file") == (3 if failure == "many" else 0)


@pytest.mark.parametrize("damage", ["key", "group", "owner", "write", "parent", "link", "other"])
def test_account_permissions_are_scoped(backup_tree, monkeypatch, damage):
    b, values, modes = backup_tree
    account = b.account_directory(values, tls.check_lineage(values))
    key = account / "private_key.json"
    modes[str(key)] = 0o400
    for name in ("meta.json", "regr.json"):
        modes[str(account / name)] = 0o644
    if damage == "key":
        modes[str(key)] = 0o640
    elif damage in {"group", "owner"}:
        original = b.metadata

        def metadata(path):
            info = original(path)
            if path == key:
                setattr(info, "st_gid" if damage == "group" else "st_uid", 42)
            return info

        monkeypatch.setattr(b, "metadata", metadata)
    elif damage == "write":
        modes[str(account / "meta.json")] = 0o664
    elif damage == "parent":
        modes[str(account)] = 0o755
    elif damage == "link":
        key.unlink()
        key.symlink_to("meta.json")
    else:
        other = tls.ETC / "tls/private_key.json"
        other.write_text("{}")
        modes[str(other)] = 0o400
    with pytest.raises(tls.TLSError) as exc:
        b.inventory(values)
    assert account.name not in str(exc.value)
    if damage == "key":
        assert "0400 or 0600" in str(exc.value)


@pytest.mark.parametrize("action", ["check", "migrate", "begin"])
@pytest.mark.parametrize("second", ["--base-url", "--to"])
def test_repeated_domain_target(action, second):
    from deploy.lib import admin_cli

    args = [action, "--to", NEW, second, NEW]
    for run, command in ((admin_cli.parse, ["domain", *args]), (migration.main, args)):
        with pytest.raises(SystemExit) as exc:
            run(command)
        assert exc.value.code == 2


def test_debian_validate_before_dump(debian_tree):
    t = debian_tree
    b = tls_backup
    b.prepare_migration(t.values)
    b.prepare_migration(t.values)
    b.summary(t.values)
    evidence = b.state() / "dependency-lock.txt"
    original = evidence.read_bytes()
    evidence.write_bytes(original + b" ")
    with pytest.raises(tls.TLSError, match="Incomplete Debian"):
        b.verify(t.values, migration=True)
    assert len(t.restic) == 11 and t.restic.count("restore") == 2
    assert t.restic_args[0] == t.restic_args[5] == ["cat", "config"]
    assert [args[0] for args in t.restic_args] == [
        "cat",
        "backup",
        "snapshots",
        "restore",
        "--no-lock",
    ] * 2
    evidence.write_bytes(original)
    t.fail = "dump"
    with pytest.raises(tls.TLSError, match="Interrupted"):
        b.verify(t.values, migration=True)
    assert t.restic[11:] == ["dump"]


@pytest.mark.parametrize("condition", ["initial", "stale", "changed", "valid"])
def test_domain_preview_restic_arguments(debian_tree, monkeypatch, condition):
    t = debian_tree
    b = tls_backup
    monkeypatch.setattr(migration, "application_backup", lambda: False)
    if condition == "initial":
        b.setup_local(t.values)
        (b.LOCAL / "config").touch(mode=0o400)
    else:
        b.prepare_migration(t.values)
        if condition == "stale":
            now = time.time()
            monkeypatch.setattr(time, "time", lambda: now + 49 * 3600)
        elif condition == "changed":
            t.version = "4.0.0-2+deb13u2"
    monkeypatch.setattr("builtins.input", pytest.fail)
    monkeypatch.setattr(b.secrets, "token_urlsafe", pytest.fail)
    monkeypatch.setattr(tls, "atomic", pytest.fail)

    def files():
        return {
            p: (p.stat().st_mode, p.read_bytes())
            for root in (tls.ETC, b.LOCAL)
            for p in root.rglob("*")
            if p.is_file()
        }

    before = files()
    t.restic_args.clear()
    dump = ["--no-lock", "dump", "1" * 64, str(b.state() / "manifest.json")]
    expected = [] if condition == "initial" else [dump]
    if condition == "valid":
        migration.backups(t.values, preview=True)
    else:
        with pytest.raises(migration.PreparationPending):
            migration.backups(t.values, preview=True)
        expected.append(["--no-lock", "cat", "config"])
    assert t.restic_args == expected
    assert files() == before


@LINUX
@pytest.mark.parametrize("result", ["pending", "verified", "error"])
def test_domain_dns_blocker_priority(migration_install, monkeypatch, capsys, result):
    tls.LOCK.touch()

    def dns(host):
        if host == "department.example.org":
            raise OSError
        return {"192.0.2.1"}

    def verify(values, *, migration, planning):
        assert migration and planning
        if result == "error":
            raise tls.TLSError("Repository unavailable")

    monkeypatch.setattr(tls, "dns_addresses", dns)
    monkeypatch.setattr(tls_backup, "verify", verify)
    monkeypatch.setattr(migration, "application_backup", lambda: result == "pending")
    message = "Repository unavailable" if result == "error" else "resolve BLOCKED"
    with pytest.raises(tls.TLSError, match=message):
        migration.main(["check", "--to", NEW])
    output = capsys.readouterr().out
    assert "BLOCKED DNS A/AAAA direct hosting department.example.org" in output
    assert ("automatic refresh required" in output) == (result == "pending")
    assert not migration.journal_path().exists()


def test_domain_read_only_setup_and_resume(debian_tree, monkeypatch):
    t = debian_tree
    b = tls_backup
    monkeypatch.setattr(migration, "application_backup", lambda: False)
    with pytest.raises(tls.TLSError, match="pending"):
        migration.backups(t.values, preview=True)
    assert not t.restic and not b.state().exists() and not b.LOCAL.exists()
    t.fail = "backup"
    with pytest.raises(tls.TLSError, match="snapshot creation"):
        migration.backups(t.values)
    assert not (b.state() / "last-success.json").exists()
    password = b.state() / "repository-password"
    before = password.stat().st_ino
    t.fail = ""
    monkeypatch.setattr("builtins.input", pytest.fail)
    monkeypatch.setattr(b.secrets, "token_urlsafe", pytest.fail)
    migration.backups(t.values)
    assert password.stat().st_ino == before and t.restic.count("init") == 1
    t.restic.clear()
    migration.backups(t.values)
    assert t.restic == ["dump"]
    t.version = "4.0.0-2+deb13u2"
    with pytest.raises(tls.TLSError, match="pending"):
        migration.backups(t.values, preview=True)
    assert "backup" not in t.restic
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    migration.backups(t.values)
    assert t.restic.count("backup") == 1 and t.restic.count("restore") == 1


@pytest.mark.parametrize("problem", ["future", "proof", "manifest", "unavailable", "stale"])
def test_migration_refresh_requires_intact_evidence(debian_tree, monkeypatch, problem):
    t = debian_tree
    b = tls_backup
    monkeypatch.setattr(migration, "application_backup", lambda: False)
    b.prepare_migration(t.values)
    t.restic.clear()
    if problem in {"future", "stale"}:
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now + (49 * 3600 if problem == "stale" else -60))
    elif problem == "unavailable":
        t.fail = "dump"
    else:
        filename = "manifest.json" if problem == "manifest" else "restore-verified.json"
        (b.state() / filename).write_text("{}")
    if problem == "stale":
        migration.backups(t.values)
        assert t.restic.count("backup") == 1
    else:
        with pytest.raises(tls.TLSError):
            migration.backups(t.values)
        assert "backup" not in t.restic


@LINUX
def test_guided_migration_reuses_backups_after_cancellation(migration_install, monkeypatch):
    from contextlib import contextmanager

    created = []
    locked = False
    saved = {}

    @contextmanager
    def lock():
        nonlocal locked
        assert not locked
        locked = True
        try:
            yield
        finally:
            locked = False

    def application(*, create=False):
        if create:
            assert not locked
            created.append("application")
            saved["application"] = configuration.origins(tls.settings())
        return saved.get("application") != configuration.origins(tls.settings())

    def verify(values, *, migration, planning=False):
        assert migration and locked != planning
        if saved.get("tls") != configuration.origins(values):
            assert planning
            return "snapshot required", None

    def prepare(values, *, checked, preview):
        assert not locked
        if not preview:
            created.append("tls")
            saved["tls"] = configuration.origins(values)

    monkeypatch.setattr(migration, "backup_lock", lock)
    monkeypatch.setattr(migration, "application_backup", application)
    monkeypatch.setattr(tls_backup, "verify", verify)
    monkeypatch.setattr(tls_backup, "prepare_migration", prepare)
    state = migration_install
    with pytest.raises(tls.TLSError, match="pending"):
        migration.main(["check", "--to", NEW])
    assert not created
    with pytest.raises(tls.TLSError, match="confirmation"):
        migration.main(["migrate", "--to", NEW, "--confirm-origin", OLD])
    assert configuration.origins(tls.settings()) == (OLD,)
    assert not migration.journal_path().exists() and len(state.versions) == 1
    assert created == ["tls", "application"]
    migration.main(["migrate", "--to", NEW, "--confirm-origin", NEW])
    assert configuration.origins(tls.settings()) == (NEW, OLD)
    state.pending = 1
    with pytest.raises(tls.TLSError, match="acknowledgement"):
        migration.main(["finalize", "--confirm"])
    assert created == ["tls", "application"]
    state.pending = 0
    migration.main(["finalize", "--confirm"])
    assert configuration.origins(tls.settings()) == (NEW,)
    assert created == ["tls", "application"] * 2
    assert len([cmd for cmd in state.calls if "schedule" in cmd]) == 1


@pytest.mark.parametrize("problem", ["changed", "busy", "failure", "only-app"])
def test_application_preparation_and_final_gate(migration_install, monkeypatch, problem):
    calls = []

    def application(*, create=False):
        calls.append(create)
        if create and problem == "failure":
            raise tls.TLSError("failed")
        if problem == "changed":
            return len(calls) > 1
        return not any(calls)

    monkeypatch.setattr(migration, "application_backup", application)
    if problem == "busy":

        def busy():
            raise BlockingIOError

        monkeypatch.setattr(migration, "backup_lock", busy)
    if problem == "only-app":
        migration.backups(tls.settings())
        assert calls == [False, True, False]
        return
    with pytest.raises((tls.TLSError, BlockingIOError)):
        migration.main(["begin", "--base-url", NEW, "--confirm-origin", NEW])
    assert len(migration_install.versions) == 1 and not migration.journal_path().exists()
    assert calls.count(True) == int(problem != "changed")


def test_migration_requires_configured_application_backup(tree):
    with pytest.raises(tls.TLSError, match="firedash backup setup"):
        migration.application_backup()


def test_scheduled_snapshot_after_isolated_restore(backup_tree, monkeypatch):
    b, values, _ = backup_tree
    manifest = b.state() / "manifest.json"
    snapshots: dict[str, bytes] = {}
    calls = []

    def restic(args):
        if args[0] == "backup":
            identity = ("a" if not snapshots else "b") * 64
            snapshots[identity] = manifest.read_bytes()
            return json.dumps(dict(message_type="summary", snapshot_id=identity)).encode()
        assert args[:2] == ["--no-lock", "dump"]
        calls.append(args[2])
        return snapshots[args[2]]

    monkeypatch.setattr(b, "restic", restic)
    b.backup(values)
    shutil.copyfile(b.state() / "last-success.json", b.state() / "restore-verified.json")
    b.backup(values)
    with pytest.raises(tls.TLSError, match="verify restoration"):
        b.verify(values, migration=True)
    assert b.verify(values, migration=True, planning=True)
    assert calls == list(snapshots)
    snapshots["a" * 64] = b"changed"
    with pytest.raises(tls.TLSError, match="snapshot unavailable"):
        b.verify(values, migration=True, planning=True)


@pytest.mark.parametrize("exitcode", [0, 1, 3])
def test_migration_combined_backup_subprocess(tree, monkeypatch, exitcode):
    (tls.ETC / "backup.env").touch()
    commands = []

    def run(args, **kw):
        assert args[:-1] == ["/usr/bin/python3", "-ESB", "-m", "deploy.lib.backup"]
        assert kw["cwd"] == migration.RELEASE
        commands.append(args[-1])
        return SimpleNamespace(returncode=exitcode)

    monkeypatch.setattr(migration.subprocess, "run", run)
    if exitcode == 1:
        with pytest.raises(tls.TLSError):
            migration.application_backup()
    else:
        assert migration.application_backup() == (exitcode == 3)
    if exitcode:
        with pytest.raises(tls.TLSError):
            migration.application_backup(create=True)
    else:
        assert not migration.application_backup(create=True)
    assert commands == ["domain-readiness", "backup"]
