# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_privacy_mail_service_is_separate_and_managed():
    deploy = ROOT / "deploy"
    service = (deploy / "systemd/fire-privacy-delivery.service").read_text()
    timer = (deploy / "systemd/fire-privacy-delivery.timer").read_text()
    systemd = (deploy / "lib/systemd.sh").read_text()
    assert "User=fire_backend" in service
    assert "manage.py deliver_privacy_mail" in service
    assert "ProtectSystem=strict" in service
    assert "LoadCredential=application-secret-kek-ring:" in service
    assert "report-transfer-keyring" not in service
    assert "publication-signing-key" not in service
    assert "OnUnitActiveSec=30s" in timer
    assert "Unit=fire-privacy-delivery.service" in timer
    assert "fire-privacy-delivery.timer" in systemd.split("activate_timers()", 1)[1]
    assert "fire-privacy-delivery.service" in systemd.split("quiesce()", 1)[1]


def test_privacy_https_route_is_bounded_and_never_logs_token_paths():
    nginx = (ROOT / "deploy/nginx/fire-backend.conf").read_text()
    _, plaintext, tls = nginx.split("location ^~ /privacy/ {")
    assert "return 404;" in plaintext.split("}", 1)[0]
    route = tls.split("}", 1)[0]
    for directive in (
        "access_log off;",
        "error_log /dev/null crit;",
        'proxy_set_header Referer "";',
        "proxy_set_header X-Forwarded-For $remote_addr;",
        "client_max_body_size 16k;",
        "proxy_hide_header Cache-Control;",
        "proxy_hide_header Referrer-Policy;",
        'add_header Cache-Control "private, no-store" always;',
        "add_header Referrer-Policy no-referrer always;",
    ):
        assert directive in route


def test_privacy_rate_protection_uses_the_peer_and_inherits_shared_limits():
    nginx = (ROOT / "deploy/nginx/fire-backend.conf").read_text()
    assert nginx.split("map $uri $fire_privacy_entry {", 1)[1].split("}", 1)[0].split() == [
        "default",
        '"";',
        "~^/privacy/",
        "$binary_remote_addr;",
    ]
    assert "limit_req_zone $fire_privacy_entry zone=fire_privacy_entry:10m rate=120r/m;" in nginx
    https_server = nginx.split("listen 443 ssl default_server;", 1)[1]
    server_directives = https_server.split("    location ", 1)[0]
    assert "limit_req zone=fire_public_entry burst=40 nodelay;" in server_directives
    assert "limit_req zone=fire_privacy_entry burst=60 nodelay;" in server_directives
    assert "limit_req_status 429;" in server_directives
    privacy_location = https_server.split("location ^~ /privacy/ {", 1)[1].split("}", 1)[0]
    assert "limit_req" not in privacy_location
