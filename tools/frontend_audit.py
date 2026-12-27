# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Offline distributed-asset validation and version-specific OSV npm lookups."""

import hashlib
import json
import re
from datetime import datetime
from http.client import HTTPException
from importlib import metadata
from pathlib import Path
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from packaging.requirements import Requirement

from tools.dependency_audit import ADVISORY_ID, dev_pins, lock_manifest, project_name, unique

EXPOSURE = {
    "static/vendor": "production-delivered",
    "drf_spectacular_sidecar": "development-only",
    "rest_framework": "production-installed-excluded",
}


def exposures(parents):
    return sorted({p.rpartition("|")[2] for p in parents if "|" in p})


PAIR = tuple[str, str]
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][a-zA-Z0-9.+-]+)?")
NAME = re.compile(r"(?:@[a-z0-9._-]+/)?[a-z0-9][a-z0-9._-]*")
LIMIT = 4 * 1024 * 1024
PAGES = 5
ERRORS = (
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    OSError,
    HTTPException,
    AttributeError,
    RecursionError,
    OverflowError,
)
VENDOR = {
    "bootstrap/bootstrap.min.css": ["bootstrap"],
    "bootstrap/bootstrap.bundle.min.js": ["bootstrap", "@popperjs/core"],
    "alpine/alpine.min.js": ["alpinejs", "@vue/reactivity", "@vue/shared"],
    "alpine/csp.min.js": ["@alpinejs/csp", "@vue/shared", "@vue/reactivity"],
    "htmx/htmx.min.js": ["htmx.org"],
}
DRF = {
    "js/jquery-3.7.1.min.js": "jquery",
    "js/bootstrap.min.js": "bootstrap",
    "css/bootstrap.min.css": "bootstrap",
    "js/prettify-min.js": None,
    "css/prettify.css": None,
}
SWAGGER = {
    "swagger-ui-bundle.js",
    "swagger-ui-standalone-preset.js",
    "swagger-ui.css",
    "favicon-32x32.png",
}


def require(condition):
    if not condition:
        raise ValueError("Invalid frontend coverage evidence")


def pairs(items):
    require(isinstance(items, list) and items)
    result = []
    for item in items:
        name, version = item["name"], item["version"]
        require(NAME.fullmatch(name) and VERSION.fullmatch(version))
        result.append((name, version))
    require(len(set(result)) == len(result))
    return result


def assets(items, prefix, expected, root):
    require(isinstance(items, list))
    paths = {}
    for item in items:
        path = item["path"]
        require(path.startswith(prefix) and path not in paths)
        require(path.removeprefix(prefix) in expected)
        require(re.fullmatch("[0-9a-f]{64}", item["sha256"]))
        if root is not None:
            file = root / path
            require(
                not file.is_symlink()
                and hashlib.sha256(file.read_bytes()).hexdigest() == item["sha256"]
            )
        paths[path] = item
    require(len(paths) == len(expected))
    return paths


