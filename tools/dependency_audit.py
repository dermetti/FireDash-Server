# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Bounded, informational CI dependency reports."""

import json
import os
import re
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from time import monotonic

from packaging.utils import canonicalize_name
from packaging.version import Version

SCANS = {
    "production": "requirements/production.lock",
    "dev": "requirements/dev.txt",
    "acme": "deploy/acme/requirements.lock",
}
LOCKED_SCANS = ("production", "acme")
PIN = re.compile(
    r"([a-zA-Z0-9_.-]+)(?:\[[a-zA-Z0-9_.,-]+\])?==([^\s]+)"
    r"(?:\s+--hash=sha256:[0-9a-f]{64})+"
)
PROJECT_NAME = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9])?")
ADVISORY_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
PYPI_TIMEOUT = 5
UPDATE_BUDGET = 60
MAX_METADATA_BYTES = 32 * 1024 * 1024


def project_name(value: str) -> str:
    if not PROJECT_NAME.fullmatch(value):
        raise ValueError("Invalid project name")
    return canonicalize_name(value)


def lock_manifest(path: Path) -> dict[str, str]:
    """Read both generated lock formats, including ACME's hash continuations."""
    manifest = {}
    pending = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            pending += line[:-1].rstrip() + " "
            continue
        match = PIN.fullmatch(pending + line)
        pending = ""
        if match is None:
            raise ValueError("Invalid hashed pin")
        name, version = project_name(match[1]), str(Version(match[2]))
        if name in manifest:
            raise ValueError("Duplicate lock entry")
        manifest[name] = version
    if pending or not manifest:
        raise ValueError("Incomplete lock")
    return manifest


@dataclass(frozen=True)
class AuditSummary:
    text: str
    count: int | None


def summarize(
    report: Path, returncode: int | None, manifest: dict[str, str] | None = None
) -> AuditSummary:
    """Only complete and consistent pip-audit results support vulnerability counts."""
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
        dependencies = data["dependencies"]
        if not isinstance(dependencies, list) or not dependencies:
            raise ValueError
        scanned = {}
        affected = 0
        findings = []
        for dependency in dependencies:
            if "skip_reason" in dependency:
                raise ValueError
            name = project_name(dependency["name"])
            version = str(Version(dependency["version"]))
            vulnerabilities = dependency["vulns"]
            if name in scanned or not isinstance(vulnerabilities, list):
                raise ValueError
            scanned[name] = version
            affected += bool(vulnerabilities)
            for vulnerability in vulnerabilities:
                advisory_id = vulnerability["id"]
                fixes = vulnerability["fix_versions"]
                if not ADVISORY_ID.fullmatch(advisory_id) or not isinstance(fixes, list):
                    raise ValueError
                fixes_text = ", ".join(str(Version(fix)) for fix in fixes) or "not reported"
                findings.append(f"- {name} {version}: {advisory_id}; reported fixes: {fixes_text}")
        if manifest is not None and scanned != manifest:
            return AuditSummary(
                "**INCOMPLETE — scanned package names or versions differ from the lock.** "
                "Vulnerability totals are unknown.",
                None,
            )
        count = len(findings)
        if returncode != (1 if count else 0):
            raise ValueError
        return AuditSummary(
            "\n".join(
                [
                    f"Completed: **{count} advisory entries across {affected} affected packages**",
                    f"({len(scanned)} resolved packages scanned).",
                    *findings,
                ]
            ),
            count,
        )
    except (OSError, ValueError, KeyError, TypeError):
        return AuditSummary(
            "**INCOMPLETE — execution, resolution, malformed advisory data "
            "or skipped dependencies.** "
            "Vulnerability totals are unknown. "
            f"Process result: {returncode if returncode is not None else 'timeout/start failure'}.",
            None,
        )


def latest_stable(name: str, timeout: float) -> Version:
    # The project JSON groups distributions by release, including per-file yank
    # status. Read metadata only and never use the resolver's index configuration.
    name = project_name(name)
    url = f"https://pypi.org/pypi/{name}/json"
    with urllib.request.urlopen(url, timeout=timeout) as response:  # nosec B310
        raw = response.read(MAX_METADATA_BYTES + 1)
    if len(raw) > MAX_METADATA_BYTES:
        raise ValueError("Release metadata too large")
    data = json.loads(raw)
    if project_name(data["info"]["name"]) != name or not isinstance(data["releases"], dict):
        raise ValueError("Invalid release metadata")
    versions = []
    for value, files in data["releases"].items():
        version = Version(value)
        if not isinstance(files, list):
            raise ValueError("Invalid distribution list")
        if version.is_prerelease:
            continue
        yank_flags = [file["yanked"] for file in files]
        if any(type(yanked) is not bool for yanked in yank_flags):
            raise ValueError("Invalid yank status")
        if False in yank_flags:
            versions.append(version)
    return max(versions)


