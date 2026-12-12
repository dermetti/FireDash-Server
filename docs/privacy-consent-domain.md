<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Privacy consent domain

PM-02.1, PM-02.2 and PM-03.1 implement the internal identity, versioned forms,
consent engine and operational identity reconciliation
for [Privacy Management PRD 2.1](FireDash_Privacy_Management_PRD_2.1.md).
The PM-01 database constraint continues to keep the portal disabled.

## Schema

| Record | Stored fields and invariants |
| --- | --- |
| `PrivacySubject` | UUID, department, current email, optional first and last names, optional station, creation and update timestamps. The database requires a nonempty, lowercase, space-trimmed ASCII representation and makes it unique within the department. Django validates the address, strips surrounding whitespace, lowercases the ASCII local part, and converts the domain to lowercase IDNA ASCII. |
| `ConsentDefinition` | Stable UUID and department. PostgreSQL prevents changes to this identity and its department. |
| `ConsentDefinitionVersion` | Internal bigint ID, definition, sequential text version number, semantic purpose revision, title, original Markdown, explicit accept and decline labels, sorted scope array, creation timestamp, responsible user, and lowercase SHA-256 fingerprint. The database checks positive revisions, uniqueness per definition and version number, canonical scope sets, fingerprint format, and append rules. |

The subject's optional station and department are checked together by a composite
foreign key backed by a unique Station index on `(id, department_id)`. It covers
ORM bulk writes and changes at either end of the relationship. A normal Django
Station deletion clears the optional link. The migrations create no subjects,
definitions, versions or operational records and leave existing records intact.

The internal subject creation and version append services require active,
explicit Department Administrator membership. They lock the department and
actor and recheck persisted authorization before writing. Appending to an
existing definition also locks that definition. A missing or foreign definition
ID receives the same denial. Audit writes are in the same transaction. Audit
metadata omits subject email and names and omits the original consent content.
No subject or definition management views, routes or Django admin registrations
are exposed. The ORM is a trusted persistence layer. It does not authenticate
the caller or verify which person controls a mailbox. Portal email changes and
administrative identity review UI remain deferred.

## Text versions and semantic purpose revisions

The first version and first purpose revision are both 1. Each append increments
the text version. An explicitly classified editorial change keeps the current
purpose revision and scope set. A semantic change increments the purpose
revision by one and may keep or change the scope set. A scope change always
requires a semantic change. Meaning is classified by the responsible
administrator. Automated text comparison cannot classify a purpose change.
The empty scope set is valid. Publication enforces unique technical scope
assignment across blocks. The responsible administrator classifies purpose
changes and determines whether the original wording covers every assigned scope.
New definition versions and published blocks require distinct, nonblank answer
labels after trimming surrounding whitespace. Previously stored text is preserved
and must meet these checks before it can appear on a published form.

The append trigger locks the parent and checks these numeric and scope
transitions against the latest version. PostgreSQL rejects updates to version
rows and definition identities, including bulk writes by the table owner.
Delete and truncate are blocked for non-owner roles. The database owner can
remove rows, so a future authorized retention workflow can remove eligible
history. Such a workflow must preserve the latest version of any continuing
definition for allocation, account for portal and declaration evidence references, and define
any whole-definition removal. This package schedules no deletion and chooses
no retention periods.

## Content fingerprint

`ConsentDefinitionVersion.canonical_content()` serializes a JSON object with the
following keys, sorted lexicographically by the encoder.

- `format` with the fixed string `firedash-consent-definition-v1`
- `definition_id` as a lowercase, hyphenated UUID
- `version_number` and `purpose_revision` as decimal JSON integers
- `title`, `markdown_body`, `accept_label`, and `decline_label` as exact stored strings
- `scopes` as a lexicographically sorted array of technical scope strings

It uses Python JSON serialization with `ensure_ascii=False` and separators
`(",", ":")`, then encodes the output as UTF-8. There is no trailing newline or
Unicode normalization. JSON escaping preserves embedded line endings and
other original text. The application stores the SHA-256 digest as 64 lowercase
hex characters. Author and timestamp are separate attribution fields outside
the content digest. Direct SQL and bulk inserts are trusted database write
paths. PostgreSQL enforces fingerprint shape and row immutability. It leaves
content hashing to the normal application insertion path.

