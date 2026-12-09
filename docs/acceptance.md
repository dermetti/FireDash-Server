<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Production-like acceptance checklist

This checklist records evidence still required before an environment is called
production-ready. A source implementation is not itself acceptance evidence.

| Area | Required evidence |
| --- | --- |
| Installer convergence | Run the installer twice; confirm units, files, and symlinks converge. |
| HTTPS and health | `nginx -t`, reload through the approved process, and HTTPS `/health/` check. |
| Application Health API | Use the [monitoring acceptance checks](#application-health-monitoring) with synthetic credentials. |
| PostgreSQL | Deployment verifier confirms PostGIS, separated roles, constraints, and audit immutability. |
| Credentials | Verifier proves web cannot read KEK/private signing key; delivery/build can, maintenance cannot. |
| PDF boundary | Upload/sanitise an allowed fixture and confirm broker/sandbox limits and private paths. |
| Publication pipeline | Source edits coalesce; nightly 00:05 build auto-publishes a current result; failure preserves known-good data. |
| Manual publication | Build & publish now and bulk expedite wake the socket after commit without web systemd privilege. |
| Delivery latency | Request a changed manifest and confirm delivery service handles `202`/ready transition inside client retry expectations. |
| Maintenance | Verify manifest retention and stale artifact cleanup without private publication credentials. |
| Tablet lifecycle | Exercise adoption, ordinary lease threshold behavior, inactive empty-manifest sync, stale auto-recovery, revoke/lost/retire. |
| Manifest/download | Verify ETag/304, protected range transfer, cryptographic ETag preservation, signature, HPKE unwrap, and AES-GCM verification. |
| Authorisation isolation | Confirm cross-department/station access is denied for portal and tablet paths. |
| Role-based administration | As Department, Station, and System Administrator, verify only valid navigation/destinations are available; confirm Overview is attention-first, the top-bar count matches distinct actionable problems, and an empty attention state is quiet and positive. |
| Administrator lifecycle | Suspend, reinstate, and revoke both administrator scopes; prove suspended/revoked accounts lose access and the last effective Department Administrator cannot be removed. |
| Imports and canonical publication state | Exercise Station/Vehicle and Personnel import review, ambiguous/missing station rejection, atomic failure, and one dirty/publication scope per affected canonical scope. |
| Vehicle retirement recovery | Retire a Vehicle with an assigned Tablet; confirm explicit unassigned attention, preserved Tablet/install history, revoked former distribution, and supported reassignment to an active same-department Vehicle. |
| Publication recovery | Verify rollback, active deletion with a safe predecessor, rejection without one or during conflicting live work, retention protection under the configured READY-rank or strict policy, terminal snapshot purge, and post-commit artifact cleanup. |
| Backup/restore | Verify a backup and complete an isolated restore drill. |
| Swift interoperability | Perform the required iOS/Swift HPKE, signature, manifest, and artifact interoperability test. |

Automated tests and the deployment verifier support these checks; they do not
replace environment-specific operator evidence. Record results in the release
process rather than retroactively marking this checklist complete.

## Application Health monitoring

- On a fresh host verify API 404, the protected directory mode, and unchanged
  liveness and readiness. Verify an existing token survives a repeated update.
- In System Settings exercise MFA reauthentication, generation, copy and Done,
  renewal, stale confirmation and revocation as system administrator. Check
  keyboard focus, feedback and narrow-screen layout down to about 375 px.
- With controlled downtime in an isolated environment, verify a valid token
  returns structured critical JSON during a PostgreSQL outage. Verify invalid
  and revoked tokens, and browser cookies without a token, are rejected.
- Validate the per-peer and global rate limits from multiple controlled client
  addresses, normalized route variants, HTTPS-only access and JSON 429 responses.
  Verify a second monitoring request is refused while the first evaluates, and
  that ordinary traffic remains serviceable. Exercise disconnect or timeout with
  an evaluation still running to confirm the upstream guard remains effective.
- Verify canonical logs and audit events omit synthetic credential values.
  Confirm an isolated replacement-host restore starts disabled and requires
  a newly provisioned monitoring token.

## Beta exact-SHA gate

Create and push the final candidate commit, deploy that exact SHA with the
release entrypoint, and record the SHA alongside the verifier output. Do not
perform beta acceptance from an uncommitted tree. Complete the role-based
administration checks above for a Department Administrator, Station
Administrator, and System Administrator, then complete the Tablet lifecycle
exercise (including stale recovery and terminal-state denial) with a real or
fake-iPad client as appropriate.

## Fake-iPad beta exercises

Run these only against the intended authorized beta/LXC environment. The fake client is
an independent verifier: it never changes compatibility policy, tablet state,
invitations, or signing keys. In Windows PowerShell, set the server and the
human-created invitation token(s), then use a dedicated local state directory:

```powershell
$Server = "https://firedash.example.org"
$AdoptionToken = "<human-created-adoption-token>"
$State = ".firedash-fake-ipad-beta"
python .\tools\fake_ipad.py adopt --server $Server --token $AdoptionToken --state-dir $State --app-version 1.0.0 --app-build 10
python .\tools\fake_ipad.py verify --state-dir $State
python .\tools\fake_ipad.py check-in --state-dir $State
python .\tools\fake_ipad.py refresh --state-dir $State
python .\tools\fake_ipad.py status --state-dir $State
```

For app-version policy, a system administrator first sets the `/api/v1`
minimum to `1.2.0`. The first command must report 426 with
`client_update_required`; it must not purge the local state. The next command
reports the new version/build before the server evaluates the restriction:

```powershell
python .\tools\fake_ipad.py check-in --state-dir $State --app-version 1.0.0 --app-build 10
python .\tools\fake_ipad.py check-in --state-dir $State --app-version 1.2.0 --app-build 25
python .\tools\fake_ipad.py check-in --state-dir $State --telemetry version-only
python .\tools\fake_ipad.py check-in --state-dir $State --telemetry none
```

The system administrator must reset the policy to unrestricted after this
exercise. Completion-recovery and terminal-state exercises require separate
human-created invitations/state changes; the client does not manufacture them:

```powershell
$RecoveryToken = "<human-created-adoption-token>"
python .\tools\fake_ipad.py adopt --server $Server --token $RecoveryToken --state-dir ".firedash-fake-ipad-lost-adoption" --app-version 1.2.0 --app-build 25 --simulate-lost-completion-response

# Human replaces or revokes this installation first; status must be allowed and all probes denied.
python .\tools\fake_ipad.py terminal-matrix --state-dir $State
```

For ordinary unchanged state and a complete encrypted artifact path:

```powershell
python .\tools\fake_ipad.py update-check --state-dir $State --expect-unchanged station_personnel
python .\tools\fake_ipad.py download --state-dir $State
```

The deployed public-key ring retains historical keys. During a human key
rotation, use the root-only two-phase helper and the fake client verifies both
exact versions without substituting the active key:

```powershell
python .\tools\fake_ipad.py signing-key 1 --state-dir $State
python .\tools\fake_ipad.py verify --state-dir $State
# On the LXC as root: prepare v2, verify both keys while v1 stays active,
# then activate v2. Do not rotate the publication KEK.
# sudo bash /srv/firedash/current/deploy/rotate-publication-signing-key prepare --version 2
# sudo bash /srv/firedash/current/deploy/rotate-publication-signing-key activate --version 2
python .\tools\fake_ipad.py signing-key 1 --state-dir $State
python .\tools\fake_ipad.py signing-key 2 --state-dir $State
python .\tools\fake_ipad.py verify --state-dir $State
```

The deterministic complete-manifest fixture is checked in at
`apps/publications/tests/fixtures/complete_manifest_contract.json` and is
verified by both the server fixture test and the fake-iPad client test using
the live canonicalisation and Ed25519 verification paths.

## Report Transfer beta acceptance

This is required human/environment evidence, not a completed checklist. Existing
functional tests cover the scenarios linked in the
[feature guide](report-transfer.md#compatibility-and-focused-verification).
Historical test results do not certify this candidate SHA. No tests or operational
acceptance were executed during this documentation consolidation. Record the
candidate SHA, environment, operator, time and outcome for each release check.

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
- [ ] Browser: confirm current compact ordered overview, separate detail action
  and collapsed PDF/JPEG list; detail shows dynamic fields, client/server times
  and gallery. For five synthetic reports with three JPEGs each, inspect every
  PDF and all 15 original JPEG downloads, stable distinct filenames and previews.
  Confirm safe headers/cookies and no token paths in deployed logs/telemetry.
- [ ] Access denial: anonymous/foreign report and attachment UUIDs fail; mailbox,
  policy and explicit installation/tablet/department revocations stop access.
  Ordinary lease expiry/STALE and station reassignment preserve issued grants.
  Used-token two-step revoke stops that generation; replacement invalidates old
  sessions and an old token cannot revoke the replacement. Tablet revoke is safe
  to repeat. Expired members disappear and direct download fails while live
  members remain available.
- [ ] Retention: HTML/previews and interrupted/prefetch requests do not mark a
  download. Complete explicit PDF/JPEG handoff shortens to the earliest 48-hour
  deadline within seven days; retries never extend it. In an isolated fixture,
  verify receipt recovery, failed unlink retry, orphan sweep and effective denial
  before deletion. Record actual five-minute timer execution and purge evidence.
- [ ] Native Debian/LXC: isolated helper tests plus standard exact-SHA installer
  convergence/final verifier prove actual systemd credential mounts, namespace
  probe, private spool modes, denied worker/Nginx access, expiry unit schedule
  and key preservation. Windows/Git Bash fixtures do not prove these boundaries.
  Verify protected credential backup restoration and external snapshot exclusions;
  provider mail delivery is a separate check, not part of deployment verification.

Use an authorized disposable installation and test mailbox for Fake iPad:

```powershell
python -m tools.fake_ipad report-test storm --recipient-personnel-id <test-IC-UUID> --server https://test.example --state-dir C:\private\test-ipad --json
python -m tools.fake_ipad report-test link --recipient-personnel-id <test-IC-UUID> --server https://test.example --state-dir C:\private\test-ipad --json
```

These are state-writing examples, and `link` can send real email; do not run
against production. Use the existing adopted private state root. For lost-response
recovery, `status`, exact `retry`, saved transfer request UUIDs and explicit
`revoke`, see [Fake iPad usage](report-transfer.md#compatibility-and-focused-verification).
Run cleanup acceptance only in the authorized isolated environment; no live
cleanup is part of this documentation task.

## Document Generation v2 acceptance

These checks require human-controlled deployment/live evidence for the exact
candidate, not historical local test counts. Actual applied migration state is
unknown from the repository. Review server/client release order and the
[upgrade inventory and rollback precautions](deployment.md#publication-policy-and-document-schema-upgrades)
before separately authorizing any upgrade or cleanup. Preserve the existing
ACTIVE Fake iPad installation, P-256 key, credentials and verification history;
do not adopt again, reset or delete its private state root for this exercise.

- [ ] In the approved maintenance window, verify forward migration state, generic
  tables/readiness guards, quiesced/restarted workers and the exact-SHA deployment
  verifier. Backups and private pre-removal legacy-artifact inventory are reviewed.
- [ ] Build fresh complete schema-2 Fire Plans, KLGV (when enabled), Department
  Files and Station Files. Verify `document-manifest-v2`, generic generation URLs,
  complete frozen metadata and READY installation-specific grants. Empty complete
  snapshots also activate correctly; no schema-1 document fallback is used.
- [ ] Run `python -m tools.fake_ipad verify --state-dir <existing-private-state-root>`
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

## Publication and Explorer beta acceptance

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
### Department Administrator station libraries (E.12.1-F10)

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

### Personnel station assignments (E.12.1-F11)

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

### Personnel detail and report recipients (E.12.1-F11.1)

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

### Station Administrator Tablet Management (E.12.1-F12)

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

## Remaining beta preparation

Environment evidence remains required for real Swift/tablet, mailbox/browser,
native Debian/LXC systemd/credential/sandbox boundaries, backup restoration and
production-like acceptance. Record candidate SHA and evidence; do not infer
production success from repository tests or migration files. Complete an
independent security assessment, EULA/privacy/legal review and installer polishing.
Installer B.1 implements managed HTTP-01 and provider-independent DNS lifecycle paths and retains
manual TLS. Source implementation and mocked tests do not establish operational
acceptance. Logging modes are implemented; remaining TLS evidence is below.


## Installer B TLS acceptance (pending)

- [ ] Reviewed candidate separately committed/pushed; full GitHub CI passes,
  including retained deploy security tests and native Nginx routing tests.
- [ ] Disposable Debian 13/systemd: fresh public HTTP-01 bootstrap, real staging
  issuance and unattended staging renewal with correct A/AAAA and firewall rules.
- [ ] Disposable CGNAT/no-inbound environment: fresh dns-multi staging issuance with disposable Netcup/provider credentials,
  adoption of an existing staging lineage, unattended renewal and convergence.
- [ ] Validate actual Certbot/plugin version, standard live/archive symlinks,
  sandbox access to private credentials, scheduler conflict checks and shared lock.
- [ ] Exercise DNS/network/rate-limit/challenge failure, invalid pair, expiry,
  Nginx failure, broken hook, interruption and retry without application writes,
  Gunicorn restart, credential changes or unrelated certificate changes.
- [ ] After separate authorization, validate the existing Proxmox installation
  with DNS-01 retained; preserve accounts, credentials, certificate paths and keys.
  This is not authorization to deploy during local implementation.

Follow the [Installer B workflow](installer-b-tls.md); never use production ACME
or live Netcup credentials in automated tests. A security audit follows successful
separately authorized Installer B deployment and DNS-01 validation.

## Installer B.1 acceptance gates

Local mock success is not ACME acceptance. Before beta release, require reviewed
full GitHub CI, native Debian 13 ownership/symlink/locking/Nginx/systemd tests,
pinned Certbot/dns-multi installation, actual staging issuance and unattended
systemd renewal with disposable DNS credentials, failure/retry, native Netcup
adoption without production material changes, and a second real staging provider
when credentials are available. Record any unavailable credential cases as pending.

When opting into TLS backups, require a narrowly scoped encrypted
TLS/ACME/account/credential snapshot and an isolated restore drill. B.2 supplies
the dedicated TLS backup boundary; application backup alone does not cover this
state. Optional backup acceptance remains
blocked until the encrypted restore drill is demonstrated. Preserve all earlier
deployment-security gates and application data/cryptographic selectors. See
[B.1 report](installer-b-validation.md) and [operator workflows](installer-b-tls.md).


## Installer B.2 TLS recovery and optional backups

Managed TLS works independently of backups. Operators may opt into the dedicated
root-only encrypted TLS backup service/timer with a restricted HTTPS Restic
repository and protected backup provenance. Missing or failed optional coverage
is reported as a nonfatal warning, never a certificate deployment gate.
Application backup sources, database grants and retention remain unchanged.
See [TLS recovery and isolated restore](tls-recovery.md) for provisioning,
protected inventory, journal behavior, retries and replacement-host instructions.
Monitor failed renewal units. When backups are configured, separately monitor
backup failures and the 48-hour coverage freshness warning.
Keep repository access/encryption secrets in an independent recovery store.

Never delete an unresolved recovery journal to bypass an error. Complete pair
validation and successful Nginx reload are required before journal cleanup.
Before certificate lifecycle acceptance, demonstrate real root metadata/symlinks,
lock/reload interruption and staging renewal failure/retry on disposable Debian 13.
Accept optional backups separately with an encrypted isolated restore drill.
Unit-test success is not evidence of a real restore or staging renewal.