def inventory(installed=False) -> dict[PAIR, list[str]]:
    data = json.loads(Path("docs/frontend-inventory.json").read_text(), object_pairs_hook=unique)
    require(
        set(data)
        == {
            "exposure_by_source",
            "member_declaration",
            "review_date",
            "swagger_ui_version",
            "sidecar_version",
            "source",
            "inventory_method",
            "swagger_assets",
            "swagger_bundled_packages",
            "advisory_details",
            "vendor",
            "drf_version",
            "drf_assets",
            "swagger_packages",
            "components_sha256",
        }
    )
    require(isinstance(data["advisory_details"], dict) and isinstance(data["vendor"], list))
    lock = lock_manifest(Path("requirements/production.lock"))
    require(data["exposure_by_source"] == EXPOSURE)
    sidecar = "drf-spectacular-sidecar"
    require(sidecar not in lock)
    for filename in ("base.txt", "production-constraints.txt"):
        for line in (Path("requirements") / filename).read_text().splitlines():
            if line.strip() and not line.startswith("#"):
                require(project_name(Requirement(line).name) != sidecar)
    includes = [
        line
        for line in Path("requirements/dev.txt").read_text().splitlines()
        if line.startswith("-r ")
    ]
    require(includes == ["-r base.txt"])
    pins = dev_pins(lock)
    require(pins and sidecar in pins and pins[sidecar] == data["sidecar_version"])
    roots = {}
    for dist, key, module in [
        ("drf-spectacular-sidecar", "sidecar_version", "drf_spectacular_sidecar"),
        ("djangorestframework", "drf_version", "rest_framework"),
    ]:
        if dist != sidecar:
            require(lock[dist] == data[key])
        if installed:
            package = metadata.distribution(dist)
            require(package.version == data[key])
            roots[dist] = Path(str(package.locate_file(module + "/static")))
    result: dict[PAIR, list[str]] = {}
    hashes = {
        item["path"]: item["sha256"]
        for item in [
            *data["vendor"],
            data["member_declaration"],
            *data["drf_assets"],
            *data["swagger_assets"],
        ]
    }

    def add(components, parent, paths, source):
        for pair in components:
            for path in paths:
                result.setdefault(pair, []).append(
                    f"{parent}:{path}#{hashes[path]}|{EXPOSURE[source]}"
                )

    vendor = assets([*data["vendor"], data["member_declaration"]], "static/vendor/", VENDOR, Path())
    require(data["member_declaration"]["path"] == "static/vendor/alpine/csp.min.js")
    actual = {str(p) for p in Path("static/vendor").rglob("*") if not p.is_dir()}
    require(actual == set(vendor) | {"static/vendor/alpine/CSP-LICENSE.txt"})
    versions: dict[str, str] = {}
    for path, item in vendor.items():
        components = pairs(item["packages"])
        require([n for n, v in components] == VENDOR[path.removeprefix("static/vendor/")])
        name, version = components[0]
        require(versions.setdefault(name, version) == version)
        add(components, f"{name}@{version}", [path], "static/vendor")
    drf = roots.get("djangorestframework")
    if drf:
        framework_files = {
            "css/bootstrap-theme.min.css",
            "css/bootstrap-tweaks.css",
            "css/default.css",
            "css/font-awesome-4.0.3.css",
            "js/ajax-form.js",
            "js/csrf.js",
            "js/default.js",
            "js/load-ajax-form.js",
        }
        base = drf / "rest_framework"
        require(
            {str(p.relative_to(base)) for p in base.rglob("*") if p.suffix in {".js", ".css"}}
            == set(DRF) | framework_files
        )
    for path, item in assets(data["drf_assets"], "rest_framework/", DRF, drf).items():
        expected = DRF[path.removeprefix("rest_framework/")]
        if not expected:
            require(item["unresolved"] == "Prettify version unknown" and "packages" not in item)
            continue
        components = pairs(item["packages"])
        require([n for n, v in components] == [expected])
        name, version = components[0]
        require(versions.setdefault("drf:" + name, version) == version)
        add(components, "djangorestframework@" + data["drf_version"], [path], "rest_framework")
    root = roots.get("drf-spectacular-sidecar")
    prefix = "drf_spectacular_sidecar/swagger-ui-dist/"
    swagger = assets(data["swagger_assets"], prefix, SWAGGER, root)
    if root:
        require(
            {
                str(p.relative_to(root))
                for p in root.rglob("*")
                if p.suffix in {".js", ".css", ".html"}
            }
            == {p for p in swagger if p.endswith((".js", ".css"))}
            | {
                prefix + "oauth2-redirect.js",
                prefix + "oauth2-redirect.html",
                "drf_spectacular_sidecar/redoc/bundles/redoc.standalone.js",
            }
        )
    version = data["swagger_ui_version"]
    top = pairs(data["swagger_packages"])
    require(top == [("swagger-ui-dist", version), ("swagger-ui", version)])
    parent = f"drf-spectacular-sidecar@{data['sidecar_version']}/swagger-ui-dist@{version}"
    add(top, parent, swagger, "drf_spectacular_sidecar")
    bundled = pairs(data["swagger_bundled_packages"])
    add(bundled, parent, [p for p in swagger if p.endswith(".js")], "drf_spectacular_sidecar")
    require(
        hashlib.sha256(json.dumps(sorted(result)).encode()).hexdigest() == data["components_sha256"]
    )
    return result


