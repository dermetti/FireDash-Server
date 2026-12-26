# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import json
import subprocess
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest

from tools import dependency_audit


@pytest.mark.parametrize("vulnerable", [False, True])
def test_completed_audit_counts_advisories(tmp_path, vulnerable):
    report = tmp_path / "result.json"
    report.write_text(
        json.dumps(
            {
                "dependencies": [
                    {
                        "name": "example",
                        "version": "1.0",
                        "vulns": [{"id": "TEST-1", "fix_versions": ["1.1"]}] if vulnerable else [],
                    }
                ]
            }
        )
    )
    result = dependency_audit.summarize(report, int(vulnerable))
    assert result.count == int(vulnerable)
    summary = result.text
    assert f"{int(vulnerable)} advisory entries" in summary
    assert ("TEST-1" in summary) == vulnerable


@pytest.mark.parametrize(
    "data,code",
    [
        (None, None),
        ("invalid json", 1),
        ({"dependencies": []}, 0),
        ({"dependencies": [{"skip_reason": "unavailable"}]}, 0),
        ({"dependencies": [{"vulns": []}]}, 1),
    ],
)
def test_incomplete_audit_never_reports_zero(tmp_path, data, code):
    report = tmp_path / "result.json"
    if data is not None:
        report.write_text(json.dumps(data))
    result = dependency_audit.summarize(report, code)
    assert result.count is None
    summary = result.text
    assert "INCOMPLETE" in summary
    assert "0 advisory" not in summary


@pytest.fixture
def reporting_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for label in dependency_audit.LOCKED_SCANS:
        path = Path(dependency_audit.SCANS[label])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"example==1 --hash=sha256:{'a' * 64}\n")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(
        dependency_audit.urllib.request, "urlopen", _release_response("example", {"1": [False]})
    )
    return Path("dependency-audit")


def test_all_scans_run_after_timeout_without_exposing_diagnostics(
    tmp_path, monkeypatch, reporting_workspace, capsys
):
    summary = tmp_path / "job-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    run = Mock(side_effect=subprocess.TimeoutExpired("audit", 240, stderr="secret"))
    monkeypatch.setattr(dependency_audit.subprocess, "run", run)
    dependency_audit.main()
    assert run.call_count == 3
    assert [call.args[0][call.args[0].index("-r") + 1] for call in run.call_args_list] == [
        "requirements/production.lock",
        "requirements/dev.txt",
        "deploy/acme/requirements.lock",
    ]
    assert summary.read_text().count("INCOMPLETE") == 3
    assert "--disable-pip" in run.call_args_list[0].args[0]
    assert "--disable-pip" not in run.call_args_list[1].args[0]
    assert "--disable-pip" in run.call_args_list[2].args[0]
    assert "secret" not in summary.read_text()
    assert (reporting_workspace / "summary.md").exists()
    assert summary.read_text().count("Available stable releases") == 1
    assert capsys.readouterr().out.count("::warning::") == 3


