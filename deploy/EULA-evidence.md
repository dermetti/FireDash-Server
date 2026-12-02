<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Local supplementary EULA evidence

This document describes infrastructure installer evidence. Departmental web
evidence uses a separate authoritative database store; see
[departmental evidence and service contracts](EULA-departmental-evidence.md).
The stores do not synchronize or grant Django access to root-only evidence.

`deploy.lib.eula_evidence.EvidenceStore` is the local persistence interface
used by stage 1 under the installer lock. The installer binds its checkout and
legal inputs to the release resolved by stage 0, obtains a successful
[manual outcome](EULA-acceptance.md) via
`verify_document_set()` → `assemble_agreement_set()` → `run_interactive_acceptance()`,
then calls `store.persist(outcome, SoftwareRelease(resolved_commit_sha, requested_ref))`.
Pass `requested_ref=None` when no ref was explicitly requested. The commit is
supplied by the trusted release resolver. There is no defined installer version
in this interface. Preview, selection without the supplementary EULA, decline and cancellation supply no
persistable evidence. There is no JSON import or unattended consent interface.

## Storage and publication

```text
/etc/fire-backend/eula/                         0700 root:root
    .lock                                     0600 root:root
    acceptances/                              0700 root:root
        <acceptance-UUID>/                     0700 root:root
            acceptance.json
            manifest.json
            provider-signing.pub
            EULA.public.de.md
            EULA.public.en.md
            PROVIDER.de.md
            PROVIDER.de.md.minisig
            PROVIDER.en.md
            PROVIDER.en.md.minisig
            EULA.de.md
            EULA.en.md
    current-acceptance.json                    0600 root:root
    audit.log                                 0600 root:root
```

All bundle files are 0600 root:root. The files preserve the original verified
manifest, public key, templates, provider documents, detached signatures and
both exact complete agreements. Persistence uses the bytes retained by the
verifier. It validates the declared metadata, timestamp, eligibility, exact
hashes, reconstruction, both Annex A sections and both signatures before writing.

The state base defaults to `/etc/fire-backend`. Persistence can establish a
missing base as root:root 0750 under checked ancestors. A trusted caller
can explicitly supply its validated `FIREDASH_ETC` base as a path. The store
does not read an ambient environment override. The base and ancestors must be
root-controlled; the base cannot be writable by anyone else. A root-owned
sticky shared directory may be traversed above the base if the next component
is root-owned too. All directory traversal and evidence I/O use descriptor-relative
no-follow opens. Files are bounded, regular and single-link. The API is for
root-operated local Unix storage with directory fsync, atomic same-filesystem
rename and advisory locking. The caller must keep the state outside the
checkout, release and serving roots.

All store operations take an exclusive `flock` on the protected `.lock` while
accessing evidence. Do not replace this file or access the store concurrently
through tools that ignore the lock. Persistence uses exclusive creation in a
private sibling `.staging-<UUID>` directory. It fsyncs every file and the staging
directory, then renames the directory to its final UUID after checking the final
name is unused under the lock. This rename is the authoritative **commit
point**. The parent directory is then fsynced. Repeated manual acceptances get
different UUIDs and preserve prior records. A repeated UUID is rejected.

The current reference is replaced atomically using a private, synced sibling
file. It contains only `schema_version`, `acceptance_id` and
`agreement_set_sha256`. It is a convenience for callers that already know the
organization and trusted release. It cannot establish acceptance by itself.

## Acceptance JSON schema 1

`acceptance.json` is a bounded UTF-8 JSON object. The keys below are all
required and exhaustive. Duplicate keys are rejected at every object level.
Booleans, integers and strings are distinct types. IDs use canonical lowercase
UUIDv4. The UTC acceptance timestamp has six fractional digits and a trailing
`Z`. It must be plausible against the local clock and on or after the effective
date. The two confirmations must both be JSON `true`, the method is
`interactive`, the manifest status is `approved`, and the authoritative language
is `de`. Presentation language is `de` or `en`. The three identity fields
follow the existing interactive limits. Agreement metadata and all digests
are checked against the original manifest or reconstructed bytes as applicable.
Each language hash object contains exactly `de` and `en`, and all SHA-256 digests
are 64 lowercase hexadecimal characters. The Minisign key ID has 16 uppercase
hexadecimal characters. `requested_ref` is null or a bounded ref string
from the trusted release resolver with no control characters. The resolved commit is a full
lowercase 40- or 64-character hexadecimal object ID.

Illustrative record with synthetic identities and digest values:

