<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# SEC-01 dependency security monitoring

SEC-01.0 inventory and assessment is complete and accepted. SEC-01.1 received independent
source review. Hosted CI #385 reported incomplete development coverage.
SEC-01.2 implements the correction, severity enrichment and direct alerts
with offline tests. Hosted CI #386 passed all seven jobs and 3,873 server
tests. The development audit covered 73 packages and satisfied all 43
required pins, independently confirming SEC-F08 resolved. Independent
review confirmed the SEC-F10 and SEC-F11 fixes in SEC-01.2.1.
Hosted CI #387 passed seven jobs and 3,902 server tests.
Monitoring #5 covered 34 production packages, 73 development packages with
43/43 required pins, 18 ACME packages and 103 npm pairs. The owner confirmed
synthetic ntfy receipt. The run failed as expected on 13 unreviewed findings.
Scheduled Kuma continuity and operational acceptance remain pending.

Independent review passed SEC-01.3.1 (SEC-F12 and SEC-F13). Production
omits HTTP documentation and uses JSON defaults. SEC-01.3.2 implements
SEC-F14 and SEC-F15. Independent review accepted the separation and
recovery design but identified SEC-F16 in bootstrap permission ordering.
Hosted CI #389 verified isolated production startup without sidecar.
SEC-01.3.2.1 validates static storage before directory convergence and
retires the two independent tmpfiles mode rules. CI #389 passed. CI #390
failed with five mount parser regressions and a deployment helper failure
whose precise cause remains unconfirmed. SEC-01.3.2.2 addresses SEC-F17
by separating filesystem roots from mount attachments. SEC-F18 closes
the stage-zero package ordering gap on marked hosts before possible
legacy tmpfiles hooks. No actual hook-induced permission change was
established. Correction review, hosted verification,
[deployment acceptance](deployment.md#static-asset-activation) and practical
client checks remain separate.

Every npm parent now ends in `|<exposure>` from the reviewed
[delivery policy](frontend-dependencies.md). Copy the complete parent list
and fingerprint for review. A policy change triggers reassessment. Mixed
occurrences keep all labels in one finding. Read `scopes.frontend.packages`
for per-pair exposure, including clean components. The summary and German
alerts describe intended delivery only. Verify each deployed host separately.
Development-only HIGH findings still alert at priority 4. All 103 pairs
stay monitored. The [owner decisions](#owner-decisions) cover the 13
findings reviewed on 2026-12-27. No automatic
closure or acceptance follows from a deployment change.

## Development resolution

SEC-F08 concerns the difference between an installation plan and a full
dependency set. pip-audit 2.9.0 prepares pip, wheel and setuptools before
its nested dry run and reads only the report's planned installs. An already
satisfied dependency can disappear from that list even if pip inherited
the constraints. CI #385 did not identify which pin was missing or different.
The local two-candidate wheel test verifies explicit constraint selection.
A separate offline test reproduces omission of already installed packaging
and its inclusion under `--ignore-installed`. Neither test establishes the
exact historical discrepancy.

Follow the [resolution contract](production-dependencies.md#sec-01-monitoring-contract).
Check the hosted summary and strict report under `scopes.dev.reconciliation`.
Compare required and resolved counts, missing names, expected and observed
versions, closure and exact scanner agreement. At implementation the minimum
is 33 production pins plus ten development pins. The total varies. A resolver failure
before a valid plan leaves reconciliation unknown. Never publish raw pip
reports, indexes or command diagnostics.

## Execution and evidence

Push and PR CI keep the independent, non-blocking Python advisory job and
stable-release reports. Mandatory static checks now also verify the repository
and installed frontend files offline. Keep all existing tests and deployment
checks. A successful CI run alone cannot clear dependency findings.

The independent **Dependency monitoring** workflow runs at 05:23 UTC on the
default branch. Separate non-overlapping Monday and other-day cron expressions
select Monday's additional stable-release report even if the run starts late.
For a manual run, use Actions → Dependency monitoring → Run workflow, choose
the reviewed ref and optionally select **Include stable release comparison**.
Manual runs use the same strict status and never refresh scheduled continuity.

The job summary and `dependency-monitoring` artifact (14 days subject to
repository policy) contain the source revision, UTC time, per-scope coverage
and durations, logical findings and decision status. Read `monitoring.json`
for all versions, aliases, parent paths, source occurrences and fingerprints.
Validated Python reports omit raw descriptions and diagnostics. Ordinary
production/ACME updates have separate JSON and Markdown reports. Archive
release evidence before artifact expiration.

| Condition | Strict result | Scheduled heartbeat |
| --- | --- | --- |
| Complete, clear or only exact current acceptances | Success | Eligible |
| Complete, action required, including invalid decisions | Failure | Eligible |
| Required inventory, resolution, query, pagination or detail incomplete | Failure, totals unknown | Withheld |
| Scanner startup failure or missing required report | Failure | Withheld |
| Ordinary metadata unavailable | Maintenance incomplete only | Eligible if security complete |
| Configured delivery or mandatory publication fails | Integration failure | Does not change security coverage |

The final status is applied after publication where possible. If the run
terminates before reporting, investigate missing evidence as an outage.
Review both coverage and dispositions even when an integration fails.

Python scans share 400 seconds, each capped at 240 seconds. OSV uses the
remaining budget up to 490 seconds from start. Each OSV request has a
five-second socket limit and 4 MiB response limit. Transient errors allow
one retry. Rate limits or explicit retry instructions defer work to a later
run. Five batch rounds, 1,000 matches and 100 distinct details are ceilings.
Exhaustion of required work means incomplete coverage. Optional Python
enrichment shares the run-local OSV detail cache, with at most 40 additional
distinct IDs and 25 seconds, ending by second 515. Maintenance has its own 60-second
budget. The scan step has a ten-minute outer limit inside the 15-minute job.
Runner setup, slow network reads or platform interruption can still prevent
completion. No cross-run advisory cache is used.

## Scope and response

- [Production dependency policy](production-dependencies.md) covers exact
  production and ACME locks, constrained development resolution and installed
  host reconciliation. PyPI records via pip-audit may lack severity or upstream
  information. Unknown severity requires human assessment.
- [Frontend inventory](frontend-dependencies.md) covers identified npm
  versions via [OSV querybatch](https://google.github.io/osv.dev/post-v1-querybatch/).
  The ordered response identifies matches. The detail record supplies aliases,
  modification evidence, reported fixed boundaries and available database
  severity. Review affected ranges manually. A listed boundary may apply to
  another release line or be unavailable in the parent distribution.
- A complete result covers the declared queries only. Review upstream sources,
  unresolved browser components, native wheel libraries, the deployed release
  SHA, installed application and certificate environments and Debian security
  backports separately. This workflow does not inspect hosts, change packages,
  send application mail or deploy releases.

For a new finding, check the upstream advisory and aliases, affected versions,
actual deployed or tooling scope, reachable inputs, usage, severity, supported
fixes and regression implications. Prioritize potentially reachable critical
and high findings immediately. Confirmed exploitable critical/high issues in
reachable FireDash functionality block production approval through the existing
explicit release decision. A notification decision cannot override that policy.
Use a reviewed release for remediation and verify deployed versions separately.

For incomplete monitoring, examine the failed scope, expected and observed
coverage, installation step and service status. Correct inventory drift through
review, or wait for rate limits or service recovery. Retry manually and verify
complete results. An absent advisory or an incomplete scan never closes a
finding automatically. Investigate missed schedules independently, including
workflow enablement, default branch, GitHub limits and inactivity suspension.

## Severity and prioritization

In strict monitoring, pip-audit supplies primary Python findings and aliases.
Look up GHSA, PYSEC and CVE identifiers through OSV, checking the returned
identifier and affected PyPI package. npm uses its mandatory OSV details.
Inspect `occurrences` for source fields, scores, unsupported evidence and
unavailable lookups. A Python enrichment outage preserves detection and
does not withhold the heartbeat. Missing required npm details still do.

Use the highest supported OSV database category or numeric CVSS v3/v4
score from the record or matching package. PyPI matching validates and
canonicalizes both names. npm names must match exactly. MEDIUM becomes MODERATE.
Thresholds are 0.1 LOW, 4 MODERATE, 7 HIGH and 9 CRITICAL through 10.
Zero, malformed scores, unsupported formats and unscored vectors alone
leave UNKNOWN. No vector scoring or automatic applicability inference.
Review conflicting or absent data manually. A prior reviewed serious
severity protects alert priority during unavailable Python enrichment or
missing or inconsistent required npm details. For the same advisory and
versioned component, prior CRITICAL preserves priority 5 and HIGH at least
4. Current severity stays UNKNOWN without usable current evidence. There is
no cross-run memory of unreviewed scores.

## Owner decisions

SEC-01.4 records the FireDash Project Owner's decisions of 2026-12-27 in
[the review register](dependency-advisory-reviews.json). Complete monitoring
run 52172125365 for `f5830b18974fc213b7f9b855da666293d2575b2b` matched all
13 findings from run #6 (52104786109), including fingerprints. All remain visible.

- The owner accepted residual risk for Pillow and the development-only Swagger
  bundles (seven DOMPurify and three qs findings) until 2027-01-26 UTC, exclusive.
- The two DRF Bootstrap findings are not applicable to the verified configuration
  until 2027-03-27 UTC, exclusive. Operational acceptance confirmed removal and
  HTTP 404 over HTTPS. Reassess any new use, environment or exposure change.

Historical
CI #384 reported Pillow 13.0.0 GHSA-rr9w-vmjp-9cg9 (CVE-2026-137940) in
production and development with no reported fix. No direct ImageMath usage was
identified in the paths inspected in SEC-01.0. Indirect applicability remains
unproven. Retain the five DOMPurify and three qs assessments in the
[Swagger review](frontend-dependencies.md#advisory-review) as historical context.

Use a JSON array. For each owner decision copy the complete matching entry in
`monitoring.json` → `findings`, remove `status` and any derived `new_fix`, `previous_severity` and
`enrichment_gap` fields, then add `decision`,
`reviewer`, `rationale`, `reviewed` and `expires`. Use a complete scan of the
intended revision. The following fictional record illustrates the schema only.

```json
[
  {
    "ecosystem": "PyPI",
    "name": "example-component",
    "version": "1.0",
    "ids": ["CVE-2099-0001", "GHSA-example"],
    "environments": ["dev", "production"],
    "parents": [],
    "fixes": [],
    "severity": ["UNKNOWN"],
    "fingerprint": "0000000000000000000000000000000000000000000000000000000000000000",
    "decision": "pending",
    "rationale": "Synthetic example. Awaiting validation of the affected export path.",
    "reviewer": "Example review role",
    "reviewed": "2099-01-01",
    "expires": "2099-01-15"
  }
]
```

Use canonical PyPI names or exact npm names and versions. Preserve sorted
unique lists including aliases and every parent asset. Python environments
are `production`, `dev` and `acme`. npm entries use `frontend` and exact
parent identifiers. The fingerprint binds all sanitized occurrences including
reported fixes, PyPI description hashes or OSV metadata. SEC-01.2 also
binds severity evidence and enrichment availability. The severity list now
holds the highest canonical category. Reassess changed fingerprints before
renewal. Source changes can
conservatively reopen a finding.

- `pending` remains actionable.
- `accepted` records explicit time-limited owner acceptance of assessed risk.
- `not_applicable` records a time-limited owner finding supported by usage evidence.

Only the latter two can silence repeated failures for the exact observed
condition. Every occurrence stays visible. Use UTC calendar dates. The review
must have happened and the expiry date is the first invalid day. Reject
wildcards and overlapping records. Invalid, stale or unmatched records require
review. Replace an expired or changed decision only after reassessment.
Remove an unmatched entry only after verifying withdrawal, removal or a fixed
version against complete evidence. Preserve separate deployed-release evidence.
Revisit decisions in the same change as any relevant usage, configuration or
input-path change. The tool cannot infer these semantic changes.

## Optional direct ntfy

Use a dedicated protected topic with a separate publish-only credential.
Set these Actions secrets together on the trusted repository.

| Secret | Required format |
| --- | --- |
| `SECURITY_NTFY_URL` | `https://<approved-host>/` with optional numeric port, no user info, path prefix, query, redirect or fragment |
| `SECURITY_NTFY_TOPIC` | Dedicated non-reserved topic, 1–64 ASCII letters, digits, hyphens or underscores |
| `SECURITY_NTFY_TOKEN` | Dedicated ntfy access token with `tk_` prefix, supplied without the Bearer scheme |

All absent disables delivery. Partial or invalid configuration fails the
integration. The optional repository variable `SECURITY_NTFY_INCLUDE_MODERATE`
accepts `true` or `false` and defaults to false. Invalid settings disable
moderate alerts and fail a configured integration while preserving urgent delivery.

Only a scheduled default-branch run in the non-fork repository sends real
alerts. One German message combines up to three prioritized entries and a
remaining count, technical problems and a GitHub run link. Unresolved
conditions can repeat daily. GitHub retains the authoritative outcome.

| Actionable condition | Direct priority |
| --- | --- |
| CRITICAL / HIGH | 5 / 4 |
| UNKNOWN | 3, classification required |
| MODERATE / LOW | 3 if enabled / none |
| New fix for previously reviewed HIGH or CRITICAL | At least 4 |
| Incomplete monitoring, failed heartbeat or evidence upload | 3 or higher with findings |
| Clean, unchanged valid decisions, ordinary maintenance or absent heartbeat secret | None |

Expired and changed reviews follow current severity. A delivery failure
does not change coverage. Inspect the summary and `dependency-alert-status`
artifact (`ntfy.json`, 14 days). An absent scan report uses a static warning.
The isolated step posts authenticated JSON to the HTTPS root once, with
normal certificate checks, no redirects and a five-second socket timeout
inside a 15-second process limit. An ambiguous timeout may follow successful
publication. Check subscriber receipt before retrying. Check access scope,
rate limits, valid TLS and hosted runner reachability on failure. Rotate
credentials through the owner-controlled provider and Actions secrets,
revoke superseded access promptly and repeat the synthetic test. Never
paste secrets or provider responses into evidence. No recursive alerts.
Runner termination, GitHub outages and missed schedules require independent
monitoring.

## Operator checklist

Repeat for configuration changes and record outstanding operator acceptance.

- [ ] Protect the dedicated topic, deny anonymous access, authorize subscribers
  separately and restrict the GitHub credential to publishing there.
- [ ] Configure the three Actions secrets above. Confirm the approved root
  is reachable from GitHub-hosted runners without production network changes.
- [ ] Dispatch **Dependency monitoring** on the default branch with
  **Send synthetic ntfy test** enabled. Verify one labelled synthetic message
  and run link, no findings in the message and no Kuma heartbeat. The real
  scan still runs and can fail. Ordinary dispatch sends nothing.
- [ ] Verify hosted development reconciliation and complete production, ACME
  and frontend results. Check decision matches, changes and expiry dates.
- [ ] Configure a separate Kuma push monitor and independent ntfy channel.
  Verify scheduled freshness and a controlled missed-heartbeat alert within
  the 48-hour policy. Record evidence and restore normal monitoring.

### Further acceptance details

1. Assign a responsible maintainer. Check GitHub Actions notification settings,
   the scheduled workflow recipient and actual receipt of a controlled failure.
   Unreviewed findings can cause daily failures. No exactly-once delivery is
   promised. Confirm successful manual and scheduled reporting and retention.
2. Check Dependency Graph and Dependabot coverage against the custom locks,
   secret scanning and push protection availability, and CodeQL eligibility
   and suitability. No GitHub security setting is assumed.
3. Optionally create a dedicated Uptime Kuma push monitor with a maximum
   48-hour interval. Store its complete HTTPS push URL (normal up status,
   no sensitive message content) only in the GitHub Actions secret
   `SECURITY_MONITOR_HEARTBEAT_URL`. Use a trusted endpoint reachable from
   hosted runners with a valid certificate and no redirects. Do not change
   production networking. The isolated delivery step sends one GET with no
   scan data and expects HTTP 200 with JSON `ok` true. Inspect `heartbeat.json`
   for eligible runs and the job summary for skipped or failed delivery.
   An absent secret is reported and leaves core monitoring operational.
4. Verify a complete scheduled scan refreshes Kuma even with actionable
   findings. Verify missed execution detection and Kuma's existing ntfy
   notification integration independently. A heartbeat proves fresh execution,
   not security clearance. Without it there is no independent missed-run alarm.
5. Reconcile actual installed application, ACME/plugin and Debian inventory
   against the [acceptance requirements](acceptance.md). Record the resulting
   evidence outside short-lived Actions artifacts.
