# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Strict, repository-only security monitoring. No application or host state."""

import argparse
import hashlib
import json
import os
import re
from datetime import UTC, date, datetime
from pathlib import Path
from time import monotonic
from typing import Any

from tools import dependency_audit as python
from tools import frontend_audit as frontend
from tools import production_lock

DEST = Path("dependency-audit")
REGISTER = Path("docs/dependency-advisory-reviews.json")
SCOPES = {*python.SCANS, "frontend"}
BUDGET = 400


def logical_findings(hits):
    """Join only source-supplied aliases of the same versioned component."""
    groups: list[dict[str, Any]] = []
    for hit in hits:
        key = (hit["ecosystem"], hit["name"], hit["version"])
        ids = {hit["id"], *hit.get("aliases", [])}
        rows = [hit]
        for group in groups.copy():
            if group["key"] == key and ids & group["ids"]:
                rows.extend(group["rows"])
                ids.update(group["ids"])
                groups.remove(group)
        groups.append(dict(key=key, ids=ids, rows=rows))
    findings = []
    for group in groups:
        rows = group["rows"]
        ecosystem, name, version = group["key"]
        evidence = sorted(json.dumps(row, sort_keys=True) for row in rows)
        findings.append(
            dict(
                ecosystem=ecosystem,
                name=name,
                version=version,
                ids=sorted(group["ids"]),
                environments=sorted({row["scope"] for row in rows}),
                parents=sorted({p for row in rows for p in row.get("parents", [])}),
                fixes=sorted({v for row in rows for v in row.get("fix_versions", [])}),
                severity=[
                    max((row.get("severity", "UNKNOWN") for row in rows), key=frontend.LEVELS.index)
                ],
                fingerprint=hashlib.sha256(json.dumps(evidence).encode()).hexdigest(),
            )
        )
    return findings


def reconcile(findings, records, today):
    """An acceptance binds all observed evidence. No write-back or auto-resolution."""
    required = {
        "ecosystem",
        "name",
        "version",
        "ids",
        "environments",
        "parents",
        "fixes",
        "severity",
        "fingerprint",
        "decision",
        "rationale",
        "reviewer",
        "reviewed",
        "expires",
    }
    for f in findings:
        f["status"] = "unreviewed"
    seen: set[tuple[str, str, str, str]] = set()
    issues = []
    if not isinstance(records, list):
        return ["invalid register"]
    for index, r in enumerate(records, 1):
        try:
            if not isinstance(r, dict) or set(r) != required:
                raise ValueError
            for key in ["ids", "environments", "parents", "fixes", "severity"]:
                values = r[key]
                if (
                    not isinstance(values, list)
                    or not all(isinstance(s, str) and s.strip() and "*" not in s for s in values)
                    or values != sorted(set(values))
                ):
                    raise ValueError
            if (
                not r["ids"]
                or not r["severity"]
                or not set(r["severity"]) <= set(frontend.LEVELS)
                or not r["environments"]
                or not set(r["environments"]) <= SCOPES
                or not all(python.ADVISORY_ID.fullmatch(i) for i in r["ids"])
                or not re.fullmatch("[a-f0-9]{64}", r["fingerprint"])
                or r["decision"] not in ("pending", "accepted", "not_applicable")
                or not all(
                    isinstance(r[k], str) and r[k].strip() for k in ["rationale", "reviewer"]
                )
            ):
                raise ValueError
            if r["ecosystem"] == "npm":
                frontend.pairs([r])
                if not r["parents"] or r["environments"] != ["frontend"]:
                    raise ValueError
            elif (
                r["ecosystem"] != "PyPI"
                or python.project_name(r["name"]) != r["name"]
                or str(python.Version(r["version"])) != r["version"]
                or r["parents"]
                or "frontend" in r["environments"]
            ):
                raise ValueError
            reviewed, expires = date.fromisoformat(r["reviewed"]), date.fromisoformat(r["expires"])
            if not reviewed <= today or reviewed >= expires:
                raise ValueError
            keys = {(r["ecosystem"], r["name"], r["version"], i) for i in r["ids"]}
            if keys & seen:
                raise ValueError
            seen.update(keys)
            status = r["decision"]
            if expires <= today:
                issues.append(f"expired decision #{index}")
                status = "expired"
            matched = False
            for f in findings:
                if (f["ecosystem"], f["name"], f["version"]) != (
                    r["ecosystem"],
                    r["name"],
                    r["version"],
                ) or not set(r["ids"]).intersection(f["ids"]):
                    continue
                matched = True
                if any(
                    f[k] != r[k]
                    for k in required - {"decision", "reviewer", "rationale", "reviewed", "expires"}
                ):
                    f["status"] = "reassess"
                    f["previous_severity"] = max(r["severity"], key=frontend.LEVELS.index)
                    f["new_fix"] = bool(set(f["fixes"]) - set(r["fixes"]))
                else:
                    f["status"] = status
            if not matched:
                issues.append(f"unmatched decision #{index} (verify scope or withdrawal)")
        except (ValueError, TypeError, KeyError):
            issues.append(f"invalid or conflicting decision #{index}")
    return issues


