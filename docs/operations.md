<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Operations runbook

For installation, routine updates and interrupted-upgrade recovery, use
[Deployment](deployment.md). Apply host tuning through the allowlist in
[Configuration](configuration.md), then converge the installation.

- **Routine checks** — [CLI](#administration-cli), [health and logs](#health-and-logs), [timers](#schedulers-and-workers) and [backup status](#routine-checks)
- **Maintenance** — [signing keys](#publication-signing-key-rotation), [release cleanup](#manual-release-cleanup), [import staging](#canonical-import-staging), [retention](#publication-retention-policy-and-audit) and [hostname changes](#managed-hostname-change)
- **Delivery problems** — [Report Transfer](#report-transfer-expiry-and-recovery), [privacy mail](#privacy-publication-mail), [privacy cleanup](#privacy-cleanup-and-evidence) and [Feedback](#feedback-operations)
- **Recovery** — [troubleshooting](#safe-troubleshooting), [application restore](#guided-application-recovery), [certificates](#certificates-and-tls-recovery) and [incidents](security.md#suspected-credential-compromise)

## Administration CLI

Run host commands on the installed server. Examples using `python manage.py`
assume the active release, its `venv/bin/python` and the named authorized
service account with its provisioned settings and credentials. Preserve the
same access boundaries as the corresponding unit. Never print or source
credential files in an interactive shell.

Prefer `firedash` for routine administration. Run `firedash help` or append
`--help` to any command. `firedash backup` and `firedash release` print help.
Use `firedash version` to compare the active SHA with the last successful
deployment. `firedash status` adds a local systemd overview. Both work without
root where permissions allow. Use `sudo firedash status` for protected metadata.
Updates, backup operations (including backup status) and cleanup require root.

An inactive backend can wait on a listening socket. Application backup is
optional. A timer or a successful service result alone cannot establish
freshness, repository integrity or recovery readiness. For a first local repository, follow [guided setup](#backup-and-restore).

| Task on the installed host | Command | Effect |
| --- | --- | --- |
| Check configured repository | `sudo firedash backup status` | Read freshness and retention status |
| Create a recovery point | `sudo firedash backup run` | Write a combined snapshot |
| Apply retention | `sudo firedash backup prune` | Remove expired recovery points and reclaim space. [Review retention first](#backup-and-restore). |
| Recover an installation | `sudo firedash backup restore` | Interactive validation and separately confirmed destructive replacement. [Read the recovery procedure first](#guided-application-recovery). |

Help returns 0 and syntax errors return 2. Version and status return 1 for
invalid or inaccessible essential state or a release mismatch. Older
installations may lack a recorded SHA. Status also returns 1 for failed
core units, failed backup or pruning services (even without configuration),
unsafe configuration metadata or unavailable essential unit information.
Both timers must be enabled and active with configuration, disabled and
inactive without it. Status shows both states. A service with no recorded
execution has an unknown historical result and can still be healthy. Delegated operations retain
their exit codes. The low-level scripts in `/srv/firedash/current/deploy/scripts/`
remain available for systemd and troubleshooting where shipped, including
`fire-backup status`, `fire-restore` and `fire-release-cleanup`.

## Administrator account upgrades

The forward migration `accounts.0003_administrator_lifecycle` preserves
account IDs and authority history. It disables authentication for a single
documented legacy suspension and retains pending setup links, including
expired links for identification. A legacy anonymized account must have
the generated address format, deleted name, disabled login, unusable password
and revoked history. Its latest revocation supplies the historical date.
Revoked history alone never marks an account as offboarded.

A suspended incomplete setup requires an inactive account, an unusable
password, an unused setup link (even if expired), no prior login or MFA
enrollment and documented suspension. The upgrade invalidates all its links.
Offboard the account and provision a fresh one if access is needed.

The data migration `accounts.0004_revoked_administrators` also covers
installations already on 0003. It disables accounts with tenant history
only when every authority was revoked and there is no system role, staff
flag, superuser privilege or offboarding marker. It invalidates sessions,
setup links and temporary access while retaining the identity and audit
history. Migration `accounts.0005_release_revoked_administrator_emails` releases
the login email for those inactive identities, including upgrades from 0004.
The original UUID retains its legal and audit history. An active revoked-only
account or conflicting placeholder stops the upgrade. Review the reported
UUID and address ownership through the approved recovery process before
retrying. Never reassign the historical account.

For a legacy overlap, `accounts.0003` accepts one active department membership
plus any number of active station grants entirely within that department.
The account must be active with a usable password and no system role history,
staff or superuser privileges. After `accounts.0005`,
`authorization.0008_normalize_department_scope` rechecks the full scope and
retires the redundant station grants. Keep services stopped through activation.
If interrupted, rerun the installer. Affected administrators sign in again
with their existing email, password and MFA. Prior sessions, unused setup
links and temporary access expire.

Activation reports recognized administrator conflicts by UUID and category.
If the migration reports an administrator UUID, stop the upgrade and review
the account's current scopes, system roles, suspension provenance, setup
state and audit history with the owner. Resolve ambiguous data through the
approved recovery process before retrying. Keep historical records intact.
Never enable an inactive account to bypass the check. Users partway through
MFA when upgrading must restart login.

## Administrative SSH access

Manage SSH policy on the host. If an install or upgrade reports an SSH policy
warning, review the effective configuration for the service that handles your
administrative connections. Keep an existing session and independent console
access through validation, manual activation and a fresh login. The
[SSH hardening procedure](security.md#administrative-ssh-and-hybrid-post-quantum-key-exchange)
covers client compatibility, live negotiation tests and rollback.

## Operational safety and fallbacks

Operating organizations should distribute the complete notices from Legal to
tablet users and other operational personnel through their existing briefing
and document channels. Supply German as the authoritative version and English
where useful. Keep copies and instructions available independently of
FireDash, including during outages, and redistribute revised notices.

For each intended use, document an independent fallback that can be used
within the time the task requires, including if FireDash, a data source or
shared infrastructure fails. Brief responsible personnel on when to switch
and how to use it. Test intended functions and fallbacks under realistic
conditions and document the results and any internal operational approval.
Repeat testing at intervals determined by risk and after significant changes
to software, infrastructure, data or procedures.

The installer/operator must acknowledge the operational safety notice before a
fresh install. Each web administrator must explicitly acknowledge it before
initial administration use, regardless of the voluntary supplementary EULA
decision. FireDash does not manage internal operational approval or certify
readiness.

For tablet operators or emergency report recipients, obtain each individual's
factual acknowledgment through the organization's preparedness briefing before
their first use. A tablet bearer identifies an installation and cannot identify
the individual operating it. An emergency report token grants time-sensitive
access and does not provide general user onboarding. FireDash Server currently
enforces neither acknowledgment over these protocols. Tablet enforcement needs
a client onboarding screen tied to an individual, with the full notices
available offline and acknowledgment tied to their revision and hashes. An
emergency report recipient needs a verified preparedness step before they are
assigned that role. Keep tablet check-ins and live emergency report access
independent of those steps.

## Health and logs

Check liveness and readiness through the deployed proxy and inspect the
relevant service journal.

```sh
systemctl status fire-backend fire-publication-delivery
journalctl -u fire-backend -u fire-publication-delivery --since '30 minutes ago'
curl --fail "https://firedash.example.org/health/live"
curl --fail "https://firedash.example.org/health/ready"
```

Do not paste credentials, bearer tokens, CEKs, KEKs, private keys, adoption
tokens, or complete signed payloads into tickets or journals.

The public `GET /health/live` returns HTTP 200 with `{"status":"ok"}` when
Django responds. It is independent of PostgreSQL. The public
`GET /health/ready` checks PostgreSQL/PostGIS and returns the same HTTP 200
response on success or HTTP 503 with `{"status":"unavailable"}` on a database
error. These two public probes are separate from the application checks.
The authenticated `GET /health/application` reports the shared application
health result over HTTPS.

### Application Health API

In **System Settings → Monitoring API**, generate a token to enable the API.
Recent MFA reauthentication is required. After reauthentication, return to
System Settings and deliberately submit the action again. Copy the full token
from the one-time result, then select **Done**. If the result was lost, renew
the token to obtain a replacement. Renewal invalidates the old token for
subsequent authentication attempts. Revocation disables the API. An already
admitted request may finish after renewal or revocation.

Send the credential only in `Authorization: Bearer <monitoring-token>`. The
token is 47 ASCII characters: `fdm_` followed by 43 unpadded URL-safe Base64
characters generated from 32 random bytes. The API accepts no query parameters.
Store the token as a secret in the polling service and keep it out of command
histories, URLs, tickets and screenshots. Authentication uses installation-local
state even when PostgreSQL is unavailable. Browser sessions have no authority
for this API.

| HTTP | Result |
| --- | --- |
| 200 | Shared result with `ok` or `degraded` |
| 503 | Shared result with `critical` or `unknown`, or a generic unavailable error if evaluation could not return a result |
| 401 | Enabled API, missing or rejected credential or query parameters |
| 404 | API disabled or credential state fails closed |
| 405 | Unsupported method |
| 429 | Rate or concurrency limit reached |

Responses from the application are JSON with `Cache-Control: no-store`.
Within Django, the method is checked first, then credential availability, then
the query string and Bearer credential. The proxy may reject before Django.
The HTTP result has the same schema and metrics described below, with
`checks.liveness` set to `ok`. A confirmed PostgreSQL outage has
`status: "critical"`, `checks.database: "critical"`, and the issue
`database_unavailable`, with dependent counts set to `null`.

#### External monitoring

For repository dependency monitoring, scheduled execution freshness and
optional direct ntfy alerts, follow the [dependency monitoring operator checklist](dependency-security.md#operator-checklist).
Direct alerts report findings and technical failures. A separate Uptime
Kuma push monitor detects missing complete scheduled scans within the
48-hour freshness policy. Keep its credentials and notification path
independent. Both operate outside the application health API.

An HTTPS monitor such as Uptime Kuma can use these settings.

| Setting | Recommended value |
| --- | --- |
| URL | `https://<firedash-host>/health/application` |
| Method | GET |
| Authorization | Bearer monitoring token |
| Interval | 120–300 seconds |
| HTTP timeout | 10 seconds |
| TLS certificate verification | Enabled |

A status-only monitor sees both `ok` and `degraded` as HTTP 200. To detect
degraded components, use a JSON-aware rule against `status` or a component
such as `checks.publication_build`. Both `critical` and `unknown` return
503. A JSON-aware monitor may record non-2xx as a failure before running its
JSON assertions. Consider confirming two consecutive failures before alarming.
At five-minute intervals, this can take up to about ten minutes plus request
time.

Nginx permits 6 requests per minute per socket-peer IP and 12 per minute
globally, each with a burst of 2 additional requests and immediate rejection
of excess requests. The global proxy concurrency limit is one, with a second
nonblocking process-shared guard for authenticated evaluations. The guard
continues to cover work after a proxy timeout or client disconnect. Nginx
uses a 2-second connect, 5-second send and 9-second upstream read timeout
for this route. The read timeout applies between upstream reads and does
not cancel an evaluation. Runtime or transport failures can prevent a
structured result.

These controls protect the two synchronous application workers from concurrent
monitoring evaluations. A stolen token is subject to the same limits. Global
saturation can reject legitimate polls. Volumetric attacks require mitigation
at the hosting provider or network boundary.

#### Credential recovery and restore

The `fire_backend` runtime owns `/var/lib/fire-backend/monitoring` (0700).
`token.json` and the lock files are 0600. The state file contains schema
version, a SHA-256 digest, a UTC state timestamp and a random non-secret
generation. Revocation retains the generation marker with a null digest to
prevent stale forms from restoring access. Each authentication reads the
current state. Updates and restarts preserve it.

If System Settings reports unavailable credential state, a host operator
should isolate ingress, stop the web service before touching monitoring
state or locks, and inspect ownership and file types without displaying the
contents. Repair trusted directory provisioning or quarantine unsafe state
outside the served and backed-up trees using protected storage. Treat unsafe
credential state as revoked and generate a new token once the directory is
private and available. Never repair state by inserting a known digest or by
copying a historical token file.

A committed administrative audit attempt is required before changing the
file. A separate event records the outcome. A failed write before replacement
leaves the previous credential in effect. If replacement is visible but
directory sync or outcome auditing fails, System Settings reports the
uncertainty. The new state is already in effect and the old credential is
never restored automatically. After a response-rendering failure, review
the state and renew the active credential to obtain a new one-time result.

Application backups exclude the monitoring directory. A replacement host
requires deliberate provisioning. A database-only restore leaves local
credential state in place. If a manual host snapshot includes monitoring
state, keep ingress isolated until the restored credential is revoked and a
new one is provisioned. Use synthetic credentials in isolated restore tests.

### Local application health

Run from the FireDash release directory with its Python environment and
ordinary Django runtime settings. Use the existing application runtime identity
and database access, such as the provisioned `fire_backend` application
environment on an installed host. The command needs neither root privileges nor
a monitoring token, a publication signing credential or a report decryption
credential.

```sh
timeout 15s python manage.py monitoring_status --json
```

JSON mode writes one compact object with integer `schema_version` 1, an
ISO-8601 UTC `checked_at`, aggregate `status`, component `checks`, aggregate
`metrics` and an ordered `issues` array. The default output is indented JSON.
Django must load the runtime settings before an evaluation can return JSON.
The local `liveness` value is `not_checked` and has no effect on the aggregate.
Use the public proxy checks to assess HTTP availability separately.

| Exit code | Status | Meaning |
| --- | --- | --- |
| 0 | `ok` | No abnormality was found by the checks. |
| 1 | `degraded` | A component disturbance was confirmed. |
| 2 | `critical` | Database/PostGIS unavailability or a stalled build was confirmed. |
| 3 | `unknown` | The evaluation could not establish a reliable result for at least one check. |

Aggregate priority is `critical > unknown > degraded > ok`. Confirmed findings
still appear in `issues` when another observation is incomplete. A metric is a
nonnegative integer, including zero for an evaluated count with no matches.
An incomplete count is `null`. Confirmed database unavailability leaves every
dependent check `unknown` and every metric `null`. A technical error during
the database probe also leaves dependent checks unknown.

| Check | Metric | Rule |
| --- | --- | --- |
| `liveness` | — | The local command records `not_checked`; authenticated HTTP evaluation records `ok`. |
| `database` | — | The shared PostgreSQL/PostGIS probe tests `postgis_version()`. |
| `publication_build` | `publication_jobs_stalled` | Counts running jobs with a heartbeat strictly older than `PUBLICATION_JOB_HEARTBEAT_TIMEOUT_SECONDS` (default 300), or with no heartbeat and a start strictly older than that threshold. |
| `publication_build` | `recent_publication_failures` | Counts failed jobs using `completed_at`. |
| `publication_delivery` | `recent_delivery_failures` | Counts failed dataset key grants, document-generation key grants and signed manifests using `completed_at`. Each failed record counts separately. |
| `report_transfer` | `stalled_report_transfers` | Counts PROCESSING transfers issued strictly more than 600 seconds ago, with no revocation and token expiry strictly after `checked_at`. |
| `outbound_mail` | `recent_mail_failures`, `recent_mail_unknown` | Counts transfers with FAILED or UNKNOWN mail state, respectively, using `issued_at`. Expired and revoked transfers still count within the window. |

Historical counts use the same inclusive window from `checked_at` minus
3,600 seconds through `checked_at`. Mail has no failure-state timestamp, so
`issued_at` is a proxy for when the mail disturbance occurred. The mail
check does not verify recipient delivery or contact providers. Active stalls
are independent of the historical window. Regular queueing, scheduling and
non-failure terminal states do not count as disturbances.

A running job with no heartbeat and a recent or missing start makes the
stalled-job total unknown. The check remains critical when another job is
confirmed stalled. A failed build, grant or manifest with a missing completion
timestamp makes the affected historical total unknown. Confirmed in-window
failures still contribute their issue code. Records completed after `checked_at`
are excluded from the current observation and may count in a subsequent
evaluation. The monitor validates the existing heartbeat threshold and can
still evaluate failure history if that threshold is invalid.

Issue codes appear in this fixed order when applicable.

| Issue | Meaning |
| --- | --- |
| `database_unavailable` | PostgreSQL or the PostGIS probe is confirmed unavailable. |
| `publication_job_stalled` | At least one running publication job is confirmed stalled. |
| `publication_heartbeat_missing` | A running job without a heartbeat cannot be classified reliably. |
| `publication_job_failed` | A recent failed publication job was confirmed. |
| `publication_delivery_failed` | A recent failed delivery record was confirmed. |
| `report_transfer_stalled` | A valid, unrevoked transfer was confirmed stalled in PROCESSING. |
| `report_mail_failed` | A recently issued transfer has FAILED mail state. |
| `report_mail_unknown` | A recently issued transfer has UNKNOWN mail state. |
| `monitoring_unavailable` | A technical failure, exhausted budget, invalid threshold or incomplete completion evidence prevents reliable evaluation. |

The shared evaluator uses a separate connection with the ordinary runtime
database identity and short PostgreSQL read-only transactions. It counts
records in SQL without reading payloads, private keys or stored diagnostics.
An unsuccessful query rolls back its own transaction so later checks can
continue while the connection and budget permit. Separate transactions can
observe records committed during evaluation, and all checks use the same UTC
reference timestamp. A failed transfer aggregation leaves both Report Transfer
and Outbound Mail unknown. Evaluation does not change records, enqueue work,
contact providers or record per-poll audit events.

The evaluator targets a five-second database budget measured with a monotonic
clock. It uses a five-second driver connect timeout, a PostgreSQL statement
timeout based on the remaining budget and a lock timeout capped at 500 ms.
This is a best-effort budget. Connection setup (including name resolution and
per-address connection attempts), transport stalls, and transaction cleanup
can exceed it. Use a 15-second external process timeout when a wall-clock
bound is needed. A process stopped externally can exit without a JSON result.
Query count is independent of row count. The current schema has no dedicated
completion-time or mail-state/window indexes for these checks, so the cost
of scanning qualifying history can increase as tables grow.

The application performs no periodic polling, keeps no monitoring history
and performs no automatic repair. Coverage excludes active email delivery
verification, delivery-worker heartbeats, end-to-end tablet synchronization
and operating-system, storage, backup, TLS and CrowdSec monitoring.

A healthy monitoring status does not establish complete operational
functionality, correctness, data freshness or suitability for emergency use.
FireDash remains a supplementary tool, and independent operational fallback
solutions remain necessary.

## Schedulers and workers

Confirm these units have the intended state:

- `fire-publication-delivery.service` — persistent low-latency grants and manifests
- `fire-publication-build.socket` and `fire-publication-build.timer` — manual wake and nightly 00:05 builds
- `fire-publication-maintenance.timer` for daily artifact and manifest housekeeping
- `fire-import-staging-maintenance.timer` for daily [staging and session maintenance](#canonical-import-staging)
- `fire-stale-installation.timer` every 15 minutes and `fire-temporary-assignment-expiry.timer` hourly
- `fire-report-expiry.timer` every five minutes for ciphertext expiry and receipt recovery
- `fire-privacy-delivery.timer` every 30 seconds for mail and [privacy cleanup](#privacy-cleanup-and-evidence)
- `fire-feedback.timer` every five minutes for [notifications and retention](#feedback-operations)
- When configured, `fire-backup.timer` at minute 15 each hour and `fire-backup-prune.timer` daily at 04:45 UTC
- For managed TLS, `fire-tls-renew.timer` twice daily. Check the separate `fire-tls-backup.timer` only for [scheduled TLS backups](tls-management.md#protected-inventory).

Calendar entries without an explicit timezone use host time. Check the
[UTC build eligibility rule](#publication-retention-policy-and-audit) against the host clock.

Use `systemctl list-timers` and targeted `journalctl` queries. A manifest
pending response is normal while the delivery worker creates a signature; if
latency is unexpected, inspect delivery work before touching publication
records. Build failures leave the previous known-good publication current;
inspect the safe recorded build error and use the normal admin workflow to
expedite a corrected source state.

The build socket is advisory. A failed wake does not invalidate committed
database work; the nightly timer remains the fallback. Never use `sudo
systemctl` from the web account or create a helper that grants that privilege.

## Publication signing-key rotation

The publication KEK is unrelated to signing-key rotation: **do not rotate the
KEK in this procedure**. Historical Ed25519 public keys must remain in the
root-managed ring while any retained manifest or artifact may reference them.
`GET /api/v1/tablet/signing-keys/<version>` returns only that exact retained
version; an unknown version is 404 and clients must never substitute the
active key.

Use the root-only two-phase helper from the deployed exact-SHA release. It
does not send private material through Django, Gunicorn, HTTP, audit events, or
logs. It stages root-only private material, atomically adds the public key to
the ring, and then atomically swaps the active worker credentials only after
the staged pair and ring entry match.

`prepare` is fail-closed: duplicate versions, malformed/empty rings, invalid
keys, and staged-version conflicts fail before it creates staging material,
replaces the ring, or invokes systemd. A duplicate version is never a reason
to regenerate or overwrite anything. If prepare or activate fails, do not try
to repair it by rewriting historical signatures or publication metadata; use
`status`, the deployment verifier, and the retained root-only backup/staging
material to investigate.

After the ring has been atomically prepared, the helper refreshes the web
service's public `LoadCredential` snapshot. If that refresh fails, it returns
non-zero and does not claim preparation succeeded; the old active signer still
remains active and the operator must restore web-service health and verify the
retained ring before any activation.

```sh
sudo bash /srv/firedash/current/deploy/rotate-publication-signing-key status
sudo bash /srv/firedash/current/deploy/rotate-publication-signing-key prepare --version 2
sudo bash /srv/firedash/current/deploy/rotate-publication-signing-key status
```

Before activation, with the old signer still active, ensure `fire-backend` has
restarted after prepare (the helper attempts this) and use an authorised test
tablet/fake iPad to fetch and validate both the old and prepared public key.
Run the normal exact-SHA installer convergence procedure before and after the
transition as required by the release process; installer reruns preserve every
historical ring entry and never regenerate signing keys. When those checks are
clean, activate:

```sh
sudo bash /srv/firedash/current/deploy/rotate-publication-signing-key activate --version 2
sudo bash /srv/firedash/current/deploy/rotate-publication-signing-key status
# Run the approved exact-SHA installer convergence rerun for this release.
sudo /srv/firedash/current/deploy/verify-deployment.sh
journalctl -u fire-publication-delivery -u fire-publication-build --since '15 minutes ago'
```

The helper pauses only publication build activation (service, socket, and
timer) plus delivery during the active credential transition, then re-enables
their expected state. Maintenance is untouched, and the helper does not run a
build.
Use the normal administrator publication workflow to produce one legitimate
new signed manifest/artifact, then verify both that new v2 material and old v1
material with the exact corresponding public keys. Do not “roll back” by
rewriting prior signatures or publication metadata. Staging remains under
`/etc/fire-backend/credentials/publication-signing-key-staging/`; remove a
root-only staged private key only after the retention/recovery review, never
the retained public-ring entry merely because it is no longer active.

## Automatic release cleanup

After successful deployment, including same-SHA convergence, the installer
checks top-level release names against the active release and verified history.
It can stop locally, including for pins from the invoking installer and EULA
evidence. If needed, a single Restic inventory checks complete recovery tags
across installation identities regardless of age. This fast path skips tree
scans and individual metadata dumps. It cannot authorize removal or certify
backup health. Continue monitoring backups independently.

Deletion requires three distinct successful SHAs and the full manual safety
assessment, including verification of every relevant recovery point. The
installer keeps its installation lock, releases the verified shared bootstrap
lock and tries the exclusive release lock without waiting. It rechecks state
and holds the configured backup lock through assessment and removal. All
eligible releases are retired sequentially with reduced CPU and I/O priority.
Large backlogs can extend the installer run. Use `--verbose` for elapsed time.

Use immutable release storage and full host process visibility. With
application backups configured, automatic removal is disabled by default
for local, separately mounted and external repositories alike. To enable it
on an existing installation, first verify that this installation is the sole
writer and all writes use its supported backup and recovery mechanisms.
Then set a single literal `BACKUP_EXCLUSIVE_WRITER=true` in the protected
`/etc/fire-backend/backup.env`. Upgrades never opt in. This declaration is
an operator commitment. The backup lock coordinates only this installation.

Remove the setting or set it to `false` **before** allowing other installations,
external writers or independent Restic jobs to write outside that coordination.
For shared writers use [reviewed manual cleanup](#manual-release-cleanup)
with all writers excluded. Read-only access and historical installation
identities are compatible with exclusive writing. Keep all retained combined
recovery points verifiable, including those from previous identities.

Automatic assessment has one 300-second budget from the first inventory
through the final decision before removal. Each Restic command gets at most
90 seconds or the remaining budget, whichever is shorter. Process shutdown
can add up to five seconds of termination grace plus scheduling overhead.
Timeouts defer removal without affecting deployment success. Retirement
already underway runs to completion independently of this deadline.

Busy locks, incomplete history and unresolved recovery references defer
removal. Maintenance warnings remain visible in quiet mode and leave the
verified deployment and its history intact. After a failure inspect the
manual preview for interrupted retirements before retrying.

## Manual release cleanup

Use an exclusive administrative window on the installation host with full
process visibility. Keep mounts, configuration, release contents and repository
identity stable. Exclude concurrent administrators, older installers, direct
release commands, files-only drills and external repository writers, including
on shared storage. Allow normal application traffic through `current`.
Run between backup jobs. Cleanup takes the release-directory lock, installer
lock and configured local backup lock in order. A competing job can fail fast.
Check backup status afterwards.

Cleanup rechecks live processes immediately before retirement. Only its own
verified inspection descriptor for that candidate is excluded. Other open
descriptors, including those in the same process, working directories,
executables, process roots, mappings and command lines still protect releases.
Keep the exclusive window throughout preview and manual execution.

Run the preview from outside the release tree. Review **every eligible SHA**
and the protected reasons. **The second command deletes eligible releases.**
Set `REVIEW_DIGEST` to the printed digest only after approving that preview.

```sh
sudo firedash release cleanup
sudo firedash release cleanup --apply --review "${REVIEW_DIGEST:?}"
```

Both modes recalculate the
inventory. A changed plan requires another review. Exit 0 means success, 1
means blocked or interrupted and 2 means invalid arguments. Estimated allocated
bytes can differ from the measured filesystem free-space change during traffic.

Keep the actual active release, the last success and two distinct predecessors,
in-use releases, legal evidence references and every release referenced by a
retained complete combined recovery or rollback point across **all installation
identities** in the configured repository, regardless of age. Inventory reads
Restic snapshots and relevant recovery metadata once per invocation. At least
one point must still match the current or configured legacy identity. Review
independently retained recovery material before approval. Partial backup
configuration, unavailable inventory, missing backup lock state, unresolved
recovery metadata, ambiguous legacy points, recovery maintenance
or unsafe mounts block cleanup. A genuinely unconfigured host needs no repository.
Retaining code alone cannot reverse migrations. Recovery needs the matching
release and a compatible database and file recovery point.

Release trees are immutable and exclusively installer-managed. Store persistent
configuration, backups, credentials and manual operational data outside them.
Recognizable local environment files, dumps, backup archives, SQLite databases
and private credential filenames protect the entire affected release. Filename
checks cannot detect every manual addition. Inspect eligible releases for local
data before approving removal.

Cleanup compares the installer layout record with the release SHA and actual
top-level names and types. An unsafe, damaged or inconsistent record protects
the release. Older builds without a record use the conservative legacy layout.
Four historical additions (API documentation, an audit cache and two simulator
directories) require exact approved Git object identities, checked locally
within size and entry limits. Changes or unknown additions protect the release.
These checks do not certify every nested file. Never add or repair a layout
record manually to authorize deletion.

With incomplete history, wait for three distinct verified successes or independently
identify and protect one predecessor for each missing slot. For example, with
only the last success known, set `KEEP_ONE` and `KEEP_TWO` to the verified
full SHAs. Use the same values for both commands. Set `REVIEW_DIGEST` from
this new preview before authorizing removal.

```sh
sudo firedash release cleanup --keep "${KEEP_ONE:?}" --keep "${KEEP_TWO:?}"
sudo firedash release cleanup --keep "${KEEP_ONE:?}" --keep "${KEEP_TWO:?}" --apply --review "${REVIEW_DIGEST:?}"
```

Repeat these protections while history remains incomplete. They never become
success records. If predecessors cannot be established, wait. Unknown layouts,
untrusted trees and unfinished builds remain protected. After interruption,
review the inventory again. A partially removed tree stays isolated under
`.retiring-<sha>` and requires separate operator inspection. Never rename it
back to a release or manufacture markers. Previously removed releases are
absent from the next plan. Resolve any errors before authorizing a new plan.

## Backup and restore

### First local application backup

On a successfully installed server with managed local PostgreSQL, run
`sudo firedash backup setup` from an interactive terminal. The active release
and installed CLI must both support setup. The wizard uses the existing
read-only backup role and checks its access, the installed tools, staging
space and systemd units. Start with both application timers disabled and
inactive. Leave enough room for the dump and encrypted data.

1. Choose a new dedicated local directory (default `/var/backups/firedash`).
   Use an existing root-owned parent with no untrusted writers or links.
   An empty root-owned 0700 directory needs explicit confirmation. Use a
   canonical absolute path with letters, digits, dots, underscores or hyphens
   in its components. Keep it separate from application, release, staging,
   credential and TLS storage.
2. Enter and confirm a password from a password manager (at least 16
   printable characters without surrounding whitespace). **Preserve it
   separately from the server.** Local backups alone cannot protect against
   complete host or storage loss.
3. Confirm exclusive writing only if this installation alone writes through
   the coordinated FireDash backup lock. The default **no** blocks automatic
   release removal while ordinary backup, retention and pruning continue.
4. Review the summary. Cancelling here leaves configuration and storage
   unchanged. Setup initializes the encrypted repository, creates one
   combined backup and checks its identity, release, recovery metadata,
   freshness and retention. Restic reads all data for this initial integrity
   check. A restore drill remains a separate operation.
5. After verification, setup publishes the configuration and enables and
   starts both application timers. An overdue hourly job may run immediately.
   Check `sudo firedash status` and `sudo firedash backup status`.

### Interrupted setup

Retry after correcting preflight errors if no backup files were published.
If initialization or verification was interrupted, preserve the repository,
password and protected credential files. Review any partial state privately
before proceeding. Setup refuses adoption, replacement and automatic repair.
Without the final `backup.env`, installer convergence cannot activate these
jobs. If verification and configuration succeeded but activation failed,
check both timer units, resolve the reported problem and retry
`sudo systemctl enable --now fire-backup.timer fire-backup-prune.timer`.
An existing complete configuration is left unchanged, including timer state.
For shared or external repositories retain the
[manual configuration procedure](configuration.md#tablets-backups-and-restore).

### Routine checks

Run `sudo firedash backup status` to see the
newest complete recovery point and its age. Check both timer states and the
last service outcomes with `systemctl status fire-backup.timer
fire-backup.service fire-backup-prune.timer fire-backup-prune.service`.
The backup journal records duration and identifies dump, snapshot, retention
or prune failures without publishing repository credentials. A disabled timer,
missing configuration or a stale snapshot requires operator attention.

The hourly job at minute 15 UTC uses the read-only backup identity and a
durable custom-format PostgreSQL dump. A single encrypted Restic point
contains the dump, durable source documents and library files, publication
artifacts, application configuration and the credentials needed to decrypt
and verify the restored data. It omits report spool files and receipts,
import staging, quarantine, sanitizer output, temporary publication builds,
logs, host caches, repository access credentials, TLS and supplementary EULA
evidence. The latter follows its [separate recovery procedure](../deploy/EULA-evidence.md#audit-and-privacy).

After each successful ordinary hourly backup, FireDash logically removes
this installation's older complete and abandoned pending snapshots at or
before the current UTC time minus seven days. The newest complete point
is always protected. At 04:45 UTC the daily job checks for a complete point
at most two hours old, then repeats the same selection under the shared host
lock to catch snapshots that expired since the hourly decision. It verifies
changes against the same fixed cutoff before Restic physically reclaims
unreferenced data. Space reclamation can therefore lag logical expiry.
Both jobs use lowered CPU and best-effort I/O priority.

Status and daily pruning reject a missing backup or a newest complete backup
dated in the future or older than two hours. Both daily steps are blocked
if the initial check fails. Failed removal or verification
blocks physical pruning. Investigate failures, restore hourly backups if needed
and retry the daily service or await its next run. Each retry reads current
inventory. `sudo firedash backup status` reports retention overruns without changing data.
Independent TLS and infrastructure backups follow their own policies.
Keep each installation's repository or stable installation identity separate.
Legacy snapshots require isolated validation of a combined point followed by
explicit approval in the assistant. Return to the legacy action when remaining
legacy snapshots cross the seven-day cutoff.
[Restic snapshot retention semantics](https://restic.readthedocs.io/en/stable/060_forget.html).

### Guided application recovery

Run `sudo firedash backup restore` in an interactive
terminal on the existing installation or a replacement host prepared with
the same FireDash release, public origin, PostgreSQL major and PostGIS. Set
up local database roles and service identities and provide independent
repository access before starting. The web application and production
database may be unavailable for snapshot selection and isolated validation.

Select a combined point and follow the prompts to restore into private file
staging and a separate PostgreSQL process with a private Unix socket. The
assistant verifies migrations, privileges, durable file checksums and key
compatibility before allowing takeover. PostgreSQL and filesystem snapshots
can differ across a concurrent change. Missing referenced files block
takeover. Choose another point if a complete set cannot be recovered.

Recovery reports a fixed failure group and keeps subprocess diagnostics
private. Publication verification is read-only. It checks retained signed
generations, ciphertext, keys and references, including the wire contract
for current and deliverable File Library generations. Historical unsigned
snapshot fields such as the former Fire Plan path are ignored. Publication
review, activation and rollback still apply their strict eligibility rules.

A terminal retirement can leave historical metadata after cleanup removes the
ciphertext and releases its references. Missing data still required by a
retained generation, or an ambiguous storage or reference state, blocks
takeover. Review the asset failure and choose a complete recovery point.

For a recovery exercise, restore an exact encrypted snapshot from an upgraded
installation with historical signed Fire Plans and retained File Library
generations. Verify the isolated recovery checks and exercise delivery with an
authorized installation before recording acceptance.

Production replacement installs persistent systemd recovery overrides and
quiesces the prepared host's Nginx ingress and application workers. Use a
dedicated FireDash deployment host, since stopping Nginx also stops any other
sites served by that instance. The assistant checks that the effective backup
connection uses `backup_role` and matches the prepared production database
name, loopback address and PostgreSQL port. It then attempts a combined
encrypted rollback point. Before replacing production, it restores that exact
new snapshot in a private PostgreSQL instance and runs the same schema,
privilege, file integrity and key checks as for the selected point. It prints
the validated rollback ID. Backup and prune are excluded from the recovery
operation by the existing lock. The selected and rollback points remain
available during recovery and ordinary seven-day retention resumes afterward.
If rollback creation or validation fails, cancel to keep the current database
and durable files intact in maintenance or explicitly accept continuing without
a validated rollback. Keep application and independent TLS backup credentials,
repository configuration and any local Restic repository outside the accepted
source, publication, report spool and import staging trees and their recovery
workspaces. Move or reprovision overlapping configuration before takeover.
The old production report and import staging files are discarded. If takeover
fails or is interrupted, rerun the assistant and select the same validated
point or the encrypted rollback point.
An interruption before production confirmation leaves production untouched.
Hourly backup and daily pruning resume according to target configuration.

Before release, restored sessions and temporary authorization are invalidated,
uncertain or pending delivery is retired, and report rows with no payload
become expired replay records. Review the interval from the chosen backup to
takeover. On the private recovery terminal, compare restored administrator
roles, tablets, installation authorization and remaining temporary access to
approved records. Numbered entries support confirmed revocation using a
current Department administrator's password and MFA. The normal lifecycle
services enforce tenant boundaries and protect the final usable Department
administrator. System roles are reviewed without changing them. If a necessary
correction cannot be made, stop and leave maintenance active. Arrange supported
account recovery or select a suitable validated point and repeat the review.
A repeated takeover restores the selected point again, so review any earlier
corrections again. Use authorized workflows to reapply verified operational
changes and arrange renewed member input where consent evidence was lost.

Recovery runs the backend on its private Unix socket with Nginx stopped and
all side-effecting workers quiesced. It checks liveness and readiness, and
verifies the database identity and restored service keys under the backend's
systemd user and credential configuration. Only the backend socket and service
receive private verification permission. After separate public release
confirmation, volatile permissions allow application activation and then
Nginx for HTTPS verification. The systemd drop-ins remain in place through
these checks. After required units, timers and HTTPS are verified, removing
and syncing the Nginx recovery drop-in releases the shared hold. Remaining
drop-ins allow normal starts immediately and can be cleaned up on retry.
Isolated validation reads enabled policies and verifies each current published
snapshot, digest and tenant-bound definition references offline. A missing or
corrupt publication stops validation. Backup, validation, restarts and upgrades
preserve activation. Only quiesced takeover runs `prepare_firedash_recovery`.
It revokes restored credentials, cancels pending invitations, marks interrupted
mail uncertain and turns off every enabled portal. Check the disabled count and
the actorless `privacy.portal_disabled_by_recovery` events. A repeat reports zero
newly disabled portals. On failure keep maintenance active. Before reactivation
each Department administrator must reconcile post-backup changes, review the
form, address, mail and domain policy, then explicitly confirm activation.
The existing risk of losing later changes or restoring deleted data remains.
No additional deletion ledger or archive format is introduced.

A handled failure before that boundary revokes temporary permissions and
quiesces affected units. Reboot clears all volatile permissions and leaves
incomplete release held by the persistent drop-ins. Activation conditions
cannot stop running units. If the assistant is killed abruptly without a
reboot, units already started can keep running and any temporary permissions
can remain until the assistant is rerun. Rerun it promptly to revoke those
permissions and quiesce the host before resuming recovery. Keep the drop-ins
in place while the shared hold remains active.

The existing isolated file-only drill remains available from the systemd
restore unit with a protected `restore.env`. It restores only into an empty
resolved child of `/var/lib/fire-backend/restore-tests` and leaves databases
untouched.

## Canonical import staging

The daily `fire-import-staging-maintenance` service also reconciles accepted file
storage with a seven-day grace period as the accepted-root owner, prunes
tablet API activity (90 days and 200 records per installation),
clears expired Django sessions and cleans authentication counters whose seven-day
inactivity, failure window and lockout thresholds have all elapsed. Monitor failed
unit invocations. Report tombstones use report maintenance. Privacy audit
minimization and residual personnel cleanup use the privacy worker. Inspect a reconciliation dry
run before the first cleanup. If `REFERENCE_DATA_ACCEPTED_ROOT` differs from
the default, limit the unit's write exception to that root and preserve the
publication worker's read-only access.

Administrative invitation drafts share Django session expiry maintenance.
They expire independently after two idle hours or earlier with the login.
Logout removes drafts for that login. Rotation makes the old drafts inaccessible
until cleanup. Treat the session table and backups as sensitive. Recovery
preparation invalidates drafts with other web sessions. No separate invitation
maintenance job is needed. A confirmed group is queued for the existing privacy
worker. Investigate uncertain delivery before authorizing an individual resend.

Import sources and temporary sanitized PDF outputs live under the private
`INGESTION_STAGING_ROOT`, never under the release tree or an Nginx location.
`fire-import-staging-maintenance.service` runs `python manage.py
cleanup_import_staging` as `fire_backend` to expire unapplied previews after
seven days and applied source material after 30 days (or the configured
retention). [Personnel and phonebook imports](privacy-consent-domain.md#retention-and-permanent-deletion)
release terminal source data earlier. This cleanup does not change canonical records, publication
artifacts, audit history, or keys. `fire_publication` has no access to this
directory.

## Safe troubleshooting

Run `nginx -t` before an Nginx reload and run the deployment verifier after
deployment changes. Check filesystem ownership, systemd credential delivery,
database role privileges, and unit hardening with read-only inspection first.
Do not loosen PostgreSQL HBA, disable audit triggers, expose credential files,
or recursively change ownership or modes to make a command work. Escalate a
key compromise according to [security.md](security.md).

## PostgreSQL encoding repair

`fire_backend` must be `UTF8` with `LC_COLLATE` and `LC_CTYPE` both `C.utf8`.
The installer creates a new database from `template0` with exactly those values,
independent of `LANG` or other process locale settings. It refuses an existing
database with a different encoding or locale; it never changes, drops, or
reinitializes that database in place.

For an existing incompatible database, schedule a separately approved
maintenance migration. Do not use the normal installer as a repair tool:

1. Quiesce application writers using the normal deployment maintenance
   procedure and take a retained logical custom-format UTF-8 backup with the
   backup role. Set `DUMP_FILE` to a fresh absolute path in a private
   directory and restrict creation permissions.

   ```sh
   umask 077
   pg_dump --format=custom --encoding=UTF8 --file="${DUMP_FILE:?}" fire_backend
   ```

   Keep the dump root-only and inspect its command diagnostics; this is not a
   request to repair non-UTF-8 bytes.
2. Create a distinct replacement database owned by `database_owner` with
   `TEMPLATE template0`, `ENCODING UTF8`, `LC_COLLATE C.utf8`, and `LC_CTYPE
   C.utf8`. Apply the FireDash database `CONNECT`/schema grants to that new
   database; do not use `--create` or `--clean` during this repair.
3. Set `REPLACEMENT_DB` to the verified empty replacement database name.
   Confirm the restore identity and target again before writing the dump.

   ```sh
   pg_restore --exit-on-error --dbname="${REPLACEMENT_DB:?}" "${DUMP_FILE:?}"
   ```

   The restore must stop visibly on an invalid UTF-8 byte sequence; do not
   transliterate, strip, or otherwise repair stored bytes.
4. Before any cutover, verify Django migrations/checks, role access,
   audit immutability, extensions, canonical/publication/ingestion state, and a
   representative Unicode round trip. Only then use an approved maintenance
   cutover procedure to swap database names while application connections are
   stopped; retain the old database under a retired name until acceptance.

Keep the old database and logical dump until the replacement is accepted. Do
not rewrite audit/history rows, publication metadata, or historical signatures
as part of this repair.

## Report Transfer expiry and recovery

`fire-report-expiry.timer` is persistent, starts about five minutes after boot
and repeats five minutes after the service last activated. The oneshot runs
`expire_report_submissions` as `fire_backend` with production settings/runtime
database access, a 120-second timeout and only the report spool writable under
`ProtectSystem=strict`. It has no report RSA credential. Web and cleanup must use
the same canonical `/var/spool/firedash-reports`. Access/status enforce expiry
immediately, even before the next timer run. See [retention](report-transfer.md#retention-and-cleanup).

Start troubleshooting with read-only metadata checks:

```sh
systemctl status fire-report-expiry.timer fire-report-expiry.service
systemctl list-timers fire-report-expiry.timer --all
journalctl -u fire-report-expiry.service -u fire-backend --since '30 minutes ago'
stat -c '%U:%G:%a %n' /var/spool/firedash-reports
```

Cleanup prints `expired`, `orphans` and `failed` counts. A cutoff commits before
unlinking; a pending purge stays inaccessible and retains its spool reference.
Unlink, directory sync, journal recovery or database failures produce a failed
result and retry at the next run. Check disk health, directory access, database
availability and the timer's last result before an authorized rerun of the
canonical service. A missing file after a previous unlink is safe to retry.
Receipt recovery records completed downloads independently of retention. A
completed stream publishes its receipt before attempting database reconciliation.
The same private spool directory lock serializes publication, JWE removal and
temporary receipt sweeping. If deletion removes the JWE before publication,
the worker logs a sanitized diagnostic and skips the late receipt. An invalid
receipt is logged and discarded without creating a download audit.
Investigate repeated receipt or spool failures without copying sensitive spool
material or inventing audit evidence.
Do not edit report deadlines or mark downloads successful to clear an alert.

Monitor the [configured spool budget and free-space reserve](configuration.md)
along with host disk capacity. Admission counts regular spool files, including
orphans and receipts, and fails closed on uncertain storage state. Exact
accepted retries bypass storage admission. The checks cannot reserve disk
against writes from other host processes.

The report spool must remain a real private `fire_backend:fire_backend` 0700
directory with 0600 files, outside media/publication/import/accepted-source roots.
Nginx and publication workers must have no direct read access. Do not serve it
as a static alias or recursively change modes/ownership. Monitor capacity and
cleanup failures without dumping JWE, decrypted JSON/JPEG, keys or receipts.
Use safe UUIDs/timestamps/fixed audit outcome codes for diagnosis. Relevant audit
actions use `report_transfer.`: acceptance, grant creation/link outcome, bounded
login failures, login success, revocation, JPEG download handoff and content
purge. New purge audit events carry `retention_expiry` or `recipient_completed`.
Audit retention removes unnecessary personal fields at 90 days while preserving
report receipt evidence that still has a submission dependency.
The expiry service also removes completed technical records after the 96-hour
window and retires logged-out or idle portal bindings.

A FAILED/UNKNOWN/PROCESSING send must not be replayed by a worker or manually
resent from stored internals. An authorized tablet can recover the same request
outcome, then intentionally request a fresh generation. A changed mailbox/domain
policy or explicit security revocation can explain denial; ordinary lease expiry
or reassignment alone does not invalidate an already issued portal grant.

Read the installed unit's effective credential and spool properties privately
with `systemctl show`. Examine `fire-backend.service`,
`fire-publication-delivery.service` and `fire-report-expiry.service`.
Use the [provisioning verifier](deployment.md#report-transfer-provisioning)
if a property is opaque. With existing private adopted Fake iPad state, the
`configuration` command can confirm Report Transfer is enabled with version 1,
the preserved active `kid`, RSA-OAEP-256/A256GCM and a positive attachment limit.
Inspect only these fields. The probe sends no mail.
Restore missing/invalid report credentials from protected matching backups;
never regenerate to bypass the initialized marker or historical report records.
Keep every required key version. An interrupted installer may leave writers
stopped: reconcile the recorded failure and rerun the same approved exact SHA.

Normal file backups exclude spool/receipts but include protected credential
backups; external snapshot operators must enforce the same exclusion. A database
restore cannot recover excluded report contents, recreate used tokens or prove
missing download events. Do not fabricate packages or extend deadlines. Revoke
unusable grants and let retained metadata/content follow their existing expiry;
new reports require the normal tablet workflow. Check the [report retention clocks](report-transfer.md#retention-and-cleanup)
for content, replay and transfer generations. The daily
[staging maintenance service](#canonical-import-staging) clears expired Django sessions. Review swap/core dumps/APM and token-path logging
at every ingress. Native filesystem, systemd credentials and real timer execution
require [target acceptance](acceptance.md#report-transfer-acceptance).

## Privacy publication mail

The existing `fire-privacy-delivery.timer` interleaves up to ten publication
messages per run with authentication, invitations and confirmations under
the worker deadline. A separate rolling Department counter uses the configured
`PRIVACY_INVITATION_DEPARTMENT_HOUR` ceiling. Publication commits the queue
without contacting a provider. The worker checks current access, address
binding, decision applicability and later publications before handoff.
A later editorial edit preserves an information update. A newer substantive
update replaces it. Completed decisions drop out of combined messages.

Check **Versandprobleme prüfen** in publication history. A confirmed retry
is available only after definite failure. An interrupted claim becomes
unknown after five minutes. Unknown outcomes never retry. A handoff already
in progress can finish after revocation. Completed change mail records
expire after seven days. The history distinguishes expired data from
publications made before scheduling existed.

With writers and ingress stopped, `prepare_firedash_recovery` retires pending
and failed change mail and marks interrupted claims unknown. Re-enabling a
restored portal cannot replay these messages.

## Privacy cleanup and evidence

The existing `fire-privacy-delivery.timer` runs confirmation delivery and
bounded refusal cleanup through `deliver_privacy_mail`. The initial cleanup
attempt follows the committed consent decision immediately. A failure leaves
the original scope and record restricted, with a retry after five minutes.
Open conflicts wait for administrator identity reconciliation. The worker
rechecks ownership and the original record UUID and creation time before
physical deletion.

Department administrators can follow **Datenbereinigung nicht abgeschlossen**
from **Administration → Datenschutzverwaltung → Personen & Einwilligungen**
or open **Datenschutzeinstellungen →
Datenbereinigung und Nachweise** while the portal is disabled. The list shows
the affected identity, scope, restriction and status. Resolve the linked
identity case where required. Pending tasks disappear after completion. The
same settings entry gives authorized access to reduced evidence for closed
families. The original official email remains personal data. The operator
should treat exported TXT and JSON as personal records.

A confirmation is delivered once, with a verified UTF-8 privacy information
attachment for the applicable versions. Address correction, access revocation
and closure invalidate pending delivery. A provider handoff already authorized
may still finish after revocation. The authorization change permanently revokes affected report
generations, including access through bound sessions, in the authorization
mutation transaction. Fail Forward and tablet synchronization replace the
active Known-Good personal dataset through its established publication flow.

The same privacy worker applies the Department evidence policy and removes
expired technical privacy records, unnecessary old audit data and unreferenced
removed personnel UUIDs. The worker reports aggregate counts when it has
changes or failures. A family deletion failure rolls back only that family
and is retried by subsequent invocations. Monitor
`journalctl -u fire-privacy-delivery.service` and the existing import staging
maintenance unit. Pending import file removal remains retryable after the
database payload is cleared. Review unexplained failures through restricted
administrative access and database diagnostics without writing evidence or
credential values to logs.

The Nginx privacy location disables access logging. The general safe format
uses request identifiers and timing. Gunicorn filters token-bearing
diagnostics and omits request URLs from its access format. Operators control
journal, proxy and any external ingress log access and rotation. Restrict
mail-provider retention and exported evidence separately. Encrypted hourly
backups, seven-day backup retention and controlled restore credential
invalidation follow the [backup and recovery procedure](#backup-and-restore).

## Publication retention policy and audit

The application default is `PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED=False`:
protect the newest two superseded READY-metadata rows per scope, even if not
strictly restorable. `True` selects up to the configured number of newest strictly
restorable predecessors; invalid generations do not consume slots. Both policies
protect the current publication and serialize against live lifecycle work. The
repository does not establish the deployed flag value.

For `station_personnel`, `department_phonebook` and `station_phonebook`, both
modes use Fail Forward with zero protected rollback predecessors. The regular
maintenance timer removes superseded ciphertext and terminal personal
snapshots without the ordinary terminal snapshot age cutoff. Terminal builds
that promoted ciphertext before losing their artifact metadata can be
cleaned by their exact canonical attempt path. Active content and ongoing
builds remain protected. To correct an active dataset, change the current
source and let the nightly build process the successor when jobs become
eligible at 00:05 UTC, or use the authorized immediate build action. The
existing systemd unit uses the host timezone for its 00:05 calendar entry.
The prior active publication remains
available to eligible tablets until successful successor activation.

Owner-controlled read-only inventory in the normal deployed environment:

```console
python manage.py audit_publication_retention
python manage.py audit_publication_retention --json
```

This independent command performs SELECTs without lifecycle write locks or audit
writes; it does not invoke maintenance, cleanup or workers. It compares READY-rank
and strict selection, reports candidate reasons/newly unprotected versions,
potential retirements and active-job/current/attempt protection. Output includes
the flag and predecessor limit; the text's CURRENT/PROPOSED labels name the two
policies even when strict mode is enabled. Save output privately. It excludes
payloads, tokens and wrapping material. It reads no artifact files or private keys;
restore eligibility is metadata-level, not proof of physical integrity or a new
cryptographic signature verification. Repeat during quiet operation if concurrent
changes invalidate the inventory. Long invalid histories can require many bounded
inspections, including the locked recheck; assess maintenance duration from the
inventory before activation rather than imposing a history cutoff.

Before enabling strict selection, separately review every affected scope and
candidate, shared references, storage ownership and recoverable backups; obtain
separate owner approval. The next scheduled maintenance pass after activation can
retire previously protected invalid generations. To withdraw approval before that
pass, prevent maintenance from running, set the flag false through the reviewed
configuration/restart procedure, and re-audit. Once retirement has released
references or deleted ciphertext, toggling false cannot recover it: separately
reviewed backup recovery is required. Never rewrite signed generations in place.

Retention rechecks candidates under scope -> job -> publication locks and skips
current/live work and newly protected predecessors. Retirement preserves database
identity/version/timestamps/signed metadata and audit evidence, marks successful
rows OBSOLETE, revokes delivery grants and releases terminal content/artifact
references. Failed/cancelled snapshots expire after the configured 30-day default
without changing their status. Physical deletion follows commit and final-reference
checks. Generic deletion failures remain in the durable `DocumentArtifactCleanup`
queue; concurrent workers skip locked queue work and retries remain observable.

Maintenance counters distinguish `files_deleted`, `files_already_missing`,
`cleanup_deferred`, `cleanup_failed`, `temporary_entries_removed`,
`document_cleanup_records_processed`, `document_orphan_records_removed` and
`document_cleanup_pending_records`. They count attempts, not unique paths; an
already-missing file is not a failure. Failed deletion remains deferred; inspect
permissions/I/O/path failures without weakening root containment or symlink checks.
Never infer historical untracked ciphertext is disposable from age or delete the
artifact root. Review journal parsers that assume an old combined removal total.

## File publication logical-revert reconciliation

In the [deployed application environment](#administration-cli), set
`DEPARTMENT_ID` to the exact persisted UUID of the department under review.

```sh
python manage.py reconcile_file_publications --department "${DEPARTMENT_ID:?}"
```

The default is read-only, including no audit writes, though it takes source/scope
locks while assessing. It includes only department/station file scopes in that
department. Review every scope before separately authorizing mutation:

```sh
python manage.py reconcile_file_publications --department "${DEPARTMENT_ID:?}" --apply
python manage.py reconcile_file_publications --department "${DEPARTMENT_ID:?}"
```

Apply rechecks source under department-source -> scope -> library locking,
clears dirty state and cancels redundant ordinary pending jobs/STAGED attempts
that match the active generation. Their version IDs/snapshots and historical
review/audit records remain; source revisions are not reset. Explicit force
rebuilds are preserved. Running jobs are deferred: let the normal worker finish
or recover, then repeat. Changed/incomplete-history scopes stay under normal
publication policy. Rerunning an already reconciled scope is safe. Do not infer
that any production reconciliation or migration has occurred from source code.

## Historical document ciphertext and recovery

Before schema-removal upgrades, follow the private database/artifact inventory
and backup prerequisites in
[Deployment](deployment.md#publication-policy-and-document-schema-upgrades).
Migration presence does not establish any host's applied state. Historical files
without generic database records are deliberately not inferred disposable.
A crash between file promotion and compensation can also leave untracked bytes.
Ordinary generic cleanup handles known orphan records, durable queue entries and
its own failed-build allocations, not an arbitrary historical directory sweep.

For separately owner-authorized physical cleanup, compare the pre-migration
inventory with current generic artifact/reference/cleanup records. Review the
exact proposed path list; every generated path must remain canonical under the
private artifact root and have no live generic artifact/reference. Preserve
current ciphertext and all pending durable cleanup work. Never glob-delete the
shared `documents/{artifact_id}/artifact.bin` tree or infer ownership from its
layout or age. Unknown ownership requires investigation. Recovery of retired or
legacy payloads requires a reviewed compatible database/storage/key backup;
signed manifests and immutable historical rows must never be rewritten to fake
readiness.

## Certificates and TLS recovery

Monitor failed `fire-tls-renew.service` runs and expiration warnings. Use
[TLS management](tls-management.md#renewal-monitoring-and-recovery) for
diagnosis, retry, durable rollback and hostname migration. If configured,
monitor the [independent TLS backup](tls-management.md#backup-ownership-and-repository)
service and its coverage freshness separately.

## Feedback operations

Check `fire-feedback.timer` and `fire-feedback.service` every deployment.
The five-minute timer runs `process_feedback` with at most 25 deliveries,
50 expired closed tickets and 50 replay expirations per invocation.
Cleanup takes overdue tickets in rounds across departments, oldest deadline
first within a round. A failed deletion rolls back individually and fails
the unit after the batch. Investigate failed units and overdue cleanup.
The next sender acquires a PostgreSQL session lock and marks interrupted
claims uncertain. Never reset uncertain sends automatically. Only explicit
transient negative responses allow up to three attempts. A provider can
accept mail before the server observes the result.

The encrypted backup includes the database, environment, application KEKs,
`feedback-keyring.json` and `feedback-public-key.json`. Keep `SECRET_KEY` stable
while any replay record exists. Changing it loses installation lookup and
invalidates recovery binding checks. Retain all historical KEKs needed by
restorable snapshots. The outbound mail rotation command also inventories
and re-encrypts feedback. For transport rotation add a distinct RSA key
under a fresh Feedback `kid`, derive the matching public credential, update
the managed `FEEDBACK_ACTIVE_KEY` selector and refresh web and manifest workers together. Keep
prior decryption keys for outstanding uploads. Accepted content uses KEKs.

During recovery, verify the isolated database read-only. Confirmed quiesced
takeover retires restored pending, running and uncertain mail and removes
tickets due under restored policy before normal controlled release.
Review the selected snapshot-to-failure interval. Later submissions and
edits can be lost, deleted tickets can reappear and restored replay records
cannot prevent every replay. The owner accepts this window. Existing backup
rotation, maintenance and release controls continue unchanged.

## Brevo privacy checks for member mail

Before sending member mail, verify the actual sending account and plan with Brevo.
Review the impact on any other users of that account before changing settings.

1. In **Settings → Transactional emails → Retention rules**, choose the shortest
   approved log period and **Never store previews**. Save and reopen to verify.
   Review old previews separately. Preview changes apply to future mail and
   log retention changes can affect existing logs. See [Brevo retention rules](https://help.brevo.com/hc/en-us/articles/4415743225746).
2. Ask Brevo to confirm whether open and click tracking and link rewriting are
   disabled for the transactional account. In **Settings → Automations →
   Transactional emails → Tracking**, check the anonymous tracking setting.
   [Anonymous tracking](https://help.brevo.com/hc/en-us/articles/11643306229906)
   still records events. If disabling tracking is required and unavailable,
   keep member mail on hold or use an approved existing SMTP configuration.
3. With controlled recipients inspect raw invitation and access mail for original
   HTTPS destinations, redirects and tracking pixels. Check transactional logs,
   previews, webhooks and exports for body or link exposure. Do not copy tokens,
   full URLs or recipient data into review notes. Restrict log and export access.

[Transactional email](transactional-email.md) sends complete plain text and simple HTML in one message.
FireDash generates direct HTTPS links without tracking parameters or remote
assets. Brevo and receiving gateways may independently rewrite links or add
tracking. Compare the decoded HTML href with the complete plain URL locally
and check redirect domains with controlled recipients. HTML cannot guarantee
tracking is disabled. See the [sender procedure](administrator-guide.md#change-a-brevo-sender).

FireDash supplies both representations through the existing [transactional API](https://developers.brevo.com/reference/send-transac-email). It does not rely on an
undocumented per-message opt-out. The provider processes recipient and content
and may retain delivery metadata. FireDash cannot guarantee provider deletion.

## Managed hostname change

Start with the [ordered HTTP-01 procedure](tls-management.md#migrate-a-managed-http-01-hostname).
Use `sudo firedash domain status` to check progress. Keep the old address
available until the required acknowledgements and explicit finalization.
Status shows recorded restore results.
For optional manual TLS preparation run `sudo firedash domain backup`.
Review [local credentials, approvals and interrupted setup](tls-management.md#local-tls-preparation).
Keep both DNS records through recovery. Inspect scheduling and delivery totals
with `sudo firedash domain status`. A pending journal requires `sudo firedash domain recover`.
After database recovery pending and failed deliveries are obsolete, interrupted
attempts are unknown and completed migration markers remain. Never replay
historical notifications. Reissue report links through the normal workflow
if their original host is retired. Retain control of that domain.