def request(path, deadline, body=None):
    """Fixed OSV origin, at most one retry. Do not retry rate limits or permanent errors."""
    req = Request(
        "https://api.osv.dev/v1/" + path,
        data=json.dumps(body).encode() if body else None,
        headers={"Content-Type": "application/json"},
    )
    for attempt in range(2):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        try:
            with urlopen(req, timeout=min(5, remaining)) as response:  # nosec B310
                raw = response.read(LIMIT + 1)
            require(len(raw) <= LIMIT and monotonic() <= deadline)
            if hasattr(response, "headers") and response.headers.get("Content-Length"):
                require(int(response.headers["Content-Length"]) == len(raw))
            data = json.loads(raw, object_pairs_hook=unique)
            require(isinstance(data, dict))
            return data
        except (OSError, HTTPException) as exc:
            if (
                attempt
                or isinstance(exc, HTTPError)
                and (exc.code < 500 or exc.headers.get("Retry-After"))
            ):
                raise
            sleep(0.5)


LEVELS = ("UNKNOWN", "LOW", "MODERATE", "HIGH", "CRITICAL")


def matches_package(pkg, ecosystem, name):
    if not isinstance(pkg, dict) or pkg.get("ecosystem") != ecosystem:
        return False
    external = pkg.get("name")
    if not isinstance(external, str) or not isinstance(name, str):
        return False
    if ecosystem == "PyPI":
        try:
            return project_name(external) == project_name(name)
        except ValueError:
            return False
    return external == name


def severity(record, ecosystem, name):
    """Retain usable OSV evidence. Vector strings are not base scores."""
    evidence: list[dict[str, object]] = []
    unsupported = False
    sources = [("record", record)]
    for affected in record.get("affected", []):
        pkg = affected.get("package", {})
        if matches_package(pkg, ecosystem, name):
            sources.append(("affected", affected))
    for origin, data in sources:
        db = data.get("database_specific")
        category = db.get("severity") if isinstance(db, dict) else None
        if isinstance(category, str):
            category = category.upper()
            if category == "MEDIUM":
                category = "MODERATE"
            if category in LEVELS:
                evidence.append(dict(source=origin + ".database_specific", level=category))
            else:
                unsupported = True
        scores = data.get("severity", [])
        if not isinstance(scores, list):
            unsupported = True
            continue
        for entry in scores:
            kind = entry.get("type") if isinstance(entry, dict) else None
            if kind not in ("CVSS_V3", "CVSS_V4") or not re.fullmatch(
                r"(?:[0-9]|10)(?:\.[0-9])?", str(entry.get("score"))
            ):
                unsupported = True
                continue
            score = float(entry["score"])
            if score > 10:
                unsupported = True
                continue
            level = LEVELS[sum(score >= threshold for threshold in (0.1, 4, 7, 9))]
            evidence.append(dict(source=origin + "." + kind, score=score, level=level))
    return dict(
        severity=max(
            (e["level"] for e in evidence),
            key=lambda level: LEVELS.index(str(level)),
            default="UNKNOWN",
        ),
        severity_evidence=evidence,
        unsupported_severity=unsupported,
    )


def detail(cache, identifier, deadline, limit):
    if identifier not in cache:
        if len(cache) >= limit:
            raise TimeoutError
        cache[identifier] = None
        cache[identifier] = request("vulns/" + identifier, deadline)
    return cache[identifier]


def enrich_python(hits, cache, deadline):
    """Optional detail only. Never change detection, aliases or fix boundaries."""
    limit = len(cache) + 40
    for hit in hits:
        if hit["ecosystem"] != "PyPI":
            continue
        evidence: list[dict[str, object]] = []
        unavailable = []
        unsupported = False
        for identifier in sorted({hit["id"], *hit["aliases"]}):
            if not re.fullmatch(r"(?:GHSA|CVE|PYSEC)-[a-zA-Z0-9-]+", identifier):
                continue
            try:
                record = detail(cache, identifier, deadline, limit)
                require(record["id"] == identifier and "withdrawn" not in record)
                require(
                    any(
                        matches_package(a["package"], "PyPI", hit["name"])
                        for a in record["affected"]
                    )
                )
                result = severity(record, "PyPI", hit["name"])
                unsupported |= result["unsupported_severity"]
                evidence.extend(dict(**e, id=identifier) for e in result["severity_evidence"])
            except ERRORS:
                unavailable.append(identifier)
        level = max(
            (e["level"] for e in evidence),
            key=lambda level: LEVELS.index(str(level)),
            default="UNKNOWN",
        )
        hit.update(
            severity=level,
            severity_evidence=evidence,
            unsupported_severity=unsupported,
            unavailable_details=unavailable,
            enrichment="unavailable"
            if unavailable
            else "classified"
            if level != "UNKNOWN"
            else "no usable severity",
        )


