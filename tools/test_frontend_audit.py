# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Offline distributed-asset and synthetic OSV contracts."""

import json
import shutil
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from tools import frontend_audit as audit

PACKAGES = {
    ("@example/component", "1.0.0"): ["first", "second"],
    ("@example/component", "2.0.0"): ["third"],
}
HIT = {"id": "GHSA-example", "modified": "2026-03-03T00:00:00Z"}
DETAIL = {
    **HIT,
    "aliases": ["CVE-EXAMPLE"],
    "database_specific": {"severity": "HIGH"},
    "affected": [
        {
            "package": {"ecosystem": "npm", "name": "@example/component"},
            "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "3.0.0"}]}],
        }
    ],
}


def test_installed_assets_and_browser_defaults():
    from django.template import Engine
    from rest_framework.renderers import BrowsableAPIRenderer

    from apps.tablets.api import AdoptionPreviewView

    assert BrowsableAPIRenderer in AdoptionPreviewView.renderer_classes
    template = Engine.get_default().get_template("rest_framework/base.html").source
    assert all(
        s in template for s in ["jquery-3.7.1.min.js", "bootstrap.min.js", "prettify-min.js"]
    )
    packages = audit.inventory(True)
    assert packages == audit.inventory()
    assert len(packages) == 103
    assert len(packages["bootstrap", "5.3.3"]) == 2
    assert len(packages["bootstrap", "3.4.1"]) == 2
    assert len(packages["dompurify", "3.4.13"]) == 2
    assert ("@vue/shared", "3.1.5") in packages and ("@vue/shared", "3.5.41") in packages


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    for directory in ["docs", "requirements"]:
        (tmp_path / directory).mkdir()
    for path in [
        "docs/frontend-inventory.json",
        "requirements/production.lock",
        "requirements/base.txt",
        "requirements/dev.txt",
        "requirements/production-constraints.txt",
    ]:
        shutil.copy(path, tmp_path / path)
    shutil.copytree("static/vendor", tmp_path / "static/vendor")
    monkeypatch.chdir(tmp_path)
    return Path("docs/frontend-inventory.json")


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "bytes",
        "extra",
        "sidecar",
        "swagger",
        "package",
        "duplicate",
        "embedded",
        "version",
        "missing inventory",
        "schema",
        "drf",
    ],
)
def test_inventory_drift(workspace, change):
    data = json.loads(workspace.read_text())
    path = Path(data["vendor"][0]["path"])
    match change:
        case "missing":
            path.unlink()
        case "bytes":
            path.write_bytes(b"changed")
        case "extra":
            path.with_name("new.js").touch()
        case "sidecar":
            data["sidecar_version"] = "9.0.0"
        case "swagger":
            data["swagger_assets"][0]["sha256"] = "1" * 64
        case "package":
            data["swagger_bundled_packages"].pop()
        case "embedded":
            data["vendor"][1]["packages"][1]["version"] = "2.11.9"
        case "duplicate":
            data["vendor"].append(data["vendor"][0])
        case "version":
            data["vendor"][0]["packages"][0]["version"] = "5.0.1"
        case "schema":
            data["member_declaration"]["packages"] = []
        case "drf":
            data["drf_assets"].pop()
    workspace.write_text(json.dumps(data))
    if change == "missing inventory":
        workspace.unlink()
    with pytest.raises(audit.ERRORS):
        audit.inventory(True)


def mock_osv(monkeypatch, *responses):
    mock = Mock(side_effect=responses)
    monkeypatch.setattr(audit, "request", mock)
    return mock


def test_paginated_deduplication(monkeypatch):
    mock = mock_osv(
        monkeypatch,
        {"results": [{"vulns": [HIT]}, {"next_page_token": "next"}]},
        {"results": [{"vulns": [HIT]}]},
        DETAIL,
    )
    report = audit.scan(PACKAGES, 10)
    assert report["complete"] and report["observed"] == 2
    a, b = report["findings"]
    assert a["parents"] == ["first", "second"] and b["parents"] == ["third"]
    assert a["fix_versions"] == ["3.0.0"] and b["aliases"] == ["CVE-EXAMPLE"]
    assert mock.call_count == 3
    assert mock.call_args_list[1].args[2]["queries"] == [
        {
            "package": {"name": "@example/component", "ecosystem": "npm"},
            "version": "2.0.0",
            "page_token": "next",
        }
    ]


