<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Department feedback v1

Tablet users report incorrect, outdated or missing department data to their
department administrators. The station identifies the origin. Use another
channel for emergencies, product support and incident reports. The tablet
receives a receipt only. Assignment and processing stay in the admin portal.

## Before collecting feedback

The responsible organization must document purpose, legal basis, retention
needs, privacy information, contact for rights requests and handling of
preservation obligations. The default deletion period is a product setting.
The installation, station and time may identify the sender. Do not promise
anonymity or request personal sign-in, a signature or a commander PIN.

Show this notice before input on the tablet.

> Nur Fehler in den Daten deiner Abteilung melden. Keine Einsatz-, Patienten- oder vertraulichen Personendaten eintragen. Prüfe Screenshots vor dem Senden. Die Abteilungsadministratoren sehen die Herkunftsstation. Die Installation wird technisch zugeordnet.

Before sending, show the purpose, recipients, current retention period and
access to privacy information. Allow preview and removal of optional images.
Do not attach diagnostics, location or device telemetry. Strip metadata
and check visible image content separately. Confirm cancellation and discard
drafts. Remove legacy `feedback_draft_*` values on upgrade without sending.
Keep no persistent plaintext drafts or local ticket history.

## Configuration and upload

The authenticated tablet configuration and signed manifest configuration optionally include
the following object. Absence disables submission. Use the actual advertised deployment
values. Advertising a public key alone does not establish upload readiness.
New submissions require the matching private key and separation from the
active report key. There is no email fallback. An active authorized installation needs
a valid vehicle assignment. The server verifies department and station against
the assignment. Do not supply a personnel recipient. Report and feedback
envelopes use separate keys and purpose headers and cannot be interchanged.

```json
{"feedback":{"kid":"feedback-1","public_key_pem":"<SPKI PEM>","max_request_bytes":12582912,"max_jpeg_bytes":2097152,"max_attachments":3,"max_image_pixels":16000000,"max_subject":150,"max_description":5000,"retention_days":30}}
```

Use `POST /api/v1/tablet/feedback-submissions` with installation Bearer authentication,
`application/json` and exactly the five RFC 7516 flattened JWE string members
`protected`, `encrypted_key`, `iv`, `ciphertext` and `tag`. Every binary encoding uses unpadded
canonical Base64URL. Use fresh random 32-byte CEK and 12-byte IV, 16-byte tag,
RSA OAEP with SHA256 and MGF1 SHA256, empty label, AES-256-GCM and ASCII bytes
of the encoded protected string as AAD. Use only the feedback key. The decoded
UTF-8 protected object has precisely these members. UUID strings use lowercase
hyphenated form. Use the current installation, department and station configuration.

```json
{"typ":"firedash-feedback+jwe","alg":"RSA-OAEP-256","enc":"A256GCM","kid":"feedback-1","package_version":1,"schema_version":"transport-json-v1","submission_id":"00000000-0000-4000-8000-000000000002","report_id":"00000000-0000-4000-8000-000000000001","installation_id":"00000000-0000-4000-8000-000000000003","department_id":"00000000-0000-4000-8000-000000000004","station_id":"00000000-0000-4000-8000-000000000005","submitted_at":"2026-12-17T10:00:00Z"}
```

Limit the encoded `protected` value to 4,096 characters. The key ID must match
`[A-Za-z0-9._-]{1,64}` and select the configured Feedback key.
Replace the example IDs and timestamp for each new message. Times use RFC 3339 with
zone and optional 1–6 fractional digits. New submissions allow 24 hours past and
five minutes future. Duplicate JSON members are invalid. The decrypted UTF-8 package is

```json
{"report":{"data":"<document bytes>","size":1,"sha256":"<hex>","attachment_ids":[]},"attachments":[]}
```

