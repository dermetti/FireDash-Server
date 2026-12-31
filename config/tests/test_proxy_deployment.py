# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Keep the deployment boundary used for client-IP attribution explicit."""

import re
from pathlib import Path


def test_nginx_replaces_forwarded_address_on_every_proxy_location():
    root = Path(__file__).resolve().parents[2]
    nginx = (root / "deploy/nginx/fire-backend.conf").read_text()
    proxy_count = nginx.count("proxy_pass http://fire_backend;")
    assert proxy_count > 0
    # Match this template's four-space outer locations, including their children.
    # Nginx inherits proxy_set_header as a set only when a child defines none.
    # Each outer proxy location must replace client headers; its nested proxy
    # locations must inherit the complete set without introducing overrides.
    proxy_locations = [
        match.group(1)
        for match in re.finditer(r"^    location [^\n]+\{\n(.*?)^    \}", nginx, re.M | re.S)
        if "proxy_pass" in match.group(1)
    ]
    assert sum(block.count("proxy_pass http://fire_backend;") for block in proxy_locations) == (
        proxy_count
    )
    for block in proxy_locations:
        headers = [line for line in block.splitlines() if "proxy_set_header" in line]
        assert headers
        assert all(line.startswith("        proxy_set_header ") for line in headers)
        for header in (
            "Host $host",
            "X-Real-IP $remote_addr",
            "X-Forwarded-For $remote_addr",
            "X-Forwarded-Proto $scheme",
        ):
            assert headers.count(f"        proxy_set_header {header};") == 1
    assert nginx.count("proxy_set_header X-Forwarded-For $remote_addr;") == len(proxy_locations)
    assert "$proxy_add_x_forwarded_for" not in nginx
    socket = (root / "deploy/systemd/fire-backend.socket").read_text()
    assert "ListenStream=/run/fire-backend/gunicorn.sock" in socket
    assert "SocketUser=fire_backend" in socket
    assert "SocketGroup=www-data" in socket
    assert "SocketMode=0660" in socket
    assert "DirectoryMode=0750" in socket
    gunicorn = (root / "deploy/gunicorn/gunicorn.conf.py").read_text()
    assert 'bind = "unix:/run/fire-backend/gunicorn.sock"' in gunicorn


def test_credential_logging_boundaries():
    import logging
    import runpy
    from types import SimpleNamespace

    root = Path(__file__).resolve().parents[2]
    nginx = (root / "deploy/nginx/fire-backend.conf").read_text()
    for listen in ("80", "[::]:80", "443 ssl", "[::]:443 ssl"):
        assert f"listen {listen} default_server;" in nginx
    # Both servers suppress parser errors and each credential proxy has a
    # local discard policy that survives changes to the enclosing server.
    assert nginx.count("error_log /dev/null crit;") == 5
    assert "location ^~ /accounts/setup {" in nginx
    # Select proxy locations so the HTTP-only monitoring rejection is excluded.
    proxy_locations = {
        location: block.splitlines()
        for location, block in re.findall(
            r"^    location ([^\n]+) \{\n(.*?)^    \}", nginx, re.M | re.S
        )
        if "        proxy_pass http://fire_backend" in block
    }
    strip_referer = '        proxy_set_header Referer "";'
    for location in ("^~ /reports/access/", "^~ /privacy/", "= /health/application"):
        assert strip_referer in proxy_locations[location], location
    for location in ("^~ /reports/access/", "^~ /privacy/", "^~ /accounts/setup"):
        assert "        access_log off;" in proxy_locations[location]
        assert "        error_log /dev/null crit;" in proxy_locations[location]
        for header in ("Cache-Control", "Referrer-Policy", "X-Robots-Tag"):
            lines = proxy_locations[location]
            assert lines.count(f"        proxy_hide_header {header};") == 1
            assert sum(line.startswith(f"        add_header {header} ") for line in lines) == 1
    # Setup must retain the Referer for the CSRF fallback.
    assert strip_referer not in proxy_locations["^~ /accounts/setup"]
    format_ = nginx.split("log_format fire_backend_safe", 1)[1].split(";", 1)[0]
    assert format_.strip() == "'$request_id $status $body_bytes_sent $request_time'"
    config = runpy.run_path(str(root / "deploy/gunicorn/gunicorn.conf.py"))
    logs = SimpleNamespace(
        error_log=logging.Logger("gunicorn-test-error"),
        access_log=logging.Logger("gunicorn-test-access"),
    )
    config["on_starting"](SimpleNamespace(log=logs))
    for logger in (logs.error_log, logs.access_log):
        for target in (
            "/accounts/setup/disposable?token=disposable",
            "/privacy/department/access/disposable/",
            "%252fprivacy%252fdepartment%252faccess%252fdisposable?secret=disposable",
        ):
            record = logging.LogRecord(
                logger.name, logging.ERROR, __file__, 1, "Rejected %s", (target,), None
            )
            assert logger.filter(record)
            assert "disposable" not in record.getMessage()