```json
{
  "schema_version": 1,
  "acceptance_id": "1438fb42-2f91-40cf-a8ea-b02da43cd2cd",
  "organization_legal_name": "Example Rescue Association",
  "representative_full_name": "Alex Example",
  "representative_role": "Operations Lead",
  "authority_confirmed": true,
  "annex_a_confirmed": true,
  "accepted_at": "2026-11-26T12:34:56.000000Z",
  "acceptance_method": "interactive",
  "presentation_language": "en",
  "authoritative_language": "de",
  "agreement_version": "1.0-beta",
  "agreement_revision": 3,
  "provider_revision": 1,
  "effective_date": "2026-11-25",
  "status": "approved",
  "agreement_set_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "assembled_sha256": {
    "de": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "en": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
  },
  "template_sha256": {
    "de": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
    "en": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
  },
  "provider_sha256": {
    "de": "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
    "en": "1111111111111111111111111111111111111111111111111111111111111111"
  },
  "signature_sha256": {
    "de": "2222222222222222222222222222222222222222222222222222222222222222",
    "en": "3333333333333333333333333333333333333333333333333333333333333333"
  },
  "manifest_sha256": "4444444444444444444444444444444444444444444444444444444444444444",
  "public_key_sha256": "5555555555555555555555555555555555555555555555555555555555555555",
  "minisign_key_id": "0123456789ABCDEF",
  "requested_ref": "example-beta",
  "resolved_commit_sha": "0123456789abcdef0123456789abcdef01234567"
}
```

The record stores the declaration time only. The audit event, when written,
has its own event time. No event or record indicates installation completion,
independent verification of identity or authority, operational safety
certification, fallback testing or organizational approval.

## Historical validation, applicability and repair

- `read_historical(acceptance_id)` checks bundle shape, filesystem metadata,
  JSON schema, identity, timestamp, eligibility, metadata, all exact hashes and
  byte-for-byte deterministic reconstruction. The bundled key provides format
  and key ID information here. The return value establishes internal
  consistency only.
- `verify_historical(acceptance_id, trusted_legal_dir)` additionally requires
  exact matching independently trusted historical release-local manifest,
  templates and public key, then verifies both retained signatures with
  local Minisign. The caller must authenticate the historical release
  independently. Selecting the record's own artifacts as a trust source
  provides no independent verification.
- `find_applicable(legal_dir, organization, acceptance_id=None)` uses the
  current trusted release's local legal directory. With no explicit UUID it
  checks the current reference and its digest against the bundle. It requires
  exact organization-name equality, complete eligible evidence, exact local
  manifest and key bytes and hashes, matching templates, and valid retained
  provider signatures. The trusted manifest pins the provider hashes and
  agreement metadata, so validating the reconstructed complete agreements
  establishes the current agreement-set identity offline. A different
  release commit alone does not affect reuse. Changed legal inputs or a
  different organization return no match. A missing store or reference returns
  no match. Unsafe or corrupt state and validation failures raise
  `EULAError`. There is no automatic search for another record.
- `repair_current(legal_dir, organization, acceptance_id)` explicitly
  revalidates the selected record against the provided trusted release and
  organization, fsyncs the historical directory and atomically sets the
  reference. It can remove a bounded incomplete audit tail and logs a repair.
  It does not publish a new acceptance, recover damaged committed documents or
  follow unsafe reference links. Operators must address unsafe paths or
  complete audit-line corruption separately before retrying.

A successful persistence return always means a complete bundle was published.
Inspect `PersistenceResult.bundle_synced`, `reference_updated` and
`audit_written`. A false bundle flag means directory durability was not
confirmed and auxiliary updates were skipped. False auxiliary flags mean the
phase did not finish confirming success. A replaced reference or an earlier
audit event in the same call can already be visible. Keep the UUID, validate
the historical evidence and use explicit repair. Do not request acceptance again
solely to retry those updates. Ordinary staging failures clean the caller's
staged files when the filesystem permits and publish nothing. An uncatchable
exit, SIGKILL, abrupt power loss or failed cleanup can leave a private staging
directory or reference temporary file. These names are never treated as
evidence. After a crash the previous or newly published state may survive,
depending on which directory entries reached durable storage. Inspect using
the store's validators and an authenticated release before taking action.
There is no automatic sweep or deletion of historical evidence.

