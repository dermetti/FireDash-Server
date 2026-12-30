# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Synthetic strict monitoring, lifecycle, workflow and heartbeat tests."""

import json
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import yaml

from tools import dependency_audit as audit
from tools import monitor_heartbeat as kuma
from tools import monitor_ntfy as ntfy
from tools import monitoring as monitor

TODAY = date(2026, 1, 2)
HIT = dict(
    name="example",
    version="1",
    scope="production",
    ecosystem="PyPI",
    id="GHSA-example",
    aliases=["CVE-example"],
    fix_versions=[],
)


def accepted(hit=HIT):
    return dict(
        **monitor.logical_findings([hit])[0],
        reviewer="Synthetic reviewer",
        rationale="Fixture only",
        decision="accepted",
        reviewed="2026-01-01",
        expires="2026-01-03",
    )


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({}, "accepted"),
        ({"decision": "pending"}, "pending"),
        ({"expires": "2026-01-02"}, "expired"),
        ({"decision": "not_applicable"}, "not_applicable"),
    ],
)
def test_review(changes, status):
    findings = monitor.logical_findings([HIT])
    issues = monitor.reconcile(findings, [accepted() | changes], TODAY)
    assert bool(issues) == (status == "expired")
    assert findings[0]["status"] == status


@pytest.mark.parametrize(
    "changes",
    [
        {"version": "*"},
        {"reviewer": ""},
        {"reviewed": "2026-01-03"},
        {"environments": []},
        {"ids": ["*"]},
        {"decision": "allow"},
        {"fingerprint": None},
    ],
)
def test_bad_decisions(changes):
    findings = monitor.logical_findings([HIT])
    assert monitor.reconcile(findings, [accepted() | changes], TODAY)
    assert findings[0]["status"] == "unreviewed"


def test_conflicting_decisions_and_missing_advisory():
    assert monitor.reconcile(monitor.logical_findings([HIT]), [accepted(), accepted()], TODAY)
    assert "unmatched" in monitor.reconcile([], [accepted()], TODAY)[0]


@pytest.mark.parametrize(
    "changes",
    [
        {"fix_versions": ["2"]},
        {"severity": "HIGH"},
        {"modified": "2026-01-03"},
        {"version": "2"},
        {"scope": "dev"},
        {"description_sha256": "changed"},
    ],
)
def test_reassess(changes):
    findings = monitor.logical_findings([HIT | changes])
    monitor.reconcile(findings, [accepted()], TODAY)
    assert findings[0]["status"] in ["unreviewed", "reassess"]


def test_changed_npm_parent():
    hit = HIT | dict(ecosystem="npm", scope="frontend", version="1.0.0", parents=["bundle@1:path"])
    findings = monitor.logical_findings([hit | dict(parents=["bundle@2:path"])])
    assert not monitor.reconcile(findings, [accepted(hit)], TODAY)
    assert findings[0]["status"] == "reassess"


def test_aliases_only_merge_same_package_and_version():
    findings = monitor.logical_findings(
        [
            HIT,
            HIT | dict(id="CVE-example", scope="dev", aliases=[]),
            HIT | dict(version="2"),
            HIT | dict(id="GHSA-other", aliases=[]),
        ]
    )
    assert len(findings) == 3
    assert findings[0]["environments"] == ["dev", "production"]
    assert findings[0]["severity"] == ["UNKNOWN"]
    monitor.reconcile(findings, [accepted()], TODAY)
    assert all(f["status"] != "accepted" for f in findings)