@dataclass(frozen=True)
class UpdateCheck:
    name: str
    pinned: str
    latest_stable: str | None
    status: str


def warning(message: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # Callers use static labels and counts, never network or process output.
        print(f"::warning::{message}")


def report_updates(destination: Path, manifests: dict[str, dict[str, str]]) -> str:
    deadline = monotonic() + UPDATE_BUDGET
    latest: dict[str, Version | None] = {}
    results: dict[str, dict[str, str | list[dict[str, str | None]]]] = {}
    sections = [
        "# Available stable releases",
        "Informational PyPI release metadata. Security fixes, Python/platform compatibility, "
        "FireDash wheel availability and dependency constraints require separate review.",
    ]
    for label in LOCKED_SCANS:
        checks = []
        for name, pinned in sorted(manifests.get(label, {}).items()):
            if name not in latest:
                remaining = deadline - monotonic()
                latest[name] = None
                if remaining > 0:
                    try:
                        latest[name] = latest_stable(name, min(PYPI_TIMEOUT, remaining))
                    except (OSError, HTTPException, ValueError, KeyError, TypeError):
                        pass  # Only publish the unavailable status, never raw response diagnostics.
            version = latest[name]
            if version is None:
                status = "unavailable"
            elif version > Version(pinned):
                status = "update available"
            else:
                status = "no newer stable release"
            checks.append(
                UpdateCheck(name, pinned, str(version) if version is not None else None, status)
            )
        incomplete = not checks or any(check.latest_stable is None for check in checks)
        results[label] = {
            "status": "incomplete" if incomplete else "complete",
            "packages": [vars(check) for check in checks],
        }
        sections.append(f"## {label}")
        if incomplete:
            sections.append(
                "**INCOMPLETE — lock or release metadata unavailable for some or all packages.**"
            )
            warning(f"{label} version-update report is incomplete. See the dependency reports.")
        if checks:
            rows = ["| Package | Pinned | Latest stable | Result |", "| --- | --- | --- | --- |"]
            rows.extend(
                f"| {check.name} | {check.pinned} | "
                f"{check.latest_stable or 'unavailable'} | {check.status} |"
                for check in checks
            )
            sections.append("\n".join(rows))
    summary = "\n\n".join(sections) + "\n"
    (destination / "updates.json").write_text(
        json.dumps(results, indent=2) + "\n", encoding="utf-8"
    )
    (destination / "updates.md").write_text(summary, encoding="utf-8")
    return summary


def audit(requirements: str, report: Path, manifest: dict[str, str] | None) -> AuditSummary:
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip_audit",
                "-r",
                requirements,
                # Complete locks enumerate the entire reviewed set.
                *(["--no-deps", "--disable-pip"] if manifest is not None else []),
                "--vulnerability-service",
                "pypi",
                "--format",
                "json",
                "--output",
                str(report),
            ],
            timeout=240,
            # Raw resolver diagnostics can contain configured index credentials.
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        returncode = result.returncode
    except (OSError, subprocess.TimeoutExpired):
        returncode = None
    return summarize(report, returncode, manifest)


def main() -> None:
    destination = Path("dependency-audit")
    destination.mkdir(exist_ok=True)
    sections = [
        "# Dependency advisory report",
        "PyPI advisories are informational. Quality checks run independently. "
        "Advisory entries can include aliases and overlap between scans. "
        "A completed scan is not proof of dependency security.",
    ]
    manifests = {}
    for label in LOCKED_SCANS:
        try:
            manifests[label] = lock_manifest(Path(SCANS[label]))
        except (OSError, ValueError):
            pass  # The affected advisory and update reports will show incomplete.
    for name, requirements in SCANS.items():
        report = destination / f"{name}.json"
        report.unlink(missing_ok=True)
        locked = name in LOCKED_SCANS
        manifest = manifests.get(name)
        mode = (
            "Exact enumerated lock (--no-deps --disable-pip)"
            if locked
            else "Requirements resolution"
        )
        if locked and manifest is None:
            result = AuditSummary(
                "**INCOMPLETE — unreadable or invalid lock manifest.** "
                "Vulnerability totals are unknown.",
                None,
            )
        else:
            result = audit(requirements, report, manifest)
        sections.extend([f"## {requirements}\n\nMode: {mode}.", result.text])
        if result.count is None:
            # Incomplete JSON may contain diagnostic strings. Retain the summary only.
            report.unlink(missing_ok=True)
            warning(
                f"{name} dependency advisory scan is incomplete. Vulnerability totals are unknown."
            )
        elif result.count:
            warning(f"{name} dependency advisory scan reported {result.count} advisory entries.")
    summary = "\n\n".join(sections) + "\n"
    (destination / "summary.md").write_text(summary, encoding="utf-8")
    updates = report_updates(destination, manifests)
    print(summary)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a", encoding="utf-8") as stream:
            stream.write(summary + "\n" + updates)


if __name__ == "__main__":
    main()
