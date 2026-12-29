# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Standalone deployment-security gate. Only run in a disposable Linux CI runner."""

import hashlib
import io
import json
import os
import re
import secrets
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from deploy.lib import tls
from deploy.lib import tls_backup as backup


def installation(root):
    tls.ETC = root / "etc"
    tls.WEBROOT = root / "webroot"
    tls.LOCK = root / "installer.lock"
    tls.WORK = root / "acme-work"
    tls.LOGS = root / "acme-logs"
    tls.HELPER = root / "tls.py"
    tls.UNITS = root / "units"
    backup.LOCAL = root / "tls-repository"
    backup.RESTORE_ROOT = root / "restore"
    tls.ETC.mkdir()
    tls.ETC.chmod(0o750)
    tls.WEBROOT.mkdir()
    host = "portal.example.test"
    cert, key = tls.paths()
    values = {
        "FIREDASH_INSTALL_SCHEMA_VERSION": "2",
        "FIREDASH_BASE_URL": "https://" + host,
        "FIREDASH_TLS_MODE": "letsencrypt-http01",
        "FIREDASH_TLS_CERT_PATH": str(cert),
        "FIREDASH_TLS_KEY_PATH": str(key),
        "FIREDASH_ACME_EMAIL": "acme@example.test",
        "FIREDASH_ACME_AGREE_TOS": "yes",
        "FIREDASH_REQUESTED_REF": "main",
    }
    tls.config.validate_install(values)
    tls.atomic(
        tls.ETC / "install.conf", "".join(f"{k}={v}\n" for k, v in values.items()).encode(), 0o640
    )
    acme = tls.acme_root(values)
    archive = acme / "archive/firedash"
    archive.mkdir(parents=True)
    live = tls.lineage(values)
    live.mkdir(parents=True)
    tls.run(
        [
            "openssl",
            "req",
            "-x509",
            "-nodes",
            "-newkey",
            "rsa:2048",
            "-days",
            "90",
            "-subj",
            "/CN=" + host,
            "-addext",
            "subjectAltName=DNS:" + host,
            "-out",
            str(archive / "fullchain1.pem"),
            "-keyout",
            str(archive / "privkey1.pem"),
        ]
    )
    for name in ("fullchain", "privkey"):
        (live / f"{name}.pem").symlink_to(f"../../archive/firedash/{name}1.pem")
    account_id = "a" * 32
    account = acme / "accounts" / str(urlsplit(tls.SERVER).hostname) / "directory" / account_id
    account.mkdir(parents=True)
    for name in ("meta.json", "regr.json", "private_key.json"):
        (account / name).write_text('{"fixture":"synthetic-account-material"}')
    (acme / "renewal").mkdir()
    (acme / "renewal/firedash.conf").write_text(
        f"[renewalparams]\nauthenticator = webroot\nserver = {tls.SERVER}\n"
        f"webroot_path = {tls.WEBROOT},\naccount = {account_id}\n"
    )
    tls.deploy(values, reload=False)
    (tls.ETC / "tls/deployed").write_text(os.readlink(cert.parent))
    return values


def exercise(root):
    values = installation(root)
    app = root / "application-repository"
    app.mkdir()
    password = tls.ETC / "credentials/restic-password"
    password.parent.mkdir()
    password.write_text(secrets.token_hex(24))
    (tls.ETC / "backup.env").write_text(
        f"RESTIC_REPOSITORY={app}\nRESTIC_PASSWORD_FILE={password}\n"
    )
    lock = root / "dependency-lock.txt"
    lock.write_text("certbot==5.7.0\nacme==5.7.0\n")
    answers = [
        "a" * 40 + " synthetic offline test approval",
        "certbot=5.7.0 acme=5.7.0",
        str(lock),
        "initialize",
    ]
    secret = secrets.token_hex(24)
    output = io.StringIO()

    def installed_versions(values, expected):
        assert expected == {"certbot": "5.7.0", "acme": "5.7.0"}

    def active():
        return {
            p: (p.stat().st_ino, hashlib.sha256(p.read_bytes()).digest())
            for p in (tls.ETC / "install.conf", *tls.paths(), *tls.lineage(values).iterdir())
        }

    before = active()
    with (
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", side_effect=answers),
        patch("getpass.getpass", return_value=secret),
        patch.object(backup, "check_versions", installed_versions),
        redirect_stdout(output),
        redirect_stderr(output),
    ):
        backup.prepare_migration(values)
        assert not any(backup.RESTORE_ROOT.iterdir())
        state = backup.state()
        proof = state / "restore-verified.json"
        record = json.loads((state / "last-success.json").read_bytes())
        assert re.fullmatch("[a-f0-9]{64}", record["snapshot"])
        assert json.loads(proof.read_bytes()) == record
        assert (state / "dependency-lock.txt").read_bytes() == lock.read_bytes()
        assert backup.repository()["RESTIC_REPOSITORY"] == str(backup.LOCAL)
        assert not any(app.iterdir())
        for path in (proof, state / "repository-password", tls.ETC / "domain-tls-backup.conf"):
            backup.private(path)
        assert (state / "repository-password").read_text() == secret != password.read_text()
        with tempfile.TemporaryDirectory(dir=backup.RESTORE_ROOT) as directory:
            destination = Path(directory)
            backup.restore(values, record["snapshot"], destination)

            def restored(path):
                return backup.restored_path(destination, str(path))

            manifest = restored(state / "manifest.json").read_bytes()
            assert hashlib.sha256(manifest).hexdigest() == record["manifest"]
            assert json.loads(manifest)["files"] == backup.inventory(values)
            for path in (tls.ETC / "tls/current", *tls.lineage(values).iterdir()):
                assert os.readlink(restored(path)) == os.readlink(path)
            assert tls.validate_pair(values, *map(restored, tls.paths())) > 0
            for excluded in (password, state / "repository-password", tls.ETC / "backup.env"):
                assert not restored(excluded).exists()
        assert before == active() and not any(backup.RESTORE_ROOT.iterdir())
        backup.verify(values, migration=True)
        proof.write_text(json.dumps(dict(record, snapshot="0" * 64)))
        try:
            backup.verify(values, migration=True)
        except tls.TLSError as error:
            assert "verify restoration" in str(error)
        else:
            raise AssertionError("Mismatched restore proof accepted")
    sensitive = (secret, password.read_text(), "PRIVATE KEY", "synthetic-account-material")
    assert all(value not in output.getvalue() for value in sensitive)
    for path in backup.LOCAL.rglob("*"):
        if path.is_file():
            encrypted = path.read_bytes()
            assert all(value.encode() not in encrypted for value in sensitive)


def main():
    if not __debug__ or sys.platform != "linux" or os.geteuid() != 0:
        raise RuntimeError("Requires Linux root and enabled assertions")
    commands = []

    def observe(event, args):
        if event == "subprocess.Popen":
            executable, argv = args[:2]
            if executable not in ("openssl", backup.RESTIC):
                raise RuntimeError("Unexpected external command")
            if executable == backup.RESTIC:
                commands.append(argv)

    sys.addaudithook(observe)
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir="/var/lib", prefix="firedash-tls-ci-") as directory:
        exercise(Path(directory))
    assert sum("init" in argv for argv in commands) == 1
    for operation in ("cat", "backup", "snapshots", "restore", "dump"):
        assert any(operation in argv for argv in commands)
    assert all("--verify" in argv for argv in commands if "restore" in argv)
    print("OK: local encrypted TLS backup and isolated restoration")


if __name__ == "__main__":
    main()
