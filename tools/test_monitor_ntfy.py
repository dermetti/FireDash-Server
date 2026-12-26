# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Offline direct delivery, evidence and priority contracts."""

import json
from unittest.mock import Mock

import pytest

from tools import monitor_ntfy as direct

ROW = dict(
    name="@example/tool",
    version="1.0",
    ids=["GHSA-example", "CVE-2099-0001"],
    severity=["HIGH"],
    status="unreviewed",
    environments=["production", "dev"],
    fixes=[],
)
REPORT = dict(mode="strict", revision="a" * 40, complete=True, findings=[ROW])
ENV: dict[str, str] = dict(
    IS_FORK="false",
    GITHUB_EVENT_NAME="schedule",
    DEFAULT_BRANCH="main",
    GITHUB_REF="refs/heads/main",
    GITHUB_REPOSITORY="fixture/example",
    GITHUB_RUN_ID="42",
    GITHUB_SHA="a" * 40,
    SCAN="success",
    HEARTBEAT="success",
    PUBLICATION="success",
    SECURITY_COMPLETE="true",
    SECURITY_NTFY_URL="https://invalid.example/",
    SECURITY_NTFY_TOPIC="fixture-topic",
    SECURITY_NTFY_TOKEN="tk_" + "x" * 30,
)


@pytest.fixture
def connection(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    direct.DEST.mkdir()
    (direct.DEST / "monitoring.json").write_text(json.dumps(REPORT))
    conn = Mock()
    monkeypatch.setattr(direct, "HTTPSConnection", conn)
    response = conn.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = b'{"id":"abc123","event":"message","topic":"fixture-topic"}'
    return conn


@pytest.mark.parametrize(
    ("level", "moderate", "status", "priority"),
    [
        ("CRITICAL", False, "pending", 5),
        ("HIGH", False, "expired", 4),
        ("LOW", True, "unreviewed", None),
        ("MODERATE", False, "unreviewed", None),
        ("MODERATE", True, "unreviewed", 3),
        ("UNKNOWN", False, "unreviewed", 3),
        ("CRITICAL", True, "accepted", None),
        ("HIGH", True, "not_applicable", None),
    ],
)
def test_policy(level, moderate, status, priority):
    alert = direct.notification(
        REPORT | dict(findings=[ROW | dict(severity=[level], status=status)]), moderate, []
    )
    assert (alert and alert["priority"]) == priority
    if level == "UNKNOWN":
        assert "Schweregrad prüfen" in alert["message"]
    if status == "expired":
        assert "abgelaufen" in alert["message"]


def test_reassessment():
    row = ROW | dict(
        previous_severity="HIGH", new_fix=True, fixes=["2"], severity=["LOW"], status="reassess"
    )
    alert = direct.notification(REPORT | dict(findings=[row]), False, [])
    assert alert["priority"] == 4 and "Neues Sicherheitsupdate" in alert["message"]
    row.update(previous_severity="CRITICAL", new_fix=False, enrichment_gap=True)
    assert direct.notification(REPORT | dict(findings=[row]), False, [])["priority"] == 5


def test_consolidated_authenticated_post(connection, capsys):
    rows = [ROW | dict(name=f"lib{i}") for i in range(9)] + [ROW | dict(severity=["CRITICAL"])]
    (direct.DEST / "monitoring.json").write_text(
        json.dumps(REPORT | dict(findings=rows, complete=False))
    )
    result = direct.run(ENV | dict(SECURITY_COMPLETE="false", HEARTBEAT="skipped"))
    assert not result["failed"] and result["priority"] == 5
    connection.assert_called_once_with("invalid.example", None, timeout=5)
    request = connection.return_value.request
    request.assert_called_once()
    assert request.call_args.args == ("POST", "/")
    params = request.call_args.kwargs
    assert params["headers"] == {
        "Authorization": "Bearer " + ENV["SECURITY_NTFY_TOKEN"],
        "Content-Type": "application/json",
    }
    body = json.loads(params["body"])
    assert body["topic"] == "fixture-topic" and len(params["body"]) <= 3000
    assert body["click"] == "https://github.com/fixture/example/actions/runs/42"
    assert all(
        t in body["message"]
        for t in (
            "unvollständig",
            "kritisch",
            "Produktion, Entwicklung",
            "7 weitere",
            "CVE-2099-0001",
        )
    )
    assert "GHSA" not in body["message"]
    assert not any(capsys.readouterr()) and "fixture" not in str(result)


@pytest.mark.parametrize(
    "override",
    [
        {"GITHUB_EVENT_NAME": "push"},
        {"GITHUB_EVENT_NAME": "pull_request"},
        {"GITHUB_EVENT_NAME": "workflow_dispatch", "TEST_ONLY": "false"},
        {"IS_FORK": "true"},
        {
            "GITHUB_REF": "refs/heads/other",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "TEST_ONLY": "true",
        },
    ],
)
def test_untrusted(connection, override):
    with pytest.raises(ValueError):
        direct.run(ENV | override)
    connection.assert_not_called()


def test_manual(connection):
    result = direct.run(ENV | dict(GITHUB_EVENT_NAME="workflow_dispatch", TEST_ONLY="true"))
    assert result["synthetic"] and result["priority"] == 3
    body = json.loads(connection.return_value.request.call_args.kwargs["body"])
    assert "Testmeldung" in body["title"] and "CVE" not in str(body)


@pytest.mark.parametrize("cause", ["HEARTBEAT", "PUBLICATION", "SCAN"])
def test_operational_failure(connection, cause):
    (direct.DEST / "monitoring.json").write_text(json.dumps(REPORT | dict(findings=[])))
    result = direct.run(ENV | {cause: "failure"})
    assert result["priority"] == 3 and result["status"] == "delivered"
    assert result["fallback"] == (cause == "SCAN")


def test_clean_or_maintenance(connection):
    for maintenance in ("complete", "incomplete"):
        (direct.DEST / "monitoring.json").write_text(
            json.dumps(REPORT | dict(findings=[], maintenance=maintenance))
        )
        assert direct.run(ENV)["status"] == "not needed"
    connection.assert_not_called()


def test_bad_evidence_uses_only_static_message(connection):
    (direct.DEST / "monitoring.json").write_text(
        json.dumps(REPORT | dict(findings=[ROW | dict(name="https://bad.invalid")]))
    )
    result = direct.run(ENV)
    assert result["fallback"] and result["failed"]
    assert b"bad.invalid" not in connection.return_value.request.call_args.kwargs["body"]


def test_optional_and_invalid_flag(connection):
    disabled = direct.run({k: v for k, v in ENV.items() if not k.startswith("SECURITY_NTFY")})
    assert disabled["status"] == "not configured" and not disabled["failed"]
    connection.assert_not_called()
    result = direct.run(ENV | dict(SECURITY_NTFY_INCLUDE_MODERATE="invalid"))
    assert result["invalid_moderate"] and result["failed"] and result["status"] == "delivered"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("TOKEN", ""),
        ("TOPIC", "bad/name"),
        ("TOKEN", "tk_bad\nvalue"),
        ("URL", "http://invalid.example"),
        ("URL", "https://name@invalid.example"),
        ("URL", "https://invalid.example/path"),
        ("URL", "https://invalid.example/?secret"),
    ],
)
def test_invalid_config(connection, key, value):
    result = direct.run(ENV | {"SECURITY_NTFY_" + key: value})
    assert result["failed"] and result["status"] == "invalid configuration"
    connection.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        302,
        401,
        403,
        429,
        503,
        b"secret",
        b"x" * 16385,
        b'{"id":"abc","event":"message","topic":"other"}',
        TimeoutError("secret"),
    ],
)
def test_uncertain_response_no_retry(connection, failure, capsys):
    response = connection.return_value.getresponse.return_value
    if isinstance(failure, int):
        response.status = failure
    elif isinstance(failure, bytes):
        response.read.return_value = failure
    else:
        response.read.side_effect = failure
    result = direct.run(ENV)
    assert result["failed"] and "secret" not in str(result) and "fixture" not in str(result)
    connection.return_value.request.assert_called_once()
    assert not any(capsys.readouterr())
