<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Production Python dependency lock

`requirements/base.txt` remains the direct input. `production.lock` contains
the complete CPython 3.13, Debian 13 amd64 dependency closure and one reviewed
binary-wheel SHA-256 per package. Use `requirements/dev.txt` in the
repository-local Linux development environment, with
`-c requirements/production-constraints.txt` to reproduce production versions.
The generated constraints contain versions without wheel hashes.
SEC-01.3.2 retains Django, DRF and drf-spectacular in production.
The exact drf-spectacular-sidecar 2026.10.1 pin belongs only in dev.txt.
It supplies local documentation assets and stays in the development audit.
The regenerated lock has 33 packages from 12 direct inputs. No retained
wheel changed. The ten additional development requirements bring the
required union to 43. Recompute from manifests on each change.

## Generate or update

Use a disposable development environment with Python 3.13, pip and `packaging`
(provided by the existing development tooling). Native Debian 13 amd64 is the
preferred execution environment. From the repository root:

```sh
python tools/production_lock.py generate
python tools/production_lock.py check
```

Generation invokes the real pip resolver against HTTPS PyPI with explicit
CPython 3.13, cp313/compatible abi3, manylinux_2_17/2_28 x86_64 and universal
wheel support, binary-only and ignore-installed. Existing generated constraints
hold reviewed versions constant. For an intentional update, copy the constraints
to a disposable file, change only reviewed version constraints there and the
applicable direct input, and pass `generate --constraints /path/to/candidate.txt`.
Review both generated files and all version/hash changes together. Never edit
hashes by hand or accept a missing wheel by allowing source builds.

Pip cross-platform options do not consistently change host marker evaluation.
The generator therefore evaluates wheel metadata dependencies and extras against
an explicit Linux/Python 3.13 environment, selects the reachable closure and
rejects missing or conflicting dependencies. Windows-only tzdata/colorama from
the cross-target resolver report are excluded. This is validated cross-target
resolution, not a claim of native Linux execution. Wheel filenames are recorded
in the lock. Each selected hash is checked against PyPI release metadata and
the downloaded distribution bytes; yanked files are rejected.

Before approval, install into a fresh native target environment:

```sh
python3 -m venv /tmp/firedash-production
/tmp/firedash-production/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements/production.lock
/tmp/firedash-production/bin/python -m pip check
/tmp/firedash-production/bin/python -I deploy/tests/production_profile.py
```

The isolated profile check requires native GIS libraries. It rejects the sidecar
module and distribution, starts Django with a dummy database, checks URL names,
validates the generated schema and collects into temporary storage.
The mandatory deployment-security job performs this check and imports the
production libraries in a disposable Debian 13 amd64 container. Mandatory CI
application and production-schema jobs first install the same hash-verified lock,
then install development tools constrained to its exact versions and run
`pip check`. Their native PostgreSQL, PDF and Nginx security tests remain intact.
The advisory job in CI and the independent daily and manually dispatched
dependency-monitoring workflow use the same PyPI advisory reporter. It checks
the scanned production and ACME package names and versions against their
enumerated locks and scans the development resolution separately. Review the
summaries, warning annotations and artifacts, including INCOMPLETE results,
before release approval. Incomplete scans have unknown advisory totals.

The separate update report compares the production and ACME pins with stable
releases that have at least one unyanked distribution on PyPI. These are
informational version comparisons. They do not establish security fixes,
compatibility or availability of a FireDash production wheel.

Review upstream security announcements and native libraries embedded in wheels
even when the package advisory report is complete with zero entries. Package
advisory feeds can omit independently verified upstream advisories.

The installer creates the virtual environment at its final SHA-addressed path,
uses hash verification/binary-only installation and checks dependencies before
marking the release complete. Failed installs/checks remain incomplete.
Previously completed releases are reused without rebuilding or changing their
packages; a new lock requires a new reviewed release SHA. Updating the separate
repository ACME lock does not update an installed ACME environment. Its
installed dependencies require separate operator verification and a reviewed
upgrade. The operator or Debian supplies the bootstrap pip separately from the
application runtime lock.

## Installed-host acceptance

Record the actual beta release's `pip list --format=json`, `pip check` and
installed-environment advisory review separately from repository lock results.
Inventory Debian packages with versions and security status, accounting for
Debian security backports rather than comparing upstream version strings alone.
Include system Python, the isolated PDF helper's Debian pikepdf/qpdf/libmagic and
their native dependencies, OpenSSL, Nginx, PostgreSQL 17, PostGIS, GDAL, GEOS,
PROJ and libpq. Review native libraries bundled in cryptography, Pillow, pikepdf,
psycopg-binary and lxml wheels (their notices/build provenance), as Python package
advisory counts do not fully cover those embedded libraries.

