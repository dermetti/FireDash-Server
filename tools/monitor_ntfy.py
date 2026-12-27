# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Isolated ntfy delivery. No application, scanner or site-package imports."""

import json
import os
import re
from http.client import HTTPSConnection
from pathlib import Path
from urllib.parse import urlsplit

LEVELS = {
    "UNKNOWN": "ungeklärt – Schweregrad prüfen",
    "LOW": "niedrig",
    "MODERATE": "mittel",
    "HIGH": "hoch",
    "CRITICAL": "kritisch",
}
SCOPES = {"dev": "Entwicklung", "production": "Produktion", "frontend": "Frontend", "acme": "ACME"}
POLICY = {
    "production-delivered": "Produktiv ausgeliefert",
    "development-only": "Nur Entwicklung und Tests",
    "production-installed-excluded": "Produktiv installiert, Web-Auslieferung ausgeschlossen",
}
STATUS = {
    "pending": "Prüfung offen",
    "expired": "Entscheidung abgelaufen",
    "reassess": "Neu bewerten",
    "unreviewed": "Ungeprüft",
    "accepted": "",
    "not_applicable": "",
}
DEST = Path("dependency-audit")


def check(ok):
    if not ok:
        raise ValueError


def finding(row, moderate):
    status = STATUS[row["status"]]
    if not status:
        return None
    (level,) = row["severity"]
    previous = row.get("previous_severity", "UNKNOWN")
    new = row.get("new_fix", False)
    check(level in LEVELS and previous in LEVELS and type(new) is bool)
    priority = {"CRITICAL": 5, "HIGH": 4, "UNKNOWN": 3, "MODERATE": 3 if moderate else 0, "LOW": 0}[
        level
    ]
    if previous in ("HIGH", "CRITICAL") and (new or level == "UNKNOWN"):
        priority = max(priority, 4)
    gap = row.get("enrichment_gap") is True and previous in ("HIGH", "CRITICAL")
    if gap:
        priority = max(priority, 5 if previous == "CRITICAL" else 4)
    if not priority:
        return None
    name, version = row["name"], row["version"]
    check(re.fullmatch(r"(?:@[a-z0-9._-]+/)?[a-z0-9][a-z0-9._-]*", name) and len(name) <= 128)
    check(re.fullmatch(r"[0-9][a-zA-Z0-9.!+_-]{0,80}", version))
    ids = row["ids"]
    check(
        isinstance(ids, list)
        and ids
        and all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", i) for i in ids)
    )
    identifier = min(ids, key=lambda i: (not i.startswith("CVE-"), not i.startswith("GHSA-"), i))
    scopes = row["environments"]
    check(isinstance(scopes, list) and 0 < len(scopes) <= 4 and isinstance(row["fixes"], list))
    scope = ", ".join(SCOPES[s] for s in scopes)
    if "frontend" in scopes:
        labels = sorted({POLICY[p.rpartition("|")[2]] for p in row.get("parents", []) if "|" in p})
        if labels:
            scope += " (Plan: " + ", ".join(labels) + ")"
    fix = (
        "Neues Sicherheitsupdate gemeldet"
        if new
        else "Update gemeldet"
        if row["fixes"]
        else "Kein Fix gemeldet"
    )
    message = f"{name} {version} · {LEVELS[level]}\n{identifier} · {scope}\n{status} · {fix}"
    if gap:
        message += f"\nZuletzt {LEVELS[previous]} eingestuft. Aktuelle Daten unvollständig."
    return priority, new, message


def notification(report, moderate, problems):
    check(type(report["complete"]) is bool and isinstance(report["findings"], list))
    if not report["complete"]:
        problems.append("Sicherheitsprüfung unvollständig")
    if any(not issue.startswith("expired decision") for issue in report.get("review_issues", [])):
        problems.append("Prüfentscheidungen kontrollieren")
    rows = sorted((r for f in report["findings"] if (r := finding(f, moderate))), reverse=True)
    if not rows and not problems:
        return None
    priority = rows[0][0] if rows else 3
    if priority == 5:
        title = "Kritische Sicherheitsmeldung"
    elif rows and rows[0][1]:
        title = "Sicherheitsupdate gemeldet"
    elif priority == 4:
        title = "Sicherheitsmeldung mit hoher Priorität"
    elif not report["complete"]:
        title = "Sicherheitsprüfung unvollständig"
    elif problems:
        title = "Technische Störung der Überwachung"
    elif any("ungeklärt" in r[2] for r in rows):
        title = "Schweregrad prüfen"
    else:
        title = "Sicherheitsmeldung"
    parts = problems + [r[2] for r in rows[:3]]
    if len(rows) > 3:
        parts.append(f"{len(rows) - 3} weitere Meldungen im Prüfbericht.")
    return dict(title="FireDash – " + title, message="\n\n".join(parts), priority=priority)


