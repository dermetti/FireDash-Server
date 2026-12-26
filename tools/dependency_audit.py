# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Bounded, informational CI dependency reports."""

import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, replace
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from packaging.requirements import Requirement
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
ADVISORY_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
PYPI_TIMEOUT = 5
UPDATE_BUDGET = 60
MAX_METADATA_BYTES = 32 * 1024 * 1024


def unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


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
    observed: int | None = None
    reconciliation: dict[str, object] | None = None


def summarize(
    report: Path,
    returncode: int | None,
    manifest: dict[str, str] | None = None,
    *,
    subset=False,
    development=False,
) -> AuditSummary:
    """Only complete and consistent pip-audit results support vulnerability counts."""
    try:
        if report.stat().st_size > MAX_METADATA_BYTES:
            raise ValueError
        data = json.loads(report.read_text(encoding="utf-8"), object_pairs_hook=unique)
        dependencies = data["dependencies"]
        if not isinstance(dependencies, list) or not dependencies:
            raise ValueError
        scanned = {}
        safe = []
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
            clean: list[dict[str, object]] = []
            safe.append(dict(name=name, version=version, vulns=clean))
            affected += bool(vulnerabilities)
            for vulnerability in vulnerabilities:
                advisory_id = vulnerability["id"]
                fixes = vulnerability["fix_versions"]
                if not ADVISORY_ID.fullmatch(advisory_id) or not isinstance(fixes, list):
                    raise ValueError
                aliases = vulnerability.get("aliases", [])
                if not isinstance(aliases, list) or not all(
                    ADVISORY_ID.fullmatch(a) for a in aliases
                ):
                    raise ValueError
                description = vulnerability.get("description", "")
                if not isinstance(description, str):
                    raise ValueError
                clean.append(
                    dict(
                        id=advisory_id,
                        aliases=sorted(aliases),
                        fix_versions=sorted(str(Version(f)) for f in fixes),
                        description_sha256=hashlib.sha256(description.encode()).hexdigest(),
                    )
                )
                fixes_text = ", ".join(str(Version(fix)) for fix in fixes) or "not reported"
                findings.append(f"- {name} {version}: {advisory_id}; reported fixes: {fixes_text}")
        if development or subset:
            comparison = reconciliation(manifest or {}, scanned)
            comparison["unexpected_count"] = len(scanned.keys() - (manifest or {}).keys())
            if not comparison["satisfied"] or (not subset and comparison["unexpected_count"]):
                return AuditSummary(
                    "**INCOMPLETE — scanner differs from required development set.** "
                    "Vulnerability totals are unknown. " + json.dumps(comparison),
                    None,
                    len(scanned),
                    comparison,
                )
        elif manifest is not None and scanned != manifest:
            return AuditSummary(
                "**INCOMPLETE — scanned package names or versions differ from the lock.** "
                "Vulnerability totals are unknown.",
                None,
                len(scanned),
            )
        count = len(findings)
        if returncode != (1 if count else 0):
            raise ValueError
        report.write_text(json.dumps({"dependencies": safe}, indent=2) + "\n")
        return AuditSummary(
            "\n".join(
                [
                    f"Completed: **{count} advisory entries across {affected} affected packages**",
                    f"({len(scanned)} resolved packages scanned).",
                    *findings,
                ]
            ),
            count,
            len(scanned),
        )
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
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
                    except (
                        OSError,
                        HTTPException,
                        ValueError,
                        KeyError,
                        TypeError,
                        RecursionError,
                        OverflowError,
                    ):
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