@pytest.fixture
def synthetic(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for path in audit.SCANS.values():
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("example==1 --hash=sha256:" + "a" * 64 + "\n")
    Path(audit.SCANS["dev"]).write_text("-r base.txt\ntool==2\n")
    monitor.REGISTER.parent.mkdir()
    monitor.REGISTER.write_text("[]")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(monitor.frontend, "inventory", lambda: {("sample", "1.0.0"): ["parent"]})
    monkeypatch.setattr(monitor.frontend, "request", Mock(return_value={"results": [{}]}))
    monkeypatch.setattr(audit, "latest_stable", Mock(side_effect=TimeoutError("private")))
    vulnerabilities: list[dict[str, object]] = []

    def scanner(args, **kwargs):
        assert 0 < kwargs["timeout"] <= 240
        target = Path(args[-1])
        dev = target.name == "dev.json"
        if "pip" in args:
            assert args[args.index("-c") + 1] == "requirements/production-constraints.txt"
            assert "--ignore-installed" in args and "--dry-run" in args
            target.write_text(
                json.dumps(
                    dict(
                        version="1",
                        install=[
                            dict(metadata=dict(name=n, version=v))
                            for n, v in [("example", "1"), ("tool", "2")]
                        ],
                    )
                )
            )
            return Mock(returncode=0)
        assert "--disable-pip" in args and "--no-deps" in args
        if dev:
            assert Path(args[4]).read_text() == "example==1\ntool==2\n"
        hits = [] if "acme" in target.name else vulnerabilities
        deps = [dict(name="example", version="1", vulns=hits)]
        if dev:
            deps.append(dict(name="tool", version="2", vulns=[]))
        target.write_text(json.dumps(dict(dependencies=deps, extra="private")))
        return Mock(returncode=int(bool(hits)))

    monkeypatch.setattr(audit.subprocess, "run", scanner)
    return vulnerabilities


def test_clean_maintenance_failure_and_missing_required_report(synthetic):
    report = monitor.run(True)
    assert report["complete"] and not report["action_required"]
    assert report["maintenance"] == "incomplete"
    assert monitor.verify() == report
    (monitor.DEST / "acme.json").unlink()
    with pytest.raises(SystemExit):
        monitor.verify()


def test_strict_vs_informational_and_reviewed(synthetic, capsys):
    synthetic.append(dict(id="GHSA-example", fix_versions=[], description="private"))
    audit.main()
    report = monitor.run()
    assert report["complete"] and report["action_required"]
    (finding,) = report["findings"]
    assert finding["environments"] == ["dev", "production"]
    record = accepted() | finding
    record.pop("status")
    record["expires"] = "2099-12-01"
    monitor.REGISTER.write_text(json.dumps([record]))
    reviewed = monitor.run()
    assert reviewed["complete"] and not reviewed["action_required"]
    assert reviewed["findings"][0]["status"] == "accepted"
    synthetic[0]["fix_versions"] = ["2"]
    assert monitor.run()["action_required"]
    assert "private" not in capsys.readouterr().out
    assert all("private" not in p.read_text() for p in monitor.DEST.iterdir())


def test_partial_results_retained(synthetic, monkeypatch):
    synthetic.append(dict(id="GHSA-example", fix_versions=[]))
    monkeypatch.setattr(monitor.frontend, "request", Mock(side_effect=TimeoutError()))
    result = monitor.run()
    assert not result["complete"] and result["findings"]
    assert not result["scopes"]["frontend"]["complete"]
    assert result["scopes"]["production"]["complete"]


def test_scanner_start_failure(synthetic, monkeypatch):
    monkeypatch.setattr(audit.subprocess, "run", Mock(side_effect=OSError("private")))
    report = monitor.run()
    assert not report["complete"] and report["scopes"]["frontend"]["complete"]
    assert "0 logical" not in (monitor.DEST / "summary.md").read_text()


def test_shared_deadline(synthetic, monkeypatch):
    scanner = Mock()
    monkeypatch.setattr(audit.subprocess, "run", scanner)
    _, scopes, _ = audit.collect(monitor.DEST, 0)
    scanner.assert_not_called()
    assert all(not scope["complete"] for scope in scopes.values())


@pytest.mark.parametrize(
    ("version", "code", "complete"),
    [("1", 0, True), ("2", 0, False), ("1", 1, False), ("1", 2, False)],
)
def test_constrained_subset(tmp_path, version, code, complete):
    path = tmp_path / "dev.json"
    path.write_text(
        json.dumps(
            {
                "dependencies": [
                    dict(name="a", version=version, vulns=[]),
                    dict(name="b", version="1", vulns=[]),
                ]
            }
        )
    )
    assert (audit.summarize(path, code, {"a": "1"}, subset=True).count == 0) == complete
    assert audit.summarize(path, code, {"missing": "1"}, subset=True).count is None


@pytest.fixture
def push(monkeypatch):
    for k, v in dict(
        DEFAULT_BRANCH="main",
        GITHUB_REF="refs/heads/main",
        GITHUB_EVENT_NAME="schedule",
        SECURITY_COMPLETE="true",
        SECURITY_MONITOR_HEARTBEAT_URL="https://invalid.example/api/push/synthetic",
    ).items():
        monkeypatch.setenv(k, v)
    connection = Mock()
    monkeypatch.setattr(kuma, "HTTPSConnection", connection)
    response = connection.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = b'{"ok":true}'
    return connection


@pytest.mark.parametrize(
    "override",
    [
        {"GITHUB_EVENT_NAME": "push"},
        {"GITHUB_EVENT_NAME": "pull_request"},
        {"GITHUB_EVENT_NAME": "workflow_dispatch"},
        {"GITHUB_REF": "refs/heads/other"},
        {"SECURITY_COMPLETE": "false"},
    ],
)
def test_restricted_push(push, override, monkeypatch):
    for k, v in override.items():
        monkeypatch.setenv(k, v)
    assert kuma.heartbeat() == "skipped"
    push.assert_not_called()


def test_optional_push(push, monkeypatch):
    monkeypatch.delenv("SECURITY_MONITOR_HEARTBEAT_URL")
    assert kuma.heartbeat() == "not configured"
    push.assert_not_called()


@pytest.mark.parametrize(("action", "updates"), [(False, False), (True, False), (True, True)])
def test_push_independent_of_finding_and_updates(push, synthetic, action, updates, monkeypatch):
    if action:
        synthetic.append(dict(id="GHSA-test", fix_versions=[]))
    report = monitor.run(updates)
    assert report["action_required"] == action
    monkeypatch.setenv("SECURITY_COMPLETE", str(report["complete"]).lower())
    assert kuma.heartbeat() == "delivered"
    push.return_value.request.assert_called_once_with("GET", "/api/push/synthetic")
    assert all("synthetic" not in f.read_text() for f in monitor.DEST.iterdir())


@pytest.mark.parametrize(
    "url",
    [
        "http://example.invalid/api/push/test",
        "https://user@example.invalid",
        "https://example.invalid/api/push/x?status=down",
        "invalid",
    ],
)
def test_bad_destination(push, url):
    assert not kuma.deliver(url)
    push.assert_not_called()


@pytest.mark.parametrize("status", [302, 500, 200, None])
def test_no_redirect_or_disclosure(push, status, capsys):
    response = push.return_value.getresponse.return_value
    response.status = status
    response.read.return_value = b'{"ok":false}'
    if status is None:
        push.return_value.request.side_effect = TimeoutError("synthetic private")
    assert kuma.heartbeat() == "delivery failed"
    push.return_value.request.assert_called_once()
    assert not any(capsys.readouterr())


def test_offline_workflow_contracts():
    def workflow(name):
        return yaml.load(
            Path(".github/workflows/" + name + ".yml").read_text(), Loader=yaml.BaseLoader
        )

    ci = workflow("ci")
    assert ci["jobs"]["dependency-audit"]["continue-on-error"] == "true"
    assert "tools.frontend_audit" in str(ci["jobs"]["static-checks"])
    assert "SECURITY_MONITOR_HEARTBEAT_URL" not in str(ci)
    wf = workflow("dependency-monitoring")
    assert wf["permissions"] == {"contents": "read"}
    assert wf["on"]["schedule"] == [{"cron": "23 5 * * 0,2-6"}, {"cron": "23 5 * * 1"}]
    assert wf["on"]["workflow_dispatch"]["inputs"]["updates"]["default"] == "false"
    job = wf["jobs"]["dependency-monitoring"]
    assert job["timeout-minutes"] == "15" and "continue-on-error" not in job
    steps = job["steps"]
    scan, push_step, upload, alert, receipt = [s for s in steps if "id" in s]
    assert "github.event.schedule == '23 5 * * 1'" in scan["env"]["UPDATES"]
    assert "inputs.updates" in scan["env"]["UPDATES"]
    assert "schedule" in push_step["if"] and "default_branch" in push_step["if"]
    assert "outputs.complete" in push_step["if"] and "action" not in push_step["if"]
    assert [s for s in steps if "secrets.SECURITY" in str(s)] == [push_step, alert]
    assert "SECURITY_NTFY" not in str(ci)
    assert "SECURITY_MONITOR_HEARTBEAT_URL" not in str(alert)
    assert "SECURITY_NTFY" not in str(push_step)
    assert "always()" in alert["if"] and "success()" not in alert["if"]
    assert all(
        term in alert["if"]
        for term in ("default_branch", "fork == false", "schedule", "inputs.ntfy_test == true")
    )
    assert wf["on"]["workflow_dispatch"]["inputs"]["ntfy_test"]["default"] == "false"
    assert receipt["with"]["path"] == "dependency-audit/ntfy.json"
    assert "python -I -S" in alert["run"]
    assert upload["with"]["retention-days"] == "14"
    assert upload["with"]["if-no-files-found"] == "error"
    assert "dependency-audit/\n" not in upload["with"]["path"]
    assert "exit" in steps[-1]["run"] and "outputs.action" in str(steps[-1])
    assert monitor.BUDGET + 115 + audit.UPDATE_BUDGET < 60 * int(scan["timeout-minutes"])


@pytest.mark.parametrize(
    ("complete", "action", "delivery", "publication", "alert", "receipt", "failure"),
    [
        ("true", "false", "success", "success", "skipped", "skipped", False),
        ("true", "false", "skipped", "success", "skipped", "skipped", False),
        ("true", "false", "success", "success", "success", "success", False),
        ("true", "true", "success", "success", "success", "success", True),
        ("false", "false", "skipped", "success", "skipped", "skipped", True),
        ("true", "false", "failure", "success", "skipped", "skipped", True),
        ("true", "false", "success", "failure", "skipped", "skipped", True),
        ("", "", "skipped", "skipped", "skipped", "skipped", True),
        ("true", "false", "success", "success", "failure", "success", True),
        ("true", "false", "success", "success", "success", "failure", True),
        ("true", "false", "success", "success", "success", "skipped", True),
    ],
)
def test_final_workflow_status(
    tmp_path, complete, action, delivery, publication, alert, receipt, failure
):
    import subprocess

    workflow = yaml.load(
        Path(".github/workflows/dependency-monitoring.yml").read_text(), Loader=yaml.BaseLoader
    )
    final = workflow["jobs"]["dependency-monitoring"]["steps"][-1]
    result = subprocess.run(
        ["/bin/bash", "-eu", "-c", final["run"]],
        cwd=tmp_path,
        env=dict(
            COMPLETE=complete,
            ACTION=action,
            DELIVERY=delivery,
            ALERT=alert,
            RECEIPT=receipt,
            PUBLICATION=publication,
            GITHUB_STEP_SUMMARY=str(tmp_path / "summary"),
        ),
        timeout=3,
        check=False,
    )
    assert result.returncode == int(failure)


def test_incomplete_coverage_prevents_heartbeat(push, synthetic, monkeypatch):
    monkeypatch.setattr(monitor.frontend, "inventory", Mock(side_effect=ValueError()))
    result = monitor.run()
    assert result["logical_count"] is None
    monkeypatch.setenv("SECURITY_COMPLETE", str(result["complete"]).lower())
    assert kuma.heartbeat() == "skipped"
    push.assert_not_called()


def test_valid_review_does_not_cover_other_advisories():
    findings = monitor.logical_findings([HIT, HIT | dict(id="GHSA-unrelated", aliases=[])])
    assert not monitor.reconcile(findings, [accepted()], TODAY)
    assert [f["status"] for f in findings] == ["accepted", "unreviewed"]


def test_invalid_register_action_separate_from_scan(synthetic):
    monitor.REGISTER.write_text("invalid")
    report = monitor.run()
    assert report["complete"] and report["action_required"]
    assert report["review_issues"] == ["invalid register"]


@pytest.mark.parametrize(
    ("score", "level"),
    [
        (0, "UNKNOWN"),
        (0.1, "LOW"),
        ("3.9", "LOW"),
        (4, "MODERATE"),
        (6.9, "MODERATE"),
        (7, "HIGH"),
        (8.9, "HIGH"),
        (9, "CRITICAL"),
        ("10.0", "CRITICAL"),
        (10.1, "UNKNOWN"),
        (-1, "UNKNOWN"),
        (float("inf"), "UNKNOWN"),
        (float("nan"), "UNKNOWN"),
        ("CVSS:3.1/AV:N", "UNKNOWN"),
        (None, "UNKNOWN"),
    ],
)
def test_shared_severity(score, level):
    for kind in ("CVSS_V3", "CVSS_V4"):
        result = monitor.frontend.severity(
            dict(severity=[dict(type=kind, score=score)]), "npm", "tool"
        )
        assert result["severity"] == level
        if level != "UNKNOWN":
            assert result["severity_evidence"] == [
                dict(source="record." + kind, score=float(score), level=level)
            ]


def test_enrichment_aliases_reassessment(monkeypatch):
    def lookup(path, deadline):
        identifier = path.split("/")[-1]
        return dict(
            id=identifier,
            affected=[dict(package=dict(name="Example", ecosystem="PyPI"))],
            database_specific=dict(severity="MEDIUM" if identifier.startswith("GHSA") else "HIGH"),
        )

    request = Mock(side_effect=lookup)
    monkeypatch.setattr(monitor.frontend, "request", request)
    hits: list[dict[str, Any]] = [HIT.copy(), HIT | dict(scope="dev")]
    monitor.frontend.enrich_python(hits, {}, 1)
    assert request.call_count == 2
    assert hits[0]["severity"] == "HIGH"
    assert {e["level"] for e in hits[0]["severity_evidence"]} == {"MODERATE", "HIGH"}
    decision = accepted() | monitor.logical_findings(hits)[0]
    for hit in hits:
        hit.update(severity="CRITICAL", fix_versions=["2"])
    findings = monitor.logical_findings(hits)
    assert not monitor.reconcile(findings, [decision], TODAY)
    assert findings[0]["status"] == "reassess" and findings[0]["new_fix"]
    assert findings[0]["previous_severity"] == "HIGH"


def test_optional_outage_preserves_detection(synthetic, monkeypatch):
    synthetic.append(dict(id="GHSA-example", fix_versions=[]))
    monkeypatch.setattr(
        monitor.frontend, "request", Mock(side_effect=[{"results": [{}]}, TimeoutError()])
    )
    result = monitor.run()
    assert (
        result["complete"] and result["action_required"] and result["unavailable_enrichment"] == 2
    )
    assert result["findings"][0]["severity"] == ["UNKNOWN"]


def test_npm_conflicting_sources():
    record = dict(
        database_specific=dict(severity="LOW"),
        affected=[
            dict(
                package=dict(name="tool", ecosystem="npm"),
                severity=[dict(type="CVSS_V4", score="9.5")],
            )
        ],
    )
    result = monitor.frontend.severity(record, "npm", "tool")
    assert result["severity"] == "CRITICAL" and len(result["severity_evidence"]) == 2


@pytest.mark.parametrize(
    "spelling", ["demo-lib", "Demo_Lib", "demo.lib", "DEMO-LIB", "demo__lib", "demo.-_lib"]
)
def test_pypi_affected_priority(monkeypatch, spelling):
    record = dict(
        id=HIT["id"],
        database_specific=dict(severity="MODERATE"),
        affected=[
            dict(
                package=dict(ecosystem="PyPI", name=spelling),
                database_specific=dict(severity="CRITICAL"),
            )
        ],
    )
    monkeypatch.setattr(monitor.frontend, "request", Mock(return_value=record))
    hits = [HIT | dict(name="demo-lib", scope=scope, aliases=[]) for scope in ("production", "dev")]
    monitor.frontend.enrich_python(hits, {}, 1)
    findings = monitor.logical_findings(hits)
    monitor.reconcile(findings, [], TODAY)
    (finding,) = findings
    assert finding["severity"] == ["CRITICAL"]
    alert = ntfy.notification(dict(complete=True, findings=findings), False, [])
    assert alert["priority"] == 5 and alert["message"].count("demo-lib") == 1


@pytest.mark.parametrize(
    ("ecosystem", "name", "source", "external", "base", "affected", "expected"),
    [
        ("PyPI", "Demo.Lib", "PyPI", "demo-lib", "MODERATE", "CRITICAL", "CRITICAL"),
        ("PyPI", "demo-lib", "PyPI", "Demo_Lib", "HIGH", "LOW", "HIGH"),
        ("PyPI", "demo-lib", "PyPI", "demo-library", "MODERATE", "CRITICAL", "MODERATE"),
        ("PyPI", "demo-lib", "npm", "demo-lib", "MODERATE", "CRITICAL", "MODERATE"),
        ("PyPI", "demo-lib", "PyPI", "demo/lib", "MODERATE", "CRITICAL", "MODERATE"),
        ("PyPI", "demo-lib", "PyPI", None, "MODERATE", "CRITICAL", "MODERATE"),
        ("npm", "@org/demo-lib", "npm", "@org/demo-lib", "LOW", "HIGH", "HIGH"),
        ("npm", "@org/demo-lib", "npm", "@org/demo_lib", "LOW", "HIGH", "LOW"),
        ("npm", "demo-lib", "npm", "demo.lib", "LOW", "HIGH", "LOW"),
    ],
)
def test_severity_scope(ecosystem, name, source, external, base, affected, expected):
    record = dict(
        database_specific=dict(severity=base),
        affected=[
            dict(
                package=dict(ecosystem=source, name=external),
                database_specific=dict(severity=affected),
            )
        ],
    )
    assert monitor.frontend.severity(record, ecosystem, name)["severity"] == expected


NPM_MATCH = dict(id="GHSA-sample", modified="2026-03-03T00:00:00Z")
BATCH = dict(results=[dict(vulns=[NPM_MATCH])])


def npm_detail(level):
    return dict(
        **NPM_MATCH,
        database_specific=dict(severity=level),
        affected=[dict(package=dict(ecosystem="npm", name="sample"), versions=["1.0.0"])],
    )


def review_sample(monkeypatch, level, **changes):
    monkeypatch.setattr(monitor.frontend, "request", Mock(side_effect=[BATCH, npm_detail(level)]))
    (finding,) = monitor.run()["findings"]
    finding.pop("status")
    record = accepted() | finding | dict(expires="2099-12-01") | changes
    monitor.REGISTER.write_text(json.dumps([record]))


@pytest.mark.parametrize(
    ("previous", "detail", "priority"),
    [
        ("CRITICAL", TimeoutError(), 5),
        ("HIGH", TimeoutError(), 4),
        ("CRITICAL", {}, 5),
        ("CRITICAL", npm_detail("LOW") | dict(id="GHSA-other"), 5),
        (None, TimeoutError(), 3),
    ],
)
def test_required_detail_outage(synthetic, push, monkeypatch, previous, detail, priority):
    if previous:
        review_sample(monkeypatch, previous)
    synthetic.append(dict(id="GHSA-other", fix_versions=[]))
    monkeypatch.setattr(
        monitor.frontend, "request", Mock(side_effect=[BATCH, detail, TimeoutError()])
    )
    result = monitor.run()
    assert not result["complete"] and result["action_required"]
    assert result["unavailable_enrichment"] == 2
    python, npm = result["findings"]
    assert python["environments"] == ["dev", "production"]
    assert npm["ids"] == [NPM_MATCH["id"]] and npm["severity"] == ["UNKNOWN"]
    assert npm["status"] == ("reassess" if previous else "unreviewed")
    alert = ntfy.notification(result, False, [])
    assert alert["priority"] == priority
    assert "unvollständig" in alert["message"] and "GHSA-other" in alert["message"]
    assert alert["message"].count("GHSA-sample") == 1
    if previous:
        assert npm["enrichment_gap"] and npm["previous_severity"] == previous
        assert "Zuletzt" in alert["message"]
    monkeypatch.setenv("SECURITY_COMPLETE", str(result["complete"]).lower())
    assert kuma.heartbeat() == "skipped"
    push.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        dict(name="other"),
        dict(version="2.0.0"),
        dict(ids=["GHSA-other"]),
        dict(ecosystem="PyPI", parents=[], environments=["dev"]),
        dict(reviewer=""),
    ],
)
def test_outage_no_unrelated_review(synthetic, monkeypatch, changes):
    review_sample(monkeypatch, "CRITICAL", **changes)
    monkeypatch.setattr(monitor.frontend, "request", Mock(side_effect=[BATCH, TimeoutError()]))
    result = monitor.run()
    assert "previous_severity" not in result["findings"][0]
    assert ntfy.notification(result, False, [])["priority"] == 3