def select(env):
    check(
        env["IS_FORK"] == "false"
        and env["DEFAULT_BRANCH"]
        and env["GITHUB_REF"] == "refs/heads/" + env["DEFAULT_BRANCH"]
    )
    if env["GITHUB_EVENT_NAME"] == "workflow_dispatch":
        check(env["TEST_ONLY"] == "true")
        return dict(
            priority=3,
            title="FireDash – Testmeldung",
            message="Synthetischer Zustelltest ohne Prüfdaten.",
        ), False
    check(env["GITHUB_EVENT_NAME"] == "schedule")
    problems = []
    if env.get("HEARTBEAT") not in ("success", "skipped"):
        problems.append("Kontinuitätssignal fehlgeschlagen")
    if env.get("PUBLICATION") != "success":
        problems.append("Prüfbericht nicht veröffentlicht")
    try:
        check(env["SCAN"] == "success")
        path = DEST / "monitoring.json"
        check(path.stat().st_size <= 16 * 1024 * 1024)
        report = json.loads(path.read_text())
        check(report["mode"] == "strict" and report["revision"] == env["GITHUB_SHA"])
        check(str(report["complete"]).lower() == env["SECURITY_COMPLETE"])
        return notification(
            report, env.get("SECURITY_NTFY_INCLUDE_MODERATE") == "true", problems
        ), False
    except Exception:
        return dict(
            priority=3,
            title="FireDash – Technische Störung der Überwachung",
            message="Prüfnachweis fehlt oder ist ungültig. Abdeckung ungeklärt.",
        ), True


def publish(env, alert):
    url, topic, token = (env.get("SECURITY_NTFY_" + k, "") for k in ("URL", "TOPIC", "TOKEN"))
    if not any((url, topic, token)):
        return "not configured"
    try:
        check(re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/?", url))
        target = urlsplit(url)
        host = target.hostname
        check(
            host
            and len(host) <= 253
            and target.port != 0
            and all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in host.split(".")
            )
        )
        check(
            re.fullmatch(r"[A-Za-z0-9_-]{1,64}", topic)
            and topic
            not in (
                "app",
                "file",
                "docs",
                "static",
                "auth",
                "v1",
                "ws",
                "settings",
                "account",
                "signup",
                "login",
                "attachments",
            )
        )
        check(re.fullmatch(r"tk_[A-Za-z0-9_-]{16,128}", token))
        if not alert:
            return "not needed"
        repo, run = env["GITHUB_REPOSITORY"], env["GITHUB_RUN_ID"]
        check(
            re.fullmatch(r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", repo)
            and re.fullmatch(r"[0-9]+", run)
        )
        payload = json.dumps(
            dict(**alert, topic=topic, click=f"https://github.com/{repo}/actions/runs/{run}"),
            ensure_ascii=False,
        ).encode()
        check(len(payload) <= 3000)
    except Exception:
        return "invalid configuration"
    try:
        client = HTTPSConnection(host, target.port, timeout=5)
        try:
            client.request(
                "POST",
                "/",
                body=payload,
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
            )
            response = client.getresponse()
            if response.status != 200:
                return {
                    401: "authorization failed",
                    403: "authorization failed",
                    429: "rate limited",
                }.get(response.status, "HTTP failure")
            raw = response.read(16385)
            check(len(raw) <= 16384)
            data = json.loads(raw)
            check(
                data["event"] == "message"
                and data["topic"] == topic
                and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", data["id"])
            )
            return "delivered"
        finally:
            client.close()
    except TimeoutError:
        return "timeout"
    except Exception:
        return "delivery or response failure"


def run(env):
    alert, fallback = select(env)
    status = publish(env, alert)
    invalid = env.get("SECURITY_NTFY_INCLUDE_MODERATE", "") not in ("", "true", "false")
    return dict(
        status=status,
        eligible=bool(alert),
        priority=alert["priority"] if alert else None,
        fallback=fallback,
        invalid_moderate=invalid,
        synthetic=env["GITHUB_EVENT_NAME"] == "workflow_dispatch",
        failed=fallback
        or (status != "not configured" and (invalid or status not in ("delivered", "not needed"))),
    )


if __name__ == "__main__":
    try:
        result = run(os.environ)
        DEST.mkdir(exist_ok=True)
        (DEST / "ntfy.json").write_text(json.dumps(result))
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as out:
            print(
                f"ntfy {result['status']} · eligible {result['eligible']}"
                f" · priority {result['priority']}.",
                file=out,
            )
            if result["invalid_moderate"]:
                print("Invalid moderate alert setting. Moderate alerts disabled.", file=out)
        if result["failed"]:
            raise SystemExit(1)
    except Exception:
        raise SystemExit("Direct alert integration failed") from None
