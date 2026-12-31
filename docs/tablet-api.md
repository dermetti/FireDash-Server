# FireDash Tablet API integration contract

This document defines the iOS/tablet protocol, including lifecycle, retries,
headers, canonical bytes and cryptographic verification. Development and test
profiles expose OpenAPI at `/api/v1/schema/`. Production omits this route.
See [development](development.md#local-tests-and-quality-checks) for offline generation and validation.

## API conventions

All operational API paths begin with `/api/v1/` and have **no trailing slash**.
Production uses HTTPS. Send JSON as `Content-Type: application/json`. JSON
success uses `application/json`, problem details use `application/problem+json`
and successful artifact transfers use `application/octet-stream`.
Report Transfer and Feedback application errors can instead return a JSON
object with a `code` member. Handle proxy errors without assuming JSON.

Production uses JSON as the only default DRF renderer. Omitted `Accept`,
`*/*`, JSON and browser preferences allowing JSON select JSON for ordinary
responses. HTML alone and `application/problem+json` alone yield 406 before
authentication. Request JSON even when an error can return problem details.
`?format=json` works. Unsupported `?format=api` and `?format=html` give 404
inside the API. Missing documentation paths instead use normal Django 404
handling. DRF no longer adds `Vary: Accept` to single-renderer views.
Private no-store handling continues.

Both protected download types also negotiate `application/octet-stream`.
On success they deliver binary data even when JSON was negotiated. Clients
can omit `Accept`. Keep validating ETags, empty conditional 304 responses
and problem JSON on applicable failures.

Use lower-case, hyphenated UUID strings. Except where a profile specifies otherwise (notably Base64URL in JWE),
binary fields use strict standard RFC
4648 Base64 (`+` and `/`, with padding): reject URL-safe substitutions,
whitespace, malformed padding, PEM, DER, and JWK wrappers. The opaque
installation credential is URL-safe and must be used verbatim.

Timestamps are ISO 8601/RFC 3339 strings. In normal API data, both `Z` and
`+00:00` represent UTC. Adoption `expires_at` is specifically
canonical UTC with `Z`, is byte-bound into HPKE `info`, and must be preserved
as the exact returned string. Manifest timestamp strings are signed and must
not be normalized before verification.

Authenticated calls use exactly:

```http
Authorization: Bearer <opaque-installation-credential>
```

Never send an installation ID as an authentication selector. The server finds
the credential itself and compares its protected digest.

## Encrypted Report Transfer

The supported reporting workflow uploads an encrypted ReportDocument JSON
package with JPEG attachments, stores the encrypted submission, and emails an
authorized recipient a Magic Link to the report portal for temporary HTML viewing
and individual JPEG downloads.

### `POST /api/v1/tablet/report-submissions`

Send `application/json` containing exactly the flattened JWE members `protected`,
`encrypted_key`, `iv`, `ciphertext`, and `tag`. These use canonical unpadded
Base64url, unlike the publication/adoption binary fields described above.
The protected header contains exactly `typ: "firedash-report+jwe"`,
`alg: "RSA-OAEP-256"`, `enc: "A256GCM"`, `kid`, `package_version: 1`,
`schema_version: "transport-json-v1"`, and UUID strings `submission_id`,
`report_id`, `recipient_personnel_id`, `installation_id`, `department_id`,
and `station_id`. Use the current `configuration.report_transfer` public key
and limits. The server checks the header against the authenticated installation
and its current assignment and resolves the recipient from persisted state.

The decrypted transport object contains exactly `report` and `attachments`.
`report` contains exactly `data`, `size`, `sha256`, and `attachment_ids`.
Base64url `data` holds a valid ReportDocument v1.
Each attachment contains `id`, `report_id`, `media_type: "image/jpeg"`,
`size`, `sha256`, and Base64url `data`; attachment IDs must match the document.
The implementation validates JSON, document structure, hashes, JPEG content,
pixel count and all advertised limits before accepting the encrypted package.
See [ReportDocument v1](report-transfer.md#reportdocument-v1) and
[JWE and content integrity](report-transfer.md#jwe-and-content-integrity) for
the canonical format guide. `documents.py` and `contract.py` under
`apps/report_transfer/` implement validation.

A new accepted submission returns HTTP 201; an identical encrypted-envelope
replay for the same installation and submission UUID returns HTTP 200.
Both return `{submission_id, report_id, state, expires_at}`. A reused submission
or report identity with different content returns 409 `idempotency_conflict`.
Persist both IDs and the exact JWE before sending; replay it after a lost
response. Re-encryption conflicts even when plaintext is identical. Outer JSON
whitespace/member order may change, but its five string values must stay identical.
Within the 96-hour technical retention window from initial server acceptance,
exact replay of a deleted or expired report returns EXPIRED without recreating
content or extending either retention clock. The installation must still be
authorized and match the original scope. Exact replay returns technical
metadata even after recipient revocation. A new submission requires fresh
recipient authorization. A conflicting replay returns 409. Cleanup prunes the
technical record after the window once physical deletion is complete. After
pruning, the server can no longer detect reuse of those identities.

The server does not set the local lifetime of unsent drafts. The app must delete local report
content immediately after validating HTTP 201 or an exact HTTP 200 acceptance
replay. Persist the exact encrypted envelope securely while awaiting acceptance
within the local lifetime. Coordinate queue/status and signed configuration
handling with the supported Swift app before rollout.

### `GET /api/v1/tablet/report-submissions/<submission_id>/status`

Returns HTTP 200 `{submission_id, report_id, state, expires_at}` for the owning
installation. State is `READY` or `EXPIRED`. The deadline is at most 48 hours
after server acceptance, with earlier existing deadlines preserved. Confirmed
completion ends availability immediately and returns terminal EXPIRED through
status and exact replay while the technical record is retained.
Foreign or unknown submission IDs return 404 `submission_not_found`.
Current operational authorization is required, but historical submissions remain
queryable within the same installation/department after station reassignment.
Upload/replay still requires the original encrypted station scope.

### `POST /api/v1/tablet/report-transfers`

Send exactly `{"transfer_request_id":"<UUID>","recipient_personnel_id":"<UUID>"}`
within 4096 bytes. `submission_ids`, email addresses and extra members are rejected.
The default report limit is 20 (operator range 1 to 100).
The server snapshots available, unexpired submissions belonging to this
installation and recipient, including earlier stations in the department.
It verifies their stored payloads, enforces report
count and mail-rate limits, revokes prior grants for that installation/recipient,
and attempts one Magic-Link email through the configured provider. Recipient
eligibility, a valid personnel email address and exact department domain policy are rechecked.

A new transfer returns HTTP 201. For the authorized installation, replay
with the same UUID and recipient returns HTTP 200 with the recorded outcome,
even after recipient revocation. It cannot grant access or send mail again. Both return only
`{transfer_id, status}`. Status is `SENT`, `FAILED`, `UNKNOWN`, `PROCESSING`,
or `REVOKED`; no mailbox, token or provider details appear in the response.
Reusing a request UUID for a different recipient yields 409
`idempotency_conflict`; an empty snapshot yields 409 `no_reports_available` without creating a transfer,
sending mail or revoking a previous grant,
excess reports yield 409 `too_many_reports`, and throttling yields 429
`transfer_rate_limited`. Replay the persisted request UUID after a lost response;
`UNKNOWN` or `PROCESSING` must not trigger an automatic new send.

Transfer generations are retained for 96 hours from issuance. The original
request UUID supports replay within that window. Afterward the server may
treat the same UUID as a new request and recheck current installation and
recipient authorization and report availability. Tablets must avoid unattended
replay after the window. Loss of access still revokes a generation permanently
and the 60-minute single-use link remains unchanged.

The emailed link expires after 60 minutes and permits one login. A scanner GET
does not consume it. Portal access continually checks authorization, recipient
policy, mailbox identity, report expiry and revocation. Recipients can view
report overview/detail pages and download original JPEGs, or confirm that they
have taken over one report and request its deletion. Downloads and Magic Link
activity leave the retention clock unchanged. An otherwise valid link whose
selected reports have all disappeared can be consumed to show a neutral empty
page without opening a report session.
Before a fresh access request, synchronize locally finalized reports for the
app-authenticated commander and confirm READY. Pending/failed/unconfirmed records
block issuance; confirmed EXPIRED history may remain local. Finalization, upload
and access issuance are separate states. Later uploads require an intentional
new request UUID to join a new snapshot.

### `POST /api/v1/tablet/report-transfers/<transfer_id>/revoke`

Send no body. The owning authorized installation receives HTTP 200
`{transfer_id, status: "REVOKED"}`; repeat revocation is idempotent.
Foreign or unknown transfer IDs return 404 `transfer_not_found`. Revocation
invalidates access through the grant, including existing portal sessions.

Report Transfer service errors return JSON `{code}` with the applicable HTTP
status (400 malformed package, 403 authorization, 404 missing resource,
409 conflict/availability, 413 size limit, 429 throttling,
503 unavailable keys/storage/portal). Status represents expiry as EXPIRED;
410 `submission_expired` belongs to export/portal processing. Submission errors
include `invalid_package`, `unknown_report_key`, `scope_not_authorized`,
`installation_not_authorized`, `recipient_not_authorized`, `package_too_large`,
`report_keys_unavailable` and `report_storage_unavailable`. Transfer parsing
uses `request_too_large` (413); invalid HTTPS origin uses `portal_unavailable` (503).
Shared authentication and app-version failures use the standard tablet problem
response below. The four routes require a current,
active, assigned installation and retain normal app compatibility checks.

Standard tablet problem responses have this RFC 9457 shape.

```json
{"type":"https://fire-backend.internal/problems/<code>","title":"Forbidden","status":403,"code":"stable_machine_code","detail":"Safe reason.","request_id":"correlation id"}
```

Switch on HTTP status plus `code`, never title or detail. Keep `request_id` only for support diagnostics. Current authentication and
authorisation failures are rendered as 403; malformed input is 400; unknown
routes/resources are 404; a queued manifest is 202; conditional matches are
304. Report Transfer and Feedback also use the JSON `{code}` errors described above.

## Endpoint matrix

| Method and path | Authentication | Request body / headers | Success | Other results | Eligible state |
| --- | --- | --- | --- | --- | --- |
| `POST /api/v1/adoption/preview` | None | Preview JSON | 201 challenge | 400, 403, 426 | Valid unused invitation and eligible assigned tablet, including INACTIVE |
| `POST /api/v1/adoption/complete` | None | Completion JSON | 201 credential | 400, 403 | Matching live challenge and invitation or [bounded completion recovery](#provisioning-origin-and-completion-recovery) |
| `POST /api/v1/tablet/check-in` | Bearer | No body or JSON object with optional `domain_transition_ack` on the new origin. Optional version/build headers | 200 lease JSON | 400, 403, 426 | ACTIVE operational. Eligible current STALE recovers automatically. INACTIVE records control-plane contact without operational renewal |
| `POST /api/v1/tablet/refresh` | Bearer | No body; optional version/build headers | 200 lease JSON | 403, 426 | ACTIVE, unexpired, operational |
| `GET /api/v1/tablet/status` | Bearer | None | 200 status JSON | 403 | Any recognized credential, including REPLACED |
| `POST /api/v1/tablet/report-submissions` | Bearer | Flattened JWE JSON | 201 new / 200 replay submission | 400, 403, 409, 413, 426, 503 | Active assigned installation; authorized recipient for new submissions |
| `GET /api/v1/tablet/report-submissions/<submission_id>/status` | Bearer | None | 200 submission status | 403, 404, 426, 503 | Owning active assigned installation |
| `POST /api/v1/tablet/feedback-submissions` | Bearer | [Feedback JWE](feedback.md) | 201 new / 200 replay | 400, 403, 404, 409, 413, 415, 426, 429, 503 | Active assigned installation |
| `GET /api/v1/tablet/feedback-submissions/{submission_id}/status` | Bearer | None | 200 receipt | 403, 404, 426, 429 | Same authorized installation and original scope |
| `POST /api/v1/tablet/report-transfers` | Bearer | UUID `transfer_request_id`, UUID `recipient_personnel_id` | 201 new / 200 replay `{transfer_id,status}` | 400, 403, 409, 413, 426, 429, 503 | Active assigned installation; authorized recipient and available reports for new transfers |
| `POST /api/v1/tablet/report-transfers/<transfer_id>/revoke` | Bearer | None | 200 `{transfer_id,status:"REVOKED"}` | 403, 404, 426, 503 | Owning active assigned installation |
| `GET /api/v1/tablet/configuration` | Bearer | None | 200 configuration JSON | 403, 426 | ACTIVE or INACTIVE current installation with a valid assignment |
| `GET /api/v1/tablet/signing-keys/{version}` | Bearer | None | 200 public key JSON | 403, 404, 426 | ACTIVE or INACTIVE current installation; exact configured public key version |
| `GET /api/v1/tablet/manifest` | Bearer | No body; `If-None-Match` optional | 200 manifest | 202, 304, 403, 426 | ACTIVE returns assigned publications; INACTIVE returns a signed empty dataset list |
| `GET /api/v1/tablet/datasets/{publication_id}/download` | Bearer | No body; `If-None-Match` optional | 200 encrypted bytes | 304, 403, 404, 426 | ACTIVE, unexpired, authorised and manifest-listed |
| `GET /api/v1/tablet/document-generations/{publication_id}/manifest` | Bearer | No body; no conditional headers | 200 signed generation JSON | 202 empty, 403, 404, 426 | ACTIVE, unexpired, current assignment and dataset entitlement; per-installation generation-key grant must be READY for 200 |
| `GET /api/v1/tablet/document-generations/{publication_id}/artifacts/{artifact_id}/download` | Bearer | No body; optional exact quoted `If-None-Match` | 200 immutable ciphertext (`application/octet-stream`) | 304 empty, 403, 404, 426 | Same generation authorization, referenced artifact and READY generation-key grant |

304 has no body. A 202 **complete tablet manifest** is a problem object with
`Retry-After: 5`. A 202 **document-generation manifest** instead has an empty
body and `Retry-After: 5`: the worker has not yet prepared this installation's
HPKE generation-key grant. Retry the generation manifest; do not activate it or
attempt artifact downloads until it returns 200. This endpoint does not emit an
ETag, evaluate `If-None-Match`, or return 304. A 200 returns the complete signed
snapshot plus the installation-bound grant, not PDF bytes.

Artifact downloads require membership in the authorized generation and a READY
grant; otherwise they return 403, or 404 for an unknown generation manifest or
artifact reference. Retained successful file generations are accessible only
while their scope remains currently authorized. A previous grant never bypasses
reassignment, expiry, revocation, feature visibility or compatibility checks.
The artifact's quoted ETag is its ciphertext SHA-256. An **exact** matching
`If-None-Match` returns 304 after authorization; 200 returns the whole immutable
ciphertext. Reuse only a previously verified cached body for that artifact.
The complete tablet manifest has its own signed JSON and ETag contract below;
its 304 support must not be assumed for generation manifests.
Request the complete encrypted artifact: do not send `Range` as part of the
FireDash application protocol, and never accept a partial/206 response as a
fully verified artifact. Protected Nginx may serve ranges, but FireDash
verification requires the complete body.

## App version, build, and compatibility

Use numeric `MAJOR.MINOR.PATCH`, with three decimal components from 0 to
2,147,483,647 and no leading zeros. Compare components numerically.
The build is a diagnostic integer from 1 to 9,223,372,036,854,775,807.
Only the version determines compatibility. Adoption preview requires
`app_version` and accepts optional `app_build`. Check-in and Refresh
may send these headers (canonical decimal build, no leading zeros).

```http
X-FireDash-App-Version: 1.2.0
X-FireDash-App-Build: 57
```

With neither header, stored telemetry is unchanged. A valid version/build pair
replaces both. Version without build preserves the existing build only if the
version is unchanged; otherwise it clears the unknown build. Build without a
version, or malformed telemetry, is ignored without changing authorization.

Older clients can omit these headers. Successful Check-in and Refresh still
update Last contact. Adoption establishes the initial version and build.
Subsequent changes to the stored pair appear only in the tablet's Installation
history for department administrators, including telemetry persisted before a
426 response. They do not generate server-wide audit events. The timestamp is
when the server detected the change. The actual app update time is unknown.
Changes before this feature was introduced are not reconstructed.

Every `/api/v1/...` handler selects API major 1 from its server route. System
administrators may configure an independent minimum app version per supported
generation in **System Settings → FireDash App Compatibility**. A missing row
or blank value imposes no additional minimum for that generation. If configured and the
effective version is lower, adoption preview and authenticated installation
requests other than the installation status probe return 426 with
`code: "client_update_required"` and `minimum_app_version`. Check-in and
Refresh process valid telemetry before this decision, then do not renew or top
up an unsupported client. Dataset schema/minimum version and immutable
publication version remain independent compatibility concepts. Adoption
completion validates its challenge and proof without repeating the preview
minimum-version check. Submission status routes require a compatible version.

## Provisioning origin and completion recovery

The administrator QR code contains compact JSON with exactly
`"protocol":"firedash-provisioning-v1"`, HTTPS `origin`, and `token`.
Persist the origin and resolve API paths below `<origin>/api/v1/`; manual entry
uses the same origin/token pair. Resolve relative downloads only against that
same origin and never forward bearer credentials cross-origin.

If a successful completion response is lost, or its returned credential cannot
be safely committed during client-local Keychain, vault, or sync finalization,
the exact completed request and cryptographic proof can be retried for a fixed
10-minute window. Each valid retry rotates a fresh credential for the same
installation, never creates a second installation, and never extends the
window. This recovery remains valid despite the invitation being consumed by
the original successful request, but fails for wrong proof, mode, binding,
expiry, or administrative invalidation.

## Credential lifecycle and installation states

Generate one random UUID as `installation_uuid` and one P-256 key pair before
adoption. Store the latest successful completion `credential` in Keychain
with device-only access appropriate to the application; never log, display,
back up, or place it in a URL.

Successful adoption replaces prior ACTIVE/STALE installations for the tablet. A STALE
installation normally retains its durable credential and recovers through an
eligible check-in; it does not need an administrator invitation. A REPLACED
credential is accepted only by the
terminal status probe and no operational endpoint.

| State | Bearer authenticates | Status | Check-in / Refresh | Config / signing keys / manifest / download | Purge |
| --- | --- | --- | --- | --- | --- |
| ACTIVE and unexpired | Yes | 200 | 200 | Allowed when tablet, vehicle, department, features are authorised | No |
| ACTIVE but expired | Yes until stale transition | 200 with deadline | Check-in may mark stale then recover atomically if eligible; Refresh is 403 | 403 until recovery | Offline lease expired |
| STALE | Yes | 200 | Eligible check-in restores ACTIVE and lease; Refresh is 403 | 403 until recovery | No new data |
| INACTIVE | Yes | 200 | Check-in records control-plane contact only; Refresh is 403 | Configuration/signing key/normal signed empty manifest allowed; dataset download is 403 | No new purge directive |
| REVOKED | Yes | 200, `purge_provisioned_data: true` | 403 | 403 | Purge all provisioned material |
| REPLACED | Status only | 200, `purge_provisioned_data: true` | 403 | 403 | Purge all provisioned material |

Lost, retired, or otherwise unauthorised tablets cannot check in, refresh,
configure, obtain a manifest, or download. An inactive tablet may be adopted
or re-provisioned while it has a valid assignment, but its asset state remains
inactive until an administrator explicitly activates it.

`GET /api/v1/tablet/status` is the safe state probe for any recognized
credential, including a terminal REPLACED credential:

```json
{"status":"active","authorization_valid_until":"2026-08-22T00:00:00Z","purge_provisioned_data":false,"server_time":"2026-08-15T00:00:00Z"}
```

REVOKED and REPLACED return `purge_provisioned_data: true`. A required purge removes
the credential, private key, CEKs, verified encrypted artifacts, decrypted or
plaintext cache, and manifest/configuration/cache metadata. Treat a denied
status request as replacement/invalid-credential recovery rather than a reason
to reuse cached authority indefinitely.

## P-256 HPKE requirements

Use NIST P-256/secp256r1. The suite string is exactly:

```text
DHKEM(P-256,HKDF-SHA256)/HKDF-SHA256/AES-128-GCM
```

The public key is an ANSI X9.62 uncompressed point: exactly 65 bytes,
`0x04 || X(32 bytes) || Y(32 bytes)`, then standard Base64. Compressed points,
PEM, DER/SPKI, JWK, another curve, scalar bytes, and any other length are
rejected. Its fingerprint is lower-case hexadecimal
`SHA-256(uncompressed-point-bytes)`.

Retain the private P-256 key for the installation lifetime. The corresponding
private key is required to open adoption challenges and later grants.
The protocol does not establish Secure Enclave compatibility; use a key-storage
mechanism only if it can provide this exact P-256/HPKE representation.

## Adoption: byte-exact flow

An administrator supplies an out-of-band adoption token. Invitations normally
last 15 minutes; a preview challenge lasts 5 minutes. The fixed suite is
mandatory: an unsupported `hpke_ciphersuite` is rejected at preview.

`POST /api/v1/adoption/preview` is unauthenticated:

```json
{"token":"invitation token","installation_uuid":"11111111-1111-1111-1111-111111111111","app_version":"1.2.3","hpke_public_key":"Base64(65-byte X9.62 point)","hpke_ciphersuite":"DHKEM(P-256,HKDF-SHA256)/HKDF-SHA256/AES-128-GCM"}
```

It returns 201:

```json
{"adoption_request_id":"22222222-2222-2222-2222-222222222222","encrypted_challenge":"Base64(enc || ciphertext)","expires_at":"2026-08-09T12:39:56.789012Z","tablet_id":"33333333-3333-3333-3333-333333333333","hpke_ciphersuite":"DHKEM(P-256,HKDF-SHA256)/HKDF-SHA256/AES-128-GCM","hpke_public_key_fingerprint":"64 lower-case hex characters","mode":"adoption","protocol":"tablet-adoption-v1"}
```

Decode `encrypted_challenge` as `enc || ciphertext`. For P-256, `enc` is the
first 65 bytes; the remainder is the HPKE ciphertext. Open it with the private
key. Plaintext is a 32-byte nonce.

Build HPKE `info` from the response plus the original installation UUID. It is
ASCII, sorted-key, compact JSON; do not normalize or reformat `expires_at`:

```json
{"adoption_request_id":"22222222-2222-2222-2222-222222222222","expires_at":"2026-08-09T12:39:56.789012Z","hpke_ciphersuite":"DHKEM(P-256,HKDF-SHA256)/HKDF-SHA256/AES-128-GCM","hpke_public_key_fingerprint":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","installation_uuid":"11111111-1111-1111-1111-111111111111","mode":"adoption","protocol":"tablet-adoption-v1","tablet_id":"33333333-3333-3333-3333-333333333333"}
```

Compute `HMAC-SHA256(key=decrypted_nonce, message=exact_info_ascii_bytes)`.
Then call `POST /api/v1/adoption/complete`:

```json
{"adoption_request_id":"22222222-2222-2222-2222-222222222222","challenge_response":"Base64(32-byte HMAC)","confirmed":true}
```

201 returns the installation ID, one-time credential, initial deadline, and
server-time anchor:

```json
{"installation_id":"44444444-4444-4444-4444-444444444444","credential":"opaque URL-safe credential","authorization_valid_until":"2026-08-16T12:39:56.789012Z","server_time":"2026-08-09T12:39:56.789012Z"}
```

Persist UUID, private-key reference, credential, deadline, and server-time
anchor atomically. If the successful completion response is lost, or the
returned credential cannot be safely committed during client-local credential,
vault, or sync finalization, replay the **exact same** completion request and
proof within the fixed ten-minute recovery window. Do not create a new preview
or alter the proof. Each accepted recovery replay rotates the unknown
credential and returns a fresh one; persist only that returned credential. The
window starts with the first successful completion and never extends.

`confirmed:false` fails completion without incrementing proof counters. An
invalid HMAC increments both the request and invitation counters; on the fifth
invalid proof the invitation is revoked. Expired or already-completed requests,
used or revoked invitations, changed proof/request/mode bindings, and replay
after the recovery window fail. Successful completion consumes the invitation
for new provisioning, but that consumption does not prevent the exact bounded
lost-response recovery replay. Administrative replay invalidation, invitation
revocation, and tablet removal also block recovery.

## Lease, check-in, Refresh tablet

The department sets the lease length from 3 to 365 days. The default is seven days.

`POST /api/v1/tablet/check-in` accepts no request body or a JSON object with an
optional `domain_transition_ack` field. An ordinary check-in can send an empty object.

```json
{}
```

If a JSON body is supplied, use `Content-Type: application/json`. No request
properties are required. Legacy storage properties and other extra object
properties are ignored and never stored or evaluated. Malformed JSON and non-object
JSON remain invalid; nonempty non-JSON bodies are unsupported. Existing Bearer
authorization and optional app version/build headers remain unchanged. A bodyless
request needs no Content-Type. `POST /api/v1/tablet/refresh` remains a separate,
bodyless request.

See [device storage](#device-storage-and-file-library-quotas) for local capacity handling.

Check-in records activity after request validation. With more
than 48 hours remaining it leaves `authorization_valid_until` unchanged. With
48 hours or less it sets the deadline to `server_time + department lease`. A
current STALE installation with a valid durable credential automatically becomes
ACTIVE and receives a fresh department lease when the physical Tablet is ACTIVE,
its department and assignment are valid, and no terminal installation state
applies. It never recovers REVOKED or REPLACED credentials.

`POST /api/v1/tablet/refresh` is the firefighter's explicit user action and has no
body. For an ACTIVE, unexpired, operational installation it records activity
and sets:

```text
authorization_valid_until = max(current_expiry, server_time + department_lease)
```

Repeated presses do not stack lease periods; a longer deadline is not shortened.
Refresh audits the action but does not create a `SignedManifest`,
`DatasetKeyGrant`, signature, or download. Both endpoints return 200:

```json
{"status":"active","server_time":"2026-08-15T00:00:00Z","authorization_valid_until":"2026-08-22T00:00:00Z"}
```

One iOS **Refresh tablet** action is this orchestration, not a combined API:

1. `POST /api/v1/tablet/refresh`.
2. `GET /api/v1/tablet/configuration`.
3. Conditional `GET /api/v1/tablet/manifest` using a trusted cached ETag.
4. On 202, retain verified cache; wait **at least** the supplied `Retry-After`
   duration and never retry earlier, then retry manifest.
5. On 304, retain verified manifest/datasets.
6. On 200, verify the manifest and reconcile its complete authoritative
   dataset set: retain already-verified identical artifact identities; download
   new, missing, or changed artifacts; and remove locally committed documents
   absent from the new manifest only when the complete verified candidate
   commits atomically. Any failed or incomplete reconciliation preserves the
   previously committed generation.

At app start/foreground, use normal check-in, configuration, then conditional
manifest retrieval. Do not make automatic check-in an explicit lease top-up.

## Managed domain transition

Successful authenticated `POST /api/v1/tablet/check-in` and
`POST /api/v1/tablet/refresh` responses can include this optional field during
a server-managed hostname change. The existing response fields are unchanged.

```json
{
  "domain_transition": {
    "migration_id": "aa351ac9-5e72-4366-a006-dcb5a89d68b1",
    "previous_origin": "https://old.example.org",
    "new_origin": "https://new.example.org",
    "valid_until": "2026-12-07T10:10:00Z"
  }
}
```

The migration ID and normalized HTTPS origins are stable for the transition.
The server issues a fresh UTC expiry ten minutes from each successful response.
Responses with the field have `Cache-Control: no-store`. Expiry only limits the
announcement's use. Both domains continue to serve until explicit finalization.

After committing the new origin, send
`{"domain_transition_ack":"aa351ac9-5e72-4366-a006-dcb5a89d68b1"}` in a
check-in to the new origin. The server records acknowledgement after successful
authentication, lifecycle and compatibility checks. Repeating the same
acknowledgement is idempotent. A mismatched ID, absent transition, or
acknowledgement sent to the previous origin yields HTTP 400. A regular check-in
on the new hostname leaves the installation pending. This includes active
tablets registered directly on the new origin during the transition. They must
acknowledge the matching announcement at their already trusted origin to count
toward finalization. Refresh stays bodyless.

### Client origin trust requirements

- Persist the trusted HTTPS origin alongside installation credentials.
  Initialize it safely for existing installations, and enforce origin changes
  in the networking and configuration layers. Registration QR codes must
  respect the same restriction after registration.
- Accept authorization to migrate only from a successful authenticated
  response at the currently trusted HTTPS origin. Validate the migration ID,
  both origins, and expiry. Send the existing installation credential to the
  candidate only after this authorization, using a narrowly scoped validation
  request. The candidate must return a matching, unexpired announcement.
  A candidate's response confirms the transition and grants no independent
  authority to change trust.
- Until promotion, prevent candidate responses from causing local deletion,
  revocation processing, configuration replacement, or ordinary
  synchronization. Serialize the transition with other network operations so
  they cannot mix old and new origin state.
- Commit the new trusted origin atomically, then acknowledge at the new origin.
  Retry unsuccessful transitions with the existing trusted origin, and retry
  acknowledgement after a successful local commit. If a retry is rejected,
  perform an ordinary authenticated check-in at the committed origin. Once a
  successful check-in no longer announces that migration ID, clear the pending
  acknowledgement and continue using the committed origin. Finalization can
  make a retry obsolete if the original acknowledgement was recorded but its
  response was lost. Preserve the installation UUID, credentials, encryption
  keys, vault, PIN, and downloaded data.

Verify origin locking and transition recovery on each client build before rollout.

## Configuration and signing keys

`GET /api/v1/tablet/configuration` returns:

```json
{"installation_id":"...","tablet_id":"...","department_id":"...","station_id":"...","vehicle_id":"...","report_transfer":{"version":1,"enabled":false}}
```

The optional [feedback configuration](feedback.md#configuration-and-upload)
also appears in signed configuration when available. Derive vehicle and
station from the current assignment. `report_transfer` is always
present. When unavailable it is `{"version":1,"enabled":false}`; when enabled it
includes `kid`, `alg`, `enc`, `public_key_pem`, `max_request_bytes`, `max_json_bytes`,
`max_jpeg_bytes`, `max_attachments`, `max_image_pixels`, `document_schema_versions`,
`retention_max_hours`. The key is SPKI PEM RSA (at least 3072 bits), schema
versions are `[1]`, and the retention maximum is 48 hours from acceptance.
`retention_after_download_hours` was removed when download-triggered expiry
ended. Clients that required the old field must accept its absence. This same object is included
in signed manifests and affects their state hash/ETag. Disabled configuration
has no fallback key. See [Report Transfer](report-transfer.md) and
[operator settings](configuration.md#report-transfer). Use these current limits
when building encrypted JSON/JPEG packages. `department_id` scopes
department datasets; `station_id` scopes station datasets; `vehicle_id` is the
assignment identity. Refresh configuration before processing changed
authorisation state or applying a newly retrieved manifest.

`GET /api/v1/tablet/signing-keys/{version}` returns:

```json
{"algorithm":"Ed25519","version":"1","public_key":"Base64(raw-32-byte-Ed25519-key)"}
```

Require `algorithm == "Ed25519"`, the requested matching version, strict
Base64, and exactly 32 decoded bytes. The initial trust
bootstrap is the key obtained from this authenticated HTTPS FireDash backend.
There is currently no independent signing root and no public-key pinning
mechanism. HTTPS transport and installation authentication are therefore part
of the initial signing-key trust decision.

**Historical signing-key retrieval:** the endpoint returns the exact configured
public key for every retained version; unknown versions
return 404. Cache each strictly validated key by version and never substitute
the active key for a different requested version. The server retains historical
public keys while signed material referring to them remains available.

## Manifest retrieval and complete wire format

### Publication scope identity

Every dataset manifest entry has an explicit `scope` object: `{"type":"SYSTEM"}`, `{"type":"DEPARTMENT","department_id":"..."}`, or `{"type":"STATION","department_id":"...","station_id":"..."}`. JSON artifact signature scope adds `dataset_type_code` to that descriptor object. Existing HPKE scope instead has `dataset_type_code`, `department_id`, and nullable `station_id` as specified below; reconstruct its exact canonical shape, rather than substituting the descriptor object. Missing tenant IDs never mean SYSTEM. SYSTEM ownership alone does not authorize delivery; exposure and installation authorization remain separate.

### Vehicle Rescue Guides capability

Every current manifest has this required signed capability. It is system-managed configuration, not a dataset publication:

```json
{"capabilities":{"vehicle_rescue_guides":{"provider":"euro_rescue","mode":"web","web_url":"https://rescue.euroncap.com/"}}}
```

Clients require `provider == "euro_rescue"`, `mode == "web"`, and an absolute credential-free HTTPS `web_url`, then open that URL in the Euro RESCUE web experience. The whole `capabilities` member participates in both the canonical Ed25519 payload and ETag. There is no missing-capability fallback, provider selection, offline mode, licensing, or entitlement behavior in the current contract.

`GET /api/v1/tablet/manifest` only reads/coalesces database work in the web process;
it never loads the KEK or signing private key. A ready manifest returns 200 and
a quoted ETag. The ETag is SHA-256 of sorted compact JSON of the response payload
excluding `generated_at`; send it unchanged in `If-None-Match`. A match returns
304 with the same ETag and no body.

If grant/manifest work is pending, return 202:

```json
{"type":"https://fire-backend.internal/problems/manifest-pending","title":"Manifest pending","status":202,"detail":"The authorized manifest is being prepared.","request_id":"...","manifest_request_id":"..."}
```

It has `Content-Type: application/problem+json` and `Retry-After: 5`.
Unchanged concurrent requests coalesce to the same work. Never replace trusted
cache on 202. Persist a new ETag only after manifest verification and all
required dataset updates commit safely.

Representative complete 200 body (names are exact):

```json
{
  "manifest_generation":1,
  "signature_algorithm":"Ed25519",
  "signing_key_version":"1",
  "generated_at":"2026-08-15T00:00:00+00:00",
  "authorization_valid_until":"2026-08-22T00:00:00+00:00",
  "configuration":{"installation_id":"11111111-1111-1111-1111-111111111111","tablet_id":"22222222-2222-2222-2222-222222222222","department_id":"33333333-3333-3333-3333-333333333333","station_id":"44444444-4444-4444-4444-444444444444","vehicle_id":"55555555-5555-5555-5555-555555555555","report_transfer":{"version":1,"enabled":false}},
  "capabilities":{"vehicle_rescue_guides":{"provider":"euro_rescue","mode":"web","web_url":"https://rescue.euroncap.com/"}},
  "datasets":[{
    "publication_id":"66666666-6666-6666-6666-666666666666","type":"station_personnel","scope":{"type":"STATION","department_id":"33333333-3333-3333-3333-333333333333","station_id":"44444444-4444-4444-4444-444444444444"},"version":7,"schema_version":2,"required":true,"minimum_app_version":null,"artifact_format":"json","encrypted_size":1234,"ciphertext_sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","content_encryption_algorithm":"AES-256-GCM","content_encryption_nonce":"Base64(12 bytes)","content_key_wrapped_for_kek":"Base64(AES-KW wrapped CEK)","content_key_wrapping_algorithm":"AES-KW-RFC3394","content_key_kek_version":"1","artifact_signature":"Base64(64-byte Ed25519 signature)","artifact_signature_algorithm":"Ed25519","artifact_signing_key_version":"1","download_url":"/api/v1/tablet/datasets/66666666-6666-6666-6666-666666666666/download",
    "key_grant":{"scheme":"HPKE","ciphersuite":"DHKEM(P-256,HKDF-SHA256)/HKDF-SHA256/AES-128-GCM","encapsulated_key":"Base64(65-byte enc)","wrapped_content_key":"Base64(HPKE ciphertext)"}
  }],
  "signature":"Base64(64-byte Ed25519 signature)"
}
```

`version` is an immutable publication-attempt version. Failed/obsolete attempts
consume numbers, so clients must not assume `vN+1` exists.

### Phonebook datasets

Phonebook delivery is additive JSON dataset delivery using the same encrypted artifact,
signature, and HPKE key-grant contract shown above. A manifest for an assigned Tablet can
contain both `department_phonebook` (department scope) and `station_phonebook` (only the
currently assigned Station scope). It never contains another Station's Phonebook.

Each decrypted JSON artifact has this stable shape:

```json
{"entries":[{"id":"<canonical UUID>","first_name":"Ada","last_name":"Lovelace","organization_unit":"Operations","function":"Duty officer","phone_number":"+1 202 555 0147"}],"source_revision":1}
```

`department_phonebook` contains only department-wide entries; `station_phonebook` contains
only entries owned by that exact Station. Clients present these two complete datasets together
as one logical Phonebook. They must not assume either dataset includes the other scope.

### Dangerous goods (`dangerous_goods`, `artifact_format: json`)

`dangerous_goods` is a required SYSTEM-owned schema-1 dataset, shared by all
otherwise authorized operational tablets. The signed descriptor has the normal
JSON encryption, artifact signature, download URL and installation-bound grant
fields shown above. Its identifying fields are:

```json
{"publication_id":"66666666-6666-6666-6666-666666666666","type":"dangerous_goods","scope":{"type":"SYSTEM"},"version":7,"schema_version":1,"required":true,"minimum_app_version":null,"artifact_format":"json"}
```

For the same publication and example installation, construct the exact HPKE
`info` object below from the signed descriptor and authenticated configuration.
The hash is the descriptor's ciphertext hash; both owner IDs are JSON null:

```json
{"ciphertext_sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","installation_id":"11111111-1111-1111-1111-111111111111","protocol":"firedash-hpke-v1","publication_id":"66666666-6666-6666-6666-666666666666","schema_version":1,"scope":{"dataset_type_code":"dangerous_goods","department_id":null,"station_id":null},"tablet_id":"22222222-2222-2222-2222-222222222222","version_number":7}
```

Use the normal encrypted artifact and generic download URL shown above; there is
no dangerous-goods-specific tablet endpoint.

The decrypted plaintext is the exact UTF-8 JSON byte sequence validated and
retained from the curated source file. It is not reserialized, normalized, or
compressed by FireDash. A representative compact document is:

```json
{
  "dataset_type":"dangerous_goods",
  "schema_version":1,
  "metadata":{"publication_profile":"compact","record_count":1,"eri_card_count":1,"default_name_language":"de","placard_catalog":{"scheme":"adr","delivery":"bundled_with_tablet_app","available_assets":{"3":"...","7A":"...","7B":"...","7C":"..."},"special_values":{"7X":{"kind":"variable","candidate_codes":["7A","7B","7C"],"selection_basis":"transport_index_and_dose_rate"}}}},
  "goods":[{"id":"bam-example-1","un_number":"1203","names":{"official":{"de":"BENZIN","en":"GASOLINE","fr":"ESSENCE"},"aliases":{"de":["MOTORBENZIN"]}},"adr":{"hazard_identification_number":"33","class":"3","classification_code":"F1","packing_group":"II","placards":["3",{"kind":"conditional","code":"6.1"}]},"eri":["3-01"]}],
  "eri_defaults":{"1203":"3-01"},
  "eri_cards":{"3-01":[["title","BENZIN"],["heading","Gefahr"],["item","Geeignete Maßnahmen treffen."]]},
  "sources":[{"id":"bam","provider":"BAM","dataset":"ADR","source_file":"...","sha256":"...","source_url":"...","legal":{"legal_url":"...","license":{},"attribution":{},"processing":{}}},{"id":"ericards","provider":"Cefic","dataset":"ERI","source_file":"...","sha256":"...","source_url":"...","legal":{"terms_url":"...","guidance_url":"...","disclaimer_url":"...","attribution":{},"reproduction":{}}}]
}
```

`metadata.publication_profile` is `"compact"`. `record_count` and
`eri_card_count` describe the complete `goods` list and `eri_cards` map.
Metadata/source provenance is supplied for interpretation and audit; a client
uses the document's `dataset_type` and `schema_version` to select this parser.

Each good has a stable source `id`, a four-digit string `un_number`, and
`names.official`, a non-empty language-keyed map of source strings.
`names.aliases`, when present, is a language-keyed map of string arrays. Language
keys are not limited to `de`, `en`, or `fr`; clients must preserve all supplied
keys and source spelling/content. Search normalization is a client-side concern
and must not mutate stored or displayed source text.

`adr` may contain string fields `hazard_identification_number` (Gefahrnummer),
`class`, `classification_code`, and `packing_group`, plus `placards`. `eri` is
either absent/null/empty or a list of keys in `eri_cards`. `eri_defaults` maps a
four-digit UN number to an ERI card key and is the fallback when the relevant
Gefahrnummer/ERI selection is unavailable. Each `eri_cards` value is an ordered
list of `[kind, text]` pairs: the first pair is `['title', text]`; remaining
kinds are only `title`, `heading`, or `item`. Preserve both order and text.

Placards are semantic data, not server-hosted artwork. An ordinary fixed
placard is a string code such as `"3"` or `"6.1"`. A conditional placard is
`{"kind":"conditional","code":"6.1"}`. The variable `7X` form is exactly
`{"kind":"variable","candidate_codes":["7A","7B","7C"],"selection_basis":"transport_index_and_dose_rate"}`:
select only among those candidates and never interpret or infer `7D`. A
`{"kind":"none"}` placard specifies no placard. A
`{"kind":"reference","reference":"ADR 5.2.2.1.12"}` placard carries ADR
reference text rather than an invented label. Placard SVG assets are
Tablet-bundled presentation resources; catalog asset filenames are not a
required runtime server contract.

Because this entry is `required:true`, a client that cannot understand
`dangerous_goods` schema version 1 must reject the candidate manifest and must
not activate it.

### Manifest Ed25519 verification

Fetch the raw 32-byte public key named by `signing_key_version`. The endpoint
returns that exact configured public-ring entry whether or not it is the active
signing version; an unknown version is 404. Cache keys by exact version and
never substitute the active/current key for a requested historical version.
Remove only
the top-level `signature`. Serialize all remaining members, including
`signature_algorithm`, `signing_key_version`, configuration, datasets, and key
grants using sorted keys, compact separators, and ASCII encoding:

```text
json.dumps(unsigned_manifest, sort_keys=True, separators=(',', ':')).encode('ascii')
```

Strictly Base64-decode the signature and verify Ed25519. Failure makes every
manifest-derived field and new download untrusted: discard the candidate,
retain prior verified state, and report recovery required. The exact helper is
`canonical_manifest_payload` in `apps/publications/manifests.py`. The complete
test-only frozen vector is
`apps/publications/tests/fixtures/complete_manifest_contract.json`; its test
also freezes the distinct quoted response ETag rule (response payload excluding
only `generated_at`). Do not treat the ETag hash as the signed-payload hash.

The verified manifest supplies the publication identity/binding: its signed
dataset entry binds the publication ID, scope, version, artifact metadata,
download URL, and HPKE grant. The artifact signature is a second integrity
binding for the encrypted artifact metadata, but is not by itself a standalone
assertion of a publication identity.

## Client persistence and cache transaction

Persist installation state atomically enough that a crash cannot leave a
credential paired with the wrong private key or a trusted ETag paired with
unverified bytes. The durable model should include:

- installation UUID, Keychain private-key reference, and Bearer credential;
- last verified server-time anchor and `authorization_valid_until`;
- current configuration and trusted signing public keys by version;
- verified manifest, quoted manifest ETag, and manifest generation;
- per-publication manifest metadata, verified ciphertext, and quoted artifact
  ETag;
- optional decrypted representation/cache, separated from ciphertext.

Maintain three distinct states: unverified download (temporary only), verified
encrypted artifact, and decrypted cache. Verify into a temporary directory,
then atomically replace the verified metadata/files only after every required
manifest and changed dataset succeeds. A failed candidate must never overwrite
known-good verified ciphertext or plaintext.

When a configuration/manifest no longer authorises a dataset, remove its CEK
and decrypted representation. On a server `purge_provisioned_data: true`, a
REPLACED credential, or explicit local deprovisioning, remove the credential,
private key, CEKs, verified artifacts, plaintext/decrypted cache, and
manifest/configuration/cache metadata. Encrypted residue without a CEK is not
usable, but prompt complete purge is the required client behavior.

## Client state machine

| State | Meaning | Required action / transition |
| --- | --- | --- |
| Unprovisioned | No usable credential/key pair | Generate UUID/P-256 pair and complete adoption. |
| Adoption preview/challenge | Challenge held only until expiry | Open the 32-byte nonce, HMAC the exact info and submit completion. Use only [bounded recovery](#provisioning-origin-and-completion-recovery) for lost results. |
| Active | Credential and lease valid | Foreground: check-in, configuration, conditional manifest. |
| Refreshing | User selected **Refresh tablet** | Refresh, configuration, conditional manifest, reconcile datasets. |
| Manifest pending | Server returned 202 | Retain cache; wait at least `Retry-After` and never retry earlier, then retry only manifest. |
| Manifest ready | Verified 200 or trusted 304 | Use only fully verified data until deadline. |
| Offline-valid | Network unavailable before deadline | Use prior verified data and elapsed server-time anchor. |
| Stale / automatic recovery | Deadline expired or server says STALE | Stop offline use; retry normal check-in when connected. On success, resume only after normal configuration/manifest verification. |
| Revoked / replaced | Server denies use or asks purge | Purge local provisioned material; do not retry as active. |

For offline authorization, anchor the last verified server time to a monotonic
clock reading. Estimate current server time only as `verified_server_time +
monotonic_elapsed`; never move the estimate backwards from wall-clock changes.
At/after `authorization_valid_until`, stop using decrypted/reference data for
operational use, erase cached CEKs and decrypted plaintext, and enter recovery.
Verified encrypted artifacts may remain only as inert recovery/cache material;
they must not be decrypted or presented after lease expiry. Offline mode may
use only already verified data; it must not activate unverified downloads or
infer a lease renewal.

## Errors, retries, and recovery actions

| Result or failure | Client action |
| --- | --- |
| Transport failure / 5xx | Retain verified state; use bounded exponential backoff with jitter. For Report Transfer, replay the same persisted submission envelope or transfer request UUID within the applicable replay window. After an uncertain send, a new transfer requires a deliberate request. |
| 202 manifest | Retain cache; wait at least the supplied `Retry-After` duration and never retry earlier before manifest retry. This remains correct when iOS resumes later from suspension/backgrounding. |
| 304 | No body: retain the corresponding verified cache and ETag. |
| 400 | Treat as client/protocol error; do not blind-retry malformed canonical crypto input. |
| 401 or 403 | The API does not promise a stable authentication/authorisation distinction. If status can be fetched, use it to distinguish terminal revoked/replaced purge from an eligible stale check-in retry; otherwise enter credential recovery and do not assume cached authority remains valid. |
| 404 | Treat unknown signing key/resource/publication as a safe protocol/state error; do not substitute another key or dataset. |
| 409 | Check the endpoint code. Resolve quota or availability problems. Never change the bytes or recipient under an existing request identity. |
| 426 | Preserve verified state subject to existing lease limits. Update the client to meet `minimum_app_version`. |
| 429 | Back off and honor `Retry-After` when present. Proxy throttling may omit the application error body. |
| Invalid Base64, point, JSON canonicalization, or UUID/scope | Reject the candidate without cache replacement. |
| Manifest or artifact Ed25519 failure | Security failure: discard candidate, retain known-good cache, surface support/recovery. |
| HPKE or AES-GCM failure | Reject candidate and its CEK; do not attempt plaintext parsing. |
| Size/hash/schema/app-version failure | Reject candidate; do not activate partial data. |

Honor a server `Retry-After` as a minimum delay: never retry earlier. Other
retries must be bounded; do not spin on a permanently invalid credential, a
malformed payload, or a cryptographic verification failure.

## iOS implementation notes

- Put credentials and the private-key reference in Keychain with the least
  exportable/accessibility setting compatible with operational requirements.
- Use P-256 public bytes in uncompressed X9.62 form. Validate the 65-byte
  shape before Base64 encoding and retain the private key for the installation lifetime.
- Standard Base64, timestamp bytes, field names, sorted keys, separators, and
  ASCII/UTF-8 encodings are protocol data. Generic JSON reserialization that
  changes any of them will break verification.
- HTTPS authenticates transport, not publication content. Never accept a
  manifest/artifact merely because the HTTP request succeeded.
- Do not infer version ordering or expect consecutive published versions.
- Use temporary files plus atomic replacement; never silently continue after a
  cryptographic failure.
- This contract does not endorse a particular Swift HPKE implementation. Prove
  the selected implementation against the frozen vectors before deployment.

## DatasetKeyGrant: HPKE unwrap

For each dataset, decode `key_grant.encapsulated_key` as exactly 65 bytes and
`key_grant.wrapped_content_key` as the HPKE ciphertext. Open it with the
installation private P-256 key and the fixed suite stated above. Its `info`
bytes are ASCII, sorted-key, compact JSON:

```json
{"ciphertext_sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","installation_id":"11111111-1111-1111-1111-111111111111","protocol":"firedash-hpke-v1","publication_id":"66666666-6666-6666-6666-666666666666","schema_version":1,"scope":{"dataset_type_code":"station_personnel","department_id":"33333333-3333-3333-3333-333333333333","station_id":"44444444-4444-4444-4444-444444444444"},"tablet_id":"22222222-2222-2222-2222-222222222222","version_number":7}
```

The field set is exact: `ciphertext_sha256`, `installation_id`, `protocol`,
`publication_id`, `schema_version`, `scope`, `tablet_id`, and
`version_number`. `scope` always has `dataset_type_code`, `department_id`, and
`station_id`. For SYSTEM scope both IDs are JSON `null`; for DEPARTMENT scope
only `station_id` is null; for STATION scope both are UUID strings. These are
the publication's owners, not the receiving tablet's department. Use
`json.dumps(info, sort_keys=True, separators=(',', ':')).encode('ascii')` in
equivalent Swift canonicalization. The resulting CEK is exactly 32 bytes; any
wrong point, Base64, suite, `info`, or authentication failure is fatal for that
candidate dataset. Do not try another publication or retain unverified output.

`content_key_wrapped_for_kek` is opaque, server-side KEK-wrapped, signed
metadata. The iPad has no server KEK and **never** AES-KW unwraps it. Its usable
32-byte CEK comes exclusively from HPKE-opening
`key_grant.wrapped_content_key`. The AES-KW value is still required verbatim
when reconstructing the artifact-signature payload.

`apps/publications/tests/fixtures/hpke_contract.json` is the deterministic
HPKE info and RFC 9180 interoperability vector. Its expected canonical
`info` must match byte-for-byte.

## Artifact download, verification, and decryption

Request the manifest-provided relative `download_url`; it is currently:

```text
GET /api/v1/tablet/datasets/{publication_id}/download
```

Send the verified encrypted-artifact ETag in `If-None-Match`, including its
quotes. A 304 has no body and retains the existing verified ciphertext. A 200
has `Content-Type: application/octet-stream`, a quoted cryptographic `ETag`
equal to `"` + `ciphertext_sha256` + `"`, `Accept-Ranges: bytes`, and the
complete encrypted artifact. The application-level ETag survives the internal
Nginx handoff; it is not an mtime/size ETag. The manifest authorises the
publication ID, so an arbitrary known ID is not downloadable.

On a 200, before accepting bytes:

1. Require byte count to equal `encrypted_size`.
2. Calculate SHA-256 over the downloaded ciphertext and require exact match
   with `ciphertext_sha256` and the unquoted ETag value.
3. Verify the artifact Ed25519 signature below.
4. HPKE-open the key grant and require a 32-byte CEK.
5. AES-256-GCM decrypt with the decoded 12-byte
   `content_encryption_nonce`, CEK, and no AAD (`nil`).
6. Parse and validate the resulting plaintext according to `artifact_format`,
   dataset type, scope, and schema version.

The download is AESGCM ciphertext in which the 16-byte GCM authentication tag
is appended by the AEAD library. It is not separately transmitted. A size,
hash, signature, HPKE, AEAD, or schema failure makes the candidate
untrusted: delete its temporary files and retain the last verified cache.

### Artifact Ed25519 signature

The manifest artifact key version identifies the same 32-byte Ed25519 public
key retrieval/validation process. The artifact signature independently binds
the encrypted artifact and its publication scope/version; the manifest
signature binds the dataset list, grants, configuration, and lease.

Verify `artifact_signature` over UTF-8, sorted-key, compact JSON exactly:

```json
{"ciphertext_sha256":"<64-lowercase-hex>","ciphertext_size":1234,"encryption_algorithm":"AES-256-GCM","kek_version":"1","nonce":"Base64(12 bytes)","schema_version":1,"scope":{"dataset_type_code":"station_personnel","department_id":"33333333-3333-3333-3333-333333333333","station_id":"44444444-4444-4444-4444-444444444444","type":"STATION"},"version_number":7,"wrapped_cek":"Base64(AES-KW wrapped CEK)","wrapping_algorithm":"AES-KW-RFC3394"}
```

Use `content_key_wrapped_for_kek` for `wrapped_cek`,
`content_key_wrapping_algorithm` for `wrapping_algorithm`,
`content_encryption_algorithm` for `encryption_algorithm`,
`content_encryption_nonce` for `nonce`, and `content_key_kek_version` for
`kek_version`. Those names intentionally differ from the artifact-signature
payload. `publication_id`, manifest signature fields, and HPKE grant are not
part of this payload. Decode/verify `artifact_signature` as a 64-byte Ed25519
signature. The deterministic canonical payload, ciphertext, signature, and
public key are in
`apps/publications/tests/fixtures/artifact_signature_contract.json`, validated
by `test_artifact_signature_contract_fixture_is_canonical_and_verifiable`.

## Dataset plaintext formats

Every entry has a registered `schema_version`. An unsupported **required**
dataset, schema, or `minimum_app_version` blocks activation of the candidate
manifest. An unsupported optional dataset may be ignored only when the server
marks that entry `required:false`; retain existing verified data rather than
activating an unverified replacement. The current production datasets
`department_hydrants` and `station_personnel` are `required:true` with compact encrypted artifacts.
Hydrants use schema 1 and new personnel uses schema 2. Both have no minimum
app version in the manifest. All four document datasets use schema 2 and
`document-manifest-v2`; Fire Plans has no schema-1 delivery fallback.
`department_klgv_plans` is a department-scoped schema-2
`document-manifest-v2` dataset. It is `required:true` whenever its department
feature is enabled and the authoritative current publication is discoverable.
The feature is disabled by default, so a department without an enabled KLGV
rollout does not advertise the dataset. The internal test-only dataset is not a
production client contract.

### Document snapshot caching and supported dataset inventory

All generation signatures must use the exact advertised retained signing-key
version; never substitute the active key. Use the shared v2 synchronization
engine for all four document datasets, with adapters only for metadata validation
and rendering. Cache by immutable artifact identity and verify its binding to
each new signed generation. Equal hashes/names across different logical documents
or scopes do not establish identity, reuse rights or access. Stage complete
snapshots independently, activate atomically only after required metadata and
bytes verify, and remove absent members only after activation. Preserve the
last verified complete snapshot on failure, including local space failures.
Complete empty snapshots are valid. Retained File Library generations still
require current installation/scope authorization; cached URLs, grants and ETags
cannot bypass revocation, lease, assignment or compatibility checks.

| Dataset | Ownership | Schema | Delivery format | Required |
| --- | --- | --- | --- | --- |
| `dangerous_goods` | SYSTEM | 1 | `json` | Yes |
| `department_hydrants` | DEPARTMENT | 1 | `geojson` | Yes |
| `department_fire_plans` | DEPARTMENT | 2 | `document-manifest-v2` | Yes |
| `department_klgv_plans` | DEPARTMENT | 2 | `document-manifest-v2` | Yes when enabled/discoverable |
| `department_files` | DEPARTMENT | 2 | `document-manifest-v2` | Yes |
| `station_files` | STATION | 2 | `document-manifest-v2` | Yes |
| `station_personnel` | STATION | 2 (historical 1) | `json` | Yes |
| `department_phonebook` | DEPARTMENT | 1 | `json` | No |
| `station_phonebook` | STATION | 1 | `json` | No |

KLGV rollout defaults disabled per department. Internal test datasets are not a
production contract. Required flags do not waive publication discoverability or
authorization. Administrator upload format versions are independent of these
generated schemas. Historical monolithic PDF bundles are not v2 delivery and
have no fallback/redirect/cutover protocol in the supported interface.

### `department_hydrants` (`artifact_format: geojson`)

The plaintext is a GeoJSON FeatureCollection:

```json
{"type":"FeatureCollection","features":[{"type":"Feature","id":"00000000-0000-4000-8000-000000000001","geometry":{"type":"Point","coordinates":[10.0,53.5]},"properties":{"external_identifier":"string","street":"string or null","house_number":"string or null","location":"string or null","hydrant_type":"string","diameter_mm":100,"status":"string"}}],"schema_version":1,"source_revision":42}
```

Coordinates are `[longitude, latitude]`. `source_revision` is diagnostic
source tracking, not the publication version.

### Shared Document Generation v2 contract

`department_fire_plans`, `department_klgv_plans`, `department_files`, and
`station_files` use schema **2** exclusively. Their main-manifest descriptor
has `artifact_format:"document-manifest-v2"`, explicit scope, publication ID,
version, required flag, minimum app version, and
`manifest_url:"/api/v1/tablet/document-generations/{publication_id}/manifest"`.
There is no publication-level document archive or companion ciphertext.

All requests require the authenticated installation's bearer credential:

| Method | Path | Result |
| --- | --- | --- |
| GET | `/api/v1/tablet/document-generations/{publication_id}/manifest` | Complete signed generation and installation-specific generation-key grant |
| GET | `/api/v1/tablet/document-generations/{publication_id}/artifacts/{artifact_id}/download` | Referenced immutable ciphertext |

Both endpoints check installation authorization before looking up the requested
UUIDs. Revoked installations and expired authorization leases receive HTTP 403
regardless of object existence. For an authorized installation, a missing or
out-of-scope generation or artifact returns a generic HTTP 404 problem response.
An artifact UUID paired with the wrong generation UUID also returns HTTP 404.

The signed generation payload is exactly `format:"document-generation-v2"`,
`dataset_type`, `publication_id`, `version`, `schema_version:2`, and the complete
`documents` array. File Library adds `source_revision`, `library` and `folders`
as described below. Documents are ordered by canonical document UUID. Empty
collections are valid authoritative snapshots. Missing entries remove membership;
clients must verify the complete candidate before activation and preserve their
last verified generation on failure. Publication contents and signed metadata
are immutable. A metadata-only update reuses ciphertext for the same canonical
document and PDF hash; different identities never share an identity-scoped artifact.

Every document includes its dataset metadata object plus this common envelope:
`artifact_id`, `sanitized_pdf_sha256`, `ciphertext_sha256`, `ciphertext_size`,
`nonce`, `encryption_algorithm:"AES-256-GCM"`,
`wrapping_algorithm:"AES-KW-RFC3394"`, `kek_version`, `signature`,
`signature_algorithm:"Ed25519"`, `signing_key_version`,
`generation_wrapped_cek`, `generation_key_wrapping_algorithm:"AES-KW-RFC3394"`,
and `download_path`. The download path is always
`/api/v1/tablet/document-generations/{publication_id}/artifacts/{artifact_id}/download`.
UUIDs are canonical lowercase strings, hashes lowercase hexadecimal, sizes and
versions JSON integers, and binary fields padded Base64. Storage paths are absent.

Verify the top-level Ed25519 signature over ASCII
`json.dumps(payload, sort_keys=True, separators=(",", ":"))` bytes, before
response-only `signature`, `signature_algorithm`, `signing_key_version`, and
`generation_key_grant` are attached. This authenticates all document metadata,
ciphertext integrity fields and generation-wrapped CEKs.

`generation_key_grant` contains `scheme:"HPKE"`,
`ciphersuite:"DHKEM(P-256,HKDF-SHA256)/HKDF-SHA256/AES-128-GCM"`,
`encapsulated_key` (Base64 65-byte P-256 point), `wrapped_generation_key`, and
`info`. Validate every info field against the signed generation and local
installation before serializing that object as sorted-key compact ASCII JSON:

```json
{"installation_id":"<installation UUID>","protocol":"firedash-document-generation-hpke-v2","publication_id":"<publication UUID>","schema_version":2,"scope":{"dataset_type_code":"department_fire_plans","department_id":"<department UUID>","station_id":null},"tablet_id":"<tablet UUID>","version_number":42}
```

HPKE opens the 32-byte generation key using the installation's private key.
AES Key Wrap RFC3394 unwraps each `generation_wrapped_cek` to a 32-byte document
CEK. Check ciphertext size and SHA-256, decrypt AES-256-GCM with the decoded
12-byte nonce and no AAD, then require plaintext SHA-256 to match
`sanitized_pdf_sha256` and the metadata hash. The GCM tag is appended to ciphertext.

Each artifact also has independent server Ed25519 integrity metadata signed over
UTF-8 sorted compact JSON containing `artifact_id`, `dataset_type_code`,
`canonical_document_id`, `sanitized_pdf_sha256`, `ciphertext_sha256`,
`ciphertext_size`, `nonce`, `wrapped_cek`, `encryption_algorithm`,
`wrapping_algorithm`, and `kek_version`. The server KEK-wrapped CEK is not exposed;
clients verify the complete generation signature instead of attempting to
reconstruct this server-only artifact signature payload.

The generation endpoint returns 200 only with a READY installation-bound grant.
While pending it returns **202 with an empty body and `Retry-After: 5`**.
It has no conditional ETag contract. This differs from the complete tablet
manifest's **202 problem JSON** response. Downloads return 200 octet-stream
ciphertext and a quoted SHA-256 ETag; an exact `If-None-Match` returns **304 with
an empty body**. Authorization runs before conditional processing. Every request
rechecks active installation, lease, tablet/vehicle assignment, department/station
scope, feature entitlement, visibility, current publication and app compatibility.
File Library also permits its authorized retained successful generations.
Missing/unreferenced identities return 404; authorization or missing/non-ready
grants return 403; incompatible apps receive 426. A guessed UUID or cached ETag
never grants access. No document Range/resume contract is defined.

### Fire Plan metadata

Every `department_fire_plans` document has a `fire_plan` object with exactly:
`id`, `external_identifier`, `object_name`, `address`, `postal_code`, `city`,
`fsd_location`, `bmz_location`, `rwa_info`, `longitude`, `latitude`, `sha256`,
and `page_count`. Optional text is null when absent. Coordinates are paired
nullable WGS84 values: longitude is Point.x and latitude is Point.y; absence
is null, never zero. `sha256` covers accepted sanitized PDF bytes. There is no
ZIP member path. Complete membership and department ownership are frozen by
the publication snapshot.

### KLGV metadata

Every `department_klgv_plans` document has a `klgv_plan` object with exactly
`id`, `external_identifier`, `object_name`, `address`, `postal_code`, `city`,
`longitude`, `latitude`, `sha256`, and `page_count`. It uses the identical common
cryptographic envelope, endpoints, HPKE domain and acceptance chain above.

### `department_files` and `station_files` (`artifact_format: document-manifest-v2`)

Both file-library datasets start at schema version **2**, with no ZIP or v1
artifact. Each scope has independent publication versions. The complete signed
tablet manifest discovers only the installation's current department library
and assigned vehicle's station library. Both published datasets are `required:true`.
The existing unsupported-required-type/schema rule applies: a client without
file-library support must not activate that candidate complete manifest.
The server does not report delivery.

Descriptors use the existing explicit scope object (not a string):

```json
{"publication_id":"11111111-1111-1111-1111-111111111111","type":"department_files","scope":{"type":"DEPARTMENT","department_id":"22222222-2222-2222-2222-222222222222"},"version":1,"schema_version":2,"required":true,"minimum_app_version":null,"artifact_format":"document-manifest-v2","manifest_url":"/api/v1/tablet/document-generations/11111111-1111-1111-1111-111111111111/manifest"}
```

For `station_files`, `scope.type` is `STATION`, with both `department_id` and
`station_id`. Both types use the generic document-generation manifest and
individual artifact download endpoints above. Every request rechecks current
installation entitlement, assignment, lease, revocation and app compatibility.
Old station publication/artifact IDs and previously READY grants do not grant
access after station reassignment. Required datasets are discovered only after
a successful publication; no placeholder implies delivery.

The signed generation payload has exactly these top-level fields, before the
standard response-only signature and grant fields are attached:

| Field | Contract |
| --- | --- |
| `format` | `document-generation-v2` |
| `dataset_type` | `department_files` or `station_files` |
| `publication_id`, `version`, `schema_version` | Match the signed complete-manifest descriptor; schema is 2. |
| `source_revision` | Nonnegative integer identifying the frozen source revision. |
| `library` | `{id, name, scope}`: stable library UUID, configured display name, and the same explicit scope object as the descriptor. |
| `folders` | Complete array of `{id, name, parent_id}`, ordered by UUID. `parent_id:null` means root. |
| `documents` | Complete array ordered by logical document UUID, using the shared v2 artifact envelope and the `file` metadata object below. |

Every document's `file` object has exactly `id`, `name`, `folder_id`,
`size_bytes`, and `sha256`. `id` is the logical document UUID, preserved through
rename, move and content replacement. `folder_id:null` means root; otherwise it
must identify a folder in this generation. `size_bytes` and `sha256` describe
the sanitized plaintext PDF; `sha256` must equal `sanitized_pdf_sha256` in the
artifact envelope. Names are display metadata, never filesystem paths or
download addresses. UUIDs are canonical strings, hashes lowercase hexadecimal,
and size/revision/version fields are JSON integers. Folder parents must exist
in the same generation, be acyclic, and have at most five folder levels. All
folder and document UUIDs are unique within the generation.

The artifact envelope is the unchanged generic v2 envelope: `artifact_id`,
`sanitized_pdf_sha256`, `ciphertext_sha256`, `ciphertext_size`, `nonce`,
`encryption_algorithm`, `wrapping_algorithm`, `kek_version`, `signature`,
`signature_algorithm`, `signing_key_version`, `generation_wrapped_cek`,
`generation_key_wrapping_algorithm`, and `download_path`, plus `file`.
The download path is `/api/v1/tablet/document-generations/{publication_id}/artifacts/{artifact_id}/download`.
No internal content IDs or accepted-storage paths are exposed.

Verify the **entire** generation payload, including library/folder metadata,
with the existing Ed25519 canonical-JSON rules before using it. The generic
HPKE info discriminator remains `firedash-document-generation-hpke-v2`.
Its `scope.dataset_type_code`, `department_id`, and nullable `station_id` must
match the descriptor, generation, and local installation entitlement. Apply
the complete shared v2 acceptance chain unchanged: exact signing-key version,
manifest verification, HPKE generation-key opening, AES-KW CEK unwrap,
ciphertext size/hash verification, AES-256-GCM with no AAD, and plaintext
hash verification. Also require plaintext length to match `file.size_bytes`.
The independent artifact signature remains server integrity metadata, not an
additional client-verifiable signature. Generic artifact signatures bind
`dataset_type_code` and `canonical_document_id`.

Metadata-only changes produce a new signed authoritative generation and key,
while unchanged logical-document/content pairs reuse their immutable encrypted
artifacts. Clients may reuse a verified cached artifact only after validating
its binding in the new manifest. Equal filenames or PDF hashes in other
documents or scopes do not authorize reuse.

Empty `documents` and empty `folders` arrays are valid, including the first
publication of an empty library. A library with only empty folders is also
valid. A successful empty generation removes the previous local document set;
an empty array is never a missing-response/error signal. Source deletion does
not change the previous published manifest: it takes effect only when a newer
generation succeeds. Activate the complete generation atomically after all
required content verifies, preserving the existing complete-manifest sync
contract. Never merge current source metadata or a partially downloaded
candidate into the active generation.

The current generation and policy-protected superseded generations retain their
immutable payloads, keys and content references until normal retention retires
them. The default protects two READY-metadata predecessors; opt-in strict
selection may protect fewer. See [retention configuration](configuration.md#publications). While retained, historical file-library URLs
remain authorized only within the installation's **current** scope. Discovery
still advertises only the current generation. A retained historical manifest
is not permission for a client to roll back the version advertised by the
current complete manifest. Failed and superseded-in-progress builds do not
count as retained successful history.

The department library's configurable `name` has no server-added suffix.
The iPad client must display the mandatory ` (global)` suffix for
`department_files` without modifying the signed name or its local identity.
The station root displays its configured name without that suffix. The root
identity is `library.id`; no synthetic folder UUID is inserted into `folders`.

### Device storage and file-library quotas

The server receives no device-capacity measurements or insufficient-storage
reports. Clients must check space before download and activation, preserving
verified data if an update cannot fit. Lease and authorization limits still
apply. See [source quotas](file-libraries.md#department-quota-policies).

Authorized department and station publications follow the normal lifecycle without
capacity projections, thresholds, approval, or telemetry rechecks. Historical
capacity reviews and measurements remain inert. Upload success still does not
confirm publication or delivery.

The iPad must handle actual disk exhaustion during download/decryption/staging,
retain a verified active generation on failure, and avoid partial activation.
Keep serving the verified active generation only while its offline authorization
lease remains valid. On stale recovery, recheck configuration/current scope and
obtain a fully verified complete manifest before resuming; retained generation IDs
never bypass current entitlement. Respect revocation/replacement purge rules.

### `station_personnel` (`artifact_format: json`)

Schema 2 plaintext:

```json
{"station_id":"station UUID","source_revision":42,"people":[{"id":"person UUID","display_name":"Name","incident_commander_eligible":true}]}
```

Rows contain exactly the three illustrated keys. Match the plaintext
`station_id` to the manifest/configuration station scope. The manifest,
encrypted artifact signature and HPKE grant bind schema 2 through the
existing version field. The protocol, artifact format and report API are
unchanged. `incident_commander_eligible` reflects digital report recipient
eligibility at snapshot time, including the official address and department
recipient-domain policy. Report recipient selection and requests use
personnel UUIDs. The server remains the final authority and checks current
eligibility for report acceptance, transfer issuance, mail delivery and portal
access.

Historical schema 1 included a required nullable `commander_email` key.
Its signed artifacts, digests and persisted statistics remain intact. New
snapshots, artifacts and summaries omit addresses and email-specific metrics.
A current signed schema 1 generation remains deliverable until superseded.
The server builds only schema 2 and never reactivates a historical generation.

During the transition the client must read schemas 1 and 2, ignoring legacy commander
email fields without retaining or using them. Installing a verified successor
must completely replace the corresponding personnel or phonebook contents,
including empty collections and any legacy email values. Remove datasets no
longer authorized by the current configuration and manifest. Continue to apply
the existing verification, Known-Good and offline authorization rules.

Install the compatible app on affected tablets before deploying the
corresponding server release. See the [deployment sequence](deployment.md#personnel-schema-2-tablet-rollout).

## Swift compatibility / acceptance checklist

Before releasing an iOS implementation, prove it against the adoption proof,
HPKE DatasetKeyGrant, complete SignedManifest, and artifact-signature/AES-GCM
vectors below. Exercise lost completion-response recovery; 202 with a delay of
at least `Retry-After`; manifest and artifact 304; exact historical signing-key
lookup; same-origin download enforcement; lease expiry; and REVOKED/REPLACED
purge. A candidate manifest with an unsupported `required:false` dataset must
activate its supported required entries; an unsupported required type, schema,
or minimum app version must block activation.

For Report Transfer, also prove encrypted JSON/JPEG submission and identical
replay, all four routes, persisted recipient authorization, domain restrictions,
Magic-Link creation/redemption/revocation, current portal overview/detail,
JPEG downloads, recipient completion, expiry and empty snapshots. Confirm that configuration and signed
manifests expose only the supported `report_transfer` object for reporting.

## Current known limitations / interoperability gaps

- **Trust-bootstrap limitation:** authenticated HTTPS to FireDash supplies the
  initial public-key trust. There is no independent signing root or public-key
  pinning mechanism.

## Frozen vectors and contract sources

Use these deterministic materials when building Swift interoperability tests:

| Protocol area | Implementation source | Tests / fixture |
| --- | --- | --- |
| Adoption canonical info and proof | `apps/tablets/services.py`, `apps/publications/hpke.py` | `apps/tablets/tests/test_provisioning_crypto.py`, especially `test_adoption_context_has_a_frozen_mode_bound_canonical_encoding` |
| HPKE grant info and RFC 9180 vector | `apps/publications/hpke.py` | `apps/publications/tests/fixtures/hpke_contract.json`, `apps/publications/tests/test_hpke.py` |
| Complete manifest signed bytes, signature, and ETag | `apps/publications/manifests.py`, `apps/publications/worker_grants.py` | `apps/publications/tests/fixtures/complete_manifest_contract.json`, `apps/publications/tests/test_manifest_contract.py` |
| Artifact signature and AES-GCM metadata | `apps/publications/artifacts.py` | `apps/publications/tests/fixtures/artifact_signature_contract.json`, `apps/publications/tests/test_artifacts.py` |
| Tablet routes, request validation, headers and states | `apps/tablets/api_urls.py`, `apps/tablets/api.py`, `apps/tablets/services.py`, `apps/tablets/models.py` | `apps/tablets/tests/test_api.py`, `apps/tablets/tests/test_adoption_api_crypto.py` |
| Report Transfer contracts and recipient policy | `apps/report_transfer/`, `apps/outbound_mail/recipients.py` | `apps/report_transfer/tests/`, `apps/outbound_mail/tests/test_recipients.py` |
| Dataset schemas | `apps/publications/registry.py`, `apps/publications/builders.py` | publication builder tests |

## API v1 compatibility

The `/api/v1` contract is frozen. The retired tablet PDF-mail API and its
attachment-limit setting are outside this contract. Supported v1 routes, fields, field types, and
meanings will not be removed, renamed, or changed. Later v1 evolution is
additive and optional; a breaking wire or lifecycle change requires a future
`/api/v2`. Exact-version historical signing-key retrieval is part of this v1
compatibility contract: clients may cache a retained key by version, but must
never substitute another active or historical key.

## Department feedback

See the [feedback v1 wire contract and fixtures](feedback.md) for the optional
configuration, authenticated submission and transmission-only status routes.
The report endpoint reserves the feedback document type.