@pytest.mark.parametrize(("level", "priority"), [("CRITICAL", None), ("HIGH", 4), (None, 4)])
def test_complete_npm_details(synthetic, monkeypatch, level, priority):
    review_sample(monkeypatch, "CRITICAL")
    monkeypatch.setattr(monitor.frontend, "request", Mock(side_effect=[BATCH, npm_detail(level)]))
    result = monitor.run()
    assert result["complete"]
    alert = ntfy.notification(result, False, [])
    if priority:
        assert result["findings"][0]["status"] == "reassess"
        assert not result["findings"][0]["enrichment_gap"]
        assert alert["priority"] == priority
    else:
        assert not result["action_required"] and alert is None


def test_python_reviewed_outage(synthetic, monkeypatch):
    synthetic.append(dict(id="GHSA-example", fix_versions=[]))
    record = accepted() | dict(severity=["CRITICAL"], expires="2099-12-01")
    monitor.REGISTER.write_text(json.dumps([record]))
    monkeypatch.setattr(
        monitor.frontend, "request", Mock(side_effect=[{"results": [{}]}, TimeoutError()])
    )
    result = monitor.run()
    assert result["complete"] and result["findings"][0]["enrichment_gap"]
    assert ntfy.notification(result, False, [])["priority"] == 5