def test_separate_complete_and_incomplete_artifacts(reporting_workspace, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    def audit(args, **kwargs):
        assert kwargs["timeout"] == 240
        assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
        report = Path(args[-1])
        if "requirements/dev.txt" in args:
            report.write_text('{"dependencies": []}')
            return Mock(returncode=0)
        vulnerabilities = (
            [{"id": "TEST-ACME", "fix_versions": ["2"]}] if "acme" in str(report) else []
        )
        report.write_text(
            json.dumps(
                {"dependencies": [{"name": "example", "version": "1", "vulns": vulnerabilities}]}
            )
        )
        return Mock(returncode=int(bool(vulnerabilities)))

    monkeypatch.setattr(dependency_audit.subprocess, "run", audit)
    dependency_audit.main()
    destination = reporting_workspace
    assert (destination / "production.json").is_file()
    assert (destination / "acme.json").is_file()
    assert not (destination / "dev.json").exists()
    summary = (destination / "summary.md").read_text()
    assert summary.count("INCOMPLETE") == 1
    assert "0 advisory entries" in summary
    assert "1 advisory entries" in summary
    assert "TEST-ACME" in summary

    assert (destination / "updates.json").is_file()
    assert (destination / "updates.md").is_file()
    output = capsys.readouterr().out
    assert "::warning::dev dependency advisory scan is incomplete" in output
    assert "::warning::acme dependency advisory scan reported 1 advisory entries" in output
    assert "::warning::production" not in output


def test_actual_generated_locks_use_supported_pin_formats():
    root = Path(__file__).resolve().parents[1]
    production = dependency_audit.lock_manifest(root / dependency_audit.SCANS["production"])
    acme = dependency_audit.lock_manifest(root / dependency_audit.SCANS["acme"])
    assert "psycopg" in production and "psycopg-binary" in production
    assert "certbot-dns-multi" in acme
    assert len(production) > len(acme) > 0


@pytest.mark.parametrize(
    "pins",
    [
        "name>=1 --hash=sha256:" + "a" * 64,
        "name==1",
        "name==1 " + chr(92),
        f"foo-bar==1 --hash=sha256:{'a' * 64}\nfoo_bar==1 --hash=sha256:{'a' * 64}",
    ],
)
def test_rejects_invalid_lock_manifests(tmp_path, pins):
    lock = tmp_path / "lock"
    lock.write_text(pins)
    with pytest.raises(ValueError):
        dependency_audit.lock_manifest(lock)


@pytest.mark.parametrize(
    "scanned,complete",
    [
        ([("Other_Package", "1.0"), ("Example", "2.0")], True),
        ([("example", "2.0")], False),
        ([("example", "2.0"), ("other-package", "1.0"), ("extra", "3")], False),
        ([("example", "2.1"), ("other-package", "1.0")], False),
        ([("example", "2.0"), ("foreign", "1.0")], False),
        ([("example", "2.0"), ("other-package", "1.0"), ("other_package", "1.0")], False),
    ],
)
def test_complete_lock_result_matches_all_pins(tmp_path, scanned, complete):
    report = tmp_path / "audit.json"
    report.write_text(
        json.dumps(
            {
                "dependencies": [
                    {"name": name, "version": version, "vulns": []} for name, version in scanned
                ]
            }
        )
    )
    result = dependency_audit.summarize(report, 0, {"example": "2.0", "other-package": "1.0"})
    if complete:
        assert result.count == 0
        assert "2 resolved packages scanned" in result.text
    else:
        assert result.count is None
        assert "INCOMPLETE" in result.text
        assert "0 advisory" not in result.text


def test_lock_mismatch_removes_report_and_emits_warning(reporting_workspace, monkeypatch, capsys):
    def audit(args, **kwargs):
        name = "wrong-package" if "requirements/production.lock" in args else "example"
        Path(args[-1]).write_text(
            json.dumps({"dependencies": [{"name": name, "version": "1", "vulns": []}]})
        )
        return Mock(returncode=0)

    monkeypatch.setattr(dependency_audit.subprocess, "run", audit)
    dependency_audit.main()
    assert not (reporting_workspace / "production.json").exists()
    assert (reporting_workspace / "acme.json").exists()
    summary = (reporting_workspace / "summary.md").read_text()
    assert "scanned package names or versions differ from the lock" in summary
    assert "wrong-package" not in summary
    assert "::warning::production dependency advisory scan is incomplete" in capsys.readouterr().out


def _release_response(name, releases):
    raw = json.dumps(
        {
            "info": {"name": name},
            "releases": {
                version: [{"yanked": flag} for flag in flags] for version, flags in releases.items()
            },
        }
    ).encode()
    return Mock(side_effect=lambda *args, **kwargs: BytesIO(raw))


def test_stable_release_uses_pep440_and_file_yank_status(monkeypatch, tmp_path):
    request = _release_response(
        "Example",
        {
            "1.9": [False],
            "1.10": [False],
            "1.10.post1": [True, False],
            "2.0rc1": [False],
            "2.0.dev1": [False],
            "3.0": [],
            "1!1.0": [True, True],
        },
    )
    monkeypatch.setattr(dependency_audit.urllib.request, "urlopen", request)
    report = dependency_audit.report_updates(
        tmp_path, {"production": {"example": "1.9"}, "acme": {"example": "1.10.post1"}}
    )
    assert "| example | 1.9 | 1.10.post1 | update available |" in report
    assert "| example | 1.10.post1 | 1.10.post1 | no newer stable release |" in report
    request.assert_called_once_with("https://pypi.org/pypi/example/json", timeout=5)


@pytest.mark.parametrize(
    "raw",
    [
        b"private malformed response",
        b'{"info":{"name":"example"},"releases":[]}',
        b'{"info":{"name":"other"},"releases":{"2":[{"yanked":false}]}}',
        b'{"info":{"name":"example"},"releases":{"2":[{"yanked":"false"}]}}',
        b'{"info":{"name":"example"},"releases":{"2":[{}]}}',
        b'{"info":{"name":"example"},"releases":{"2":[{"yanked":true}]}}',
    ],
)
def test_malformed_or_unavailable_metadata_is_incomplete(monkeypatch, tmp_path, capsys, raw):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(
        dependency_audit.urllib.request, "urlopen", Mock(side_effect=lambda *a, **k: BytesIO(raw))
    )
    summary = dependency_audit.report_updates(
        tmp_path, {"production": {"example": "1"}, "acme": {"example": "1"}}
    )
    assert "INCOMPLETE" in summary
    assert "| example | 1 | unavailable | unavailable |" in summary
    assert "private malformed response" not in summary
    assert "no newer stable release" not in summary
    assert capsys.readouterr().out.count("::warning::") == 2


def test_timeout_marks_affected_projects_unavailable_and_continues(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    timeout = Mock(
        side_effect=[
            TimeoutError("private timeout detail"),
            _release_response("second", {"3": [False]})(),
        ]
    )
    monkeypatch.setattr(dependency_audit.urllib.request, "urlopen", timeout)
    summary = dependency_audit.report_updates(
        tmp_path, {"production": {"example": "1", "second": "2"}, "acme": {"example": "1"}}
    )
    assert timeout.call_count == 2
    assert "| second | 2 | 3 | update available |" in summary
    assert summary.count("INCOMPLETE") == 2
    assert "private timeout detail" not in summary + capsys.readouterr().out
    result = json.loads((tmp_path / "updates.json").read_text())
    assert result["production"]["status"] == "incomplete"
    assert result["production"]["packages"][0]["latest_stable"] is None


def test_update_time_budget_marks_remaining_packages_unavailable(monkeypatch, tmp_path):
    clock = Mock(side_effect=[0, 0, dependency_audit.UPDATE_BUDGET])
    monkeypatch.setattr(dependency_audit, "monotonic", clock)
    request = _release_response("example", {"2": [False]})
    monkeypatch.setattr(dependency_audit.urllib.request, "urlopen", request)
    summary = dependency_audit.report_updates(
        tmp_path, {"production": {"example": "1", "second": "2"}, "acme": {"example": "1"}}
    )
    request.assert_called_once()
    assert "| second | 2 | unavailable | unavailable |" in summary
    result = json.loads((tmp_path / "updates.json").read_text())
    assert result["production"]["status"] == "incomplete"
    assert result["acme"]["status"] == "complete"


def test_real_offline_constrained_install_plan(tmp_path, monkeypatch):
    from zipfile import ZipFile

    monkeypatch.chdir(tmp_path)
    Path("requirements").mkdir()
    for name, version in [("fixturelib", "1"), ("fixturelib", "2"), ("fixturetool", "1")]:
        stem = f"{name}-{version}"
        meta = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        if name == "fixturetool":
            meta += 'Provides-Extra: binary\nRequires-Dist: fixturelib; extra == "binary"\n'
            meta += 'Requires-Dist: omitted; python_version < "2"\n'
        with ZipFile(f"{stem}-py3-none-any.whl", "w") as wheel:
            wheel.writestr(f"{stem}.dist-info/METADATA", meta)
            wheel.writestr(f"{stem}.dist-info/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
    Path("inputs.txt").write_text("--no-index\n--find-links .\nfixturetool[binary]==1\n")
    for constraint, expected in [("", "2"), ("fixturelib==1", "1")]:
        Path("requirements/production-constraints.txt").write_text(constraint)
        assert dependency_audit.resolve_dev("inputs.txt", Path("plan.json"), 20) == (
            {"fixturelib": expected, "fixturetool": "1"},
            True,
        )


@pytest.mark.parametrize(
    "pins", [{"prod": "1"}, {"tool": "2"}, {"prod": "2", "tool": "2"}, {"prod": "1", "tool": "3"}]
)
def test_safe_plan_discrepancies(tmp_path, monkeypatch, pins):
    def plan(args, **kwargs):
        Path(args[-1]).write_text(
            json.dumps(
                dict(
                    version="1",
                    install=[
                        dict(metadata=dict(name=k, version=v), download_info="private")
                        for k, v in pins.items()
                    ],
                )
            )
        )
        return Mock(returncode=0)

    monkeypatch.setattr(subprocess, "run", plan)
    required = {"prod": "1", "tool": "2"}
    result = dependency_audit.audit("dev", tmp_path / "audit", required, development=True)
    assert result.count is None and "unknown" in result.text and "private" not in str(result)
    assert result.reconciliation == dict(
        required=2,
        resolved=len(pins),
        satisfied=False,
        missing=sorted(required.keys() - pins.keys()),
        closure_complete=True,
        mismatches={
            n: dict(expected=required[n], observed=v) for n, v in pins.items() if required[n] != v
        },
    )


@pytest.mark.parametrize(
    "entries",
    [
        [],
        [{}],
        [{"name": "bad/url", "version": "1"}],
        [{"name": "tool", "version": "1"}] * 2,
        [{"name": "tool", "version": "1", "requires_dist": ["missing"]}],
    ],
)
def test_invalid_plan(tmp_path, monkeypatch, entries):
    def plan(args, **kwargs):
        Path(args[-1]).write_text(
            json.dumps(dict(version="1", install=[dict(metadata=m) for m in entries]))
        )
        return Mock(returncode=0)

    monkeypatch.setattr(subprocess, "run", plan)
    result = dependency_audit.audit("dev", tmp_path / "audit", {"tool": "1"}, development=True)
    assert result.count is None and "bad/url" not in str(result)


def test_installed_packaging_omitted_from_default_plan(tmp_path, monkeypatch):
    from importlib.metadata import version
    from zipfile import ZipFile

    monkeypatch.chdir(tmp_path)
    Path("requirements").mkdir()
    installed = version("packaging")
    stem = f"packaging-{installed}"
    with ZipFile(f"{stem}-py3-none-any.whl", "w") as wheel:
        wheel.writestr(
            f"{stem}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: packaging\nVersion: {installed}\n",
        )
        wheel.writestr(f"{stem}.dist-info/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
    constraint = "requirements/production-constraints.txt"
    Path(constraint).write_text(f"packaging=={installed}")
    Path("inputs.txt").write_text("--no-index\n--find-links .\npackaging\n")
    old = dependency_audit.run_tool(
        [
            "pip",
            "install",
            "--isolated",
            "--no-index",
            "--dry-run",
            "-c",
            constraint,
            "-r",
            "inputs.txt",
            "--report",
            "old.json",
        ],
        20,
    )
    assert old.returncode == 0 and json.loads(Path("old.json").read_text())["install"] == []
    assert dependency_audit.resolve_dev("inputs.txt", Path("new.json"), 20) == (
        {"packaging": installed},
        True,
    )


def test_scanner_disagreement_preserves_safe_diagnostics(tmp_path):
    path = tmp_path / "dev.json"
    path.write_text(
        json.dumps(
            dict(dependencies=[dict(name="Tool_Name", version="2", vulns=[], extra="private")])
        )
    )
    result = dependency_audit.summarize(
        path, 0, {"tool-name": "1", "transitive": "1"}, development=True
    )
    assert result.count is None and "private" not in result.text
    assert result.reconciliation and result.reconciliation["missing"] == ["transitive"]
    assert result.reconciliation["mismatches"] == {"tool-name": {"expected": "1", "observed": "2"}}