Use [ReportDocument v1](report-transfer.md#reportdocument-v1) with
`report_type=feedback`, empty header, client finalization time, author
`{"id":"firedash-tablet","display_name":"FireDash iPad"}` and no signature
attachment. The trimmed title must contain 1–150 characters and description
1–5,000. Allow up to three JPEGs of at most 2 MiB each within the advertised
pixel limit. Apply the underlying package limits too.

Replace sizes with exact decoded byte counts and hashes with lowercase SHA256 hex
of the exact bytes. See the [complete ReportDocument example](../apps/feedback/document.json)
and [deterministic package and digest](../apps/feedback/vector.json).
Use the report v1 text rules and trim title and description before finalizing.
Use exactly one section with key `feedback` and a text block with key
`description`. With images append
a second block and use these corresponding entries for every image.
The three lines below are separate JSON fragments in document and package order.

```jsonl
{"kind":"attachment_refs","key":"images","attachment_ids":["<image UUID>"]}
{"id":"<image UUID>","title":"Bild 1","caption":""}
{"id":"<image UUID>","report_id":"<report UUID>","media_type":"image/jpeg","size":1,"sha256":"<hex>","data":"<JPEG bytes>"}
```

The second line belongs in document.attachments, the third in package.attachments.
Include every image UUID exactly once in the gallery and report.attachment_ids.
Set titles to Bild 1, Bild 2 and Bild 3 in document order with empty captions. Never include filenames. Re-encode oriented pixels before hashing.
Allow only an optional standard JFIF APP0 without thumbnails, no other APP markers
or comments. Strip EXIF, XMP, IPTC and GPS. Three 2 MiB images occupy 8 MiB
after inner encoding and about 10.67 MiB after outer encoding. Check the final
body against 12 MiB. Keep document bytes within 1 MiB and the advertised request cap.

The server computes SHA256 of canonical JSON of
`{"profile":"firedash-report-document-sha256-v1","document":D,"attachments":[{"id":I,"sha256":H}]}`
with attachment hashes sorted by UUID. Use recursively sorted keys, compact
separators, ASCII JSON escapes including lowercase Unicode hex and surrogate pairs,
no slash escaping, no Unicode normalization. Preserve array order. The digest is
computed locally, never added as a wire member.

## Receipts and retry

201 returns `{"status":"accepted","ticket_id":"<server UUID>"}`. Keep the exact
encrypted HTTP body for retry. A byte-identical replay returns 200 even at quota,
a changed body with the same ID returns 409 `submission_conflict`.
`GET /api/v1/tablet/feedback-submissions/{submission_id}/status` uses the same Bearer
authorization and returns 200 with the same receipt or 404 `not_found` outside
the original scope or for an unknown ID. Both return only `{"status":"accepted"}`
for recognized deleted submissions. Discard local retry data on acknowledgement,
cancellation, unpairing or after 24 hours. Never infer success from a timeout.
Application validation failures use `{"code":"…"}`. Handle 400 `invalid_package`
or `invalid_submission_time`, 403 authentication or scope failure, 404
`not_found` for a replay outside its original scope, 409 `quota_exceeded`,
413 oversized body, 415 unsupported media type, 426 `client_update_required`,
429 throttling and 503 key unavailability. Proxy errors may omit JSON.

Keep only the encrypted body and necessary retry state in protected device
storage while delivery remains uncertain. Remove temporary previews with
retry data. Leave personal photo library originals alone.
See [Fake iPad verification](acceptance.md#fake-ipad-feedback-acceptance).

## Ticket access and storage

All active department administrators of the active department can act on
every ticket there, regardless of assignment. Active system roles and
superuser accounts are excluded even with membership. Station and temporary
access do not qualify. Apply the same checks to settings, images and
notifications. Use authenticated, non-cacheable image routes. A ticket
reference helps locate a record but grants no access.

PostgreSQL stores the subject, original validated package and optional closing
note encrypted separately under application keys bound to department, ticket
and field. Lists decrypt subjects without loading images. The server commits
acceptance, quota, replay protection, audit and notification jobs together.
The locked 1 GiB department quota counts encrypted subject, payload and note.
A full store rejects additional usage without evicting tickets. A closing
note can also exceed quota. See [administrator actions](administrator-guide.md#administration--feedback--tickets).

## Notifications

First acceptance queues one job per eligible administrator. Delivery rechecks
permission and account email and uses the department provider independently
of report recipient lists and domain restrictions. Missing recipients or
provider failure leave the ticket available. Check the portal warning and
[worker diagnostics](operations.md#feedback-operations).

The subject is **FireDash – Feedback – Neue Rückmeldung**. Both
[mail alternatives](transactional-email.md) give administrative guidance
only, without links, identifiers, origin, content or attachments. Retry
only explicit transient rejections, five minutes apart, up to three attempts.
Treat uncertain delivery as final. Deletion cannot recall handed-off mail.

## Retention and deletion

Server receipt and closure times govern review and deletion. Open and
in-progress tickets have no automatic expiry. Review them monthly. The
current department period applies retroactively in full 24-hour days from
last closure. Cleanup rechecks policy and closed status under lock. Monitor
[worker backlogs](operations.md#feedback-operations) against the requirement to delete within 24 hours of becoming due.

For accidental sensitive submissions delete the entire ticket and request a
clean submission if needed. Deletion removes content, assignments, origin
and jobs, releases quota and leaves a minimized replay record for 30 days.
Audit actions use technical references without message content. Manage
downloads separately. Logical deletion cannot guarantee immediate physical
erasure from database pages, WAL or backups. Review the
[restore window](operations.md#feedback-operations) before takeover.