Inventory the installed Certbot environment for the selected TLS mode: FireDash's
separate ACME lock when used, or the adopted operator-managed environment and its
approved external DNS plugins. A clean application scan does not clear either.
Record separate evidence for each installed environment.

## Release advisory review

Dependency advisories are tracked maintenance findings, not automatic CI failures.
Every standard CI run has an independent, non-blocking `dependency-audit` job.
It audits the complete production and ACME locks without re-resolution and the
development requirements with dependency resolution, publishes
`dependency-advisories` JSON/Markdown artifacts and a job summary, and reports
advisory-entry and affected-package counts separately for each scan. Counts can
overlap between scans and advisory aliases. Each Python scan has a four-minute ceiling within the applicable job budget.
Timeouts, resolution/service errors and skipped dependencies are reported as
**INCOMPLETE**, with unknown totals; they must never be interpreted as zero
vulnerabilities. Tool-installation failures are also reported in the job summary.
Raw resolver logs and environment values are not published.

The independent mandatory jobs `static-checks`, `server-tests` and
`deployment-security` retain deployment tests, Django checks, migration drift,
Ruff, mypy, Bandit, the full PostgreSQL/PostGIS regression suite and OpenAPI
validation. Their success does not mean the advisory scan is clean or that
dependencies are secure. No blanket advisory ignores are applied.

Review each advisory for severity (unknown severity is not harmless), affected
functionality used by FireDash, reachability from untrusted inputs, patched-version
availability, compatibility and regression results. Confirmed exploitable
critical/high-severity vulnerabilities in reachable FireDash functionality must
block production release approval through an explicit release decision. Require
green quality checks independently of this review. This policy triggers no
automatic deployment or credential operation.

For local reproduction, run `python tools/dependency_audit.py`. It audits
`requirements/production.lock` and `deploy/acme/requirements.lock` with
`--no-deps --disable-pip` (every dependency is enumerated in these complete
locks), and `requirements/dev.txt` with resolution. Separate JSON and summary
sections retain each result. `pip-audit --local` separately audits an actual
installed environment; it does not establish a fresh resolution or clear a
host that was not inspected. Always record the scan mode and incomplete results.

### Findings to reconcile against installed environments

FD-SEC-004 concerned an installed development environment. The resolved
application requirement sets superseded the open status for those resolutions
only. Installed development hosts and the selected Certbot/plugin environment
still require their own review. Use these advisory identifiers when evaluating
hosts that may retain the affected versions. Verify current applicability and
patched ranges before closing a finding.

| Observed package | Observed version | Advisories to reconcile against installed versions |
| --- | --- | --- |
| certifi | 2026.7.22 | PYSEC-2026-4320 |
| filelock | 3.32.2 | GHSA-v4x8-3wr5-3wq8, GHSA-9vhv-jxww-xfm5, GHSA-567q-5qvw-pf92, GHSA-m462-7rxw-wvpg, GHSA-j8f7-rjxc-mr56, GHSA-8mx5-7m5m-r77g, GHSA-69hj-f68j-2879, GHSA-9c4x-gm8v-wgc4, GHSA-rfpc-qcw5-3pc4, GHSA-cwqr-hh33-gh44, GHSA-fq56-3cx3-fjxp, GHSA-6627-m3xw-93mp |
| msgpack | 1.2.1 | GHSA-j586-36cw-2gc2 |
| sqlparse | 0.5.5 | PYSEC-2026-3698, PYSEC-2026-3697, PYSEC-2026-3699, PYSEC-2026-3696, PYSEC-2026-3923 |
| urllib3 | 2.7.0 | PYSEC-2026-4177, PYSEC-2026-4176, PYSEC-2026-4175 |

Also review the [bundled JavaScript findings](frontend-dependencies.md#advisory-review).

## SEC-01 monitoring contract

The [monitoring procedure](SEC-01.md) adds daily strict security outcomes,
Monday stable-release comparison and manual dispatch. The standard CI audit
remains informational. Both paths use pip-audit 2.9.0. Development resolution
uses a wheel-only pip dry run with `--isolated --ignore-installed`, explicit
`-c requirements/production-constraints.txt` and a temporary JSON report.
Validate active dependency edges, markers and extras, every production pin
and every directly pinned development tool. Audit the entire resulting set
with `--no-deps --disable-pip` and check the returned set again. Other
development transitives resolve afresh. Missing wheels or incomplete plans
require investigation. See [SEC-F08](SEC-01.md#development-resolution)
for the previous omission risk and hosted verification procedure. This does not inspect installed hosts.
Raw scanner diagnostics and descriptions are not published. Review decisions
never remove packages or advisories from scanning.