## Portal versions, declarations and projections

| Record | Stored fields and invariants |
| --- | --- |
| `PrivacyPortalVersion` | UUID, department, sequential version number, publisher, UTC publication time, complete JSON content snapshot and SHA-256 digest. The ordered blocks retain the stable definition UUID, exact definition version ID and version number, purpose revision, original Markdown, labels, scopes, fingerprint and scope applicability start. The general content includes the title, preamble, controller, contact, version and exact content of privacy information, confirmation, withdrawal and both email templates. |
| `PrivacyDeclaration` | UUID, subject, department, per-subject sequence, kind, previous declaration, portal version for a full submission, UTC server time, authentication method, UUID idempotency key and request digest. The hashed snapshot includes the confirmed names, subject email, station ID, name and short code when assigned, exact form and privacy information for a submission, and the ordered decisions. A withdrawal retains each original granted block, the originating event and declaration identifiers, evidence and portal digests, and original withdrawal text. |
| `ConsentEvent` | Internal ID, declaration, department, subject, exact definition version, stable definition, purpose revision, position, event kind and exact historical scopes. Submissions record a grant or decline for each block. Withdrawals use a distinct withdrawn event. |
| `EffectiveConsent` | Unique subject, definition and purpose revision, with a pointer to the latest explicit event for that purpose. |
| `EffectiveScopeConsent` | Unique subject and technical scope, with a pointer to the latest explicit event covering that scope. |

The schema uses composite foreign keys to bind subjects, portal versions,
previous declarations, events and projections to their owning tenant or subject.
Ordered version and declaration numbers are unique, a declaration must link to the
preceding sequence for the same subject, and event position and purpose are unique
within a declaration. Event triggers require the scopes and purpose revision
of the referenced definition version. A scope projection can only point to an
event for that subject covering the specified scope. A row trigger makes the
subject UUID and department immutable even in direct SQL. PM-01's activation
constraint still applies. These migrations create no evidence, consent decisions,
subjects or operational records.

Publication and the private decision writers are the trusted insertion paths
for canonical JSON and for the complete event and projection set. PostgreSQL
enforces digest format, relationships, and immutability. It does not derive hashes
from JSON or independently confirm presentation, completeness of an arbitrary
SQL insert, or which person authenticated. Portal block references inside
JSON are verified against department-scoped immutable definition versions
when publishing and when recording evidence. Definition versions referenced
by events are protected by database foreign keys. A future retention workflow
must also preserve definition versions referenced within retained portal snapshots.

All three evidence tables, plus the PM-02.1 definition history, reject SQL
updates, including updates by the table owner. The production runtime has
SELECT and INSERT on evidence. The definition parent also grants UPDATE on
its ID column alone so that PostgreSQL permits the append path to lock the row.
The definition trigger rejects actual updates. Delete and truncate require
the table owner and remain subject to foreign key dependencies. The owner
path is reserved for a future controlled retention workflow. This package
selects no retention periods and schedules no cleanup.

## Canonical portal, declaration and request digests

Portal, declaration and request objects each carry a separate format identifier
(`firedash-privacy-portal-v1`, `firedash-privacy-declaration-v1` and
`firedash-consent-request-v1`). The encoder uses sorted object keys, compact
JSON, UTF-8, direct Unicode, and no trailing newline. It rejects nonfinite
numbers. UUIDs use lowercase hyphenated strings and timestamps use ISO 8601
UTC with six fractional digits and a `+00:00` offset. Array order is significant.
Markdown, labels and privacy information retain their exact whitespace and
line endings. The resulting SHA-256 hashes are stored as lowercase hexadecimal.

