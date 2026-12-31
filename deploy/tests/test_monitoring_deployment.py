# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Disposable provisioning, backup and reverse-proxy tests for monitoring."""

import http.client
import json
import os
import shutil
import socket
import ssl
import subprocess
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep

import pytest

from apps.health import tokens

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "deploy/nginx/fire-backend.conf"
STATE_DIRECTORY = "/var/lib/fire-backend/monitoring"


def test_installer_provisions_private_directory_and_preserves_existing_state(tmp_path):
    source = (ROOT / "deploy/scripts/create-service-users.sh").read_text()
    start = source.index("monitoring_dir=")
    end = source.index("install -d -o root -g fire_backend", start)
    state = tmp_path / "monitoring"
    script = (
        source[start:end]
        .replace(STATE_DIRECTORY, str(state))
        .replace(" -o fire_backend -g fire_backend", "")
        .replace("fire_backend:fire_backend:700", f"{os.geteuid()}:{os.getegid()}:700")
        .replace("%U:%G:%a", "%u:%g:%a")
    )
    tmpfiles = (ROOT / "deploy/systemd/fire-backend.tmpfiles.conf").read_text()
    assert f"d {STATE_DIRECTORY} 0700 fire_backend fire_backend -" in tmpfiles.splitlines()
    subprocess.run(["bash", "-ec", script], check=True)
    assert state.stat().st_mode & 0o777 == 0o700 and not list(state.iterdir())
    token_file = state / "token.json"
    token_file.write_text("synthetic credential state")
    token_file.chmod(0o600)
    subprocess.run(["bash", "-ec", script], check=True)
    assert token_file.read_text() == "synthetic credential state"
    assert token_file.stat().st_mode & 0o777 == 0o600
    state.rename(tmp_path / "previous")
    state.symlink_to(tmp_path / "previous", target_is_directory=True)
    assert subprocess.run(["bash", "-ec", script], capture_output=True).returncode == 1
    assert (tmp_path / "previous/token.json").read_text() == "synthetic credential state"


def test_backup_selects_only_explicit_sources_and_no_static_alias_matches():
    from deploy.lib.backup import CONFIGS, CREDENTIALS, ROOTS, storage_roots

    # Assert the explicit inventory here and the emitted archive contents in
    # test_backup_recovery.py, both in deployment-security.
    assert ROOTS == {
        "REFERENCE_DATA_ACCEPTED_ROOT": "/var/lib/fire-backend/fire-plans",
        "PUBLICATION_ARTIFACT_ROOT": "/var/lib/fire-backend/publications",
    }
    assert set(CONFIGS) == {"fire-backend.env", "install.conf"}
    assert set(CREDENTIALS) == {
        "application-secret-kek-ring.json",
        "publication-kek",
        "publication-signing-key",
        "publication-signing-public-key",
        "publication-signing-public-key-ring.json",
        "report-transfer-keyring.json",
        "feedback-keyring.json",
        "feedback-public-key.json",
        "report-transfer-public-key.json",
    }
    root = Path("/var/lib/fire-backend/fire-plans")
    _, excluded = storage_roots({"REPORT_TRANSFER_ROOT": str(root / "spool")})
    assert root / "spool" in excluded
    state = Path(STATE_DIRECTORY)
    for line in TEMPLATE.read_text().splitlines():
        directive = line.strip().removesuffix(";").split()
        if directive and directive[0] in ("alias", "root"):
            assert not state.is_relative_to(Path(directive[1]))


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _UpstreamServer(ThreadingHTTPServer):
    entered: Event
    release: Event
    guarded: bool
    denied: Event