@pytest.mark.parametrize(
    "result",
    [
        {},
        {"results": []},
        {"results": [{}]},
        {"results": [None, {}]},
        {"results": [{}, {"error": 1}]},
        {"results": [{}, {"vulns": "invalid"}]},
        {"results": [{}, {"vulns": [{"id": "bad id"}]}]},
    ],
)
def test_bad_batch(monkeypatch, result):
    mock_osv(monkeypatch, result)
    assert not audit.scan(PACKAGES, 1)["complete"]


def test_empty_batch_matches(monkeypatch):
    mock_osv(monkeypatch, {"results": [{}, {"vulns": []}]})
    report = audit.scan(PACKAGES, 1)
    assert report["complete"] and not report["findings"]


def test_pagination_bound(monkeypatch):
    pages = [{"results": [{"next_page_token": str(i)}] * 2} for i in range(audit.PAGES)]
    mock = mock_osv(monkeypatch, *pages)
    assert not audit.scan(PACKAGES, 1)["complete"]
    assert mock.call_count == audit.PAGES


@pytest.mark.parametrize(
    "detail",
    [
        TimeoutError(),
        {},
        dict(DETAIL, id="other"),
        dict(DETAIL, affected=[]),
        dict(DETAIL, aliases="bad"),
    ],
)
def test_details_required_but_identifier_retained(monkeypatch, detail):
    mock_osv(monkeypatch, {"results": [{}, {"vulns": [HIT]}]}, detail)
    report = audit.scan(PACKAGES, 1)
    assert not report["complete"]
    assert report["findings"][0]["id"] == HIT["id"]


@pytest.mark.parametrize(
    ("response", "calls"),
    [
        (TimeoutError(), 2),
        (HTTPError("example", 429, "limited", Message(), None), 1),
        (HTTPError("example", 503, "failed", Message(), None), 2),
        (b" " * 100, 1),
        (b'{"results":', 1),
        (b'{"a":1,"a":2}', 1),
    ],
)
def test_bounded_request_failures(monkeypatch, response, calls):
    monkeypatch.setattr(audit, "LIMIT", 50)
    monkeypatch.setattr(audit, "sleep", Mock())
    opener = Mock(side_effect=[BytesIO(response) if isinstance(response, bytes) else response] * 2)
    monkeypatch.setattr(audit, "urlopen", opener)
    with pytest.raises(audit.ERRORS):
        audit.request("querybatch", audit.monotonic() + 10, {})
    assert opener.call_count == calls


def test_http_truncated_and_exhausted_budget(monkeypatch):
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = b"{}"
    response.headers = {"Content-Length": "3"}
    opener = Mock(return_value=response)
    monkeypatch.setattr(audit, "urlopen", opener)
    with pytest.raises(ValueError):
        audit.request("querybatch", audit.monotonic() + 1)
    with pytest.raises(TimeoutError):
        audit.request("querybatch", 0)
    opener.assert_called_once()


def test_detail_metadata_mismatch_and_unavailable_page(monkeypatch):
    mock_osv(
        monkeypatch,
        {"results": [{"vulns": [HIT], "next_page_token": "abc"}, {}]},
        TimeoutError(),
        dict(DETAIL, modified="2026-03-04T00:00:00Z"),
    )
    result = audit.scan(PACKAGES, 10)
    assert not result["complete"] and result["observed"] == 1
    assert len(result["errors"]) == 3
    assert result["findings"][0]["id"] == HIT["id"]


@pytest.mark.parametrize(
    "file",
    [
        "base.txt",
        "production-constraints.txt",
        "production.lock",
        "missing",
        "wrong",
        "duplicate",
        "policy",
    ],
)
def test_delivery_evidence(workspace, file):
    pin = "drf-spectacular-sidecar==2026.10.1"
    if file == "policy":
        workspace.write_text(
            workspace.read_text().replace("development-only", "production-delivered")
        )
    elif file in {"missing", "wrong", "duplicate"}:
        dev = Path("requirements/dev.txt")
        dev.write_text(
            dev.read_text().replace(
                pin, {"missing": "", "wrong": pin + "1", "duplicate": pin + "\n" + pin}[file]
            )
        )
    else:
        path = Path("requirements") / file
        path.write_text(
            path.read_text()
            + pin
            + (" --hash=sha256:" + "a" * 64 if file.endswith("lock") else "")
            + "\n"
        )
    with pytest.raises(ValueError):
        audit.inventory()


def test_exposure_partition():
    from collections import Counter

    packages = audit.inventory()
    assert (
        len(
            json.loads(Path("docs/frontend-inventory.json").read_text())["swagger_bundled_packages"]
        )
        == 90
    )
    assert Counter(
        scope for parents in packages.values() for scope in audit.exposures(parents)
    ) == {"production-delivered": 9, "development-only": 92, "production-installed-excluded": 2}
