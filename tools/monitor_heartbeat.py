# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Isolated optional continuity signal. Never print destination or response data."""

import json
import os
import re
from http.client import HTTPSConnection
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


def deliver(url):
    try:
        target = urlsplit(url)
        if (
            target.scheme != "https"
            or not target.hostname
            or target.username is not None
            or target.fragment
            or not re.fullmatch(r"/(?:[\w.-]+/)*api/push/[a-zA-Z0-9_-]+", target.path)
            or parse_qs(target.query, keep_blank_values=True).get("status", ["up"]) != ["up"]
            or not url.isascii()
            or any(c.isspace() for c in url)
        ):
            return False
        client = HTTPSConnection(target.hostname, target.port, timeout=5)
        try:
            client.request("GET", target.path + ("?" + target.query if target.query else ""))
            response = client.getresponse()
            if response.status != 200:
                return False
            body = response.read(4097)
            return len(body) <= 4096 and json.loads(body)["ok"] is True
        finally:
            client.close()
    except Exception:
        # Even exception text may contain the private push path.
        return False


def heartbeat():
    if (
        os.getenv("GITHUB_EVENT_NAME") != "schedule"
        or not os.getenv("DEFAULT_BRANCH")
        or os.getenv("GITHUB_REF") != "refs/heads/" + os.environ["DEFAULT_BRANCH"]
        or os.getenv("SECURITY_COMPLETE") != "true"
    ):
        return "skipped"
    url = os.getenv("SECURITY_MONITOR_HEARTBEAT_URL")
    if not url:
        return "not configured"
    return "delivered" if deliver(url) else "delivery failed"


if __name__ == "__main__":
    status = heartbeat()
    Path("dependency-audit/heartbeat.json").write_text(json.dumps({"heartbeat": status}))
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as out:
        print(f"Independent continuity heartbeat: {status}", file=out)
    if status in ("delivery failed", "skipped"):
        raise SystemExit(1)