class _Upstream(BaseHTTPRequestHandler):
    server: _UpstreamServer

    def do_GET(self):
        if self.server.guarded and self.path.partition("?")[0] == tokens.APPLICATION_PATH:
            try:
                with tokens.evaluation_guard():
                    self._respond()
            except tokens.LockBusy:
                self.server.denied.set()
                self._json(429, {"error": "too_many_requests"})
        else:
            self._respond()

    def _respond(self):
        if self.path == "/health/application?hold=yes":
            self.server.entered.set()
            self.server.release.wait(timeout=10)
        self._json(
            200,
            {
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "peer": self.headers.get("X-Forwarded-For"),
                "cookie": self.headers.get("Cookie"),
            },
        )

    def _json(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        with suppress(BrokenPipeError, ConnectionResetError):
            self.end_headers()
            self.wfile.write(data)

    def log_message(self, *_args):
        pass


@contextmanager
def _proxy(tmp_path, *, guarded=False) -> Iterator[tuple[int, int, _UpstreamServer]]:
    nginx = shutil.which(os.environ.get("FIREDASH_TEST_NGINX", "nginx"))
    openssl = shutil.which("openssl")
    if not nginx or not openssl:
        pytest.skip("nginx and openssl are required for disposable runtime validation")
    http_port, https_port = _free_port(), _free_port()
    certificate, key = tmp_path / "tls.crt", tmp_path / "tls.key"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-nodes",
            "-newkey",
            "rsa:2048",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=10,
    )
    with _UpstreamServer(("127.0.0.1", 0), _Upstream) as upstream:
        upstream.entered, upstream.release = Event(), Event()
        upstream.guarded, upstream.denied = guarded, Event()
        worker = Thread(target=upstream.serve_forever, daemon=True)
        worker.start()
        site = (
            TEMPLATE.read_text()
            .replace("listen [::]:80 default_server;", "")
            .replace("listen [::]:443 ssl default_server;", "")
            .replace("listen 80 default_server;", f"listen 127.0.0.1:{http_port} default_server;")
            .replace(
                "listen 443 ssl default_server;",
                f"listen 127.0.0.1:{https_port} ssl default_server;",
            )
            .replace("unix:/run/fire-backend/gunicorn.sock", f"127.0.0.1:{upstream.server_port}")
            .replace("__SERVER_NAME__", "localhost")
            .replace("__TLS_CERT_PATH__", str(certificate))
            .replace("__TLS_KEY_PATH__", str(key))
            .replace("/var/log/nginx/fire-backend-access.log", str(tmp_path / "access.log"))
        )
        config = tmp_path / "nginx.conf"
        config.write_text(
            "daemon off; master_process off; pid nginx.pid; error_log stderr;\n"
            "events { worker_connections 32; }\n"
            "http { client_body_temp_path client_body; proxy_temp_path proxy; "
            "fastcgi_temp_path fastcgi; uwsgi_temp_path uwsgi; scgi_temp_path scgi;\n"
            f"{site}\n}}\n"
        )
        argv = [nginx, "-p", str(tmp_path), "-c", str(config), "-e", "stderr"]
        try:
            subprocess.run([*argv, "-t"], check=True, capture_output=True, timeout=5)
            with subprocess.Popen(argv, stderr=subprocess.PIPE) as proxy:
                try:
                    # Wait for the process to accept connections without consuming a poll.
                    for _ in range(50):
                        if proxy.poll() is not None:
                            _, stderr = proxy.communicate()
                            pytest.fail(stderr.decode())
                        try:
                            with socket.create_connection(("127.0.0.1", https_port), timeout=0.1):
                                break
                        except ConnectionRefusedError:
                            Event().wait(0.02)
                    else:
                        pytest.fail("Disposable Nginx did not begin listening")
                    yield https_port, http_port, upstream
                finally:
                    proxy.terminate()
                    proxy.communicate(timeout=5)
        finally:
            upstream.release.set()
            upstream.shutdown()
            worker.join(timeout=5)


def _request(port, path, tmp_path, *, peer="127.0.0.1", spoof="203.0.113.1"):
    # The certificate and origin are generated locally for this isolated test.
    context = ssl.create_default_context(cafile=str(tmp_path / "tls.crt"))
    connection = http.client.HTTPSConnection(
        "127.0.0.1",
        port,
        context=context,
        source_address=(peer, 0),
        timeout=5,
    )
    try:
        connection.request(
            "GET",
            path,
            headers={
                "Authorization": "Bearer synthetic",
                "X-Forwarded-For": spoof,
                "Cookie": "sessionid=synthetic",
            },
        )
        response = connection.getresponse()
        body = response.read()
        if response.getheader("Content-Type") == "application/json":
            body = json.loads(body)
        return response.status, body, response.getheader("Cache-Control")
    finally:
        connection.close()