def run_tool(args, timeout):
    # Fixed module commands without a shell. Never relay resolver or scanner diagnostics.
    return subprocess.run(
        [sys.executable, "-m", *args],
        timeout=timeout,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def resolve_dev(requirements, path, timeout):
    """Use pip's install plan, independent of tools already present on the runner."""
    result = run_tool(
        [
            "pip",
            "install",
            "-r",
            requirements,
            "--isolated",
            "--disable-pip-version-check",
            "--no-input",
            "--ignore-installed",
            "--only-binary=:all:",
            "--dry-run",
            "--timeout",
            "10",
            "--retries",
            "1",
            "-c",
            "requirements/production-constraints.txt",
            "--report",
            str(path),
        ],
        timeout=timeout,
    )
    if result.returncode or path.stat().st_size > MAX_METADATA_BYTES:
        raise ValueError
    data = json.loads(path.read_text(), object_pairs_hook=unique)
    if data["version"] != "1" or not isinstance(data["install"], list) or not data["install"]:
        raise ValueError
    resolved = {}
    edges = {}
    pending: list[tuple[str, str]] = []
    for item in data["install"]:
        meta = item["metadata"]
        name = project_name(meta["name"])
        if name in resolved or "skip_reason" in item:
            raise ValueError
        resolved[name] = str(Version(meta["version"]))
        deps = meta.get("requires_dist", [])
        extras = item.get("requested_extras", [])
        if not isinstance(deps, list) or not isinstance(extras, list):
            raise ValueError
        edges[name] = [Requirement(d) for d in deps]
        pending.extend((name, extra) for extra in ["", *extras])
    seen = set()
    while pending:
        name, extra = pending.pop()
        if (name, extra) in seen:
            continue
        seen.add((name, extra))
        for dep in edges[name]:
            if dep.marker and not dep.marker.evaluate({"extra": extra}):
                continue
            child = project_name(dep.name)
            if child not in resolved or not dep.specifier.contains(
                resolved[child], prereleases=True
            ):
                # Leave pin diagnostics available even if a required edge is missing.
                return resolved, False
            pending.extend((child, e) for e in dep.extras)
    return resolved, True


def reconciliation(required, resolved):
    missing = sorted(required.keys() - resolved.keys())
    different = {
        n: dict(expected=v, observed=resolved[n])
        for n, v in required.items()
        if n in resolved and Version(v) != Version(resolved[n])
    }
    return dict(
        required=len(required),
        resolved=len(resolved),
        missing=missing,
        mismatches=different,
        satisfied=bool(required) and not missing and not different,
    )


def audit(
    requirements: str,
    report: Path,
    manifest: dict[str, str] | None,
    *,
    development=False,
    timeout=240,
) -> AuditSummary:
    evidence = None
    if development:
        deadline = monotonic() + timeout
        try:
            resolved, closed = resolve_dev(
                requirements, report.with_name("resolution.json"), timeout
            )
            evidence = reconciliation(manifest or {}, resolved)
            evidence["closure_complete"] = closed
            if not evidence["satisfied"] or not closed:
                return AuditSummary(
                    "**INCOMPLETE — constrained development resolution.** "
                    "Vulnerability totals are unknown. " + json.dumps(evidence),
                    None,
                    len(resolved),
                    evidence,
                )
            manifest = resolved
            pins = report.with_name("resolved.txt")
            pins.write_text("".join(f"{n}=={v}\n" for n, v in sorted(resolved.items())))
            requirements = str(pins)
            timeout = deadline - monotonic()
            if timeout <= 0:
                raise TimeoutError
        except (
            OSError,
            subprocess.TimeoutExpired,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
            OverflowError,
        ):
            return AuditSummary(
                "**INCOMPLETE — development resolver failed or invalid report.** "
                "Vulnerability totals are unknown.",
                None,
                reconciliation=evidence,
            )
    try:
        result = run_tool(
            [
                "pip_audit",
                "-r",
                requirements,
                # Complete locks enumerate the entire reviewed set.
                "--no-deps",
                "--disable-pip",
                "--vulnerability-service",
                "pypi",
                "--timeout",
                "10",
                "--aliases",
                "on",
                "--desc",
                "on",
                "--format",
                "json",
                "--output",
                str(report),
            ],
            timeout=timeout,
        )
        returncode = result.returncode
    except (OSError, subprocess.TimeoutExpired):
        returncode = None
    summary = summarize(report, returncode, manifest, development=development)
    if evidence is not None:
        evidence["scanner_matches"] = summary.count is not None
        if summary.reconciliation:
            evidence["scanner_difference"] = summary.reconciliation
    return replace(summary, reconciliation=evidence)


def dev_pins(production):
    if not production:
        return None
    try:
        pins = production.copy()
        for line in Path(SCANS["dev"]).read_text().splitlines():
            if line and not line.startswith(("#", "-r ")):
                name, version = line.split("==")
                if project_name(name) in pins:
                    raise ValueError
                pins[project_name(name)] = str(Version(version))
        return pins
    except (OSError, ValueError):
        return None


def collect(destination, deadline=None):
    scopes: dict[str, dict[str, object]] = {}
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
        start = monotonic()
        report = destination / f"{name}.json"
        report.unlink(missing_ok=True)
        locked = name in LOCKED_SCANS
        manifest = manifests.get(name) if locked else dev_pins(manifests.get("production"))
        mode = (
            "Exact enumerated lock (--no-deps --disable-pip)"
            if locked
            else "Fresh constrained resolution (production and direct development pins required)"
        )
        if locked and manifest is None:
            result = AuditSummary(
                "**INCOMPLETE — unreadable or invalid lock manifest.** "
                "Vulnerability totals are unknown.",
                None,
            )
        else:
            timeout = 240 if deadline is None else min(240, deadline - monotonic())
            with TemporaryDirectory() as work:
                raw = Path(work) / report.name
                if timeout <= 0:
                    result = AuditSummary("**INCOMPLETE — security budget exhausted.**", None)
                else:
                    result = audit(
                        requirements, raw, manifest, development=not locked, timeout=timeout
                    )
                if result.count is not None:
                    report.write_bytes(raw.read_bytes())
        scopes[name] = dict(
            expected=len(manifest) if manifest else None,
            observed=result.observed,
            complete=result.count is not None,
            seconds=round(monotonic() - start, 2),
            mode=mode,
            errors=[result.text] if result.count is None else [],
        )
        if not locked:
            scopes[name]["reconciliation"] = result.reconciliation
            if result.reconciliation and result.count is not None:
                mode += f". Required pins satisfied: {result.reconciliation['required']}"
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
    return manifests, scopes, summary


def main() -> None:
    destination = Path("dependency-audit")
    manifests, _, summary = collect(destination)
    (destination / "summary.md").write_text(summary, encoding="utf-8")
    updates = report_updates(destination, manifests)
    print(summary)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a", encoding="utf-8") as stream:
            stream.write(summary + "\n" + updates)


if __name__ == "__main__":
    main()