def test_exposure_change_and_mixed_parent_alert(synthetic, monkeypatch):
    parents = ["sample@1:file|development-only"]
    monkeypatch.setattr(monitor.frontend, "inventory", lambda: {("sample", "1.0.0"): parents})
    review_sample(monkeypatch, "HIGH")

    def scan():
        monkeypatch.setattr(
            monitor.frontend, "request", Mock(side_effect=[BATCH, npm_detail("HIGH")])
        )
        return monitor.run()

    assert scan()["findings"][0]["status"] == "accepted"
    parents[0] = "sample@1:file|production-installed-excluded"
    changed = scan()
    assert changed["findings"][0]["status"] == "reassess"
    monitor.REGISTER.write_text("[]")
    parents[0] = "sample@1:file|development-only"
    assert ntfy.notification(scan(), False, [])["priority"] == 4
    parents.extend(["other:path|production-delivered", "extra:path|production-installed-excluded"])
    result = scan()
    assert result["complete"] and result["logical_count"] == 1
    alert = ntfy.notification(result, False, [])
    assert alert["priority"] == 4 and alert["message"].count("GHSA-sample") == 1
    assert all(label in alert["message"] for label in ntfy.POLICY.values())
    assert all(key in (monitor.DEST / "summary.md").read_text() for key in ntfy.POLICY)