def details(record, identifier, pair, modified):
    require(
        record["id"] == identifier
        and datetime.fromisoformat(record["modified"]) == datetime.fromisoformat(modified)
        and "withdrawn" not in record
    )
    aliases = record.get("aliases", [])
    require(isinstance(aliases, list) and all(ADVISORY_ID.fullmatch(a) for a in aliases))
    fixes = set()
    found = False
    require(isinstance(record["affected"], list))
    for affected in record["affected"]:
        pkg = affected["package"]
        if (pkg["ecosystem"], pkg["name"]) != ("npm", pair[0]):
            continue
        ranges = affected.get("ranges", [])
        versions = affected.get("versions", [])
        require(isinstance(ranges, list) and isinstance(versions, list) and (ranges or versions))
        found = found or pair[1] in versions or bool(ranges)
        for interval in ranges:
            if interval["type"] == "GIT":
                continue
            require(isinstance(interval["events"], list) and interval["events"])
            for event in interval["events"]:
                require(isinstance(event, dict) and len(event) == 1)
                require(set(event) <= {"introduced", "fixed", "last_affected", "limit"})
                require(all(isinstance(value, str) and value for value in event.values()))
                if "fixed" in event:
                    require(VERSION.fullmatch(event["fixed"]))
                    fixes.add(event["fixed"])
    require(found)
    return dict(
        aliases=sorted(aliases),
        fix_versions=sorted(fixes),
        **severity(record, "npm", pair[0]),
        modified=modified,
        metadata_sha256=hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest(),
    )


def scan(packages, deadline, cache=None):
    """OSV guarantees positional results. Only resubmit queries with their own next token."""
    pending = dict.fromkeys(sorted(packages), "")
    matches: dict[tuple[PAIR, str], str] = {}
    finished = set()
    errors = set()
    for _ in range(PAGES):
        if not pending:
            break
        queries = [
            {
                "package": {"ecosystem": "npm", "name": name},
                "version": version,
                **({"page_token": token} if token else {}),
            }
            for (name, version), token in pending.items()
        ]
        try:
            response = request("querybatch", deadline, {"queries": queries})
            require(set(response) == {"results"})
            results = response["results"]
            require(isinstance(results, list) and len(results) == len(queries))
        except ERRORS:
            errors.add("batch unavailable or inconsistent")
            break
        current, pending = pending, {}
        for pair, row in zip(current, results, strict=True):
            try:
                require(isinstance(row, dict) and set(row) <= {"vulns", "next_page_token"})
                vulnerabilities = row.get("vulns", [])
                require(isinstance(vulnerabilities, list))
                for hit in vulnerabilities:
                    require(len(matches) < 1000)
                    identifier = hit["id"]
                    require(ADVISORY_ID.fullmatch(identifier))
                    key = (pair, identifier)
                    require(key not in matches)
                    matches[key] = ""
                    modified = hit["modified"]
                    require(
                        re.fullmatch(r"[0-9T:Z.+-]{20,40}", modified)
                        and datetime.fromisoformat(modified).tzinfo is not None
                    )
                    matches[key] = modified
                if "next_page_token" in row:
                    token = row["next_page_token"]
                    require(
                        isinstance(token, str) and 0 < len(token) <= 4096 and token != current[pair]
                    )
                    pending[pair] = token
                else:
                    finished.add(pair)
            except ERRORS:
                errors.add("malformed batch item")
    if len(finished) != len(packages):
        errors.add("incomplete queries or pagination")
    if cache is None:
        cache = {}
    hits = []
    for (pair, identifier), modified in matches.items():
        hit = dict(name=pair[0], version=pair[1], id=identifier, parents=packages[pair])
        try:
            hit.update(
                details(detail(cache, identifier, deadline, 100), identifier, pair, modified)
            )
        except ERRORS:
            hit["unavailable_details"] = [identifier]
            errors.add("advisory details unavailable or inconsistent")
        hits.append(hit)
    return dict(
        expected=len(packages),
        observed=len(finished),
        missing_queries=[{"name": n, "version": v} for n, v in sorted(packages.keys() - finished)],
        errors=sorted(errors),
        findings=hits,
        complete=not errors,
    )


if __name__ == "__main__":
    print(f"Verified vendor and installed assets for {len(inventory(True))} npm pairs")
