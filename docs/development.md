<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Development

Follow the [documentation guide](documentation-guide.md) when changing behavior or documentation.

## Linux environment

Use Linux for development and testing. Supported environments include Debian
under WSL2 and native Fedora. Use Python 3.13 in the repository-local `.venv`,
with PostgreSQL/PostGIS, the PostgreSQL client tools (`psql` and a compatible
`pg_dump`), GDAL, GEOS, PROJ and its coordinate data, libmagic, and native
`qpdf`. Historical schema comparisons use `pg_dump`, and the native PDF
pipeline uses the qpdf executable.

For a new virtual environment, use the repository's dependency files.

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements/production.lock
.venv/bin/python -m pip install -r requirements/dev.txt -c requirements/production-constraints.txt
.venv/bin/python -m pip check
```

Use the operator-provided local database setup and repository-local `.env`.
[.env.example](../.env.example) lists the available development and test
settings. Development uses `config.settings.development` and `POSTGRES_*`.
Keep these values separate from the `TEST_POSTGRES_*` settings and use only
development credentials. This Bash example loads the existing local
configuration and uses the persistent local development database.

```bash
(
  set -a
  source .env
  set +a
  export DJANGO_SETTINGS_MODULE=config.settings.development
  .venv/bin/python manage.py migrate &&
    .venv/bin/python manage.py runserver
)
```

## Local tests and quality checks

Use the configured `firedash-test` launcher for every local pytest invocation.
It activates `.venv`, loads the repository-local `.env`, disables the pytest
cache provider, and enforces `config.settings.test`. GitHub Actions invokes
pytest directly in its separately provisioned runner environment.

```bash
# Focused module and individual case
firedash-test --tb=no apps/publications/tests/test_debounce.py
firedash-test --tb=no apps/publications/tests/test_debounce.py::test_first_change_creates_one_pending_debounced_job

# Routine development and extended workloads only
firedash-test --tb=no -m 'not slow'
firedash-test --tb=no -m slow

# Complete regression, including extended workloads, with skip and timing reports
firedash-test --tb=no -ra --durations=25