The portal hash covers the identifier, department, version, publisher, publication
time, every configured field and ordered block. The declaration hash covers
the identifier, subject, department, kind, previous identifier, sequence,
authentication method, timestamp, identity and station snapshots, form snapshot
when applicable, decisions and request hash. A full submission's request hash
covers the authentication method, kind, presented form UUID, expected latest
declaration UUID, confirmed names and explicit answers sorted by stable definition
UUID. A withdrawal request uses its authentication method and either one
definition UUID and revision or the full-withdrawal action. The idempotency key
is scoped by subject and stored separately from the request hash. There are no
IP addresses, link tokens, or reauthentication secrets in evidence.

## Applicability, locking and replay

The department's highest published portal version is authoritative. A standalone
definition append has no effect until selected for publication. The historical
purpose read returns the last explicit decision regardless of current applicability.
Scope refusals, including withdrawals, survive retirement, replacement,
deactivation and changed expectations. Only a fresh explicit grant in a valid
current form covering that scope clears the refusal. A grant applies to the same
definition, purpose revision and covered scope while that mapping remains
continuously published. Editorial changes preserve continuity. A gap or a
different revision or mapping starts a new applicability window, so reintroducing
an old block cannot revive an earlier grant. Missing or inapplicable decisions
resolve to `UNDECIDED` without creating rows.

Publication and decision writers take the exclusive `lock_department_sources()`
advisory lock before locking the Department row. Publishing rechecks persisted
administrator authorization and locks the actor. Decisions lock the department-owned
subject next. The existing subject and definition management paths take the
Department lock before their target locks and acquire no advisory lock afterward.
Consent reads use no advisory lock. Scope reads select the event and current
publication in a single statement. Future callers that modify consent must
acquire the exclusive source lock first, including when composing transactions.

With the subject locked, an exact idempotent replay returns the original
declaration before evaluating staleness. It creates no events, projection changes,
or audit activity and cannot restore a decision changed later. Reusing the key
with different request data conflicts. A new full submission must match both
the current publication UUID and the subject's latest declaration UUID.
Every displayed block, including scope-free blocks, requires an explicit grant
or decline. In case of conflict the caller must present the form again and request
fresh confirmation. Publication has no need to change existing projections.

A single withdrawal applies to a granted purpose revision. Full withdrawal
selects every purpose revision whose last explicit event is a grant, including
retired and scope-free purposes. Withdrawal uses original scope evidence and
is independent of the current form. Withdrawal events are ordered by definition
UUID and purpose revision. If several withdrawn grants cover the same scope,
the last event in that stable order supplies its projection pointer. All affected
scopes become declined. The existing audit entry captures the declaration ID,
kind and decision counts without names, email, text, tokens or IP. Evidence,
events, projections and audit all commit together.

The decision writers are private server primitives. The authentication-method
field records an assertion from the future authenticated member workflow.
This package provides no authentication mechanism, public or administrative
submission path, member views, builder, notifications, data transfers or
automatic restoration of operational records.

## Policy evaluator

The evaluator accepts the action, its relevant scope, the current consent
state and the department expectation for that scope. Its result describes
consent eligibility only. Existing operational authorization, identity
resolution and legal processing checks are still required where applicable.

| Action | Undecided | Granted | Declined |
| --- | --- | --- | --- |
| Ordinary manual write, regular import, or inclusion in a new publication | Eligible | Eligible | Blocked |
| Portal transfer | Requires a grant | Eligible | Blocked |
| Personnel or phonebook publication rollback | Unavailable | Unavailable | Unavailable |
| Report receipt | Existing authorization required | Existing authorization required | Blocked |

Only expected, undecided consent raises the administrative attention flag.
Portal activation is outside the evaluator's inputs, so deactivation cannot
cancel a refusal. The evaluator is pure. An internal, tenant-scoped service
combines it with the projected decision and current expectation. Operational
callers and enforcement remain deferred.

## Operational identity and reconciliation

`Person.privacy_subject` and `PhonebookEntry.privacy_subject` are optional.
PostgreSQL composite foreign keys bind each link to the record's department.
A partial unique index permits one active Person per subject, independently
of how many historical Person or phonebook records share the subject.
A subject with operational links is protected from deletion. Person and
PhonebookEntry UUIDs and all existing operational attributes are preserved.
The migrations add nullable columns and an empty case table and create no
subjects, links or consent decisions. PM-01's activation guard continues to apply.

