<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# PRIVACY-16 integrated technical acceptance

**Decision — PARTIAL. Hold sign-off.** Two confirmed presentation deviations remain. No blocking security defect was observed in the reviewed paths. Browser behavior, independent sign-off, Hosted CI, practical Alpha and compatible Swift delivery remain open. This record grants no deployment or production approval.

**Baseline B** is local main at `3c97082c0827a9c3383744060b207a6101a5313c`, verified by `git log -1 --format=%H` and `git status -sb`. Initial tree clean, no discrepancy. Every row below refers to B plus only the acceptance test deltas listed below. No remote comparison. Scope follows [PRIVACY-16](PRIVACY-16.md) §§2–17, including the later decisions in [architecture](architecture.md#department-privacy-administration), [domain policy](privacy-consent-domain.md), [administrator guide](administrator-guide.md), [UI conventions](FireDash_UI_Styleguide.md) and [security](security.md#member-declaration-browser-boundary). Historical requirements remain unchanged.

## Acceptance matrix

PASS means the named local check succeeded. FAIL means a demonstrated unmet requirement. PARTIAL means some evidence is missing or mixed. BLOCKED means a prerequisite is unavailable. NOT RUN means no execution. Source and automated columns are independent. Automated results include Django HTTP rendering, PostgreSQL and service tests. They do not establish native browser behavior. **Actual browser execution is BLOCKED and practical Alpha is NOT RUN for every row**. The final column identifies specific remaining checks. Test names below abbreviate `apps/privacy/tests/test_*.py` unless another app is named. See run ledger for exact selections.

| Criterion at commit | Requirement and implementation reviewed | Source | Automated evidence and result | Extra check, deviation and remaining practical evidence |
|---|---|---|---|---|
| A01 B | Active department authority on navigation, requests and writes. portal/views.py, authorization/scopes.py, privacy/services.py | PASS | PASS overview roles/tenant/CSRF, invitations_access, invitation_drafts suspended membership, portal_builder role denials, accounts authentication, portal navigation | Traced persisted checks through fragment, candidate, download and mutation paths. No UI-only gate found. Repeat role switches, expiry and reauthentication in native sessions. |
| A02 B | Three disjoint populations, answers, metrics and ADMIN-02. overview.py, overview_views.py, portal/overview.py | PASS | PASS overview population, transfer, merged history, overlapping metrics, badge routes and portal overview lifecycle | Compared shared predicates with displayed rows and traced withdrawal to zero open answers. Verify search reset, focus and badge destinations. |
| A03 B | Mixed reversible preparation. invitation_views.py, invitation_planning.py, invitation_drafts.py | PASS | PASS invitation_drafts mixed preparation/removal, clear, stale import and missing address in invitations_access | Inspected pre-commit writes and checked unlinked source through preview. Repeat mixed edit/cancel in two tabs. |
| A04 B | Stable filtered selection, 500 limit and 100 per group. select_records, _selection_entries, add, invitation_confirmation.review | PASS | PASS invitation_drafts bulk_fixed_group_and_cost, capacity_and_selection_across_filters, detail_refresh_at_capacity | 146 queued in two deliberate batches, overflow unchanged. Exercise delayed page and filter interactions. F01 affects reset convenience. |
| A05 B | CSV, duplicate suppression and identity conflicts. admission.parse_csv, invitation_views._csv_rows, Plan | PASS | PASS template_parser_and_legacy_requests, CSV station/changed identity tests, prospective_assessment_and_ready_subset | Checked BOM round trip, ambiguity, row exclusions and UUID precedence. Inspect errors and retained blocked recipients with operator. |
| A06 B | Stale preview must abort the group. invitation_confirmation._commit, admission._admit_locked, delivery.queue_invitations | PASS | PASS group_is_atomic, manual_auto_link_and_concurrent_conflict, selection_rechecks_revocation_and_confirmation_authority | Compared preview digest to final inputs, including sender, version and owner. Repeat concurrent corrections and privilege removal. |
| A07 B | Revision, session, expiry and replay protection. invitation_drafts.locked_draft, accounts/views.py, invitation_confirmation.confirm | PASS | PASS concurrent first open/write/confirm, preview racing clear, delayed filtering, logout and rotation tests | Traced expiry-only touches and absence of delayed writeback. Verify browser back, repeat click and logout in another tab. |
| A08 B | Explicit resends, uncertain results and deactivation. delivery.py, activation.py, access.py | PASS | PASS invitations_access worker, rates and obsolete attempts, invitation_drafts changed intent, activation takeover | Checked unfinished attempts versus persisted outcomes. Synthetic provider only. Verify controlled acceptance versus actual receipt and disable during work. |
| A09 B | Both unlinked directions, review, link and correct. PrivacyOverview.matching, identity_views.py, reconciliation.py | PASS | PASS matching worklist_and_links, proposals_and_conflicts, draft_reference and reconciliation correction/audit/concurrency | Traced explicit scan POST, one person plus two contacts, independent detach and reviewed rejection. Inspect evidence and action clarity. |
| A10 B | Compare, select survivor and review consequences. consolidation_review.py, decisions.py, identities.py | PASS | PASS matching signed expiry, racing reviews, reviewed_family_merge, individual_purpose_winner and consent_engine consolidation | Checked persisted winner against stage two in both directions. Verify stacked cards, two-person block, expired review and reauthentication UX. |
| A11 B | Submit, update, individually or fully withdraw. public_views.py, member_views.py, decisions.py | PASS | PASS member_portal initial/repeat, stale, parallel, historical, standalone and no-publication paths | Followed single operational UUID through invitation to withdrawal. Verify mailbox, older-grant access and actual cleanup. F02 affects invalid form UX. |
| A12 B | Separate and combined D-40. decisions.validate_report_answers, DeclarationForm, _member_form.html | PASS | PARTIAL member_portal report-first, combined, duplicate and changed prerequisite POSTs, operational_consent, builder preview | Server rejects contradictions. Live clearing, preserved refusal and absence of auto-restore need browser execution. |
| A13 B | Immutable history, TXT-only member and scoped admin exports. member_views.evidence, overview_views.evidence, evidence.py | PASS | PASS member_portal original/invalid/closed evidence, overview exports/digest/foreign references, retention and consent_engine | Rechecked original digest and owner after withdrawal. Inspect TXT, prior versions, admin JSON and reduced identity presentation. |
| A14 B | Accessible, private, resilient UI. privacy templates, report_transfer/security.py and local vendor files | FAIL | PARTIAL rendered markup, navigation, script boundary, preview isolation and POST fallback passed. Browser behavior unexecuted. | F01 and F02 below. Complete every viewport and failure-mode check. |
| A15 B | Regression and query budgets across administrative, member and tablet paths | PASS | PASS local measurements and targeted suites below, including recovery review and migration baseline | Compared counts with existing contracts. Hosted CI, privileged recovery, device sync and Alpha load remain open. |

## Findings

### F01 · Low · A14, related A04 · Source FAIL

[Selection form](../templates/privacy/invitation_selection.html#L7) lines 7–17 and [results](../templates/privacy/_invitation_selection.html#L2) lines 2–11 expose filtering and selection clearing. [select_records](../apps/privacy/invitation_views.py#L455) lines 455–500 clears selected tokens on action `clear` and continues to apply submitted filters. Select records, narrow the search and station and look for the common filter reset required by §4.1. The picker has no such control. “Auswahl aufheben” clears the selection instead. Manually clearing every criterion works. Reopening the picker loses the uncommitted choices. There is no evidence of a write to the saved draft from clearing the selection.

Provide an explicit filter-only reset preserving signed choices and revision and returning to page one. Regress both eligible source kinds with hidden and visible selections, ordinary POST, HTMX and immediate typing after reset. Check “Auswahl aufheben” independently.

### F02 · Low · A14, related A11 · Source FAIL

[Declaration wrapper](../templates/privacy/member.html#L94) lines 94–100 lists only non-field errors. [Shared form](../templates/privacy/_member_form.html#L88) lines 88–124 lists purpose links and initially hidden Alpine hints. [DeclarationForm.clean](../apps/privacy/member_views.py#L473) attaches dependency errors to the report field. Submit a long declaration with personnel refused and report granted through ordinary POST. The tested response is HTTP 400, correctly without persistence. In the template the field error is local, with no server-rendered error summary for §4.3. Static purpose links do not identify failing fields when scripts are absent. A member must scan the form, particularly with multiple errors.

Provide an accessible server-rendered summary of bound field errors with targets alongside the existing local messages. Regress multiple invalid personal and purpose fields, an explicit dependency contradiction, no-script navigation and no duplicate summary on a successful form.

Both are presentation findings. No fixes applied. Browser execution is an environment limitation, distinct from these source findings.

## Integration and security traces

The following joins were checked against executable code and regression assertions. They span several isolated fixtures. Only the new member chain and publication scenarios below share records across their respective steps.

1. **Inventory → group.** `portal/views.py:278–326,502–506` maps named routes and checks visible department plus active persisted membership. `authorization/scopes.py:active_department_ids` tests user, membership and department state. A station or system role by itself grants no action. The service rechecks membership after department and user locks (`privacy/services.py:29–39`). `overview_views.overview` ignores GET search and uses a separate selection POST. The admitted UUID set is re-scoped in `invitation_views._edit`. All sources converge on one review. An ordinary selection is a reference to a subject, not a prior address confirmation.
2. **Conflict → review → planning.** `Plan.resolve/check_identity` and `admission._admit_locked` share checked admission, owner resolution and `reconciliation._Inventory.assess`. Prospective subjects are isolated overlays. Equal names can lead to review, never a UUID merge. The pending/reviewed assignment test confirms an explicit resolution, clears and reselects the changed source. Identity actions use department-scoped UUIDs, evidence fingerprints and, for corrections, recent reauthentication. The worklist defaults to open reviews. Global identity and duplicate totals count cases. Unlinked counts rows in both directions. A single case can affect several rows. Missing links alone are neutral. Only the explicit scan POST calls both department reconciliation services.
3. **Correction → detail planning.** `invitation_views._detail_subject` validates signed login, actor, department, UUID and identity state, then revision on add. `invitation_planning.add` upgrades or refreshes the same subject in place, resolves ownership anew and retains resend only for the same stamp. Bulk cannot repair a stale strong binding. Reviewed assignment, correction, reassignment, 500-entry refresh and order tests cover the distinction.
4. **Admission → member.** `invitation_drafts.py:36–126` separates signed session rows from authentication. Reads briefly lock login and draft, cap inactivity at two hours and login expiry, and release before planning. Logout deletes its namespace. Writes lock sources, lifecycle, policy, login and draft and compare random revisions. `invitation_confirmation.py:27–210` rebuilds the exact reviewed group under lock. A 15-minute nonce, pinned version, message, sender, policy, relationship and per-person intent digest protect one batch. The nested savepoint rolls back business writes on failure while permitting stale review consumption. Queue count mismatch also aborts. `delivery.py:103–220,348–409,593–625` checks quotas, exact resend set and pending work, audits counts, and separates provider I/O from admission. Uncertain attempts become UNKNOWN, without automatic retry. Invitation contains the general portal address. Only a separate neutral public request starts Magic Link delivery. GET/HEAD cannot redeem. HTTPS, CSRF, explicit POST, cookie rotation and live grant/subject checks protect access.
5. **Declaration → inventory.** `member_views._member_endpoint/declaration` rechecks the member and signed presentation. The submission service checks replay and the current publication. `overview.py:433–477,545–560,749–798` reuses predicates for overlapping pre-status metrics after search/station. A family submission counts even if a revision is now open. Applicable negative answers stay answered. The inventory says “Kein Datensatz” without promising a transfer. The dashboard adds privacy attention only for an enabled department. General badge sums remain separate (`portal/views.py:590–603`, `portal/overview.py:116–169,289–309`). Stale counts require both active flag and ACTIVE status. Lost remains a distinct item.
6. **Consent → operations.** `decisions.py:292–355,694–793` checks revision, presentation continuity, scopes and report history. `operations.OperationalConsent` checks identity candidates, pending work and restrictions. D-36 allows ordinary undecided use where permitted. Portal transfer needs a current grant. A dismissed need does not authorize transfer. D-40 requires a later applicable report grant after historical personnel refusal and never assigns commander status. Report-only legacy publication checks remain distinct from new form validation.
7. **Withdrawal → restriction.** `decisions._record_decisions` updates projections in the write transaction. `cleanup.py:108–182` checks current targets and revokes affected report transfers independently of physical cleanup. See report_transfer portal withdrawal-before-cleanup, operational_consent cleanup failure, regrant and record incarnation tests. A report-only restriction can mask commander eligibility without removing ordinary personnel data.
8. **Restriction → publication.** Cleanup intents and invalidation occur in the mutation. Physical work can retry after commit. `operations.invalidate_publication_targets` and `publications/builders.py:391,472` apply the shared gate to current assignments and personal contacts. Functional contacts stay eligible. The tests cover refusal between freeze and activation, changed assignment and policy, and a failed worker.
9. **Merge → evidence.** `consolidation_review.py:53–110,180–310` binds ordered pair, actor, login, department, survivor, review state, family, links, access, cleanup, publication and projections. Both Django signature stages accept age 900 and reject 901 seconds in controlled-time tests with renewed reauthentication. Expired reauthentication is tested separately. The final transaction locks sources, family and live login and recomputes before mutation. `decisions._family_projection_events` serves both preview and merge. `identities.py:286–384` rejects competing active personnel, invalidates family credentials, transfers links, preserves original declaration UUIDs, recalculates cleanup and audits. Individual purposes align by definition, revision and publication window, including historical withdrawals. Tests distinguish refusal and withdrawal.
10. **Disable → sessions and pending work.** Activation uses a reviewed transition, never automatic publishing. The activation and access tests verify revocation, terminal pending invitations, unchanged evidence and no revival of old links after re-enabling. The worklist and authorized evidence remain available. Draft writes and delivery require active policy. An already invoked provider cannot be recalled.
11. **Successor → tablet.** [PM-10](privacy-consent-domain.md#pm-10-consent-compliant-publications-and-fail-forward) and [tablet API](tablet-api.md) preserve Known-Good delivery while jobs are pending or fail. The server tests obtained signed manifests and installation grants, checked old downloads through failure and then new empty personnel and both phonebook datasets, superseded downloads denied and old grants revoked. Restriction in the server's live operational gate precedes tablet replacement. Offline caches need a subsequent device sync. Provisioning and assignment boundaries stay with the existing installation contract. No candidate [cryptographic profile](FireDash_Cryptographic_Architecture.md) was assumed. No Fake-iPad or native Swift execution.

## Browser, privacy and dependencies

**Source and HTTP.** Searches in overview, matching, candidates and pickers use POST including pagination. Safe links carry statuses or record references. Reviewed markup uses 300 ms text triggers, immediate selects, replacement synchronization and stable search controls. The sensitive shell opts out of HTMX history. No push URL, application script or browser storage call was found in the reviewed privacy templates. Logging review covered sensitive request handling, redaction and the technical audit fields on queue and merge. This is not a capture of browser, proxy or provider logs.

`report_transfer/security.py:335–374` sets private no-store, frame denial, nosniff, default denial, self styles/images/forms, no base or frame ancestors. Only marked authenticated declaration HTML including validation redisplay adds a single SHA-384 script hash matching local SRI. Public entry, Magic Link, ordinary member and report pages retain default script denial. Privacy uses no-referrer, reports strict-origin. No inline or eval allowance or new connection permission. The local [inventory](frontend-inventory.json) pins Alpine CSP 3.17.6 and Vue shared/reactivity 3.5.41. SHA-256 of csp.min.js equals `4f1fac7f289fcd8ef4d00f8d0d99a002afe0bcc98c8807bc585b0992bf7fc892`. Admin preview uses the existing standard Alpine 3.14.3 only. `builder_views.preview` renders synthetic member values through the shared partial without a real presentation or submission form. No browser runtime is needed to issue a normal member POST. Server validation still decides all outcomes.

**Parser and runtime.** The tests parse rendered HTML and inspect directives. No independent Alpine expression evaluation in this review. No supported Chromium/Chrome/Firefox binary, Playwright browser cache, Python Playwright/Selenium or Node Playwright/Puppeteer found. No installation attempted. Browser console, storage, network and actual interactions are **NOT RUN**.

**Browser protocol — BLOCKED locally.** Repeat administration and member cases at 1440 × 900, 1024 × 768 and 768 × 1024, plus member cases at 390 × 844 and 320 CSS pixels wide. Record build, browser/version, viewport, case, status and sanitized discrepancy separately for each run.

- Tab forward/back, activate by keyboard, inspect focus, active navigation, logout and wrap with long Unicode text. Only table containers should scroll horizontally. Check stacked comparisons and access to older grants.
- Delay responses while typing, reset and immediately type, select station/metric, paginate, clear or confirm in another tab. Verify focus, last criteria and signed selection. Check reload/back, failed HTMX and disabled JS, no personal URL, HTMX snapshot or revived draft.
- Check sticky counts, purpose anchors unobscured, individual collapse/reopen, prior valid answers, long disclosures, summary and submit gating. Refuse personnel after a report grant, verify clearing and count decrement, regrant and require deliberate report choice. Preserve explicit refusal. Repeat combined and report-first blocks, validation redisplay and preview with no submission.
- Block Alpine, then disable JS entirely. Complete real HTML posts, withdrawal confirmation and evidence navigation. Check server rejection of contradictions. Review CSP console, actual requests, cache/history, storage and cookie flags without saving sensitive HAR, credentials or form bodies.

## Run ledger

Local Linux, repository .venv, serial launcher, config.settings.test, fixed guarded .test-tmp, disposable PostgreSQL/PostGIS template, synthetic data and in-memory provider. Bash brace expansion shown. A precedes the new assertions. B includes the first member chain and tablet withdrawal case and repeats the overview budget from A. D reruns the final strengthened cases from A/B plus privacy credential diagnostics. No sum of overlapping selections.

```bash
# A — 154 passed in 99.60 s
firedash-test --tb=no -q -s apps/privacy/tests/test_{overview,invitation_drafts,matching,member_portal}.py

# B — 35 passed in 19.27 s
firedash-test --tb=no -q -s apps/privacy/tests/test_member_portal.py::test_invitation_through_member_withdrawal_in_inventory apps/privacy/tests/test_overview.py::test_stable_pagination_and_bounded_queries apps/publications/tests/test_{privacy_fail_forward,read_path_performance}.py

# C — 843 passed in 309.82 s
firedash-test --tb=no -q apps/privacy/tests/test_{invitations_access,reconciliation,portal_builder,consent_domain,consent_engine,operational_consent,consent_policy,activation,offboarding,retention,recovery_review,policy}.py apps/accounts/tests/test_{authentication_integration,auth_page_security_headers,security_regressions}.py apps/authorization/tests/test_{administrator_lifecycle,system_admin_state}.py apps/portal/tests/test_{navigation,overview,permissions,station_admin_boundaries}.py apps/report_transfer/tests/test_{portal,authorization_audit,deletion,submissions}.py apps/tablets/tests/test_{api,lifecycle,stage21_stale,stage22_lifecycle}.py config/tests/test_migration_baseline.py

# D — 7 passed in 13.89 s
firedash-test --tb=no -q -s apps/privacy/tests/test_member_portal.py::test_invitation_through_member_withdrawal_in_inventory apps/privacy/tests/test_matching.py::test_reviewed_family_merge apps/publications/tests/test_privacy_fail_forward.py::test_known_good_downloads_grants_and_empty_successors apps/publications/tests/test_privacy_fail_forward.py::test_targeted_snapshot_inventory_query_counts_and_timings apps/accounts/tests/test_web_credential_diagnostics.py::test_privacy_bearer_and_session_do_not_reach_diagnostics
```

Local quality checks PASS. Initial line length and optional-type diagnostics in the new tests were resolved without changing existing expectations. Final Ruff formatting covered 659 files and mypy checked 588. Bandit reported zero issues and no skipped files. Django reported zero issues. Run C exercised the disposable catalog, historical upgrades and both `makemigrations --check --dry-run` and `migrate --check` via `test_fresh_baseline_matches_accepted_phase_one_schema`.

```bash
.venv/bin/ruff check . .github/scripts/summarize-pytest.py
.venv/bin/ruff format --check . .github/scripts/summarize-pytest.py
.venv/bin/mypy . .github/scripts/summarize-pytest.py
.venv/bin/bandit -r apps config manage.py deploy/lib/eula{,_acceptance,_modes,_evidence,_evidence_fs,_installer,_artifacts,_status}.py --exclude "*/tests/*,*/migrations/*"
# Local application environment, test settings
.venv/bin/python manage.py check --settings=config.settings.test
.venv/bin/python -m pip check
git diff --check
```

Offline Python hashlib checks matched all five local minified assets to [documented hashes](frontend-dependencies.md) and four installed sidecar static files to the inventory. CSP file version, inventory SHA-256 and middleware SHA-384 matched. The first lookup omitted the sidecar static directory. Rechecking the actual installed static paths succeeded. Upstream archive comparison and live advisory refresh NOT RUN. The complete local suite was not required. Hosted CI and privileged deployment checks NOT RUN.

## Measurements at B

SQL statements and elapsed milliseconds in corresponding fixture order. Single local request samples unless marked median. Includes Django and test instrumentation. No network mail, browser painting, device transfer or production load. Runs A and B supply web results, D supplies publication and tablet timing.

| Path | Fixture sizes | SQL | ms |
|---|---|---|---|
| Overview HTMX POST | 1 / 225 matching people | 19 / 19 | 93.7 / 117.7 |
| Overview full POST | 1 / 225 | 25 / 25 | 240.1 / 155.3 |
| Personnel selection | 1 / 146 | 26 / 26 | 38.8 / 45.3 |
| Bulk planning | 1 / 146 | 32 / 32 | 39.6 / 78.7 |
| Draft filter | 1 / 146 | 34 / 34 | 40.2 / 83.6 |
| Group preview | 1 / 100 / 46 | 41 / 41 / 41 | 50.5 / 92.7 / 68.5 |
| New admissions and queue | 1 / 100 / 46 | 76 / 2155 / 1021 | 68.3 / 1917.0 / 933.5 |
| Phonebook selection | 1 / 1000 of each operational type | 26 / 26 | 38.5 / 48.0 |
| Personnel selection | 1 / 1000 of each | 26 / 26 | 34.2 / 42.4 |
| Bulk / filter / preview | 500 selected of 1000 people plus 1000 contacts, preview 100 | 32 / 34 / 41 | 219.8 / 204.9 / 208.0 |
| Confirm new | 100 of 500 | 2155 | 1988.1 |
| Plan / preview / confirm admitted | 100 | 30 / 40 / 54 | 52.3 / 68.6 / 84.7 |
| Matching default | 1 / 225 / 1000 conflicts against one subject | 22 / 22 / 22 | 123.5 / 178.1 / 444.4 |
| Matching filtered | same | 22 / 22 / 22 | 124.5 / 167.8 / 253.9 |
| Candidate search | same | 18 / 18 / 18 | 27.8 / 28.0 / 30.3 |
| Matching detail | same | 28 / 28 / 28 | 61.3 / 164.7 / 270.8 |
| Comparison | same | 40 / 40 / 40 | 77.3 / 81.1 / 204.7 |
| Consequences | same | 40 / 40 / 40 | 78.3 / 83.1 / 201.6 |
| Member overview | 2 purposes, 1 declaration / 12 purposes, 26 declarations | 19 / 19 | 18.7 / 22.3 |
| Declaration | same | 22 / 22 | 21.7 / 29.5 |
| History | same, 25 max per page | 14 / 14 | 10.9 / 11.4 |
| Station phonebook source | 1 / 1500 entries, five-run median | 7 / 5 | 7.7 / 74.7 |
| Full review inventory comparator | 1501 operational records | 11 | 87.1 |
| Manifest request | three datasets, refusal / withdrawal fixture | 33 / 33 | 16.1 / 14.5 |
| Signed manifest worker | original / empty, withdrawal fixture | 40 / 40 | 17.3 / 17.8 |
| Authorized download response | personnel / station phonebook / department phonebook after failed build, withdrawal | 36 / 36 / 36 | 21.4 / 22.8 / 22.8 |
| New empty response | same order, 200 | 36 / 36 / 36 | 24.0 / 23.7 / 22.6 |
| Superseded response | same order, 404 | 36 / 36 / 36 | 25.3 / 23.9 / 23.0 |

The exact 19-query contract held. The 100-row page cap and selection/planning/filter/preview limits of <45/<60/<55/<65 held. Comparison and consequences also each used 40 queries at 0, 1 and 6 extra purposes including a revised purpose. The counts agree with prior 40-query comparisons and 19/22/14 member measurements. Relative to the earlier pre-optimization 146-person reference of 31/32/39/41 for selection/planning/filter/preview and 4554 for 100 admissions, observed 26/32/34/41 and 2155. These are historical comparators, not controlled timing trials. Department inventory construction, matching evidence, history verification and response size still scale. New admission cost grows by about 21 statements per person for target and owner checks, linking, audit and admission under locks. Existing admitted recipients avoid those writes. No new threshold inferred. Read-path tests separately checked ≤8 queries at 4/50/400 station scopes and exactly 3 for the 400-scope summary. They do not print individual times. The tablet worker used one installation and one inventory read. Download timing ends at response creation.

## Practical Alpha protocol

All rows are **NOT RUN**. Only the operator may later proceed after independent review, disposition of findings, full green Hosted CI and authorized joint Alpha deployment. Use the existing isolated Proxmox environment, synthetic linked/unlinked records, controlled official test mailboxes, an authorized test administrator and the existing Fake-iPad installation. Record tested revision, environment, UTC time, role, browser/viewport, outcome, sanitized evidence and deviations per step. No tokens, link URLs, headers, message bodies, identities, addresses, payloads or credentials in notes.

**Mail hold point.** Follow [Brevo controls](operations.md#brevo-privacy-checks-for-member-mail). Verify actual account, plan and shared-account impact, shortest approved retention, “Never store previews” saved and reopened, prior previews separately, restricted logs/webhooks/exports. Confirm open/click tracking and rewriting with provider. Anonymous tracking still records events. If required controls are unavailable, hold mail or use an already approved SMTP configuration. Inspect raw mail privately for original HTTPS destinations, redirects and pixels without copying links or logging secrets. Record control outcomes only.

| Step | Precondition and operator action | Expected observable outcome | Required safe evidence and local reference | Status |
|---|---|---|---|---|
| 1 | Fresh authorized login, enabled test department. Open Einladungen. | Empty draft, all sources visible. | Starting counts, role and browser. A01/A03 | NOT RUN |
| 2 | Synthetic personnel, contacts, manual and CSV inputs ready. Add each. | Four origins, duplicates reviewed, no admission or queue. | Counts by source and unchanged business totals. A03/A05 | NOT RUN |
| 3 | One missing address. Enter controlled official address. | Ready if eligible, operational address unchanged. | Before/after readiness and unchanged source check. A03 | NOT RUN |
| 4 | Include a conflict and duplicate. Review evidence, deliberately resolve where justified, reselect. | No name merge, correct links only, unresolved rows held. | Case counts, audit action names and resulting row count. A05/A09/A10 | NOT RUN |
| 5 | Ready subset available. Open Versand prüfen. | Exact group ≤100, remaining counts, version, sender, text, general URL, one checkbox. | Group totals and version, URL type only. A04/A06 | NOT RUN |
| 6 | Mail checks passed, addresses verified. Confirm once. | One batch committed and queued, held rows remain. | Queue delta and audit count, no repeat. A06–A08 | NOT RUN |
| 7 | Worker running. Inspect controlled inbox and raw invitation privately. | Actual receipt separately from provider acceptance, no personal bearer link. | Receipt time, outcome and privacy control checks. A08 | NOT RUN |
| 8 | Follow general entry, request Magic Link. | Neutral response, one access mail to eligible mailbox. | Receipt time and destination/tracking checks only. A11 | NOT RUN |
| 9 | Open link, deliberately activate by POST. | Correct department, member tabs and logout. Link cannot be redeemed twice. | Session and replay outcomes. A01/A11/A14 | NOT RUN |
| 10 | Separate personnel/report and other purpose configured. Exercise dependency, grant personnel, refuse another purpose and submit. | Deliberate valid answers persist once. Confirmation mail actually received with correct applicable information. | Status totals, provider and mailbox times, attachment checks only. A11/A12 | NOT RUN |
| 11 | New declaration present. Inspect Meine Nachweise and Datenschutz. | Verified original time/version and TXT, JSON denied. | Format/status and digest agreement. A13 | NOT RUN |
| 12 | Administrator signs in separately. Review inventory, attention and authorized processing. | One coherent row, refusal answered, no implied commander role, privacy separate from badge. | Metric and operational eligibility deltas. A02/A11 | NOT RUN |
| 13 | Linked permitted record in authorized scope. Observe current clean publication and initial sync. | Permitted data only, active Known-Good generation. | Scope type, version and aggregate counts. A15 | NOT RUN |
| 14 | Current personnel grant available. Confirm withdrawal. | New evidence, immediate operational restriction and cleanup/invalidation, confirmation mail checked. Prior generation may remain current until activation. | Access denial, job and mail outcomes. A11/A13/A15 | NOT RUN |
| 15 | Current successor built. Sync existing Fake-iPad, including last-record removal. | Higher active version, removed data absent even for empty replacement, old download/grant denied. | Versions, counts and denial status. A15. Swift still separate. | NOT RUN |
| 16 | Earlier evidence retained. Reopen history as member and authorized administrator. | Original information, timestamp, owner and digest unchanged. Withdrawal separate. Admin TXT/JSON retained. | Equality and format checks, no exported contents. A13 | NOT RUN |

## Documentation and change boundary

[Acceptance](acceptance.md#integrated-privacy-management-alpha-acceptance) and the administrator guide distinguish preparation, admission, queue, provider acceptance, actual receipt, access, decision, effective permission, linking and consolidation. The approved horizontal navigation exception, open worklist, neutral missing links, direct scan, separate survivor review, sticky progress, completion gating, older grants, explicit personnel prerequisite and interactive preview are consistent with the active contracts. Practical mailbox and tablet proof cannot be inferred from those documents.

Only this report and three regression files changed. `apps/privacy/tests/test_member_portal.py` joins selection, admission, simulated mail, public access, signed declaration, confirmation delivery, metrics, withdrawal and immutable prior evidence. `apps/privacy/tests/test_matching.py` compares the reviewed operational result with the surviving event and original declaration in both directions. `apps/publications/tests/test_privacy_fail_forward.py` retains refusal and adds prior grant plus withdrawal, nonempty original checks and request timing. No production, template, runtime, CSS, schema, dependency, CI or historical PRD edits. No Git writes, remote calls to GitHub, external delivery, infrastructure operations or deployment. All changes remain uncommitted.

## PRIVACY-16.5.1 follow-up

Local corrections against `55003ea394daf792d879f6c68adabaf3bed430dc`. The findings, measurements and matrix above describe the original review.

- **F01 · A04/A14**. The pickers previously offered only selection clearing. **Filter zurücksetzen** clears all four controls on activation and requests page one. The server ignores old filter and page values while checking the original revision and signed choices. **Auswahl aufheben** retains its separate meaning. `test_selection_filter_reset` passed for both sources with 102 records, ordinary POST and HTMX, including carried, checked and unchecked choices, rejected stale or tampered input, unchanged draft and exact subsequent addition.
- **F02 · A11/A12/A14**. Invalid declarations previously lacked a combined error list. The server now lists distinct messages per field with links to editable controls and numbered purpose fieldsets. General errors appear once. Local feedback remains. `test_declaration_error_summary`, `test_report_first_separate_and_combined` and the builder preview checks passed, including equal escaped titles, rejected report consent without persistence, successful correction and absence of the summary in preview.

Local automated runs passed (106 in 82.70 s and an overlapping 8 in 16.08 s). Each picker reset used 26 SQL statements for full HTML and 25 for a fragment. Overview HTMX retained 19 at both 1 and 225 matches.

**Browser BLOCKED** for both findings. No supported local browser or automation runtime was available. With synthetic records, check both pickers across pages, hide and uncheck choices, delay live requests, reset repeatedly and type immediately. Verify focus, final criteria, results and exact selected records. Follow every summary link by keyboard on a long invalid declaration, check sticky progress clearance and correct the errors. Repeat both workflows without JavaScript.

Independent source review and Hosted CI for both changes are pending. Practical Alpha remains NOT RUN. A12, A14 and integrated acceptance remain open.

## PRIVACY-16.5.2 follow-up

**F03 · Low · A04/A14.** At `86f1d403689c924cb46fc28f641553143684f2d9`, HTMX could refresh results while missing Alpine left the filters unchanged. A subsequent bulk action could therefore take only the old subset. Hosted CI #365 and independent F02 acceptance apply to that earlier baseline.

Reset now posts the original form through native navigation. Django renders all four defaults and page one together, preserving signed choices and revision. HTMX remains on live filters and individual non-reset actions. Reset is disabled alongside the selection fieldset during requests to prevent omission of checked controls. A pending debounce cannot change a submitted navigation payload or update the new document.

Local HTTP and markup checks passed for both sources (2 in 11.19 s, included in the separate 66-test draft suite in 50.64 s). Filtering to one of 102, resetting and adding all produced 103 draft recipients including one existing manual entry. Each reset used 26 SQL statements for full HTML and 25 for a directly requested fragment.

**Browser BLOCKED.** Repeat with both libraries, each alone and neither. Filter by name and station, carry selections across pages, uncheck one, reset from page two and verify defaults, count, bulk membership and independent clearing. With HTMX, delay requests, reset during debounce and after controls re-enable, repeat reset and type immediately on return. Check focus and late responses. Independent review and Hosted CI for this change remain pending. Alpha NOT RUN. A12, A14 and overall acceptance remain open.

## PRIVACY-16.5.3 follow-up

**F04 · Medium · A04/A14.** At `3fc5bb0bfb5b9a2d66a6e82a13cd005e2c0c61b4`, a pending search timer could start an HTMX request that replaced a later explicit picker request, including selection clearing or a draft mutation.

Only automatic search (300 ms) and select changes use HTMX now. All buttons use native POST, including pagination. A timer may still fire in the old document, but cannot replace the navigation through HTMX synchronization or change its submitted choices. During live requests HTMX disables the selection fieldset, reset and the first submitter (Filtern, also the Enter default) together so disabled choices cannot be omitted. Search stays editable. F01 and F03 retain signed selections, revision and Alpine-independent reset. F02 member validation is unchanged.

Both local HTTP and markup cases passed in 10.86 s, including live fragments followed by page selection with changed search text and carried choices. The overlapping draft suite passed 66 tests in 47.88 s. Both sources retained 26 SQL statements per native reset and 25 per directly requested fragment.

**Browser BLOCKED.** With both libraries, each alone and neither, check both pickers, reset and immediate new input, pagination and exact draft membership. With HTMX, type then immediately clear, select the displayed page, paginate or add. Delay, replace and fail live requests. Check Enter, disabled controls, recovery and focus. Independent review and Hosted CI for this change are pending. Alpha NOT RUN. A12, A14 and overall acceptance remain open.