# Collect node IDs or run one CI shard locally (use ID 0, 1, 2 or 3)
firedash-test --tb=no --collect-only -q
firedash-test --tb=no --collect-only -q -p tools.ci_shard --ci-shard=0
firedash-test --tb=no -p tools.ci_shard --ci-shard=1 -ra --durations=25
```

Default collection covers `apps/`, `config/`, and `tools/`, including the
fake-iPad protocol and CLI tests. The `slow` marker covers the accepted
50,000-feature GeoJSON import and the 50,000-hydrant summary builder. The
complete gate uses no marker filter. Rejected-input boundaries stay in
routine coverage. Use `--tb=no` for initial runs and collect sanitized
diagnostics when investigating a failure. If the sandbox blocks local
PostgreSQL access, request access for the specific launcher invocation through
the standard Codex approval mechanism. Automatic review is authorized. Keep
the sandbox and existing permission rules in place.

Run the relevant checks from `.venv` before review. Include the hidden CI
reporter explicitly when checking that code.

```bash
.venv/bin/ruff check . .github/scripts/summarize-pytest.py
.venv/bin/ruff format --check . .github/scripts/summarize-pytest.py
.venv/bin/mypy . .github/scripts/summarize-pytest.py
```

Generate and validate OpenAPI 3.1 offline with
`.venv/bin/python manage.py spectacular --validate --settings=config.settings.development`.
The command writes the schema to standard output. Development and tests also
serve the public schema at `/api/v1/schema/` independently of DEBUG. Production
keeps offline generation only. Application endpoints use JSON in every profile
and support binary transfers on the two [download routes](tablet-api.md).
HTML-only requests receive 406 during API content negotiation.

Run `.venv/bin/python -m tools.frontend_audit` to verify vendor and DRF assets.
The audit checks the declared inventory. A leftover `drf-spectacular-sidecar`
installation in an existing development environment is inactive. Remove it once
with `.venv/bin/python -m pip uninstall drf-spectacular-sidecar` and run
`.venv/bin/python -m pip check`.
Use disposable static roots for profile comparisons. Production finders
exclude the two framework namespaces during collection. Running collection
alone leaves stale files in an existing root.

The fake iPad in `tools/fake_ipad` omits explicit `Accept` on main and generation manifests and both
ciphertext download families, including existing conditional probes.
Other requests default to JSON. Signed data, same-origin checks, protected
binary types, ETags, ranges where supported, hashes and conditional checks
remain enforced. Test both omitted and wildcard headers because URLSession
wire behavior still requires device acceptance. See the [Fake iPad walkthrough](acceptance.md#fake-ipad-app-updates)
for adoption, update and synchronization commands.

The type gate includes tests and tools. API changes also need OpenAPI schema
validation with `manage.py spectacular --validate`. Publication changes
normally need publication, tablet manifest/API, and portal coverage. Review
links and commands for documentation-only changes. Use focused
local regression and integration coverage. Run the complete local suite
when the actual changes justify it. Hosted CI remains the full-suite release
gate. Follow applicable local instructions for Git authorization. The full suite includes
existing release-packaging tests that invoke read-only Git commands, so confirm
authorization for those subprocesses if Git operations are restricted.

## Test database and scratch isolation

`config.settings.test` uses the dedicated non-superuser test role configured
in `TEST_POSTGRES_*`. It needs the existing `CREATEDB` capability to create
disposable databases. The pre-provisioned `firedash_test_template` has PostGIS
and `btree_gist` and no application data. Tests run on disposable copies,
separate from the persistent development and production databases. If the
test role or template is unavailable, report the setup issue to the operator.
Never load `.env.db-admin` or change database roles, credentials, HBA rules, or
server configuration to run tests.

Historical migration tests validate forward upgrades and retain compatibility
with accepted migration state. Do not downgrade through irreversible
migrations or change accepted migration evidence. The migration catalog helper
requires exactly `config.settings.test` and creates a uniquely named
`test_baseline_<uuid hex>` database from the same template. It attempts to
close the disposable connection and restores Django's default connection even
if initialization, the test body, or connection cleanup fails. After a
successful create, it attempts ordinary, identifier-quoted `DROP DATABASE`
on the exact database it created. Only PostgreSQL object-in-use (SQLSTATE
`55006`) is retried, with at most five attempts and one second between
attempts. Permanent cleanup errors remain visible.

Run pytest serially in each workspace. The session hooks clean the fixed
repository-local `.test-tmp` base and sweep guarded test scratch directories
left by an interrupted run. Use the fixed base and avoid passing another
`--basetemp`. If interrupted, let the prior test process exit before starting
another run. If it leaves a scratch tree the test user cannot remove, or a
disposable database that requires cleanup, report the exact leftover when
known and leave it for the owning environment or its operator. Keep permissions
intact and avoid bulk database removal, forced drops, or terminating sessions.

## Test design and security

- Inspect existing coverage first. Extend or correct a test at the same
  regression boundary. Add a case only for a distinct failure, business rule,
  security boundary, protocol requirement, or operational contract. When
  replacing a workflow or architecture, adapt or remove obsolete tests in
  the same change. Keep supported compatibility, rejection, and migration cases.
- Parameterize representative input classes and meaningful boundaries.
  Combine dimensions only when they interact. Preserve distinct malformed
  inputs, security variations, supported protocol variants, and past regressions.
- Test observable behavior, persisted state, authorization, protocols, and
  side effects. Use response context or form errors for filtering and
  validation. Check internal structure or call order only when required by
  an approved security, performance, or operational contract.
- Leave appearance, CSS, layout, placeholders, and ordinary wording to manual
  acceptance. Check rendered output for functional controls, submission and
  navigation targets, accessibility, escaping, tenant isolation, non-disclosure,
  required legal or consent information, and other explicit product contracts.
  Keep functional HTTP/HTMX, CSRF, privacy/cache-header, CLI diagnostic,
  and redaction coverage.
- Create only the data the scenario needs. Use lightweight fixtures and
  efficient setup for prerequisites. Exercise real production services when
  testing their behavior, side effects, or authorization decisions.
- Preserve persisted authorization and negative unauthorized and cross-tenant
  coverage. Use rollback-isolated `django_db` for ordinary database tests and
  `transaction=True` for real commits, callback execution, visibility across
  connections, lock interleavings, flush, and migration checks. Callback
  capture does not establish a real commit guarantee. Preserve the test-only
  registry restoration and immutable audit protections.
- Make cryptographic tamper tests deterministically corrupt the input, for
  example by flipping a bit. Keep malformed-input typing exceptions explained
  and scoped. Keep Bandit exceptions narrow and retain credential checks.
- Keep secrets out of source, fixtures, logs and test output. Gunicorn must
  never load the publication KEK or private signing key. PostgreSQL is the
  queue. Keep that queue in place when testing background work. Preserve the
  service boundaries in [architecture](architecture.md) and the credential
  and crypto controls in [security](security.md).

In implementation reports, summarize collected pytest cases added, removed,
and the net change. Distinguish cases from test function definitions and
briefly explain significant changes. Focused collection counts suffice for
localized work.

## CI release gates and isolation

Keep the JSON fixtures under `docs/migrations/`. Migration regressions read
the accepted name mapping, pinned baseline source fingerprints, PostgreSQL
reference contract and additive forward contracts. Fresh and
accepted-upgrade graphs must agree at the current leaves. Preserve historical
recorder rows, unchanged synthetic records, and exact catalog and normalized
dump checks for the accepted baseline and approved forward migrations. Run
the catalog and dump comparison with PostgreSQL 17/PostGIS in CI.

| Job | Responsibility | Job timeout |
|---|---|---:|
| `static-checks` | Ruff, mypy, Bandit, Django system checks, OpenAPI validation, and dependency integrity | 15 min |
| `server-test-shards (0)` | Partition 0 of the complete PostgreSQL/PostGIS regression suite | 20 min |
| `server-test-shards (1)` | Partition 1 of the complete PostgreSQL/PostGIS regression suite | 20 min |
| `server-test-shards (2)` | Partition 2 of the complete PostgreSQL/PostGIS regression suite | 20 min |
| `server-test-shards (3)` | Partition 3 of the complete PostgreSQL/PostGIS regression suite | 20 min |
| `server-tests` | Required status that succeeds only when all four shards succeed | 5 min |
| `deployment-security` | Native Debian 13 worker and wheel integrity, production database bootstrap and migrations, privilege and backup checks, deployment and privileged integration tests, and migration drift | 30 min |
| `dependency-audit` | Independent advisory report for review | 15 min |
| `acme-environment` | Pinned Debian 13 Certbot/plugin verification | 15 min |

The workflow keeps the dependency audit advisory. A successful audit job
does not establish that relevant vulnerabilities are absent. Review the
reported findings and coverage as documented in [production dependency review](production-dependencies.md#release-advisory-review).
The other jobs preserve the mandatory release checks. Migration drift is
checked against the initialized disposable database with connection warnings
treated as errors. The isolated `deployment-security` runner executes the
root-only signing-key rotation test, native EULA evidence ownership and Linux
credential metadata checks. Signing-key rotation exit 77 is a failed CI
verification and means the check is unverified in an unsupported environment.

After the short serial shell checks, only the Report Transfer shell test and
the unprivileged deployment helper pytest run overlap. Report Transfer uses a
private temporary release and synthetic credentials, with modeled service and
database interactions. Only pytest owns the repository scratch tree. Both
process groups must succeed. On cancellation the wrapper stops and reaps its
children and removes the private Report Transfer log and temporary tree.
Installer tests start separate sessions for terminal isolation. Their test
helper owns those process groups and must terminate nested commands and reap
the leader within the wrapper’s interrupt grace period.
Privileged checks and backup/recovery stay separate and mandatory.

The job log reports elapsed shell seconds. The verifier matrix is included in
the Report Transfer total. The deployment pytest timing tables sum completed
setup, call and teardown phases by module or recovery workload, excluding
collection. Check results and skips separately. Use the Actions step duration
for wall time because overlapping durations cannot be added. Summing job
durations estimates accumulated runner time. Workflow wall time runs from
start to completion, including waits for dependencies and the final gate.

Each of the four shards has its own runner, workspace, scratch directory,
test log, disposable test database and PostgreSQL 17/PostGIS service.
The deployment-security job provisions its own service.
`tools.ci_shard` partitions the complete collection by the first byte of the
SHA-256 digest of each UTF-8 pytest node ID modulo four. Selection is disjoint
and exhaustive, including parametrized, historical migration, and extended
workload cases. Before filtering, the plugin checks that the workflow matrix
contains each zero-based ID exactly once. Each runner uses one serial pytest
process and the matrix uses `fail-fast: false`. Superseded runs on the same
ref are cancelled. The workflow token has read-only contents access.

Runner APT and Python dependency installation steps have five-minute limits,
the shard pytest step has 15 minutes, and its reporting step has one minute.
Job budgets also cover setup and reporting, so a job budget can expire first.
A timeout cannot satisfy a mandatory gate. Four minutes is the routine CI
performance objective and is outside the release criteria. Runner performance varies.

Runner and disposable Debian container APT installs use existing
authenticated repositories, fresh indexes, 15-second HTTP/HTTPS connection
and data timeouts, and up to two acquisition retries. Index refreshes fail
on any remaining error and package installation errors fail the step. The
deployment-security runner shares one fresh index across its APT installations
and the Debian container refreshes its own. Python installs retain locked
binary wheels, hash verification and pip dependency checks. GeoDjango jobs
install `gdal-bin --no-install-recommends`. The GIS check validates GEOS,
EPSG/PROJ data, coordinate transformations and the GDAL GeoJSON driver.
All four shards install qpdf and verify `qpdf --version` before pytest.

Each step summary identifies the shard ID and total shard count. For complete
results it shows status, pass/fail/error/skip counts and the collection size
before filtering. Selected tests belong to this shard. Deselected tests belong
to the other shards and are distinct from skipped tests. Compare pytest time
(seconds and minutes/seconds) with the Actions job duration to see how much
time the runner spent outside pytest, including setup and reporting. If the
summary step can run after an interruption, it marks incomplete results as
such. The pytest exit status, detailed logs and slow-test timings remain
available in the job.

### PostgreSQL locale contract

Production and test bootstrap require exactly `UTF8|C.utf8|C.utf8`. Bootstrap
does not convert or recreate existing databases. Owner, runtime, backup and
disposable test roles serve separate purposes. CI supplies the `C.utf8` alias
for the existing compiled locale when needed, only inside the disposable
service, and verifies the exact name and UTF-8 character map before bootstrap.
Missing locale data fails CI. `deploy/tests/test_postgres_utf8.sh` preserves
non-mutation checks and rejects SQL_ASCII, plain C, en_US.utf8, and the
alternative C.UTF-8 spelling.

## Verification boundaries

- **Local Linux** verifies the serial PostgreSQL/PostGIS regression and native
  behaviors the workstation can run. Report skips and their reasons. The
  identity-switch test can be locally unverified if the environment cannot
  perform its required non-interactive sudo operation. Leave its conditions
  and host privileges intact.
- **Hosted CI** verifies all four independent shards, their result summaries and all
  release gates, including the actual service-container locale, production
  role/audit denials and backup readability. Both real native PDF tests belong
  in this verification. Previous local results do not certify a new candidate.
- **Privileged disposable Linux** is the environment for root-only integration
  checks such as signing-key rotation. The deployment-security job supplies
  that environment. Do not run these checks on the development workstation.
- **Installed Debian/systemd** acceptance must exercise actual unit and
  credential boundaries, sanitizer isolation, timeouts and cleanup, restore,
  and interrupted deployment in a controlled environment. Portable helpers
  and native filesystem tests verify their own contracts. Follow the
  [deployment acceptance prerequisites](acceptance.md#native-deployment-security).
- **Manual acceptance** covers real tablet and browser behavior, visual
  checks, and operational deployment acceptance. Record evidence under
  [acceptance](acceptance.md).

## Report Transfer development

Read the [Report Transfer guide](report-transfer.md) and
[tablet contract](tablet-api.md#encrypted-report-transfer). Focused coverage
lives in `apps/report_transfer/tests/`,
`apps/outbound_mail/tests/test_recipients.py`, `tools/fake_ipad/test_reports.py`
and `tools/test_report_transfer_deployment.py`. Real tablet, mailbox, browser
and native Debian evidence belongs in
[Report Transfer acceptance](acceptance.md#report-transfer-acceptance).
