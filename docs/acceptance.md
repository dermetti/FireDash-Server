<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Acceptance guide

Choose checks for the capability under review. Keep the complete
[CI gate](development.md#ci-release-gates-and-isolation) intact. Start in
an isolated environment with synthetic data. Use controlled recipients and
check [mail privacy](operations.md#brevo-privacy-checks-for-member-mail)
before sending. Record only sanitized observations outside this guide.
Exclude credentials, access URLs, message bodies, form data and sensitive
network captures. Record browser, viewport and device versions where relevant.

- [Server and database](#candidate-release-and-database) · [Native deployment](#native-deployment-security) · [PDF capacity](#pdf-processing-and-workload-capacity)
- [Tablet lifecycle](#tablet-lifecycle-and-signed-delivery) · [Fake iPad](#fake-ipad-app-updates) · [Feedback](#fake-ipad-feedback-acceptance) · [Reports](#report-transfer-acceptance)
- [Administration](#administration-publication-and-imports) · [Explorer](#publication-and-explorer-acceptance) · [Privacy](#privacy-management) · [Mail](#transactional-email)
- [Certificates](#certificate-lifecycle) · [Recovery](#recovery-exercises) · [Cryptography](#cryptographic-interoperability-and-transport)

Record the exact reviewed candidate SHA, environment, verification stage,
operator, date, and outcome in release evidence. Reuse this checklist for each
candidate. Deferred items stay open. Perform state-changing exercises only
with authorization and disposable fixtures unless a check explicitly requires
separately approved operator validation.

| Stage | Evidence |
| --- | --- |
| Implementation | Source, current contracts and reviewed migrations identify the implemented capability. |
| Local verification | Report checks run, results and any environment skips or limits. |
| Hosted CI | All mandatory jobs must pass for the exact committed candidate. Review advisory results separately. |
| Native environment verification | Exercise installed Linux components, permissions, service identities, actual timers and provider integration. |
| Operator acceptance | Record approved human workflows, restore drills and real client or provider outcomes. |
| Deferred acceptance | Record the open requirement, missing evidence and dependency for completion. |

## Candidate release and database

- [ ] Independent review of the exact committed candidate and green
  [hosted CI](development.md#ci-release-gates-and-isolation), including slow
  workloads, native upstream GET/POST routing, ingress admission/rate tests,
  PDF package compatibility and kernel descriptor tests, ownership/symlink
  checks, and root-capable signing-key tests where required.
- [ ] Run the disposable [PostgreSQL role regression](../deploy/tests/test_database_privileges.sh),
  full extraction and listing checks, and runtime migrate check. Validate the
  accepted migration graph, approved forward extensions, and fresh vs.
  accepted-upgrade catalog/dump equivalence on PostgreSQL 17/PostGIS. Keep
  production-schema and runtime permissions intact.
- [ ] Confirm `/api/v1/docs/` returns 404 in every profile. Verify the public
  schema in development and tests, a production 404 for `/api/v1/schema/`
  and [offline validation](development.md#local-tests-and-quality-checks).
  Check rejection of HTML-only API requests and authorized sync on a real
  iPad, including manifest refresh, protected dataset and document downloads and 304s.
- [ ] On disposable Debian 13 LXC/KVM verify static directory permissions before upgrade and
  after reboot. Confirm an unexpected static mount at 0700 aborts without
  changing either directory, ownership or content. Verify trusted fresh and
  repeat installs converge to 0711/0755 and replaced tmpfiles rules leave
  those modes alone.
- [ ] Verify mount detection on disposable Debian 13, Proxmox LXC and KVM with
  dedicated parent storage and unrelated namespace attachments. Confirm
  static and pending mounts fail with sanitized diagnostics. Verify bootstrap
  provisions pristine hosts and stops before apt with legacy or partial
  state and missing prerequisites. Check legal preview and a pinned retry
  after prerequisite repair, including the older bootstrap limitation.
- [ ] Exercise [static activation](deployment.md#static-asset-activation) on a
  fresh host and a stale upgrade, interrupted retry and compatible rollback.
  Confirm the active environment lacks sidecar, both retired namespaces are
  absent from origin delivery, and admin, GIS, vendor and portal assets remain.
  Verify the frontend digest and both [inventory exposure classes](frontend-dependencies.md#maintained-inventory) in monitoring.
- [ ] Verify full constrained hosted development coverage, complete the [monitoring operator checklist](dependency-security.md#operator-checklist) and review all actionable findings and coverage gaps.
- [ ] Publish completed CI advisory evidence and review native Debian 13 amd64
  hash install, imports and `pip check`, actual installed dependency inventory,
  ACME environment and bundled JavaScript. Apply the
  [dependency review policy](production-dependencies.md#release-advisory-review).
- [ ] Complete independent security and installer review. Check EULA, privacy
  and legal requirements and reconcile retained transfer, audit and
  personnel data with the approved policies.

## Native deployment security

- [ ] Fresh Debian 13 amd64 install and repeat convergence at the reviewed SHA.
  Verify packaged default-site reconciliation, FireDash as the sole
  default on intended IPv4/IPv6 listeners, intended firewall and SSH exposure,
  `nginx -t`, HTTPS `/health/`, real timer execution, and the final verifier.
- [ ] Exercise interrupted build, pre-switch migration/deployment failures and
  post-switch health failure. Check the previous link and successful SHA
  tracking, stopped writers during maintenance, and retry convergence. Verify
  timers and sockets, including the build wake and PDF broker sockets, actual
  maintenance failure reporting, disabled legacy workers and the owner-role
  tablet credential index migration.
- [ ] Inspect active service fragments and effective properties, including
  rejected unsafe drop-ins and the optional absent legacy PDF path. Confirm
  service credential separation, supported namespace inspection, protected
  release ownership, and negative access for web, publication and maintenance
  identities. Check `/var/lib/fire-backend` remains root-owned mode 0711 after
  activation and reboot/tmpfiles. In disposable fixtures prove service users
  cannot rename sibling directories while permitted child paths remain writable.
- [ ] Verify ordinary and systemd-activated Gunicorn use only the protected
  `fire_backend:www-data 0660` Unix socket. Confirm unrelated users cannot
  connect. Exercise both IP families with spoofed and absent forwarded headers,
  malformed or missing Unix provenance and both account/IP lockouts. Confirm
  Nginx admission, 413/429 and ordinary unthrottled tablet sync behavior.
- [ ] With disposable setup and report credentials, verify valid setup, MFA,
  Origin/Referer CSRF paths, expiry/reuse rejection, HTTP redirects, unknown
  Host/SNI, early malformed requests, oversized inputs and upstream failures.
  Inspect effective Nginx configuration and all default/global/site,
  Gunicorn, app, diagnostic-mail and external observability paths for bearer
  leakage. Preserve sanitized error and request-ID visibility. Review swap and
  core-dump exposure and the [historical role conflicts](security.md#trust-boundaries).
- [ ] Open disposable setup, privacy and report links in separate tabs with
  JavaScript disabled. Check immediate token-free addresses, native form POST,
  expiry and reopening, used-report cancellation and generation-specific
  revocation. With JavaScript enabled, close the administrator setup modal
  and exercise Back/Forward after MFA, monitoring and tablet invitation
  displays. Check HTMX storage, the DOM and network for restored secrets or
  repeated creation requests. Verify QR and manual adoption with an existing app.
- [ ] Complete a protected application/database backup and isolated restore
  drill with matching credentials and files. Review external report spool
  exclusions and replacement-host monitoring-token provisioning.

## PDF processing and workload capacity

- [ ] Rehearse the controlled legacy-to-unified PDF upgrade during maintenance
  without administrative uploads. Verify the intended filesystem
  layout and installed PDF packages on the actual Debian/systemd/LXC host.
- [ ] Run the deployment verifier's `verify_library_pdf_sanitizer` operation
  as `fire_backend` with the real broker and isolated worker. Confirm benign,
  non-PDF, malformed, encrypted, prohibited name-only actions and repairable
  cross-references in strict/recovery modes. Check policy readability, root-owned
  helpers, distro package imports, deterministic sanitized output and cleanup.
- [ ] Test live service identity, real kernel descriptor protections, time and
  cgroup limits, private network, read-only quarantined input and writable job
  output. Confirm the worker cannot reach application credentials,
  configuration, release, accepted sources, publications or report spool.
  Exercise Fire Plans, KLGV and File Library upload/publication. Confirm that
  positive member rejection can produce partial acceptance and that timeout or
  ambiguous worker/output failure aborts preview with no canonical promotion.
  Verify private accepted storage, publication-worker read-only access and
  reconciliation of aged orphans while an upload is in progress.
- [ ] Use representative large synthetic imports and report exports to measure
  concurrent Nginx buffering/temp-space use, worker memory and host capacity.
  Check spool budget/free-space monitoring and real expiry timer behavior.

## Application Health monitoring

- [ ] On a fresh host verify API 404, the protected directory mode, and unchanged
  liveness and readiness. Verify an existing token survives a repeated update.
- [ ] In System Settings exercise MFA reauthentication, generation, copy and Done,
  renewal, stale confirmation and revocation as system administrator. Check
  keyboard focus, feedback and narrow-screen layout down to about 375 px.
- [ ] With controlled downtime in an isolated environment, verify a valid token
  returns structured critical JSON during a PostgreSQL outage. Verify invalid
  and revoked tokens, and browser cookies without a token, are rejected.
- [ ] Validate the per-peer and global rate limits from multiple controlled client
  addresses, normalized route variants, HTTPS-only access and JSON 429 responses.
  Verify a second monitoring request is refused while the first evaluates, and
  that ordinary traffic remains serviceable. Exercise disconnect or timeout with
  an evaluation still running to confirm the upstream guard remains effective.
- [ ] Verify canonical logs and audit events omit synthetic credential values.
  Confirm an isolated replacement-host restore starts disabled and requires
  a newly provisioned monitoring token.

## Tablet lifecycle and signed delivery

- [ ] Check normal adoption and [lost completion recovery](#fake-ipad-app-updates).
  Verify the lease renewal threshold, inactive empty sync, STALE recovery,
  loss, revocation and retirement. After replacement or
  revocation, status remains callable and protected terminal probes are denied.
- [ ] With an adopted Fake iPad, run `verify`, `check-in`, `refresh`, and
  `status` against its private state root. Check `update-check --expect-unchanged
  station_personnel` and `download`. Confirm ETag/304, protected range delivery,
  cryptographic ETags, manifest readiness/retry latency and cross-tenant denial.
- [ ] Temporarily set the minimum test app version to 1.2.0. Confirm version
  1.0.0 gets 426 `client_update_required` without purging state. Confirm 1.2.0
  with a current build is evaluated before restriction. Exercise empty/no-body,
  version-only and no telemetry check-ins. Reset policy after the exercise.
- [ ] Use the [signing-key rotation runbook](operations.md#publication-signing-key-rotation).
  Verify both exact public-key versions while the old key is active, then check
  old and new artifacts/complete manifests after activation. Keep the existing KEK.
  Use the [complete manifest fixture](../apps/publications/tests/fixtures/complete_manifest_contract.json)
  for deterministic interoperability regression.
- [ ] Independently verify real Swift adoption, grants, signature, manifest and
  artifact interoperability, including offline verification and recovery.

## Administration, publication and imports

- [ ] At narrow widths, landscape height and increased zoom, check long edit
  dialogs and upload errors in both themes. Reach the final field, Close,
  Cancel and Save by keyboard. Check focus return, retry and single submission.
  Verify the static coordinate link opens separately and leaves edits intact.
- [ ] Search both settings pages in English and German. Check role-specific
  results, no matches, clearing, retained edits and visible validation errors.
  Confirm filtering sends no requests and all authorized forms work without JS.

- [ ] Verify Department, Station and System Administrator navigation/scope,
  consistent general Attention totals across pages and the quiet empty state.
  Test suspend/reinstate/revoke for department and station roles,
  unauthorized and cross-tenant access, and last-effective-admin protection.
- [ ] Check the numeric general badge after full loads,
  native fallback and history restore. Check live filters and modal validation.
  With member access enabled, verify one Department Overview **Datenschutz**
  group with individual links and counts. Check wrapping and keyboard access,
  including informational transfers alongside warnings. Privacy alone leaves
  the control neutral and hides the all-clear. Clear both lists to see it.
  Disable member access and verify that the dashboard hides privacy items.
- [ ] Deactivate a stale Tablet. Check that management retains its health,
  unassigned attention remains independent and only ACTIVE assets warn for
  stale installations. Reactivate, then restore healthy check-in. Verify the
  warning returns and clears. Check lost warnings independently.
- [ ] Exercise Station/Vehicle and Personnel preview and confirmation, missing
  and ambiguous station rejection, atomic failure, and one dirty/publication
  scope per affected canonical scope.
- [ ] Retire a vehicle with an assigned tablet. Confirm unassigned attention,
  historical identity, revoked former distribution, and supported active
  same-department reassignment.
- [ ] Verify coalesced source edits, nightly 00:05 build and auto-publication,
  known-good preservation on failure, and after-commit socket wake for manual
  and bulk expedite without web systemd privilege.
- [ ] Check publication recovery, credential-free maintenance, manifest retention
  and stale artifact cleanup. Verify safe predecessor selection, conflicting
  work refusal, terminal snapshot purge and post-commit artifact cleanup.

## Report Transfer acceptance

- [ ] Real tablet/Swift: independently construct ReportDocument v1 and exact
  RSA-OAEP-256/A256GCM JSON/JPEG JWE; verify limits, scope, hashes, matching IDs,
  201 acceptance, exact 200 retry after a lost response, status and 409 conflict.
  Preserve existing adoption/HPKE/signature/publication interoperability checks.
- [ ] Queue and snapshot: offline finalized packages survive restart; pending or
  unconfirmed reports block access issuance. Confirm READY, request access for
  the app-authenticated IC, and recover a lost transfer response with the saved
  UUID without another send. Later reports enter only a new intentional snapshot.
- [ ] Synthetic test mailbox: same-department active commander eligibility and a
  valid, permitted address allow delivery. Foreign, inactive and ineligible
  personnel, missing or invalid addresses, and disallowed domains fail. One neutral mail arrives without
  report attachments. Scanner GET leaves the token unused; explicit CSRF POST
  redeems once. Reuse/60-minute expiry fails; active sessions honor 30-minute idle.
- [ ] Browser: leave an administrator sign-in form open, redeem a disposable
  Report Portal link in another tab in the same browser, then submit the stale
  form. Confirm the FireDash 403 and its recovery instructions. Follow the
  administrator sign-in link, verify it issues a GET without resubmitting
  credentials, then complete sign-in and MFA. On a rejected Report Portal form,
  verify the error page links to the report overview and gives instructions for
  regaining access when the portal session has ended. Check the page layout,
  keyboard focus, and response cache and security headers through the HTTPS proxy.
- [ ] Browser: check compact ordered overview cards, the collapsed JPEG list only
  for reports with photos, full dynamic detail, client/server times and the
  gallery. Verify no Report Transfer PDF action or endpoint. For five synthetic
  reports with three JPEGs each, inspect all 15 original downloads, stable
  filenames and previews. Confirm CSP, no-store, secure cookies and redacted logs.
- [ ] Browser: use current Chrome, Edge, Firefox, Safari and mobile Safari. Check
  narrow layouts, long titles/filenames and visible keyboard focus. Verify one
  **Bericht geschrieben** link per report in overview and detail. Use the
  standalone confirmation with scripts disabled. Verify GET and **Abbrechen**
  leave content accessible, confirmed POST removes exactly one report, success appears only
  after physical deletion, and Back cannot fetch the deleted report or images.
  Record observed handling of already-rendered history separately.
- [ ] Browser: verify the header's single **Abmelden** action revokes that
  grant across its sessions without changing report availability for a new
  grant or changing deadlines. Verify consumed-link cancellation is safe and
  the confirmed revocation still works without a portal session. Check the
  shared cards for an invalid Magic Link, unavailable session and unavailable
  report with other available reports. Verify **Zugang beendet** appears once
  after confirmed logout or revocation and a direct visit does not show success.
- [ ] Access denial: anonymous/foreign report and attachment UUIDs fail; mailbox,
  policy and explicit installation/tablet/department revocations stop access.
  Ordinary lease expiry/STALE and station reassignment preserve issued grants.
  Used-token two-step revoke stops that generation; replacement invalidates old
  sessions and an old token cannot revoke the replacement. Tablet revoke is safe
  to repeat. Expired members disappear and direct download fails while live
  members remain available.
- [ ] Retention: deny access at 48 hours from acceptance and honor an earlier
  legacy deadline. Views, JPEGs, transfers and retries leave both retention clocks
  unchanged. Verify exact terminal replay, conflict, pruning after 96 hours,
  retained audit, interruption/failure recovery, orphan sweep and the five-minute
  production-unit purge in an isolated fixture.
- [ ] Empty snapshots: last-report completion or expiry reaches the neutral page
  and ends the session. A valid unconsumed link can reach the same page. Expired
  and revoked links still fail. A new zero-report request returns 409
  `no_reports_available`, sends no mail and leaves prior grants and request replay
  intact. Later uploads never enter the old snapshot.
- [ ] Swift: confirm the app accepts configuration without
  `retention_after_download_hours` in standalone configuration and signed
  manifests, deletes local content immediately after validated HTTP 201 or exact
  HTTP 200 acceptance, and handles terminal EXPIRED and post-horizon 404. The
  local lifetime for unsent reports requires a separate owner decision and
  device verification.
- [ ] On disposable Debian 13 amd64, run the isolated helper checks and
  verify the exact-SHA installation and repeat convergence. Inspect systemd
  credential mounts, the namespace probe, private spool modes, denied worker
  and Nginx access, expiry scheduling and key preservation. Require actual service-identity and mount-namespace evidence.
  Verify protected credential backup restoration and external snapshot exclusions;
  provider mail delivery is a separate check, not part of deployment verification.

Use the [Fake iPad report commands](report-transfer.md#compatibility-and-focused-verification)
with private adopted state and an authorized disposable mailbox.

## Fake iPad app updates

Run from the Linux checkout. These commands create an installation, change
reported app identity and can renew authorization and replace local data.
Set the shell variables before use. Protect the state directory like a device
credential. Use a private state directory (`$STATE`) and an authorized disposable test
origin (`$ORIGIN`). The versions below are synthetic. Adopt once with a fresh
directory and enter the invitation token at the prompt. For an existing
installation, skip adoption and reuse its state directory. Use an active,
assigned tablet with compatible versions and a valid lease for refresh.

```bash
.venv/bin/python -m tools.fake_ipad adopt --server "$ORIGIN" --state-dir "$STATE" --app-version 1.0.0 --app-build 57
.venv/bin/python -m tools.fake_ipad check-in --state-dir "$STATE" --app-version 1.0.10 --app-build 68
.venv/bin/python -m tools.fake_ipad check-in --state-dir "$STATE"
.venv/bin/python -m tools.fake_ipad refresh --state-dir "$STATE" --app-build 69 --telemetry configured
.venv/bin/python -m tools.fake_ipad check-in --state-dir "$STATE" --telemetry none
.venv/bin/python -m tools.fake_ipad check-in --state-dir "$STATE" --telemetry version-only
.venv/bin/python -m tools.fake_ipad check-in --state-dir "$STATE" --app-version 1.0.11 --clear-app-build
```

App identity persists across commands. Supply version and build together
when changing version, or explicitly clear the previous build with
`--clear-app-build`. The repeated check-in should leave history unchanged.
Refresh reports the build-only change and performs conditional synchronization.
Both commands send bodyless POSTs and default to `configured`. For one contact,
`none` simulates an older client without version headers and `version-only`
omits the build. Neither mode clears local identity. The server retains a
known build when the reported version is unchanged.

For a separate lost-response exercise use a disposable test tablet, a new
invitation and a fresh private directory `RECOVERY_STATE`. This simulates
loss after successful adoption. The client must repeat the exact proof for
the same installation and receive a fresh credential. No second invitation
is used for the replay.

```bash
.venv/bin/python -m tools.fake_ipad adopt --server "$ORIGIN" --state-dir "$RECOVERY_STATE" --app-version 1.0.11 --simulate-lost-completion-response
```

For the original tablet entitled to `station_personnel`, establish a verified baseline.
Keep publications unchanged between verification and the comparison. A pending
manifest needs time for worker processing before the checks can complete.

```bash
.venv/bin/python -m tools.fake_ipad status --state-dir "$STATE"
.venv/bin/python -m tools.fake_ipad configuration --state-dir "$STATE"
.venv/bin/python -m tools.fake_ipad download --state-dir "$STATE" --dataset station_personnel
.venv/bin/python -m tools.fake_ipad verify --state-dir "$STATE"
.venv/bin/python -m tools.fake_ipad update-check --state-dir "$STATE" --expect-unchanged station_personnel
```

## Fake iPad feedback acceptance

Use an authorized test installation with a current vehicle assignment and
private adopted state. Use synthetic text only. Command arguments can appear
in shell history and process listings. Sending creates a real ticket and may
notify department administrators. No recipient is needed.

```bash
.venv/bin/python -m tools.fake_ipad feedback-test send --state-dir "$STATE" \
  --subject "TEST Plan" --description "Synthetische Rückmeldung" --images 3
# Set SID to the returned submission_id, distinct from ticket_id.
.venv/bin/python -m tools.fake_ipad feedback-test status --state-dir "$STATE" --submission-id "$SID"
.venv/bin/python -m tools.fake_ipad feedback-test retry --state-dir "$STATE" --submission-id "$SID"
```

- [ ] Set `STATE` to the adopted state directory. Expect HTTP 201 and both UUIDs.
  Verify three generated images on the ticket. Repeat with `--images 0` for text only.
- [ ] Expect HTTP 200 and the original ticket UUID on status and replay.
  Verify one ticket per submission. Deleted tickets may return only an acknowledgement.
- [ ] After a timeout, check status using the reported submission UUID before
  retrying. A new send creates a new submission. For controlled replay only,
  this tool keeps the encrypted body even after acknowledgement. Retry is
  limited to the original installation and HTTPS origin for less than 24 hours.
  The next feedback command removes expired files. Local device reset also
  clears them. See the [feedback contract](feedback.md) for production behavior.

### Ticket and device checks

- [ ] Exercise simultaneous retries and quota pressure. Verify one ticket and
  one job per eligible recipient. Test altered bodies, wrong JWE purpose,
  malformed images, another installation and a foreign department.
- [ ] On a device verify the notice, preview removal, metadata stripping,
  cancellation, timeout recovery and local expiry. Check no plaintext history.
- [ ] Check denial for station, system and foreign accounts including direct
  image links. Try assignment, permission loss and stale updates in two tabs.
  Check mail failure and ensure audit and notifications omit ticket content.
- [ ] Use **Feedback und Tickets** in Department System Settings to review
  storage and confirm shorter retention. Check reopening, filters, pagination
  and read-only overview on mobile and desktop.
- [ ] In isolation delete a ticket, verify image denial, quota release and
  neutral replay. Check cleanup at the deadline, concurrent reopening,
  rollback on failure and retry. Restore a pre-deletion snapshot with rotated
  keys. Verify due cleanup and suppression of restored jobs before release.

## Document Generation v2 acceptance

Review the [upgrade inventory and rollback precautions](deployment.md#publication-policy-and-document-schema-upgrades).
Preserve the existing ACTIVE Fake iPad installation, P-256 key, credentials
and verification history. Use its private state root for verification.

- [ ] In the approved maintenance window, verify forward migration state, generic
  tables/readiness guards, quiesced/restarted workers and the exact-SHA deployment
  verifier. Backups and private pre-removal legacy-artifact inventory are reviewed.
- [ ] Build fresh complete schema-2 Fire Plans, KLGV (when enabled), Department
  Files and Station Files. Verify `document-manifest-v2`, generic generation URLs,
  complete frozen metadata and READY installation-specific grants. Empty complete
  snapshots also activate correctly; no schema-1 document fallback is used.
- [ ] Run `.venv/bin/python -m tools.fake_ipad verify --state-dir "$STATE"`
  from the canonical workspace only after authorizing live verification. Verify
  complete/generation Ed25519 signatures with exact retained key versions, HPKE
  binding/unwrap, AES-KW, ciphertext lengths/hashes, AES-GCM and sanitized PDF
  hashes/membership. Counts come from current signed data; no fixed historical
  Fire Plan count is contractual.
- [ ] Exercise metadata-only reuse, retained ciphertext identity checks, missing
  or tampered bytes, unsupported optional/required datasets and schema handling,
  empty generations, local space failure and atomic activation. Preserve prior
  complete data on failure. Cached/reused snapshots are reported separately from
  new downloads. Document plaintext stays in memory; `--save-plaintext` applies
  only to the tool's JSON/GeoJSON behavior.
- [ ] Verify complete tablet manifest 202 problem JSON versus empty generation
  202 with `Retry-After: 5`; generation manifests have no 304 contract. Ciphertext
  304 reuse requires bytes verified for size/hash during that run. Test current
  scope authorization for retained URLs and denial after revoke, lease expiry,
  station reassignment and cross-tenant identity substitution.
- [ ] Real Swift/tablet independently verifies the same protocol, cache binding,
  complete snapshot activation, original PDF rendering and recovery. Fake iPad
  success is not Swift interoperability or a complete iPad UI acceptance result.

## Publication and Explorer acceptance

- [ ] As authorized System/Department admins, inspect shared detail
  status/actions/history, Rebuild confirmation, disabled/conflicting work and
  stale duplicate refusal. Rebuild only one chosen scope; old content stays
  authoritative until success. Check the Station-admin parent publication panel
  without granting access to department Publications. Keep incomplete legacy history non-restorable
  without rewriting or deleting it merely for acceptance.
- [ ] In disposable owner-approved data, exercise complete/empty restore, strict
  rejection of incomplete generations, active deletion with a safe predecessor
  and refusal without one. Review both retention policies with the read-only
  audit; actual flag activation/destructive cleanup requires separate approval.

### Department Administrator station libraries

Use disposable acceptance data with two active stations in the department, an
inactive or retired station, a station in a different department, and a synthetic
PDF.

- [ ] From Department File Management, choose **Choose station…**. Focus the search
  field to see results. Search by short code, select a row and check the announced
  station. Open it with **Open station library**. Confirm that the station name,
  short code and scope match the selection.
- [ ] In File Explorer, create a folder, upload a synthetic PDF, preview it,
  rename and move it, replace it, and download the replacement. Exercise folder
  navigation, search, sort, pagination, quota feedback and a failed upload.
  Perform two separate confirmed deletions, including a recursive deletion.
  Confirm the Explorer remains in the same station and management controls still
  work. Cancel a deletion and verify that the contents are retained.
- [ ] Return to the station's File Management page. Verify library rename, quota,
  and the station publication panel. Use **Publish Now** when permitted and
  verify the request in the owning Department Publications page. Choose another
  station, verify its scope, and use **Back to Department Files** from both a
  station File Management page and the station Explorer.
- [ ] Open two authorized station libraries in separate tabs. Open one from a
  direct or bookmarked URL, and open the other via the Station Data Hub or the
  active Station detail. Confirm each tab retains its own station. Cancel station
  switching and confirm the current page and focus are restored.
- [ ] Use keyboard arrows and Enter to select a result, Escape to close results,
  and Tab to reach **Open station library**. Verify that empty searches show
  **No matching active stations.** and that editing a selected result clears
  the choice and disables submission. Try a double submit and verify that it
  produces one navigation. Check the dialog and both navigation rows in light
  and dark themes and at a narrow viewport without horizontal overflow.
- [ ] Disable JavaScript. From the standalone selector, search for a station
  beyond the initial result limit, choose it with the native select and open its
  files. Use **Cancel** and **Back to Department Files** and verify their destinations.
- [ ] As a Station Administrator, verify normal own-station controls and try
  direct URLs for another station and the department library. Confirm that both
  are denied and that the department return and switching controls are absent.
  As the Department Administrator, verify that foreign and inactive stations are
  unavailable and that the retired station's historical Explorer requires recent
  reauthentication and allows preview and download only.

### Personnel station assignments

Use disposable acceptance data with an active person, three active stations
in one department, a configured department timezone, and a Station
Administrator for one station. Sign in as a Department Administrator first.

1. Open a person from **Personnel**. Check their personnel number and the
   home station name and short code. Follow **Back to Personnel** once to
   verify the canonical destination.
2. Open **Transfer**, check the person and current home station, select a new
   station, and submit. Verify that detail refreshes, the new home is current,
   and the success alert reports scheduled personnel updates.
3. Return to **Personnel**. Filter by the new home station and find the
   person. Filter by the old home station and confirm they are absent.
   Check that search and pagination still work with the filter.
4. Open **Add assignment**, choose the third station, enter a future local
   expiry and an optional reason, and save.
5. Verify the home station remains the same. Return to the list and check the
   temporary assignment count.
6. On detail, compare the expiry with the entered date and time and the
   configured timezone.
7. Reopen **Add assignment** and verify the current receiving station is
   unavailable. Submit a form for that station left open in a second tab
   before the first save, and verify the conflict is reported.
8. Open **End assignment**, verify the station and expiry, and confirm.
   Check that the selected temporary assignment disappears from the current
   list while the home remains current.
9. Verify detail shows current assignments and omits the assignment history
   section. Confirm the old home, ended temporary record and expired fixture
   are retained in the disposable database.
10. Sign in as a Station Administrator. Verify their Personnel list retains
    its scoped columns and detail omits assignment management/history.
    Open each copied dialog URL directly and verify access is denied.
11. As Department Administrator, submit a past or DST-ambiguous expiry and
    verify field feedback and retained input. Cancel a dialog and verify
    focus returns to its opener. Use Tab, Enter, and Escape to operate the
    dialog and keyboard-select a station. Repeat in light and dark themes.
12. Disable JavaScript and repeat opening, validating, cancelling, and
    submitting the standalone assignment forms.

### Personnel detail and report recipients

Use synthetic personnel and addresses. Keep this browser check local to the
administrative UI with no report submission or mail send.

1. As a Department Administrator, verify **Data**, **Station Assignments**,
   **Commander**, and **Lifecycle** share the same width, with no horizontal
   overflow at a narrow viewport. Check both light and dark themes.
2. Open **Grant eligibility**. Cancel and verify the badge stays unchanged.
   Confirm the action, reload and verify the **Commander eligible** badge.
   Repeat for **Remove eligibility** and verify the saved ineligible state.
3. In **Edit Data**, add, change and clear an address. Verify the form prefills
   a saved address and preserves entered values when validation fails. Create
   a person with email and leave their initial eligibility unchecked.
4. Check report delivery statuses for configured, missing, invalid stored
   and disallowed addresses, as well as ineligible and offboarded personnel.
   Confirm grant, remove and regrant update delivery status while retaining
   the stored email address.
5. Sign in as a Station Administrator. Verify their scoped eligibility badge
   and permitted grant/remove actions. Confirm the detail and dialog omit
   email data, contact editing and domain configuration.
6. Verify assignment history is absent and current assignment and lifecycle
   actions still behave as documented. Exercise keyboard operation, cancelling,
   and opening and submitting the standalone edit and eligibility forms with
   JavaScript disabled.

### Station Administrator Tablet Management

Use synthetic tablet assets in a disposable department with two active
stations. Give the first station two active vehicles and one inactive vehicle.
Prepare an Active tablet with an installation, an Inactive tablet, an unassigned
tablet and a tablet assigned to the second station. Record the synthetic asset
number and installation ID before transferring the Active tablet.

1. As the first station's Station Administrator, open **Devices / Tablets**
   from the sidebar. Check the station name and short code, the scoped summary
   counts, and the same scope after automatic refresh.
2. Search by name and asset number. Filter by asset state, installation and
   vehicle. Check sorting, reset and the filtered empty state. Confirm that
   other-station and unassigned tablets stay out of the results. Check the
   unfiltered empty state with a station that has no assigned tablets.
3. Open an assigned tablet and confirm its vehicle, station, installation
   status, health, last contact and version. Check the neutral state for a
   tablet without an installation. Verify that registration, adoption, other
   lifecycle controls, installation history and API activity are absent.
4. Open **Transfer** from the list and the detail page. Confirm the current
   vehicle and station. Verify that the select starts blank and offers only
   alternative active vehicles in the same station. With only one active
   vehicle in the station, verify the empty message and Cancel.
5. Cancel and verify that the assignment is unchanged. Reopen the dialog,
   select an eligible vehicle, and submit. Confirm the success alert and
   return to the originating filtered list or detail page. Verify the new
   vehicle and the same tablet and installation identities. Repeat with the
   Inactive tablet.
6. Disable JavaScript and repeat opening, cancelling and submitting the
   standalone transfer form.
7. As a Department Administrator, check the department-wide list, filters and
   totals. Register an asset, assign an unassigned tablet, transfer a tablet
   between stations, and check the existing lifecycle controls.
8. Use a keyboard to operate the filters and transfer dialog in light and dark
   themes. Check that the list, detail and transfer form remain usable in a
   narrow viewport.

## Certificate lifecycle

Use [TLS management](tls-management.md). Use disposable staging accounts,
domains and DNS API credentials for integration tests.

- [ ] On disposable Debian 13/systemd, verify manual TLS validation with external
  ownership, fresh public HTTP-01 with correct A/AAAA and firewall, real staging
  issuance, unattended renewal and repeat convergence.
- [ ] Verify pinned Certbot/dns-multi installation, fresh private/CGNAT DNS-01
  staging issuance and renewal with Netcup and a second real provider when
  credentials are available. Exercise adoption of existing staging lineages
  for compatible native and dns-multi plugins. Record unavailable provider
  cases as pending.
- [ ] Verify real root metadata, standard live/archive symlinks, sandbox access
  to private credentials, scheduler conflicts and the shared lock. Exercise
  DNS/network/rate-limit/challenge failure, invalid/expired pair, Nginx validation
  or reload failure, broken hook, interruption and durable recovery/retry.
  Confirm no application writes, Gunicorn restart, credential replacement or
  unrelated certificate change during renewal and recovery.
- [ ] Exercise HTTP-01 hostname migration with compatible clients, trusted-origin
  acknowledgement, stale recovery, dual-domain renewal, interruption recovery
  and safe finalization.
- [ ] Separately authorize native Proxmox DNS-01 adoption validation. Preserve
  existing account, authenticator, paths, credentials and keys. Complete the
  independent security audit after authorized deployment and DNS validation.

## Optional TLS backup

This gate applies when the operator opts in to TLS backups.

- [ ] Verify the restricted separate HTTPS Restic repository and identity,
  independent recovery secrets, approved package provenance and selected
  TLS/ACME/account/credential inventory. Review aliasing and protected paths.
- [ ] Verify real encrypted upload with Debian 13/systemd, timer and freshness
  monitoring, failure/lock contention, and isolated replacement-host restore
  by exact snapshot ID. Confirm recovery-journal handling and staging renewal
  before accepting recovered TLS service.

## Cryptographic interoperability and transport

- [ ] Complete the required client matrix on the native target, including
  default and forced hybrid/classical TLS negotiation, hostname and chain
  validation, resumption/early-data and compatibility checks. Keep SSH
  operational verification independent from the advisory-only installer check.
- [ ] Before approving any successor application protocol, complete the
  [interoperability and approval requirements](FireDash_Cryptographic_Architecture.md#interoperability-and-approval)
  with bidirectional Swift/Python evidence. Record exact protocol, dependencies,
  trust migration, downgrade, mixed-version and recovery decisions separately.

## Privacy management

### Integrated workflow

Use [administrator instructions](administrator-guide.md#department-privacy-administration)
and [policy rules](privacy-consent-domain.md#policy-evaluator). For automated
coverage see `apps/privacy/tests/`, `apps/publications/tests/test_privacy_fail_forward.py`
and `apps/report_transfer/tests/`. HTTP tests cannot establish actual browser
behavior or mailbox delivery.

Record the tested server and Swift revisions, environment, outcomes and any
remaining exceptions. Run the enabled member workflows in an isolated
test configuration with disposable contacts and routed test mail. Keep
production activation blocked until the separate product-owner approval.

1. Publish a test portal, activate it and open an empty draft. Mix linked,
   unlinked, manual and CSV recipients. Complete one missing address in the
   draft and resolve conflicts separately. Check that preparation writes
   neither operational addresses nor admissions.
2. Review one exact group, confirm once and compare queue and audit counts.
   Verify held recipients remain. Distinguish provider acceptance from actual
   receipt. The invitation contains a general portal URL.
3. Request access through the neutral entry page. Confirm the personal link
   once by POST and attempt replay. Check isolation from administrator sessions.
4. Grant personnel consent, refuse another purpose and inspect the confirmation
   attachment. Compare member TXT, administrator exports and dashboard counts.
   Verify the decision alone grants no commander role.
5. Sync a permitted publication. Withdraw consent and check immediate live
   restrictions, cleanup, confirmation and unchanged prior evidence. Simulate
   build failure, then sync the clean successor with the Fake iPad. Check
   removed entries, old download denial and grant revocation.

### Inventory and invitation browser checks

- [ ] Check 1440 × 900,
  1024 × 768 and 768 × 1024 with HTMX and Alpine together, each alone and
  neither. Inspect cards, wrapping, keyboard focus and horizontal overflow.
  Search for a synthetic surname in the overview, reset from a later page with contextual
  filters, change station and immediately search again. Confirm the search
  field and results agree, including with HTMX alone.
- [ ] Switch **Herkunft** while carrying checks across pages. Check linked
  records once, leave unresolved records independent and explicitly uncheck
  one person. Reset filters, then clear selections separately. Press Enter
  and try explicit actions immediately after typing. Delay, replace and fail
  live requests and verify controls recover. Compare actual draft membership,
  counts excluding **Bereits hinzugefügt**, removal, clearing and station
  codes through review. Confirm no delivery without explicit confirmation.
- [ ] At the same sizes inspect both inventory cards, long names, multiple
  station codes, four columns and single badges without page overflow. Check
  visible keyboard focus, delayed search, combined filters, quick counts,
  contextual dashboard links, reset and paging with and without scripts.
  Compare full grants, mixed complete answers and revised open purposes on
  detail. Verify repeat preparation reaches review without automatic sending,
  generic matching links or empty action cards. Check blocked cleanup links.
- [ ] Check privacy navigation on desktop and mobile with keyboard, rapid input,
  history restore and JavaScript disabled. Check all three subsections, active
  detail links, System Settings separation and direct/HTMX role denials.
- [ ] Compare all four counts against filters on linked, unlinked and merged
  records, including refusal, withdrawal, changed purposes and delivery issues.
  Verify POST-only personal search and pagination, no search URLs or HTMX
  snapshots and the 100-row limit. Verify the fragment query budget in the
  overview regression across small and large populations.
- [ ] At 1440 × 900, 1024 × 768 and 768 × 1024 check empty and mixed drafts,
  long station names and addresses, keyboard focus and no page overflow.
  Repeat with scripts disabled. Delay and fail live requests, type then act
  immediately, press Enter, page and reset with hidden selections. Verify
  filtering never edits the draft. Clear while filtered with one click and
  verify the whole list and old preview are gone. Confirm dispatch still
  requires the address checkbox and shows only relevant deferred groups.
- [ ] Check existing linked and outside address conflicts before reauthentication.
  Verify the proposal stays editable, the relevant link works and no final
  confirmation is available. Introduce a conflict after preview and check rollback.
- [ ] Combine all origins, manual entries and CSV. In the picker include a completed
  member alongside a revised unanswered purpose. Test explicit resends.
  Check the open default, deliberate inclusion of answered members and reset. Test BOM CSV
  round-trip, skipped rows, missing addresses, conflict links and removal.
  Check keyboard, mobile, rapid filtering, back navigation and ordinary POST
  fallback. Verify no admission, links, access or attempts before confirmation.
- [ ] Add 146 filtered people and confirm 100 then 46 separately. Check a
  501-person addition leaves the draft unchanged. Confirm that only deliberate
  per-person resends are included and unknown results carry a warning.
- [ ] Select one of two unlinked active personnel records with equal full
  names and different addresses. Repeat the preview with an unrelated ready
  recipient. Confirm only the ready recipient and verify the conflict remains.
  Repeat with a conflict introduced after preview and verify full rollback.
- [ ] Plan from a subject detail page without JavaScript. Change or release
  and reassign the address in another tab. Verify stale submission cannot
  switch identities or admit a replacement. Check explicit resends.
- [ ] Correct a planned person's address. Verify bulk selection leaves the
  old reference stale. Add the person from the updated detail page and check
  that one entry remains in its original position with the new address.
  Verify the previous preview and any obsolete resend approval cannot be used.
- [ ] Delay a draft filter response. Verify an unrelated department source
  edit can finish and the delayed response cannot undo clear, confirmation,
  expiry or logout.
- [ ] Exercise competing tabs, expired reviews, logout, session replacement,
  changed publication, address and authority, queue failure and replay. Verify
  whole-group rollback and preservation of draft entries. Disable the portal
  and check planning and sending are denied while evidence, inventory and
  existing reconciliation remain available.

### Activation and member browser checks

- [ ] Exercise access confirmation, declaration, withdrawal and logout under
  HTTPS in Safari on iPadOS, Firefox and Chromium. Check origin handling
  with no-referrer. Follow every validation summary link on a long form by
  keyboard. Ensure sticky progress leaves errors visible and repeated labels
  reach the correct fields. Repeat with Alpine blocked and scripts disabled.
- [ ] Verify the [Brevo controls](operations.md#brevo-privacy-checks-for-member-mail)
  on the controlled account. Record plan, tracking and rewriting status,
  retention period, disabled previews and controlled mailbox/log inspection
  without storing sensitive content. Anonymous tracking still counts events.
- [ ] Publish plain text containing organization and contacts. Check escaped
  markup, line breaks and legacy documents. Confirm the portal stays off.
  Check missing Impressum, invalid HTTPS, unavailable delivery and damaged
  domains block activation. Verify unrestricted domains and explicit activation
  send no mail. Open and copy the canonical address.
- [ ] Deactivate with sessions and pending invitations. Verify immediate denial,
  terminal invitations, unchanged refusals and withdrawals, and fresh links
  required after reactivation. Check undecided ordinary eligibility and
  grant-only portal transfers. Confirm upgrades preserve activation.
- [ ] Verify Department administration, station and cross-Department denial,
  recent reauthentication, evidence downloads and closed-family archive access.
- [ ] Exercise admission, actual magic-link and confirmation delivery, duplicate
  prevention, and the applicable information attached to each confirmation.
  In a native browser check CSRF rejection, cookie flags, session expiry and
  revocation, referrer policy and evidence caching.
- [ ] Publish a consent revision and verify historical applicability, stale
  form rejection, exact replay, withdrawal and immutable original evidence.
  Confirm expected-consent indicators leave authorization unchanged.
- [ ] On desktop, tablet, 390 × 844 and 320 CSS pixels check the member tabs,
  logout, sticky count, keyboard focus, purpose anchors and validation errors.
  Verify unanswered text opens, answering collapses only that text, and it can
  be reopened. Check valid preselection, progress and incomplete submit gating.
- [ ] Repeat in the saved draft preview. Check separate report grant before
  and after personnel consent, clearing without restoration, retained refusal
  and combined blocks. Confirm no writes or member submission from preview.
- [ ] Disable scripts and repeat the form with valid, contradictory and stale
  answers. Inspect CSP violations, requests and storage with scripts enabled.
  Verify individual, older and complete withdrawals, original and current
  information, paginated history, TXT and denial of direct or mixed member
  JSON requests. Verify authorized administrative JSON still matches its digest.

### Address correction and identity review

- [ ] At desktop and tablet sizes use the keyboard with scripts disabled.
  Verify focus, long addresses and station
  names without horizontal overflow. Start correction from both operational
  details, compare old and new addresses and check empty contacts stay empty.
  Reauthenticate and verify a fresh confirmation is required. Check stale
  reviews fail, old credentials expire and historical evidence stays intact.
- [ ] In Datenabgleich check privacy-only correction and departure, retirement
  address release and recovery of revoked access without mail. Link an
  operational record after preview and verify departure is blocked. Compare
  deleting one contact with permanent departure from either operational area.
- [ ] Check missing-address completion on the draft. Filter by station in
  the unified picker and verify all current codes for people with multiple
  links. Check carried choices, reset and explicit addition.

- [ ] Open each manual candidate type, page through details and return to manual
  mode. Compare ordinary list returns. Check personal and operational stations separately.
- [ ] Search all four operations with and without scripts. Check empty results,
  second pages and linked candidates. Verify search terms stay out of URLs.
- [ ] At 375, 768 and 1280 px check keyboard navigation, long addresses, unequal
  record counts, difference markers and evidence links. Review both survivor
  directions and explicit confirmation. With two active personnel records,
  verify consolidation is blocked and only a current automatic proposal allows rejection.

- [ ] Compare both entry routes, active navigation, return links, operational
  roles, review reasons, independent pagination, evidence and invitation eligibility.
- [ ] Check correction and readmission. Verify current-address release is unavailable.
  Resolve a retained former reservation with reauthentication. Check the current
  address stays intact and completed departure allows reuse without old evidence.
- [ ] Compare live and synthetic forms at 375, 768 and 1280 px. Check bold labels,
  long values, correction, station states, keyboard focus, purpose cards and
  linked Ja/Nein/Antwort fehlt updates including dependent answers. Without
  scripts verify navigation, validation and native submission.

- [ ] In **Manuell vergleichen**, tab between checkboxes and names after filtering.
  Verify selection stays independent. Open protected matching details for linked
  records and privacy details for each unlinked personnel or phonebook record.
- [ ] Compare winter, summer and midnight dates in decisions, withdrawals and evidence with the Department timezone and UTC download.
- [ ] On narrow screens and without scripts, check long email wrapping, fixed station during name correction and submission, and synthetic preview.
- [ ] Try missing and inactive assignments, no station and replacement. Check subsequent locking and rejection after an administrative change.

- [ ] Check the name row, correction button and separate email label with known, missing and invalid names and in preview.
- [ ] Check picker, manual and CSV actions. Open the dialog by keyboard, trigger a policy error, scroll, cancel and reopen. Check focus, fresh fields and backdrop cleanup.
- [ ] Correct an error and add the first recipient. Check count, filters, removal and preview without sending. Repeat without scripts on the full page.
- [ ] Verify **Manuell vergleichen** opens selection and **Automatisch abgleichen** runs only on explicit activation.

- [ ] Submit a prefilled name unchanged. Complete partial and missing names.
  Use **Name korrigieren**, trigger a field error and verify summary navigation,
  warning, new receipt and unchanged earlier evidence.
- [ ] Compare two unlinked records without email. Decide separately, reopen
  under **Entschieden** and link only after verification. Check a spelling
  difference and an earlier unresolved review where names now agree.
- [ ] Filter by one station and verify both stations in a connected case.
  Group four entries into two people. Reject incomplete grouping and stale
  changes. Search and paging alone must leave links untouched.
- [ ] Link one identity to one personnel and two phonebook records. Check one
  row, replace one link and detach another. Verify audit, evidence and
  unrelated links. Add an unlinked record to the invitation draft without
  admitting or sending. Disable the portal and verify only planning is locked
  within this workspace.
- [ ] Compare a proposed pair and a manual pair in both directions. Check
  two active personnel links block consolidation. Verify no preselection,
  a separate consequence review, reauthentication and a deliberate final
  confirmation. Change a decision in another session and verify rejection.
  Confirm refusal precedence, original evidence ownership and replay denial.
- [ ] Compare an individual-purpose grant with a refusal and then a withdrawal.
  Check the winning decision in both survivor directions and after merging.
  Publish a changed purpose and verify the old grant appears only as history.
  Let each signed step expire separately (over 15 minutes), renew authentication
  and verify that the expired step still requires a fresh comparison.
- [ ] Review an unresolved identity conflict, block operational processing
  without deleting the wrong record, then resolve it with explicit ownership.
  Exercise manual and CSV processing and authorized portal transfers.

### Enforcement, retention and tablet verification

- [ ] Withdraw and offboard. Verify immediate processing restrictions,
  failed cleanup visibility and retry, evidence reduction, and fresh
  re-admission without inherited credentials or consent.
- [ ] Exercise current recipient eligibility, address A-to-B-to-A, commander
  and policy changes, permanent report-access revocation and exact replay.
  Verify the 48-hour content and both 96-hour retention limits.
- [ ] Activate clean successors for personnel and both phonebooks, including
  empty datasets. Verify Known-Good delivery before activation and exclusion
  of historical generations after it. Use a compatible iPad build to verify
  schema 1 and 2, full dataset replacement, scope removal, UUID recipient
  selection and legacy local email removal. Interrupt synchronization after
  lease renewal and assess [remaining offline access](privacy-consent-domain.md#consent-compliant-publications-and-fail-forward).
  Verify successful replacement after reconnection.
- [ ] Verify configured retention and actual maintenance for evidence,
  credentials, attempts, import residues, audit metadata and protected
  personnel references.
- [ ] Before production require independent source and security review, green
  hosted CI, compatible device acceptance and deployment, organizational
  and privacy readiness, explicit owner approval and a process for external
  withdrawals. Review mailbox reassignment, offline data and transition risks.

## Recovery exercises

Use the [recovery runbook](operations.md#guided-application-recovery) with
separate recovery credentials on an isolated disposable host. Takeover
replaces data and can restore earlier authorizations.

- [ ] Restore an enabled backup in isolation and verify unchanged state.
  Confirm takeover reports disabled portals, rerunning reports zero and
  Department review and explicit reactivation are required.
- [ ] Configure a disposable encrypted Restic repository. Observe hourly
  combined backup, logical retention, daily prune and stale or partial failure
  alerts. Verify independent TLS and repository credentials remain outside
  the application snapshot.
- [ ] On a representative isolated deployment, restore with the Recovery
  Assistant and verify actual service permissions, credential invalidation,
  suppressed mail, report metadata with absent payloads, and active refusals.
  Interrupt takeover and release. Verify that every
  guarded unit stays held after reboot and that restarting the assistant
  quiesces units left running after abrupt termination without reboot. Exercise
  the interruption boundary during final cleanup and verify normal unit
  activation and reboot after successful release. Confirm a rollback source
  mismatch blocks rollback creation and a credential overlap blocks takeover.
  Restore a validated rollback point, review restored access and loss of
  post-backup changes, and verify controlled public release and HTTPS health.

## Transactional email

- [ ] On an isolated portal publish an information change, a revised purpose
  and a combined change. Compare recipient eligibility and the [notification
  reason](privacy-consent-domain.md#publication-change-notifications) with the
  resulting subject. Check address-change mail during the domain exercise.
- [ ] Use controlled recipients and the [Brevo checks](operations.md#brevo-privacy-checks-for-member-mail).
  Check the configured From identity and all applicable [subjects](transactional-email.md).
  Include managed and separately configured department SMTP where available.
- [ ] In Outlook and raw source compare plain text, HTML, and the decoded
  destination. Check umlauts, paragraphs, escaped markup, redirects, pixels
  and gateway rewriting. Record outcomes without addresses, message source or links.
- [ ] Check that opening each personal link leaves confirmation pending.
  Confirm once, check replay denial and check expiry with a separate unused link.
- [ ] Compare invitation preview and received subject/body. Change the sender
  during a controlled review and verify stale approval cannot queue mail.
  Check both public portal destinations and the original confirmation TXT.
- [ ] Check feedback navigation guidance without links, reporter or submission details.