The installer keeps the UUID from the manual result before calling `persist`.
If a cleanup failure, an ordinary interruption or an incomplete result leaves
publication uncertain, it reports the UUID, checks that the published evidence
matches the manual result, then attempts repair under the original UUID. It
continues only after persistence or repair has confirmed the bundle and
auxiliary updates. If automatic repair fails, note the UUID. On a subsequent
`--eula-interactive` run against the same legal inputs, enter the actual
organization name, explicitly confirm it still operates this installation,
then enter the previously reported UUID at the repair prompt. An explicit
UUID that cannot be reconciled stops that run before a new acceptance is
requested. After SIGKILL or power loss, an operator may need to inspect
protected evidence to identify the UUID; review the historical bundle and
trust context before collecting another acceptance.

## Audit and privacy

`audit.log` is root-only JSON Lines. Each bounded line has a UTC `timestamp`,
an `event`, a UUID or null in `acceptance_id`, a digest or null in
`agreement_set_sha256`, and the fixed `outcome` value `ok` or `invalid`.
Events include `acceptance_persisted`, `acceptance_validated`,
`current_reference_updated`, `invalid_evidence` and `evidence_repaired`.
No identity, raw documents, signatures or arbitrary errors go into the audit.
Unsafe store access or an unavailable audit file can prevent writing a failure
event. A successful cryptographic or applicability query must also be able to
append its audit event before returning.

The append is serialized under the same lock. The writer bounds and checks the
tail, appends one line, and syncs the file and its directory. On a short write,
sync failure or Python interruption it attempts to roll back only that append.
An incomplete trailing line left by a crash blocks further appends until explicit
repair. Repairs record the repair event, without claiming a previously missing
event occurred. This log has no independent integrity chain or tamper-proofing.
The published historical bundles remain authoritative.

The signatures authenticate the provider documents. The local evidence records
a self-declared acceptance and uses the host clock. Local integrity checks and
filesystem isolation resist unprivileged modification but do not provide
independently trusted identity, time or protection from an administrator with
unrestricted root access. Clones and transfers do not establish acceptance by
a new organization. The installer asks the operator for the exact
organization and explicit confirmation before validating any reference.

The operating organization is responsible for lawful retention, restricted
access, appropriately protected backups and deletion when appropriate. Keep
all artifacts local and out of routine diagnostics, release archives, support
collections, emails and telemetry. The application backup currently selects
database, plans, publications and `/etc/fire-backend/credentials` explicitly.
The TLS backup selects TLS artifacts separately. The deployment verifier does
not collect evidence, and the Nginx configuration has no route serving the
evidence directory. Preserve those boundaries. Whole-host backup or support
collection tools need explicit exclusions or separate authorized handling with
access controls appropriate to acceptance evidence. The general application
restore targets an isolated restore directory and does not reconcile records.

The installer reports when maintenance proceeds without established current
supplementary acceptance. The path under AGPLv3 with the applicable Section 7 terms without the supplementary EULA runs independently of the EULA evidence
store and leaves any reference and historical evidence in place. Local reuse,
acceptance and reconciliation take place before application changes. They do not
record installation completion, operational approval or independent verification
of an operator's identity.


## Protected factual acknowledgments

Explicit safety and licensing acknowledgments are independent of supplementary
acceptance, decline and installation completion. Under the installer lock,
the installer durably writes each factual acknowledgment at the time of the
operator's confirmation. The root-owned directories `/etc/fire-backend/safety`
and `/etc/fire-backend/licensing` use mode `0700` and their records use `0600`.
Licensing records retain the AGPL version, the exact hashes of the license and
both Section 7 documents, and the original UTC timestamp. The installer
migrates valid existing licensing dates and identities from trusted status
without requesting confirmation again. Both Section 7 documents must
declare the same revision. The revision is display metadata. Changes to
either document's exact bytes still require acknowledgment.

## Application-readable infrastructure status

The root-controlled runtime projection records the current infrastructure
decision even when the path without the EULA was selected. Schema 2 adds the
decision's trusted agreement-input identity and UTC timestamp, the safety
revision and exact bilingual hashes with UTC acknowledgment time, and the
licensing version and exact license and additional-terms hashes with a separate
UTC acknowledgment time. Schema 1 remains readable. Missing fields remain
unrecorded. The installer stages the projection under its lock and publishes
it after release activation. The web service reads the application projection and its release-local files.


The installer stages a minimal informational projection under its deployment
lock and publishes it after activation, before starting the application socket.
`/var/lib/fire-backend/legal-status` is root-owned, group `fire_backend`, mode
`0750`. Its `infrastructure.json` is root-owned with the same group and mode
`0640`. The parent path is checked for root ownership, unsafe write access and
symlinks. The installer publishes the file by atomic rename. Application
startup and recovery proceed if publication fails or status is unavailable.

