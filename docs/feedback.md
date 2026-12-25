# Department feedback v1 · Swift handoff

[MAIL-01](MAIL-01.md) supersedes the original PRD notification subject.
The plain and HTML alternatives retain the same minimal guidance without links.

The authenticated tablet configuration and signed manifest configuration optionally include
the following object. Absence disables submission. Use the actual advertised deployment
values. There is no email fallback. Display the privacy notice and limits in
[PRD sections 2–3](FireDash-FEEDBACK-01-PRD-v1.1.md) before sending.

```json
{"feedback":{"kid":"feedback-1","public_key_pem":"<SPKI PEM>","max_request_bytes":12582912,"max_jpeg_bytes":2097152,"max_attachments":3,"max_image_pixels":16000000,"max_subject":150,"max_description":5000,"retention_days":30}}
```

POST /api/v1/tablet/feedback-submissions with installation Bearer authentication,
application/json and exactly the five RFC 7516 flattened JWE string members
protected, encrypted_key, iv, ciphertext, tag. Every binary encoding uses unpadded
canonical Base64URL. Use fresh random 32-byte CEK and 12-byte IV, 16-byte tag,
RSA OAEP with SHA256 and MGF1 SHA256, empty label, AES-256-GCM and ASCII bytes
of the encoded protected string as AAD. Use only the feedback key. The decoded
UTF-8 protected object has precisely these members. UUID strings use lowercase
hyphenated form. Use the current installation, department and station configuration.

```json
{"typ":"firedash-feedback+jwe","alg":"RSA-OAEP-256","enc":"A256GCM","kid":"feedback-1","package_version":1,"schema_version":"transport-json-v1","submission_id":"00000000-0000-4000-8000-000000000002","report_id":"00000000-0000-4000-8000-000000000001","installation_id":"00000000-0000-4000-8000-000000000003","department_id":"00000000-0000-4000-8000-000000000004","station_id":"00000000-0000-4000-8000-000000000005","submitted_at":"2026-12-17T10:00:00Z"}
```

Use new submission and report UUIDs for every new message. Times use RFC3339 with
zone and optional 1–6 fractional digits. New submissions allow 24 hours past and
five minutes future. Duplicate JSON members are invalid. The decrypted UTF-8 package is

```json
{"report":{"data":"<document bytes>","size":1,"sha256":"<hex>","attachment_ids":[]},"attachments":[]}
```

Replace sizes with exact decoded byte counts and hashes with lowercase SHA256 hex
of the exact bytes. See the [complete ReportDocument example](../apps/feedback/document.json)
and [deterministic package and digest](../apps/feedback/vector.json).
Use the report v1 text rules and trim title and description before finalizing.
Only section feedback with one text block description is allowed. With images append
a second block and use these corresponding entries for every image.

```json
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

201 returns `{"status":"accepted","ticket_id":"<server UUID>"}`. Keep the exact
encrypted HTTP body for retry. A byte-identical replay returns 200 even at quota,
a changed body with the same ID returns 409 submission_conflict. GET
/api/v1/tablet/feedback-submissions/{submission_id}/status uses the same Bearer
authorization and returns 200 with the same receipt or 404 not_found outside
the original scope or for an unknown ID. Both return only `{"status":"accepted"}`
for recognized deleted submissions. Discard local retry data on acknowledgement,
cancellation, unpairing or after 24 hours. Never infer success from a timeout.
Other errors include 400 invalid_package or invalid_submission_time, 401/403
authentication or scope failure, 409 quota_exceeded, 413 oversized body, 415
media type, 429 throttling and 503 key unavailability. Proxy errors may omit JSON.
For Alpha use the [Fake iPad acceptance commands](acceptance.md#fake-ipad-feedback-acceptance).