def run(updates=False):
    started = monotonic()
    now = datetime.now(UTC)
    sha = os.getenv("GITHUB_SHA", "")
    report: dict[str, Any] = {
        "timestamp": now.isoformat(),
        "revision": sha if re.fullmatch("[0-9a-f]{40}", sha) else "unknown",
        "mode": "strict",
        "maintenance": "not requested",
    }
    for filename in (
        "updates.json",
        "updates.md",
        "heartbeat.json",
        "ntfy.json",
        "monitoring.json",
    ):
        (DEST / filename).unlink(missing_ok=True)
    manifests, scopes, _ = python.collect(DEST, started + BUDGET)
    hits: list[dict[str, Any]] = []
    for scope in python.SCANS:
        if scopes[scope]["complete"]:
            try:
                dependencies = json.loads((DEST / f"{scope}.json").read_text())["dependencies"]
                if len(dependencies) != scopes[scope]["observed"]:
                    raise ValueError
                hits.extend(
                    dict(**v, name=d["name"], version=d["version"], scope=scope, ecosystem="PyPI")
                    for d in dependencies
                    for v in d["vulns"]
                )
            except frontend.ERRORS:
                scopes[scope]["complete"] = False
                scopes[scope]["errors"] = ["missing or invalid required report"]
    start = monotonic()
    cache: dict[str, object] = {}
    try:
        production_lock.check()
        packages = frontend.inventory()
        result = frontend.scan(packages, started + BUDGET + 90, cache)
        hits.extend(
            dict(**hit, scope="frontend", ecosystem="npm") for hit in result.pop("findings")
        )
        result["packages"] = [
            dict(name=n, version=v, parents=p, exposures=frontend.exposures(p))
            for (n, v), p in packages.items()
        ]
        scopes["frontend"] = result
    except frontend.ERRORS:
        scopes["frontend"] = dict(complete=False, errors=["invalid inventory or production lock"])
    scopes["frontend"]["seconds"] = round(monotonic() - start, 2)
    start = monotonic()
    frontend.enrich_python(hits, cache, min(start + 25, started + BUDGET + 115))
    report["enrichment_seconds"] = round(monotonic() - start, 2)
    report["unavailable_enrichment"] = sum(
        bool(h.get("unavailable_details")) for h in hits if h["ecosystem"] == "PyPI"
    )
    findings = logical_findings(hits)
    try:
        records = json.loads(REGISTER.read_text(), object_pairs_hook=python.unique)
    except frontend.ERRORS:
        records = None
    issues = reconcile(findings, records, now.date())
    for f in findings:
        if f["status"] == "reassess":
            f["enrichment_gap"] = any(
                h.get("unavailable_details")
                and h["ecosystem"] == f["ecosystem"]
                and h["name"] == f["name"]
                and h["version"] == f["version"]
                and h["id"] in f["ids"]
                for h in hits
            )
    complete = all(scope["complete"] for scope in scopes.values())
    action = [f for f in findings if f["status"] not in ("accepted", "not_applicable")]
    package_count = len({(f["ecosystem"], f["name"]) for f in findings})
    report.update(
        logical_count=len(findings) if complete else None,
        affected_packages=package_count if complete else None,
        observed_action_count=len(action),
        inventory_limitations=[
            "DRF Prettify version unknown",
            "Installed bytes checked separately",
        ],
        scopes=scopes,
        complete=complete,
        findings=findings,
        review_issues=issues,
        action_required=bool(action or issues),
        occurrences=hits,
    )
    if updates:
        start = monotonic()
        maintenance = python.report_updates(DEST, manifests)
        report["maintenance"] = "incomplete" if "INCOMPLETE" in maintenance else "complete"
        report["maintenance_seconds"] = round(monotonic() - start, 2)
    report["seconds"] = round(monotonic() - started, 2)
    coverage = "complete" if complete else "INCOMPLETE — totals unknown"
    lines = [
        "# Strict dependency monitoring",
        f"Unavailable optional OSV evidence (occurrences): {report['unavailable_enrichment']}",
        f"{report['timestamp']} · {report['revision']}",
        f"**Security coverage: {coverage}**",
        f"Stable release comparison: {report['maintenance']}",
        "Frontend scope: repository delivery policy only, deployment unverified. "
        "DRF Prettify version unresolved. "
        "Installed files verified separately in static-checks.",
    ]
    for name, s in scopes.items():
        state = "complete" if s["complete"] else "INCOMPLETE"
        lines.append(
            f"- {name}: {state}, observed {s.get('observed', '?')}, "
            f"expected {'at least ' if name == 'dev' else ''}{s.get('expected') or '?'} "
            f"({s['seconds']}s) " + ", ".join(s.get("errors", []))
        )
    lines.extend(issues)
    if findings or complete:
        lines.append(
            f"Observed {len(findings)} logical findings across {package_count} packages, "
            f"{len(action)} require review."
        )
    for f in sorted(findings, key=lambda f: f["status"] in ("accepted", "not_applicable"))[:60]:
        parents = sorted({p.split(":")[0] for p in f["parents"]})
        policy = ", ".join(frontend.exposures(f["parents"]))
        lines.append(
            f"- **{f['status']}** `{f['name']} {f['version']}` "
            f"{', '.join(f['ids'])} ({', '.join(f['environments'])}), "
            f"{' '.join(parents)} {policy} {'/'.join(f['severity'])}, fixes: "
            f"{', '.join(f['fixes']) or 'not reported'}"
        )
    if len(findings) > 60:
        lines.append("See monitoring.json for remaining entries.")
    text = "\n\n".join(lines) + "\n"
    (DEST / "summary.md").write_text(text)
    (DEST / "monitoring.json").write_text(json.dumps(report, indent=2) + "\n")
    print(text)
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a") as out:
            out.write(text)
    return report


def verify():
    report = json.loads((DEST / "monitoring.json").read_text())
    required = ["summary.md"] + [
        f"{s}.json" for s in python.SCANS if report["scopes"][s]["complete"]
    ]
    if report["maintenance"] != "not requested":
        required += ["updates.json", "updates.md"]
    if any(not (DEST / name).is_file() or not (DEST / name).stat().st_size for name in required):
        raise SystemExit("Required dependency evidence missing")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--updates", action="store_true")
    parser.add_argument("--defer-status", action="store_true")
    args = parser.parse_args()
    run(args.updates)
    result = verify()
    if args.defer_status:
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            print("complete=" + str(result["complete"]).lower(), file=output)
            print("action=" + str(result["action_required"]).lower(), file=output)
    elif not result["complete"] or result["action_required"]:
        raise SystemExit(1)
