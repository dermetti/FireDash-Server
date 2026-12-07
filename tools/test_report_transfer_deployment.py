# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Installer runtime probe coverage without entering host namespaces or services."""

import hashlib
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from apps.report_transfer.contract import TransferError


@pytest.fixture
def helper():
    return runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "deploy/scripts/report-transfer-credential.py")
    )["main"]


@pytest.mark.parametrize(
    ("mode", "identity"), [("web", "fire_backend"), ("delivery", "fire_publication")]
)
def test_probe_uses_running_process_environment_without_secret_arguments(
    helper, monkeypatch, capsys, mode, identity
):
    environment = {
        "DJANGO_SETTINGS_MODULE": "config.settings.production",
        "CREDENTIALS_DIRECTORY": "/run/credentials/fire-backend.service",
        "POSTGRES_PASSWORD": "synthetic-database-password",
    }
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda _: b"\0".join(f"{k}={v}".encode() for k, v in environment.items()),
    )
    fingerprint, digest = "a" * 64, "b" * 64
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=digest + "\n"))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "helper",
            "probe",
            "123",
            "/srv/firedash/current",
            "v2",
            "https://fire.test",
            mode,
            fingerprint,
        ],
    )
    helper()
    args, kwargs = run.call_args
    assert args[0][:9] == [
        "nsenter",
        "--target",
        "123",
        "--mount",
        "--",
        "runuser",
        "-u",
        identity,
        "--",
    ]
    assert args[0][-5:] == ["runtime", "v2", "https://fire.test", mode, fingerprint]
    assert environment["POSTGRES_PASSWORD"] not in str(args)
    assert kwargs["env"]["POSTGRES_PASSWORD"] == environment["POSTGRES_PASSWORD"]
    assert kwargs["check"] and kwargs["stdout"] == subprocess.PIPE
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert capsys.readouterr().out == digest + "\n"
    run.return_value.stdout = "unexpected output"
    with pytest.raises(ValueError):
        helper()
    assert not capsys.readouterr().out
    # Failed namespace entry / application validation cannot look successful.
    run.side_effect = subprocess.CalledProcessError(1, "nsenter")
    with pytest.raises(subprocess.CalledProcessError):
        helper()


@pytest.fixture(scope="module")
def private_pem():
    return (
        rsa.generate_private_key(public_exponent=65537, key_size=3072)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode("ascii")
    )


@pytest.mark.parametrize(
    ("mode", "fault"),
    [
        ("web", None),
        ("web", "missing-private"),
        ("web", "mismatched-private"),
        ("web", "active"),
        ("web", "origin"),
        ("web", "spool"),
        ("web", "spool-denied"),
        ("delivery", None),
        ("delivery", "missing-public"),
        ("delivery", "malformed-public"),
        ("delivery", "unexpected-public"),
        ("delivery", "writable-public"),
        ("delivery", "private-mount"),
        ("delivery", "private-source"),
        ("delivery", "spool-readable"),
        ("delivery", "path"),
    ],
)
def test_runtime_probe_checks_real_configuration(
    helper, monkeypatch, settings, tmp_path, private_pem, capsys, mode, fault
):
    credential = tmp_path / "report-transfer-keyring"
    public = tmp_path / "report-transfer-public-key"
    public_pem = (
        serialization.load_pem_private_key(private_pem.encode("ascii"), password=None)
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode("ascii")
    )
    public.write_text(json.dumps({"kid": "v2", "public_key_pem": public_pem}), encoding="ascii")
    if mode == "web" or fault == "private-mount":
        credential.write_text(json.dumps({"keys": {"v2": private_pem}}), encoding="ascii")
    settings.REPORT_TRANSFER_KEYRING_PATH = credential
    settings.REPORT_TRANSFER_PUBLIC_KEY_PATH = public
    settings.REPORT_TRANSFER_ACTIVE_KEY = "v2"
    spool = "/var/spool/firedash-reports"
    settings.REPORT_TRANSFER_ROOT = spool
    settings.FIREDASH_PUBLIC_ORIGIN = "https://fire.test"
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "config.settings.production")

    def access(path, flags):
        if path == spool:
            return (mode == "web" and fault != "spool-denied") or (
                fault == "spool-readable" and flags == os.R_OK
            )
        if path == public:
            return fault == "writable-public"
        return fault == "private-source"

    monkeypatch.setattr(os, "access", access)
    fingerprint = hashlib.sha256(public_pem.encode("ascii")).hexdigest()
    if fault == "unexpected-public":
        fingerprint = "0" * 64
    monkeypatch.setattr(
        sys, "argv", ["helper", "runtime", "v2", "https://fire.test", mode, fingerprint]
    )
    if fault == "missing-private":
        credential.unlink()
    elif fault == "missing-public":
        public.unlink()
    elif fault == "malformed-public":
        public.write_text("{", encoding="ascii")
    elif fault == "mismatched-private":
        other_pem = (
            rsa.generate_private_key(public_exponent=65537, key_size=3072)
            .private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            .decode("ascii")
        )
        credential.write_text(json.dumps({"keys": {"v2": other_pem}}), encoding="ascii")
    elif fault == "active":
        settings.REPORT_TRANSFER_ACTIVE_KEY = "other"
    elif fault == "origin":
        settings.FIREDASH_PUBLIC_ORIGIN = "https://other.test"
    elif fault == "spool":
        settings.REPORT_TRANSFER_ROOT = Path("/var/lib/fire-backend/reports")
    elif fault == "path":
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path / "other"))
    if fault:
        with pytest.raises((ValueError, KeyError, TransferError)):
            helper()
        assert not capsys.readouterr().out
    else:
        helper()
        from apps.report_transfer.contract import canonical, configuration

        expected = hashlib.sha256(canonical(configuration())).hexdigest()
        assert capsys.readouterr().out.strip() == expected