`PhonebookEntry.personal_email` is optional and stored as null when blank.
Application writes use the same trimming, ASCII local-part lowercasing and
IDNA domain normalization as the subject email. PostgreSQL checks the
stored representation. The value is independent of report-recipient rules
and remains server-side. The existing CSV, form and tablet formats omit both
this field and the subject link.

`IdentityReconciliation` holds one current review state per subject and
operational-record pair. Each case has a UUID, department, subject, exactly
one typed Person or PhonebookEntry reference, status, match basis, conflict
reason when applicable, identity fingerprint and timestamps. Separate partial
unique indexes protect the two pair types. Composite foreign keys protect
tenant membership at both ends. Django removes a case when its referenced
record is deleted. The existing audit retains the resolution entry.
Reevaluation can update the case in place after relevant evidence changes.

Matching works from either side. An existing subject UUID is authoritative
for the stored link, and contradictory evidence about that link or a competing
candidate remains visible. An administrator may explicitly select another
existing record, including one with no inferred match. Candidate priority
after an existing link is normalized email, exact first and last names with
the same station, then exact names alone. Name comparison uses NFKC, Unicode
case folding, and collapsed Unicode whitespace. Different or absent stations
reduce a name match's priority. For a Person, only an effective HOME assignment
supplies station context. A temporary assignment has no effect, and conflicting
effective HOME assignments flag contradictory evidence. Anonymized Person
records and phonebook contacts without both individual names are excluded from
natural-person matching. A phonebook contact made functional after linking is
flagged for review without treating it as a new candidate.

Ordinary inventory reconciliation writes proposals and conflicts. The current
legacy Person email and the phonebook personal email are candidate evidence.
Neither proves present ownership or the association of the address with the
operational record. The private verified-email linking primitive requires the
caller to have independently verified the identity match for the exact pair
and to supply the verified address. It rechecks current evidence and rejects
ambiguous, contradictory, ineligible or unchanged rejected matches. PM-03.1
provides no verifier or caller supplying that assertion. No match creates
no identity or operational record.

The fingerprint is SHA-256 over compact UTF-8 JSON with sorted keys, exact
Unicode encoding and no trailing newline. Its version string is
`firedash-identity-reconciliation-v1`. It includes department, subject and
operational record identifiers and type, normalized names and email, sorted
effective station IDs, the target's current link, matching eligibility and
Person lifecycle. For active Personnel it also includes any other active
record already occupying the subject's link. It excludes telephone numbers,
job titles and incidental timestamps. An unchanged rejection stays suppressed.
A change to the fingerprint allows reevaluation. Open conflicts remain visible
when their original clues disappear, and their current status then requires
explicit review. The case read API returns persisted results without scanning
or writing, so callers should refresh cases when they need current evidence.

Inventory refresh and resolution require a persisted active Department
Administrator. Station and System Administrator roles confer no access on
their own. Mutations acquire the exclusive department source advisory lock
before Department, actor, subject, operational target and case row locks, as
applicable. The department lock is acquired before rechecking administrator
membership, and the source lock serializes matching with existing operational
writers. A confirmation verifies the reviewed fingerprint, match basis and
conflict, and rechecks the current link and active-Person constraint. A record
already linked to another subject or a second active Person produces a
persisted conflict. Confirming another record requires an explicit selection.
Successful resolutions update the case and, where applicable, the link and
audit within the same transaction. The audit contains the case UUID, record
type and whether a link was created. It contains no names or addresses.
A link never supplies consent or operational authorization.

Existing offboarding and anonymization retain their current lifecycle behavior.
PM-03.1 excludes anonymized Personnel from matching but leaves any existing
privacy link and review references in place. A future anonymization and
retention workflow must deliberately detach those references as appropriate
before treating the record as unlinkable. Evidence and subject history need
separate retention handling. Subject consolidation and assessment across
historical subject identities belong to PM-03.2. Automatic reconciliation
from existing operational CRUD, review UI, member workflows and consent
enforcement remain deferred.