def test_nginx_ip_burst_and_normalized_route_share_limits(tmp_path):
    with _proxy(tmp_path) as (port, http_port, _):
        for path in ("/health/application", "/health//application", "/health/%61pplication"):
            status, body, _ = _request(port, path, tmp_path)
            assert status == 200
            assert body == {
                "path": "/health/application",
                "auth": "Bearer synthetic",
                "peer": "127.0.0.1",
                "cookie": None,
            }
        # The global bucket frees a slot after five seconds, before the
        # original socket peer's bucket frees one after ten seconds.
        sleep(5.25)
        assert _request(port, "/health/application", tmp_path, spoof="203.0.113.99") == (
            429,
            {"error": "too_many_requests"},
            "no-store",
        )
        assert _request(port, "/health/application", tmp_path, peer="127.0.0.2")[0] == 200
        assert _request(port, "/health/live", tmp_path)[0] == 200
        assert _request(port, "/health/ready", tmp_path)[0] == 200
        plain = http.client.HTTPConnection("127.0.0.1", http_port, timeout=5)
        try:
            plain.request("GET", "/health/application?token=synthetic")
            response = plain.getresponse()
            assert response.status == 404 and response.getheader("Location") is None
            assert json.loads(response.read()) == {"error": "not_found"}
        finally:
            plain.close()


def test_nginx_privacy_paths_share_peer_limit_and_keep_credentials_out_of_logs(tmp_path):
    with _proxy(tmp_path) as (port, _, _):
        prefix = "/privacy/aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
        credential = "disposable-privacy-token"
        for index in range(90):
            path = f"{prefix}/" if index % 2 == 0 else f"{prefix}/access/{credential}/"
            status, body, cache = _request(port, path, tmp_path, spoof=f"203.0.113.{index + 1}")
            assert cache == "private, no-store"
            if status == 429:
                break
            assert status == 200 and body["peer"] == "127.0.0.1"
        else:
            pytest.fail("The privacy routes did not share the socket peer limit")
        assert _request(port, f"{prefix}/logout/", tmp_path, peer="127.0.0.2")[0] == 200
        assert _request(port, "/health/live", tmp_path)[0] == 200
    log = tmp_path / "access.log"
    assert not log.exists() or credential not in log.read_text()


def test_nginx_global_rate_limits_multiple_sources(tmp_path):
    with _proxy(tmp_path) as (port, _, _):
        for last in range(1, 4):
            assert _request(port, "/health/application", tmp_path, peer=f"127.0.0.{last}")[0] == 200
        assert _request(port, "/health/application", tmp_path, peer="127.0.0.4")[0] == 429


def test_nginx_concurrency_rejects_a_second_source(tmp_path):
    with _proxy(tmp_path) as (port, _, upstream), ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(_request, port, "/health/application?hold=yes", tmp_path)
        try:
            assert upstream.entered.wait(timeout=4)
            assert _request(port, "/health/application", tmp_path, peer="127.0.0.2")[0] == 429
            assert _request(port, "/health/live", tmp_path)[0] == 200
        finally:
            upstream.release.set()
        assert first.result(timeout=5)[0] == 200


def test_nginx_disconnect_releases_proxy_slot_but_evaluation_stays_locked(tmp_path, settings):
    directory = tmp_path / "monitoring"
    directory.mkdir(mode=0o700)
    settings.MONITORING_STATE_DIR = directory
    with _proxy(tmp_path, guarded=True) as (port, _, upstream):
        context = ssl.create_default_context(cafile=str(tmp_path / "tls.crt"))
        first = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=5)
        try:
            first.request("GET", "/health/application?hold=yes")
            assert upstream.entered.wait(timeout=4)
        finally:
            first.close()
        limit = monotonic() + 3
        access_log = tmp_path / "access.log"
        while monotonic() < limit:
            if any(line.split()[1] == "499" for line in access_log.read_text().splitlines()):
                break
            sleep(0.02)
        else:
            pytest.fail("Nginx did not record the disconnected poll")
        assert _request(port, "/health/application", tmp_path, peer="127.0.0.2") == (
            429,
            {"error": "too_many_requests"},
            "no-store",
        )
        assert upstream.denied.is_set()
