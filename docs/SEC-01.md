<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# SEC-01 dependency security monitoring

SEC-01.0 inventory and assessment is complete and accepted. SEC-01.1 is
implemented with local offline verification. Independent source review, Hosted CI,
live advisory responses and delivery acceptance remain pending. Historical CI #384
and scheduled runs #2 and #3 predate these changes.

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
Exhaustion means incomplete coverage. Maintenance has its own 60-second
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

## Owner decisions

[The review register](dependency-advisory-reviews.json) starts empty.
Previously documented findings remain **pending owner review**. Historical
CI #384 reported Pillow 13.0.0 GHSA-rr9w-vmjp-9cg9 (CVE-2026-137940) in
production and development with no reported fix. No direct ImageMath usage was
identified in the paths inspected in SEC-01.0. Indirect applicability remains
unproven. Retain the five DOMPurify and three qs assessments in the
[Swagger review](frontend-dependencies.md#advisory-review). No acceptance or
review date has been assigned. Expect initial strict failures for any matches.

Use a JSON array. For each owner decision copy the complete matching entry in
`monitoring.json` → `findings`, remove `status`, and add `decision`,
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
reported fixes, PyPI description hashes or OSV metadata. Source changes can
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

## SEC-01.2 operator acceptance (pending)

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