Under the same lock, legal preflight retires a superseded projection as soon as
the operator confirms a different actual organization, or before new manual
acceptance evidence is persisted. When reusing a different UUID, preflight
retires the old scope after verifying the replacement and, for explicit repair,
before changing the evidence-store reference. Retirement unlinks the affirmative
file and synchronizes its directory before writing a non-affirmative projection.
These steps happen independently of the temporary stage and release activation.
If staging or deployment then fails, the old UUID cannot provide department
coverage. A later interactive run can validate and publish the applicable
acceptance again.

If retirement fails or its durability cannot be confirmed, the installer
reports the previous UUID and stops the supplementary path. If the filesystem
rejects the unlink or directory sync, the previous projection may remain or
reappear after a crash. Treat that status as unverified until the protected
filesystem is repaired and retirement or replacement succeeds. If the replacement
write fails after the unlink was synced, the status and operating-model
declaration may be temporarily unavailable. Explicit selection without the supplementary EULA and unattended
maintenance remain available and do not publish acceptance from evidence.

Schema version 1 contains the initial declared `operating_model`
(`self_hosted`, `hosted` or null) and an optional `acceptance` object. The object
contains the acceptance UUID, agreement version and revision, provider revision,
agreement-set digest, manifest and public signing-key digests, and the UTC
acceptance and verification times. It contains no organization or representative
identity, agreement text, signatures or raw historical evidence. The
application checks the projection against the release-local legal inputs when
displaying status. The checks use no provider traffic. An ordinary software
commit change leaves matching legal inputs applicable. Missing, malformed or
incompatible data cannot establish current acceptance. Nginx and the existing
application and TLS backup selections remain separate from this path.

The same directory can contain `accepted-documents`, a bounded binary file
with both exact accepted Markdown documents, published together by atomic
rename. It has the same root owner, group and mode as `infrastructure.json`.
Readers reject unsafe ancestors, symlinks, extra hardlinks, extended ACLs and
unexpected ownership or permissions. Its header binds it to the active
acceptance UUID, acceptance timestamp, agreement and provider revisions and
trusted manifest and key digests. The canonical agreement-set digest binds
the hash of each language document. The application checks both document
hashes and the active status before serving either language.

The installer verifies the specific retained bundle and signatures locally
before publishing. Unchanged maintenance can backfill or repair this file for
the acceptance already named by the trusted current projection. This uses the
existing UUID and original acceptance timestamp, including when there is no
interactive terminal. Missing, damaged or mismatched documents yield an
unavailable page with recovery guidance while legal status continues to
reflect the acceptance. Retirement stops the active endpoint serving the
old documents. Fresh review still verifies provider inputs online.

The same status directory can contain a separate bounded
`acceptance-identity.json` projection with the exact legal organization,
representative name and position from the verified retained record. These
are self-declared details. The installer atomically publishes the file with
mode `0640` and owner `root:fire_backend` in the protected `0750` status
directory. The identity payload digest covers the fields and the same
acceptance binding used for the documents. The application validates that
binding against active status and checks permissions, links, ACLs, schema,
field limits and digest before use.

Only the system administrator workflow for confirming the designated
department's coverage reads these values. Ordinary status, navigation and
attention exclude them. Confirmation rechecks identity and applicability
under the association lock after recent reauthentication. Missing or invalid
identity blocks new confirmation and leaves existing confirmed coverage
intact. Maintenance backfills or repairs the file from the exact current
retained bundle without prompting or contacting the provider. When both
documents and identity need repair, the installer verifies the bundle once.

The evidence store remains authoritative. The projection reports what the
installer verified for the actual operator at the time. Explicit maintenance
without the supplementary EULA records the choice while preserving prior
applicable evidence. An explicit operator change retires the earlier scope even if the
operator later declines and independently chooses to proceed without the supplementary EULA. Historical evidence
remains available through the protected evidence store. After transfer
or cloning, review the own-department association explicitly and validate or
establish any intended acceptance through the installer. A database association
does not grant access to the root-only evidence or transfer consent.

The database holds one explicit own-department designation and, when separately
confirmed, the UUID whose represented organization and scope the administrator
attested. Removing the designation clears that binding without changing the
filesystem evidence. The system administrator can then explicitly designate the
correct department. These actions require recent reauthentication and create
audit events. Guest decisions and acceptance evidence are handled through the
departmental Legal workflow.
