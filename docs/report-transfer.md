<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Report Transfer

This is the authoritative feature guide for the supported reporting workflow.
Authenticated tablets submit encrypted ReportDocument JSON and JPEGs; recipients
receive controlled Magic-Link access to the report portal for temporary HTML
viewing and individual JPEG downloads. Recipients can confirm completion to
delete a report early.

[Tablet API](tablet-api.md#encrypted-report-transfer) is authoritative for tablet
request/response contracts. [Configuration](configuration.md#report-transfer),
[deployment](deployment.md#report-transfer-provisioning),
[operations](operations.md#report-transfer-expiry-and-recovery) and
[acceptance](acceptance.md#report-transfer-acceptance) own their respective
operator procedures. Report Transfer has no publication/generation relationship
and never imports reports into canonical reference data.

## ReportDocument v1

The [complete synthetic example](examples/report-document-v1.json) illustrates
presentation structure, not a prescribed incident form. The validator is
[`documents.py`](../apps/report_transfer/documents.py). All members below are
required except the signature reference; unknown members are rejected. Arrays
retain client order. There is no report-type registry or type-specific renderer.

| Object | Structure and bounds |
| --- | --- |
| Document | `report_id` canonical UUID matching the transport; integer `schema_version: 1`; `report_type` (1 to 80 characters, `feedback` is reserved); `title` (1 to 200); `header`, `sections`, `attachments`, `finalization` |
| Header / fields | Ordered arrays of 0 to 100 `{key,label,value}` entries; label 1 to 200 characters; value is typed as below |
| Section | `{key,title,blocks}`; title 1 to 200; at most 50 sections, 50 blocks per section and 200 blocks overall |
| Text block | `{key,kind:"text",text}`; text 0 to 20,000 characters |
| Fields block | `{key,kind:"fields",fields}`; fields follow the header structure |
| Table block | `{key,kind:"table",columns,rows}`; 1 to 8 `{key,label}` columns (label 1 to 80); 0 to 500 rows, each an ordered typed-value array with exactly one cell per column; 4,000 data cells overall |
| Attachment references | `{key,kind:"attachment_refs",attachment_ids}`; 0 to 32 unique included JPEG UUIDs per block |
| Attachment display entry | `{id,title,caption}`; title 1 to 200; caption 0 to 2,000; ordered array of at most 32 unique UUIDs, exactly matching the transport JPEG set |
| Finalization | `{author:{id,display_name},finalized_at}`; author ID 1 to 128 and name 1 to 160 characters; optional `signature_attachment_id` references an included JPEG |

Keys match `[A-Za-z0-9._-]{1,64}`. Sections and blocks share one unique key
namespace per document. Header/fields keys and each table's column keys are
unique within their collections. Attachment references can recur across blocks.
Every JPEG needs display metadata even if no block references it. Paths, URLs,
arbitrary filenames and markup are not attachment metadata.

Typed values are exactly `{type,value}`:

| Type | Value |
| --- | --- |
| `text` | String of 0 to 4,000 characters |
| `integer` | JSON integer with absolute value at most 9,007,199,254,740,991; booleans excluded |
| `decimal` | ASCII decimal string at most 32 characters; optional minus, integer part without leading zeros, optional dot and digits; no exponent or leading plus |
| `boolean` | JSON boolean |
| `date` | Valid `YYYY-MM-DD` |
| `datetime` | Valid `YYYY-MM-DDTHH:MM:SS[.ffffff]` followed by `Z` or a signed `HH:MM` offset; at most 35 characters |

Null and arbitrary nested values are unsupported. Plain text rejects literal
angle brackets and Unicode category C characters except newline/tab. Strings
are escaped on display. Canonical document size is independently limited to
1 MiB, even outside transport validation.

The author, signature reference and `finalized_at` are client declarations.
They neither authenticate a person nor prove a signature. Server acceptance
(`ReportSubmission.created_at`) is a separate server-controlled time. Retention
starts at server acceptance. The app-declared finalization time is display data.
The server records acceptance, not a `report_finalized` audit event.

## JWE and content integrity

The exact envelope/header fields are in the
[submission contract](tablet-api.md#post-apiv1tabletreport-submissions).
The five flattened JWE members use canonical unpadded Base64url.
Limit the encoded `protected` member to 4,096 characters. The protected
header binds submission/report/recipient UUIDs and installation/department/station
scope with `typ: firedash-report+jwe`, `package_version: 1`,
`schema_version: transport-json-v1`, `alg: RSA-OAEP-256`, `enc: A256GCM` and `kid`.
Key identifiers match `[A-Za-z0-9._-]{1,64}` and select dedicated RSA keys of at
least 3072 bits; configuration distributes the active public key as SPKI PEM.

For every new package generate a random 32-byte CEK and 12-byte IV. RSA wrapping
uses OAEP SHA-256, MGF1 SHA-256 and an empty label. AES-256-GCM authenticates the
ASCII bytes of the transmitted `protected` Base64url string as AAD. Separate the
16-byte tag from ciphertext. External AAD, compression, unprotected headers,
alternate algorithms and truncated tags are unsupported.

The decrypted UTF-8 JSON has exactly `report` and `attachments`. `report` has
`data` (Base64url exact UTF-8 ReportDocument bytes), decoded `size`, lowercase
hex `sha256` and `attachment_ids`. Each attachment has `id`, matching `report_id`,
`media_type: image/jpeg`, Base64url exact JPEG `data`, decoded `size` and `sha256`.
All three attachment sets (transport entries, transport references, document
metadata) must match exactly. Empty attachment lists are allowed.
Duplicate JSON keys, non-finite numbers, unknown fields, invalid UUIDs, hashes,
lengths, references or scope fail closed. Pillow verifies and fully decodes each
JPEG, enforcing byte and pixel ceilings plus JPEG start/end markers.

Default limits are 96 MiB encoded request, 1 MiB decoded report, 4 MiB per JPEG,
12 JPEGs and 16,000,000 pixels per image. The aggregate ceiling still applies;
double Base64 expansion matters. See [all limits](configuration.md#report-transfer).
Requests are whole bounded in-memory packages; there is no partial-upload resume.
Deployment must bound concurrency, request duration and total spool capacity.

`payload_digest` is SHA-256 of canonical encrypted-envelope JSON. Separately,
`document_digest` hashes `{profile:"firedash-report-document-sha256-v1",document,
attachments:[{id,sha256}]}`. Hash-wrapper attachments sort lexically by UUID;
document arrays retain order. Canonical bytes use Python-compatible sorted keys,
compact separators, ASCII JSON escaping and no non-finite numbers. Strings are
not Unicode-normalized; decimal strings and timestamps retain their exact
representation. This named FireDash profile is not RFC 8785. Whitespace/object
member order and JPEG transport order do not change the document digest;
document array order, metadata and attachment hashes do. Re-encryption changes
the transport digest and conflicts on replay.

## Tablet lifecycle and identities

The four active routes, without trailing slashes, are:

| Method | Path | Successful result |
| --- | --- | --- |
| POST | `/api/v1/tablet/report-submissions` | 201 new / 200 exact replay: `{submission_id,report_id,state,expires_at}` |
| GET | `/api/v1/tablet/report-submissions/<submission_id>/status` | 200 same metadata; READY or EXPIRED |
| POST | `/api/v1/tablet/report-transfers` | 201 new / 200 replay: `{transfer_id,status}` |
| POST | `/api/v1/tablet/report-transfers/<transfer_id>/revoke` | 200 REVOKED, including repeated revocation |

Bearer authentication proves the installation. Human operator authentication
remains the tablet app's responsibility. All four routes enforce app compatibility
and current active operational authorization, including lease and assignment.
New submissions and transfers require recipient authorization. Exact replay and
technical status require the owning operational installation and return the
stored outcome, including REVOKED or EXPIRED where applicable. Status and
revocation disclose no foreign installation resources (404).

A report identity (`report_id`) and upload attempt identity (`submission_id`)
are unique within an installation. There is no revision/resubmission mechanism
for the same report identity. Finalize immutable content, persist IDs and exact
JWE durably, then upload automatically when connectivity permits. Recover a lost
response using exact replay or status; never regenerate encryption randomness or
IDs for that retry. Conflicting reuse is 409 `idempotency_conflict`. Expired
replay cannot restore content or extend expiry. Upload/replay must still match
the original encrypted station scope; status permits historical stations in the
same installation/department after reassignment.

Access issuance is a separate action, not finalization or upload. Synchronize all
locally finalized reports for the app-authenticated incident commander first.
Pending/failed/unconfirmed uploads block a new request; server-confirmed EXPIRED
history may remain local. The server cannot discover offline-only reports.
Persist a fresh `transfer_request_id` before intentionally requesting a link,
with only `recipient_personnel_id`; no selection list or email is accepted.

The server selects READY, unexpired v1 reports for the installation, department
and recipient, including historical stations. A short installation lock orders
selection with acceptance commits. Ciphertext and document verification runs
outside database locks. The short commit transaction reauthorizes
issuance and locks the still-available, verified submissions while creating
immutable membership. Uploads accepted after selection need a fresh transfer
request. Upload cryptography and document validation also run before the commit
transaction. Default maximum is 20 (effective
clamp 1 to 100); overflow is 409 `too_many_reports`, zero is 409
`no_reports_available`. A zero-report request creates no transfer, sends no mail
and leaves prior grants intact. No silent truncation or damaged-report omission occurs.

A transfer is an access generation, distinct from its reports. A new request UUID
atomically revokes preceding generations for that installation/recipient, including
sessions. Other pairs remain isolated. Replaying the saved UUID recovers the same
outcome without another token/email, refreshed membership or extended validity;
a different recipient conflicts. Validation failures before creation reserve no
request record. Default limits allow three requests per recipient/installation
per rolling minute and ten per installation per rolling hour. Replays do not
count again; revocation is not throttled.

Transfer statuses are PROCESSING, SENT, FAILED, UNKNOWN or REVOKED. FAILED,
UNKNOWN or a crash left PROCESSING never causes an automatic resend. Use a fresh
UUID only for an intentional replacement. Revocation stops grant access without
deleting report contents or extending retention. See the API guide for exact
error bodies/codes: malformed data 400, authorization 403, missing identities 404,
conflict 409, size 413, compatibility 426, rate limit 429, unavailable services 503.

## Recipient and portal access

The recipient must be active with an ACTIVE lifecycle, commander eligible, and
in the installation's department. The operational email must be valid and, when
domain restriction is enabled, match an approved exact domain. Subdomains need
their own approval. The operational consent gate covers direct links, plausible
and persisted unresolved identity relationships, canonical families and reserved
addresses, and pending cleanup. Effective PERSONNEL or REPORT_RECIPIENT refusal
blocks receipt. UNDECIDED permits receipt subject to the [personnel consent rule](privacy-consent-domain.md#operational-consent-and-identity), which requires a
later applicable report grant after a personnel refusal and deliberate
administrative reassignment to commander eligibility. PHONEBOOK and unscoped
decisions alone leave report eligibility unchanged. Privacy Overview uses the
same recipient and consent rules for its report inventory.

The server checks current recipient state at submission, grant issuance,
dispatch, and portal access. Foreign, absent and ineligible personnel IDs
receive sanitized rejection. The server uses persisted contact data even when
the tablet has a cached personnel dataset. A keyed HMAC fingerprint binds the
grant to the normalized address at issuance without storing an address snapshot.
Relevant consent and identity restrictions, loss of eligibility, operational
address change or removal, personnel removal or offboarding, and an excluding
recipient-domain policy permanently revoke affected generations. Explicit
installation revocation or replacement, tablet deactivation, loss or retirement,
and non-operational Department status also revoke affected generations. A
bound browser session becomes unusable through its generation. Restoring an
address (including A→B→A), consent, policy or eligibility cannot restore a
revoked generation. After reauthorization the same personnel UUID can request
a fresh grant for eligible reports. A new personnel UUID has its own reports.

After committing the grant, the server rechecks authorization and uses the
verified department provider for one send attempt. [Transactional email](transactional-email.md) supplies the same
HTTPS access link and one-time login guidance in plain text and HTML.
The message omits report content, recipient name and attachments, and the
recipient display name is generic. Only SENT grants permit login. Provider
acceptance does not establish mailbox delivery. Provider I/O runs after the
authorization and claim transactions. A handoff already authorized can finish
after revocation, with the corresponding link unusable. Fixed sanitized failure
codes avoid logging provider exception text. SMTP/provider verification and egress controls
remain prerequisites; see [configuration](configuration.md#outbound-mail-egress).

The link has 256 random bits; only SHA-256 of its token is stored. It is valid
for exactly 60 minutes from issuance and permits one login. GET
`/reports/access/<token>/` immediately redirects existing links to
`/reports/access/confirm/<operation>/` without consuming, revoking or sending
anything. The matching signed browser cookie expires after ten minutes or at
link expiry, whichever comes first. Reopen the original email link to retry.
Login, revocation and cancellation stay on token-free URLs. The submission
API and Swift wire formats are unchanged.
Redemption requires a CSRF-protected POST to `redeem/` and
atomic consumption. If no selected reports remain, the otherwise authorized
link is consumed and the neutral **Keine Berichte vorhanden** page opens without
establishing a portal session.
A used link cannot log in again; within its original validity it can explicitly
revoke only its own generation via a two-step POST confirmation (`confirm=yes`).
**Abbrechen** returns to the used-link warning without changing access.
That containment action works even if recipient eligibility has since disappeared.
An old consumed token can never revoke a replacement generation. GET requests
and rejected HEAD requests cause no access state changes.

Entering the Report Portal replaces the current browser authentication session,
including any administrator sign-in in another tab. Previously opened
administrator forms may need to be reloaded. If FireDash cannot verify the
request, open a fresh administrator sign-in page from the error page.

Login flushes the current Django session and rotates CSRF. With available
reports it creates a new database session. `ReportPortalSession` binds a session-key hash to the grant with a
30-minute inactivity deadline. Active portal sessions can outlive the link's
60 minutes while reports remain available. There are no general recipient
accounts or administrative rights. **Abmelden** submits a CSRF-protected POST to
`/reports/logout/`. The server reauthorizes the session under the installation
lock and commits revocation of its exact grant and the portal revocation audit
before ending the browser session. All sessions using that grant lose access.
Replacement grants and unrelated grants are unaffected. Revocation does not
delete report content or change retention deadlines. Automatic empty-snapshot
handling ends the session without revoking the grant.

Invalid links and unavailable sessions use a shared access-status page with
instructions to request a new link in the tablet app. Logout and consumed-link
revocation show **Zugang beendet** once after confirmed revocation. A direct
visit to the status endpoint without that server confirmation shows the
unavailable-session state.

Every overview, detail, preview and download rechecks session binding/inactivity,
consumed grant, revocation, current recipient/domain/mailbox policy, historical
installation/department scope, membership and effective expiry. Issued grants
survive ordinary lease expiry, STALE state and station/vehicle reassignment.
Explicit installation revocation/replacement, `revoked_at`, disabled tablet,
INACTIVE/LOST/RETIRED tablet state or inactive department still deny access.
Historical scope is also checked against the authenticated JWE on payload load.
UUID knowledge alone never authorizes access. Expired reports disappear from
lists and direct access fails; remaining available members can still be used.

## Personnel email migration

Migration `personnel.0003_remove_person_email_verification` drops the nullable
verification timestamp and administrator reference. Personnel UUIDs, addresses,
eligibility, assignments, lifecycle state, and historical audit events are
preserved. Existing eligible addresses can authorize delivery under the new
policy immediately after upgrade. Review existing eligible contacts and the
department's domain policy before enabling the upgraded application.

Coordinate the schema migration with the web and worker release. The previous
binaries expect the removed columns. Reversing the schema operation recreates
empty verification columns and cannot recover their values. Recovery to the
previous application and verification state requires a coordinated database
backup restore or a forward fix.

Use the existing **Rebuild** action for active station personnel scopes during
rollout so current tablet datasets reflect the new address rules. Existing
signed artifacts remain immutable, and cached or previously published datasets
cannot authorize Report Transfer on the server.

## Current portal and downloads

The German overview at `/reports/` shows the title, app-declared finalization,
photo count and absolute availability deadline. Entries sort by parsed
timezone-aware finalization instant, then report UUID. Displayed times follow the
active Django timezone. A collapsed **Dateien herunterladen** list appears only
when individual JPEGs exist. Each card offers **Details ansehen** and
**Bericht geschrieben**.

The detail at `/reports/<report_id>/` renders all ordered universal header fields
and text, fields and table sections. It identifies the app-declared author and
finalization separately from server acceptance and displays the report UUID and
document digest. Attachment references are presented in the ordered photo gallery
with title, caption, preview and download. The stored document remains unchanged.
The completion card follows the gallery. The portal exposes HTML reports and
individual image downloads.

The single **Bericht geschrieben** link on each overview card and report detail
page opens a standalone confirmation by GET. Opening it or choosing **Abbrechen**
leaves the report available. The red **Bestätigen** button sends the
CSRF-protected POST for one report after the recipient confirms that the report
and needed attachments have been taken into the fire department's own
documentation system. Confirmation checks the current session, generation, installation,
department, recipient and selected snapshot member. Success appears only after
the stored package has been removed. Other selected reports remain available.
When an authorized snapshot has no available reports, overview, detail and
confirmation navigation end the session and reach the neutral empty page used
for an authorized empty redemption. If physical purge fails, confirmation
returns an explicit failure even when the session has ended. JPEG and preview
requests keep their resource access errors. Later uploads never join an
earlier snapshot. For an unavailable report in an authorized snapshot with
other available reports, the status card gives a link back to the overview.

`.../photos/<attachment_id>/` downloads original validated JPEG bytes and may
include their original image metadata. `.../preview/` creates an in-memory
thumbnail up to 640 by 480, applying EXIF orientation and stripping metadata.
There are no persistent preview files or public report-storage URLs. The stable
ASCII download name is
`report-{title-slug}-foto-{NN}-{photo-slug}-{report-UUID}-{attachment-UUID}.jpg`.
Slugs are bounded to 48/40 characters with `bericht`/`bild` fallbacks. Photo
numbers follow finalized attachment order.

Responses use private/no-store caching, `Referrer-Policy: strict-origin` (no bearer
path), restrictive local-only CSP, frame denial, nosniff and noindex/nofollow/noarchive.
No third-party resources or scripts are loaded. Portal cookies are Secure and
SameSite=Lax even in development; session cookies are HttpOnly. Use HTTPS locally
and preserve normal CSRF/Origin checks. Django/Gunicorn token filters and Nginx
access-route logging suppression protect bearer paths. Additional ingress, WAF,
APM, tracing and mail systems must also exclude token paths, bodies and mail
contents. Review the deployed proxy, not only repository templates.

## Retention and cleanup

A report and its attachments are available for at most 48 hours from initial
successful server acceptance. An existing earlier deadline takes precedence.
Viewing, previews, downloads, link issuance or redemption, and exact upload
retries leave that deadline unchanged. At the deadline the server denies access,
even before scheduled cleanup. Recipient confirmation can end availability
earlier. The server authorizes each JPEG request before returning its response.
An authorized WSGI or ASGI stream can finish after revocation while its known
content deadline still permits sending chunks. Chunk iteration checks that
deadline without querying the database. Newly authorized page responses can
similarly finish rendering after a concurrent revocation. A new request must
pass current authorization. Normal iterator exhaustion establishes server
handoff. Preview, prefetch, and streams interrupted by deadline or disconnect
do not count as completed downloads. Bytes already handed to the transport or
held by the recipient cannot be recalled.

The five-minute `fire-report-expiry.timer` runs `expire_report_submissions` with
the runtime database role and without the report RSA credential. Expiry and
recipient confirmation use the same deletion service. It commits EXPIRED and
removes snapshot membership before attempting to remove the encrypted JWE,
which contains both the report and every attachment. The cutoff clears recipient
and document/key metadata. A pending row retains the spool reference and audit
scope across failures. The service fsyncs the directory after removing
the package and associated journal files. A separate database commit clears
live metadata and records a single append-only `report_transfer.content_purged`
event with the fixed reason `retention_expiry` or `recipient_completed`. Failed
attempts are reported and retried. Missing files are expected on retry after an
unlink followed by process or database failure.

Attachment download receipts are audit recovery journals. A receipt records an
internal submission ID, completion time, download and transfer UUIDs, and file
type. It carries no report data or bearer material and has no retention effect.
Normal iterator exhaustion publishes the receipt before the first completion
database operation. An exclusive Linux flock on the private spool directory
serializes the payload existence check and receipt publication with payload
removal and temporary receipt sweeping. The receipt is published by atomic
rename after file fsync, followed by directory fsync. A worker releases the
filesystem lock before database reconciliation. Where both locks are needed,
the database lock comes first. The PostgreSQL advisory lock still coordinates
spool writes through upload commit and orphan detection. The Department source
lock serializes the final report access mutations with authorization changes.
Short installation, session and submission locks keep redemption single-use,
completion atomic and grant membership stable through commit.

The download audit is deduplicated under a submission row lock and committed
before its journal is removed. If deletion removes the payload first,
completion skips publication and logs a sanitized diagnostic. A process failure
before durable journaling or simultaneous database and spool failure can leave
no recoverable download evidence. Normal iterator exhaustion records server
handoff. Browser receipt and local save cannot be verified by the server.
See [operations](operations.md#report-transfer-expiry-and-recovery).

The completed deletion record is the minimized `ReportSubmission` row, with its
database ID, authorized installation ID, submission/report UUIDs, canonical
encrypted-envelope SHA-256, server acceptance time, effective `expires_at`,
and terminal EXPIRED state. It has no document digest, key version, payload
path, recipient, department or station reference. The same uniqueness constraints
cover live and terminal rows. The cleanup timer removes terminal identities after
96 hours from acceptance once physical deletion is complete. Unsent tablet
retention is separate from server expiry. The app must delete local report content immediately after validating
HTTP 201 or exact HTTP 200 acceptance. After technical record pruning, status
can return 404 and the server can no longer recognize reuse of those identities.
Transfer generations have a separate 96-hour retention window measured from
`issued_at`. Report-Expiry deletes aged generations with their sessions and
obsolete snapshot bindings. This does not delete submissions. Login, session
activity and replay do not extend either deadline. A repeated transfer request
after the window can succeed only as a new request with current authorization
and available reports. Token validity remains 60 minutes.

Recovery revokes every restored generation and invalidates every restored
report session. Interrupted delivery remains unknown and is never resent
automatically. The excluded spool cannot recover report content or receipts.
Restored submissions without payloads are terminal `EXPIRED` replay records
until the original 96-hour deadline.

An exact authorized replay during the window returns EXPIRED without writing
content. Conflicting replay stays rejected. The deletion audit follows existing
audit retention policy independently.

Cleanup can retire logged-out and idle portal bindings. Transfer rows still
support revocation, token use detection, mail throttles, and request idempotency.
See [privacy retention](privacy-consent-domain.md#retention-and-permanent-deletion)
and the [backup policy](operations.md#backup-and-restore) for related records.
The installed daily [staging maintenance service](operations.md#canonical-import-staging)
also runs Django `clearsessions`.

The private spool stores ciphertext outside publication/media/import/accepted
source trees. Exclude it and all report temporary files and receipts from
application backups and infrastructure snapshots. Protected credential backups
retain the report keyring. Rendering requires the original key, while exact
replay uses the retained envelope fingerprint. Plaintext and keys exist
temporarily in process memory. Host swap, core dumps, external telemetry,
browser-held content, downloaded copies and image metadata are separate data
protection concerns. See [upgrade and rollback](deployment.md#report-transfer-retention-upgrade).

## Compatibility and focused verification

Pre-ReportDocument development rows keep blank document hashes/null versions;
migration 0002 neither decrypts nor backfills invented documents/download events.
Exact replay and status use the same retention window, and new portal snapshots
exclude pre-v1 documents. Let old content expire and
submit fresh v1 content with fresh identities. Previously issued grants need no
rewrite. Request IDs reserved under the earlier selection-based contract cannot
be repurposed for recipient-based requests; use a fresh intentional request ID.
The retired `TabletReportDeliveryRequest` table and model remain inert for
migration compatibility.

**These commands change server state and can send mail.** Use only an
authorized disposable installation and mailbox. From the checkout run
`.venv/bin/python -m tools.fake_ipad report-test`
with common `--server` and `--state-dir` flags after the report subcommand:

| Command | Purpose |
| --- | --- |
| `send --recipient-personnel-id UUID` | Persist/encrypt/upload one synthetic report and verify READY |
| `storm --recipient-personnel-id UUID` | Persist five independent synthetic reports with three JPEGs each before sequential upload; no mail |
| `status --submission-id UUID` / `retry --submission-id UUID` | Confirm IDs/status or replay exact durable ciphertext |
| `link --recipient-personnel-id UUID` | Read server status for local records, then intentionally request one email |
| `link --recipient-personnel-id UUID --transfer-request-id UUID` | Recover saved request outcome without a new generation/send |
| `revoke --transfer-id UUID` | Explicitly revoke that installation's grant |

Existing adopted state
and datasets stay intact; the separate owner-protected `report-test/` directory
holds encrypted packages and minimal request/delivery metadata, no plaintext,
CEKs, private report keys, mailboxes, tokens or URLs. Report commands reject identity overrides and `--save-plaintext`.
`retry` displays HTTP 200 and terminal EXPIRED for an exact retained replay.
`link` accepts server-confirmed EXPIRED history and blocks missing, malformed,
failed or uncertain checks. The Fake iPad keeps synthetic ciphertext for
verification. Use a fresh disposable test state when the server's 96-hour
window has passed and old status checks return 404.

Functional coverage is in [Report Transfer tests](../apps/report_transfer/tests/),
[recipient tests](../apps/outbound_mail/tests/test_recipients.py),
[Fake iPad tests](../tools/fake_ipad/test_reports.py), and
[deployment probe tests](../tools/test_report_transfer_deployment.py).
Principal scenarios include exact/lost-response replay, cryptographic tampering,
cross-tenant denial, concurrent snapshot/upload, one-attempt mail, single-use
redemption, replacement and consumed-token races, session revocation, JPEG
downloads and previews, authorized completion, neutral empty snapshots,
interrupted streams, receipt recovery and cleanup retries.
These automated scenarios do not establish real Swift/JWE compatibility, browser
saving, mailbox delivery or native systemd isolation. Follow the concise
[acceptance checklist](acceptance.md#report-transfer-acceptance) and
[development testing safety rules](development.md#test-database-and-scratch-isolation).
