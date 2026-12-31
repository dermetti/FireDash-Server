<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Privacy consent domain

PM-02.1 through PM-03.2 implement internal identity, versioned forms, the consent
engine, operational identity reconciliation and canonical subject families
for [Privacy Management PRD 2.1](FireDash_Privacy_Management_PRD_2.1.md).
The Portal Builder publishes immutable versions. Department administrators
control access separately for Alpha acceptance.

## Department activation

Migration `privacy.0015_portal_activation` drops only the unconditional
disabled constraint. Missing policies and new policies default to off. A
dedicated POST requires the existing authenticated administration session,
CSRF and recent reauthentication. The server takes the Department source,
Department, administrator and policy locks, rechecks active membership and
excludes system administrators and superusers. The ten-minute signed review
binds the actor, Department, desired and previous states, policy timestamp,
publication ID and digest, and the canonical address for activation.

Activation checks the current v1 digest, identity, required text, templates,
block fingerprints and Department references, HTTPS route, published Impressum,
effective provider and recipient policy. It performs no network check.
Publication changes the current form without changing access. Neither operation
sends invitations or records decisions. Deactivation requires no working
provider, address or publication. The 0007 and 0008 triggers revoke access and
cancel pending invitations in the same transaction. Interrupted sends remain
uncertain. Reopening requires a new review and fresh credentials. These changes
leave decisions, evidence, expectations and retention deadlines intact.

## Schema

| Record | Stored fields and invariants |
| --- | --- |
| `PrivacySubject` | UUID, department, current email, optional first and last names, optional station, optional canonical subject, creation and update timestamps. The database requires a nonempty, lowercase, space-trimmed ASCII representation and makes it unique within the department. Django validates the address, strips surrounding whitespace, lowercases the ASCII local part, and converts the domain to lowercase IDNA ASCII. |
| `ConsentDefinition` | Stable UUID and department. PostgreSQL prevents changes to this identity and its department. |
| `ConsentDefinitionVersion` | Internal bigint ID, definition, sequential text version number, semantic purpose revision, title, original plain text, explicit accept and decline labels, sorted scope array, creation timestamp, responsible user, and lowercase SHA-256 fingerprint. The database checks positive revisions, uniqueness per definition and version number, canonical scope sets, fingerprint format, and append rules. |

The subject's optional station and department are checked together by a composite
foreign key backed by a unique Station index on `(id, department_id)`. It covers
ORM bulk writes and changes at either end of the relationship. A normal Django
Station deletion clears the optional link. The migrations create no subjects,
definitions, versions or operational records and leave existing records intact.

The internal subject creation and version append services require active,
explicit Department Administrator membership. They lock the department and
actor and recheck persisted authorization before writing. Subject creation
takes the exclusive department source advisory lock first. It returns an
existing active subject for the same normalized email and leaves its existing
details intact. A retired email remains reserved in its own department and
the service refuses to reuse it. Appending to an existing definition also locks
that definition. A missing or foreign definition
ID receives the same denial. Audit writes are in the same transaction. Audit
metadata omits subject email and names and omits the original consent content.
Subject management and standalone definition editing have no exposed views, routes
or Django admin registrations. The Portal Builder is the administrative
publication path for consent definitions. The ORM is a trusted persistence
layer. Caller authentication and mailbox ownership checks belong in the future
member workflow. Portal email changes and administrative identity review UI
remain deferred.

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
| `PrivacyPortalVersion` | UUID, department, sequential version number, publisher, UTC publication time, complete JSON content snapshot and SHA-256 digest. The ordered blocks retain the stable definition UUID, exact definition version ID and version number, purpose revision, original plain text, labels, scopes, fingerprint and scope applicability start. The general content includes the title, preamble, controller, version and exact content of privacy information, confirmation, withdrawal and both email templates. |
| `PrivacyDeclaration` | UUID, subject, department, per-subject sequence, kind, previous declaration, portal version for a full submission, UTC server time, authentication method, UUID idempotency key and request digest. The hashed snapshot includes the confirmed names, subject email, station ID, name and short code when assigned, exact form and privacy information for a submission, and the ordered decisions. A withdrawal retains each original granted block, the originating event and declaration identifiers, evidence and portal digests, and original withdrawal text. |
| `ConsentEvent` | Internal ID, declaration, department, subject, exact definition version, stable definition, purpose revision, position, event kind and exact historical scopes. Submissions record a grant or decline for each block. Withdrawals use a distinct withdrawn event. |
| `EffectiveConsent` | Unique active canonical subject, definition and purpose revision, with a pointer to an explicit event for that purpose in the same family. |
| `EffectiveScopeConsent` | Unique active canonical subject and technical scope, with a pointer to an explicit event covering that scope in the same family. |

The schema uses composite foreign keys to bind subjects, portal versions,
previous declarations and events to their owning tenant or subject. Ordered
version and declaration numbers are unique, a declaration must link to the
preceding sequence for the same original subject, and event position and
purpose are unique within a declaration. Event triggers require the scopes
and purpose revision of the referenced definition version. Projection event
foreign keys preserve the evidence reference. Row triggers validate its
definition and revision or its covered scope, and check that its originating
subject and the active projection owner belong to the same canonical family
and department. The subject UUID and department remain immutable even in
direct SQL. These migrations create no evidence, consent decisions,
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
(`firedash-privacy-portal-v2`, historically `firedash-privacy-portal-v1`, `firedash-privacy-declaration-v1` and
`firedash-consent-request-v1`). The encoder uses sorted object keys, compact
JSON, UTF-8, direct Unicode, and no trailing newline. It rejects nonfinite
numbers. UUIDs use lowercase hyphenated strings and timestamps use ISO 8601
UTC with six fractional digits and a `+00:00` offset. Array order is significant.
Plain text, labels and privacy information retain their exact whitespace and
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
purpose read returns the canonical family's effective decision for the purpose
revision regardless of current scope applicability. The declaration read
returns the exact original subject's declarations in sequence order.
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
subject next. Definition append takes the Department lock before its target lock
and acquires no advisory lock afterward. Consent reads use no advisory lock.
Scope reads resolve the canonical owner, pointer and current publication in a
single statement. Future callers that modify consent must
acquire the exclusive source lock first, including when composing transactions.

With the subject locked, an exact idempotent replay returns the original
declaration before evaluating staleness. It creates no events, projection changes,
or audit activity and cannot restore a decision changed later. Reusing the key
with different request data conflicts. New writes require an active subject.
The replay lookup remains scoped to the exact original subject and its key,
including when that subject has since retired. A future caller must
authenticate and authorize access before invoking any decision writer.
A new full submission must match both the current publication UUID and the
active subject's latest declaration UUID.
Every displayed block, including scope-free blocks, requires an explicit grant
or decline. In case of conflict the caller must present the form again and request
fresh confirmation. Publication has no need to change existing projections.

A single withdrawal applies to a granted purpose revision. Full withdrawal
selects each granted definition and revision in the canonical projection once,
including retired and scope-free purposes and grants inherited from a retired
subject. It records the selected authentic grant's exact scope and historical
form evidence. Withdrawal is independent of the current form. A survivor with
no earlier declaration begins its own chain at sequence 1. Its identity
snapshot uses its own stored names where available, and leaves unset names
blank when it has no prior confirmation of its own. Withdrawal events are ordered by definition
UUID and purpose revision. If several withdrawn grants cover the same scope,
the last event in that stable order supplies its projection pointer. All affected
scopes become declined. The existing audit entry captures the declaration ID,
kind and decision counts without names, email, text, tokens or IP. Evidence,
events, projections and audit all commit together.

The decision writers are private server primitives. The authentication-method
field records an assertion from the future authenticated member workflow.
The decision engine provides no authentication mechanism or public or
administrative submission path. The Portal Builder preview uses synthetic
identity data and cannot record decisions. Data transfers and
automatic restoration of operational records remain deferred.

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
combines it with the projected decision and current expectation. The PM-08.2
operational integration below adds identity checks and the report dependency.

## Operational identity and reconciliation

`Person.privacy_subject` and `PhonebookEntry.privacy_subject` are optional.
PostgreSQL composite foreign keys bind each link to the record's department.
A partial unique index permits one active Person per subject, independently
of how many historical Person or phonebook records share the subject.
A subject with operational links is protected from deletion. Person and
PhonebookEntry UUIDs and all existing operational attributes are preserved.
The migrations add nullable columns and an empty case table and create no
subjects, links or consent decisions.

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
effective HOME assignments flag contradictory evidence. Reduced technical personnel rows and genuinely organizational phonebook
contacts are excluded from new natural-person matches. A legacy link can be
reviewed and detached. A missing name on a personal record with matching
email can produce a proposal.

A reconciliation run automatically links eligible, unlinked records when the
normalized personal email and both complete normalized names match uniquely
and current evidence and open cases are conflict-free. Known station conflicts
block the automatic path. The source lock covers eligibility and evidence
evaluation as well as the write, and each auto-link has a distinct audit action.
Multiple phonebook entries can independently match the same identity. Competing
active Person records require review, including when a single record was
requested. The current legacy Person email and the phonebook personal email
are used as identity attributes under D-11, R-13 and R-14. Matching accepts the
approved corroborating evidence without a mailbox verifier and conveys no
proof of mailbox ownership or authentication eligibility. Missing names,
name-only matches, and contradictory or ambiguous evidence require review.
A missing match creates no identity or operational record.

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
explicit review. The case read APIs return persisted results without scanning
or writing. One query returns unresolved operational candidates whose
canonical scope projection is a refusal or withdrawal, for future consent
enforcement. Callers should refresh cases when they need current evidence.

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

An explicit correction requires the current linked subject, confirmation, and a
fingerprint over the current pair and any selected replacement pair. It can
detach the record or reassign it to an eligible active subject in the same
department, subject to the active Person limit. The rejected association is
recorded using the normalized pair evidence without its current link or
other active Person occupancy. The rejection stays suppressed across link
changes while the underlying identity attributes remain unchanged. The service
refreshes remaining proposals and conflicts without automatically reversing a
detachment. An ordinary candidate rejection leaves any existing link intact.
The operation changes link metadata and review state and audits subject and
record identifiers only.

[PM-08.3](#pm-083-offboarding-refusal-cleanup-and-reduced-evidence) governs
offboarding and the operational lifecycle. Automatic linking uses the
reconciliation service and remains subject to consent enforcement.

### PRIVACY-17.5 · Names and manual comparison

The authenticated subject supplies the declaration names. The signed
presentation binds each known value and the explicit edit state. Switching
to editing preserves the request key and writes no declaration. New writes
recheck the current identity. Exact replay still precedes staleness checks
in the consent service. Corrections enter the existing identity supplement
and review path without rewriting earlier evidence or operational records.

Only confirmed ownership collapses manual candidates. Open cases still
expand through the review graph. A linked conflict can remain pending after
current evidence agrees. The comparison explains that state without inferring
a historical spelling or resolving the review.

### PRIVACY-17.4 · Grouped administrative review

Datenabgleich derives connected cases from the reconciliation inventory,
confirmed links, review pairs and exact complete normalized operational names.
Filtering follows grouping. Manual selections expand to the same context.
Local numbers never persist. A signed 30-minute comparison binds actor,
department, records, assignments already fixed by links, and review evidence.
Confirmation locks sources, rechecks persisted authority, locks the referenced
rows and reconstructs the comparison. Ordinary compatible links, rejection
fingerprints, audit and operational consequences commit together. Detachment
and consolidation retain their separate protected workflows.

Explicit full reconciliation can introduce an unadmitted subject for one
unique personnel/contact pair matching both name and personal address,
with compatible stations and no competing or previously contested evidence.
The normal automatic resolver checks each link. A reviewed group can also
start without an email. Only this locked creation path permits an initially
null address. It creates no access binding, invitation or declaration.

Migration `privacy.0016_operational_separation` adds a department-scoped pair
of typed operational references and a fingerprint for a negative decision
where neither side has a subject. Missing or changed evidence cannot suppress
new review. Current records are resolved only within the authorized inventory.
Existing subject/record and subject/subject decisions continue to use
`IdentityReconciliation` and `SubjectDuplicateReview`.

## Canonical subject families

An active subject is its own canonical identity. A retired subject holds a
direct nullable self-reference, `merged_into`, to the active survivor.
A composite foreign key binds both to the same department. A check prevents
self-links. A deferred constraint trigger validates the final flat family,
prevents peeling a retired subject away from its family and ensures retired
rows own neither operational links nor projections. A retired identity cannot
be reactivated. Database guards reject new operational links and declarations
addressed to a retired subject. Historical declarations and events remain
bound to their original UUID and email snapshot.

`SubjectDuplicateReview` stores a UUID, department, ordered pair of distinct
subjects, status, fingerprint and timestamps. The pair is unique and both
references are tenant-checked. Exact complete normalized names or shared
operational identity evidence produce a proposal. Review fingerprints hash
sorted UUIDs, normalized subject data, current retired member IDs and shared
or linked operational identity attributes using
`firedash-subject-duplicate-v1` and the existing compact JSON SHA-256 encoding.
An unchanged rejected pair stays suppressed. Only explicit confirmation by a
persisted Department Administrator consolidates two active subjects. The
administrator can select a pair without a proposal. Stale identity or link
evidence requires a new review. When either root retires, obsolete open
duplicate reviews are superseded.

Consolidation takes the exclusive department source advisory lock before
Department, actor, all affected subject rows, Person rows and phonebook rows.
Subject and operational rows are locked in UUID order within each model.
It rejects a combination with two active Person records. It moves the source
and its retired members directly to the chosen survivor, transfers operational
links without changing operational attributes and refreshes affected reviews.
Plausible unresolved candidates can carry forward as conflicts against the
survivor, including candidates for whom the source family had a refusal.
The family, links, projections, review and audit changes share one transaction.
Audit contains UUIDs and link counts. Consolidation preserves both original
emails, creates no declarations or events and leaves historical evidence hashes
and sequences intact.

The two current purpose projections are merged by definition and purpose
revision. For scopes, decisions are also ranked by applicability to the latest
form. A refusal or withdrawal wins over a grant or an absent decision. An
applicable scope grant wins over an inapplicable grant. Equal priority uses the
later declaration UTC time, then the greater event ID. The survivor retains
pointers to authentic events, and the retired root's projection rows are removed.
The scope applicability window continues to apply to every selected grant.
Later explicit survivor decisions update these projections normally. Future
consolidation uses these current pointers, so it cannot resurrect a refusal
already superseded by a fresh grant from that family.

Retired subjects are excluded from matching and eligible subject reuse. The
retired email is not an alias for the survivor's future login. When member
authentication is implemented, consolidation must invalidate retired access
and invalidate displayed form contexts affected by the change, including
survivor forms whose latest declaration ID did not change. This package keeps
the existing lightweight form and latest-declaration checks and adds no
session or access-grant infrastructure.

Migration `privacy.0005_canonical_identities` adds nullable family metadata and
an empty review table, with no backfilled or seeded identity or evidence
records. It preserves populated PM-03.1 data. Schema reversal is supported
before any consolidation. Once families exist, reversing the migration would
discard identity and projection meaning and is rejected.


## Privacy information revisions

Each v2 portal digest covers an `information_revision` object alongside
`content` and `blocks`. Its `major`, `minor`, `change`, `previous` display label
and `from_legacy` flag describe that publication. `INITIAL` starts at 1.0.
`EDITORIAL` increments minor. `SEMANTIC` increments major and resets minor.
Only that publication records the semantic event. `UNCHANGED` preserves
`content.privacy_information_version` exactly, including manual labels.

The builder compares only the authored information text against the department’s
latest verified publication, ignoring browser line-ending conversion. A changed
text needs explicit classification before publication. Drafts and previews
project the result. The locked publication transaction recalculates it.
Unchanged v1 labels stay manual across unrelated publications. The first
classified edit continues canonical nonnegative decimal pairs without
leading zeros, otherwise using 1.0 as the baseline. The publication UUID and
timestamp distinguish repeated labels. Historical snapshots, digests and
declarations remain unchanged.

Information edits alone preserve consent applicability and existing
decisions. Purpose revisions and scope rules continue to
determine selective reauthorization independently.

## Publication change notifications

Only a verified `information_revision.change` of `SEMANTIC` triggers information
mail. Initial publication, editorial edits, removals and unchanged purposes
create no requests for decisions. New applicability windows identify changed
purposes independently. New or reintroduced blocks affect previous respondents
in the canonical family. Revised blocks require a previously applicable
decision, including refusal or withdrawal. An unrelated unanswered block
neither triggers nor suppresses mail. Delivery never writes consent.

The confirmation estimate and locked publication use the same set-based
selection. Current admitted identities need active portal access, a permitted
official mailbox with a valid binding and evidence of a dispatched invitation.
The successful invitation timestamp survives failed resends. Short-lived
dispatch records can also prove success in the current access generation.
Address changes clear the timestamp. A merged predecessor’s dispatch timestamp
can establish invitation history for the family. Only the current canonical
address is eligible.

Migration `privacy.0017_change_notifications` adds a nullable publication plan
outside the snapshot. Null means no historical scheduling data. There is no
backfill. Publication inserts bounded batches of `PrivacyChangeNotification`
in the same transaction. Composite tenant keys and publication/subject uniqueness
protect each combined or single-reason record. It binds the access epoch and
address digest. Revocation, closure, consolidation or portal deactivation
invalidate outstanding attempts. Final family deletion cascades to remaining
records. Attempt numbers and audit events distinguish explicit retries.

Migration `privacy.0018_domain_mail` binds each transient delivery to exactly
one publication or one committed domain migration. Pending renewals follow
only their recorded definition IDs into consecutive applicability windows.
Completed, removed, successful and uncertain work cannot trigger reminders.
Workers interleave departments under the shared change-mail quota.

The published tablet transition identifies the scheduling transaction.
Its non-personal marker and previous origin survive seven-day delivery cleanup.
Scheduling uses the same invited canonical identities regardless of consent.
Only an exact historical HTTPS portal link for that department is substituted
in transient mail copies. Historical origins grant no HTTP or CSRF trust.
Existing links expire normally and cookies stay on their original host.

## Administrative Portal Builder

Department Administrators reach the builder through System Settings
→ Datenschutzeinstellungen. The page uses the shared `base.html` shell,
`components/_page_header.html`, `components/_form_field.html`,
`components/_sidebar_nav.html` and `components/_pagination.html`. The Privacy
Settings link follows the outbound email settings pattern. Published detail
and downloads follow the legal review pattern of identifying the precise
historical version and displaying its digest. Native `details` and `summary`
elements expose the five editor sections and each consent block.
`templates/privacy/_member_form.html` is the reusable member presentation.
PM-07 must provide its own authentication, form controls and submission
context when integrating it.

### Draft schema and editing

Migration `privacy.0006_portal_builder_draft` adds an empty
`PrivacyPortalDraft` table. The department FK is also the primary key.
The nullable base publication is bound to the same department by
`privacy_draft_base_tenant_fk`. A draft also stores creation and update
timestamps and an FK to its last editor. No forms, drafts, definitions or
consent records are seeded. Reversing this migration drops the draft table,
including any saved drafts. Published snapshots and decisions survive.

The JSON document uses `firedash-privacy-portal-draft-v1` with these payload keys.

- `content` uses the exact `PortalContent` fields and its two nested
  `PortalEmailTemplate` objects. Drafts may have blank strings. The server
  recalculates the display version when reading a saved draft.
- `information_change` holds the pending `EDITORIAL` or `SEMANTIC` selection.
  It defaults to an empty string for older documents. An explicit choice survives
  further edits in that section until reversion or successful publication.
- `blocks` is an ordered array. Every item has a server-issued UUID string
  `block_id`, a nullable published definition UUID `definition_id`, the
  `title`, `markdown_body`, `accept_label` and `decline_label` strings, a sorted
  array of existing technical `scopes`, and `change` as an empty string,
  `EDITORIAL` or `SEMANTIC`. Bytes and ordering of the authored content are
  retained. New block IDs stay stable across publication. For an unsaved draft
  initialized from a publication the existing definition UUID provides its
  stable block ID.

Opening the builder initializes an in-memory copy from the latest publication
or empty defaults. Saving may store incomplete content. Add, remove and move
actions submit and save the complete draft as an ordinary POST, then redirect
to the block section. There are up to 24 consent blocks, 255 characters per
single-line field and 50,000 per multiline field, subject to existing server
request limits. Empty scope sets are allowed, and a complete form may have zero
consent blocks. Missing expected-scope mappings produce an administrative
configuration warning.

Section POSTs compare only the edited information or one existing block with
the verified draft base. They return classification guidance or, after reset
confirmation, the original inputs. Neither operation saves or audits the draft.
A signed information text digest binds continued editing to the current draft.
Saving binds the selection to the submitted text. A scope difference forces
a semantic block change without storing an automatic selection. Returning to
the published scopes requires classifying any remaining wording changes.

A SHA-256 digest uses the established compact, sorted-key, UTF-8 JSON encoding
and covers the current draft document, department, base ID, latest publication
ID and saved update timestamp. The server verifies the management counts and
ordered IDs against the current draft. Submitted values cannot select a
different department or bind a block to a different definition. A stale browser
POST requires reloading the draft. If a separate internal publication advances
the baseline, the administrator can explicitly replace the stale draft with
the latest publication. There is one shared draft and no draft history.

### Publication and evidence

Preparing publication validates required general and email content, nonblank and
distinct answer labels, scope assignment, and the fingerprints of the current
publication and its referenced definitions. It saves the draft and opens a
digest-bound confirmation view. The final POST uses CSRF, explicit confirmation
and the existing recent reauthentication mechanism, which does not replay the
POST. Persistence rechecks authorization, draft digest and publication
eligibility. Any effective Department Administrator must have an active
persisted account, department and explicit active membership.

All draft mutations and publication take the exclusive department source lock
before Department and actor locks. Publication then uses the existing append
and portal publication services. It compares block content to the latest
published version, reuses unchanged definition versions, and appends only
changed or new blocks. A changed scope mapping is semantic. An unchanged form
cannot be republished. A genuine editorial change preserves the current
published purpose revision. If a separate internal append already advanced the
definition to a later semantic revision, an editorial append against the older
published purpose is rejected for administrative review. The administrator
can retain the published block or review the edit as a new purpose. This
preserves the sequential append constraint and avoids silently publishing an
independent version. New versions, the immutable snapshot, the new draft base
and the existing publication and definition audit records commit together.
Audit metadata contains IDs, counts, versions and classifications rather
than authored text. Publication preserves the activation state and performs no
consent writes or operational transfers.

Historical detail and attachment downloads use the stored snapshot after
verifying its digest and identity. The text attachment includes the original
content, version identity and fingerprint. The canonical JSON attachment
contains the exact UTF-8 bytes used to compute that fingerprint and includes
the digest in its `Content-Digest` header. These authenticated views and the
preview are non-cacheable. There is no edit, rollback or activation path for
published versions. A future retention design must account for draft base
references alongside the existing evidence dependencies.

### Plain-text presentation

Enter the responsible organization and contact details in the complete privacy
information. The v1 `controller` key remains an empty server value in new
documents. Legacy drafts show their separate text for manual transfer. Saving
requires the complete text (allowing line-ending differences) or a one-time
confirmation that the administrator reviewed and transferred the information.
This applies to block edits and publication preparation as well. Historical nonempty values remain visible in their original forms,
evidence and exports. The server verifies the original bytes before reading
legacy content and never rewrites stored hashes.

The approved PM-04 decision supersedes Markdown rendering and external
documents in PRD 2.1 §6.6. Administrators enter complete original text in
Bootstrap inputs and textareas. Django escapes the content and renders
paragraphs and line breaks with its built-in filters. Link-like syntax, tags
and external resource markup display as text. The existing `markdown_body`
names, canonical encodings, fingerprints and historical content are preserved.
Unchanged text retains its original line endings across browser submission.
The preview shows example identity values and disabled answer and submission
controls. Templates are stored in the form snapshot.

## PM-05 Privacy Overview and administrative identity workflows

Under Administration, Datenschutzverwaltung opens Personen & Einwilligungen.
Einladungen owns the shared invitation draft. Datenabgleich owns the
identity worklist and the full-page review workflows. Configuration stays under System Settings.
Inventory search, quick filters and pagination share a CSRF-protected POST
with a full HTML fallback. GET supports non-personal filters and ignores search
text. Sensitive results opt out of caching and HTMX history snapshots.

The four quick filters share the branch aggregates after search and station
matching. Each clears other criteria and pagination. They count rows, complete
responses, open answers and actionable delivery problems. The latter can
overlap either response category. A complete response requires a departmental
SUBMISSION on the canonical person or a consolidated predecessor and no
currently expected missing decision. The open count uses the existing
enabled-portal predicate across technical and individual purposes. Legacy
review, transfer and scope criteria remain visible when applied.

Status precedence, also used by the primary filter, is as follows.

1. Pending or sending delivery shows **Versand ausstehend**.
2. Failed or uncertain delivery shows **Versandproblem** until a subsequent
   submission. Without an attempt time a complete response takes precedence.
   A failed repeat after a response remains visible. Uncertain delivery,
   missing addresses and access restrictions can add secondary hints.
3. With an open requirement, a prior submission gives **Erneute Antwort
   erforderlich**. Otherwise a missing address gives **E-Mail fehlt**, a sent
   invitation **Antwort offen**, and the remaining cases **Nicht eingeladen**.
4. Otherwise a submission gives **Geantwortet** and no submission gives
   **Nicht erforderlich**.

The summary tests for the existence of applicable decisions across effective
technical scopes and current individual purposes. Combined blocks confer
no extra weight. A grant with any negative or missing answer is **Teilweise**,
other grants are **Vollständig**. Without grants, a refusal gives **Abgelehnt**,
only withdrawals give **Widerrufen**, and no decision gives a dash.
A completed mixed answer permits signed repeat preparation on detail without
creating an open requirement or authorizing a resend.

The effective scope event distinguishes refusal from withdrawal in display and
filtering. Both remain DECLINED for domain evaluation. The applicability query
projects only scopes, definition, purpose revision and applicable-since metadata.
Consent evidence and publication text stay out of list rendering.

### Inventory and consent

`PrivacyOverview` authorizes against persisted active Department Administrator
membership. Its disjoint identity branches are active canonical subjects,
unlinked active Person records and unlinked personal phonebook records. The row
key is the record type and UUID. Links collapse operational records into the
canonical subject row. Unlinked records stay independent even when their
names or email addresses agree. Datenabgleich lists consolidated predecessors. Closed families use
the compliance evidence route. Technical personnel rows and functional phonebook
contacts are excluded from the active inventory. Reports use the corresponding Person
record and the recipient eligibility, address validation and exact Department
domain policy. Commander eligibility with an unavailable or disallowed address
is shown as an email configuration condition.

The database filters each branch before a `UNION ALL`. Ordering uses normalized
display name followed by type and UUID. One page contains up to 100 rows, as in
Personnel. Correlated subqueries and existence predicates provide scope state,
operational presence, review status, effective HOME and phonebook station
context. A station filter considers all applicable stations. Name and email
search includes linked operational data. No inventory copy or read-time
reconciliation is needed.

The consent read query uses the current published scope block and the canonical
projection, including the grant's minimum applicable publication. A refusal
remains visible even without an operational record or current block. A missing
expected technical decision requires relevant current operational processing, an enabled
consent expectation and an implicit or effective UNDECIDED state. The same
predicate drives the attention aggregate and table filter. Consent attention
counts canonical identities and individual unlinked records. Review attention
counts connected cases from the matching worklist. A review filter shows the related inventory
records, so one case may be visible on multiple detail pages. Mapping attention
counts expected scopes absent from the published form and points to Portal
Builder. Prospective transfer opportunities appear as informational items.
These categories can overlap and do not represent a total of distinct people.

With member access enabled, Department Overview shows the authorized
Department's privacy items in one **Datenschutz** group with a count and
destination per category. Informational transfers remain labelled even
alongside warnings. The privacy
overview retains its own visibility rules. Both use the request-local
inventory. The global Attention badge sums general administrative counts
only. Shared navigation never computes privacy aggregates. Publication
query and payload budgets remain unchanged.

### Identity review and evidence

The default Datenabgleich worklist shows the union of rows affected by open
identity cases and duplicate proposals. The three metrics cover the entire
authorized department. Selecting one clears search and station filters.
**Zuordnungen prüfen** counts open PROPOSED and CONFLICT cases once each.
**Duplikate** counts open subject pairs once each. Their filters show each
affected inventory row once, including a linked record's current owner.
Several cases can affect one row. A case can affect several rows.
**Ohne Zuordnung** counts canonical active subjects with neither active
personnel nor eligible personal phonebook links, plus each eligible unlinked
operational record. This condition is neutral and contributes no attention
item. Multiple phonebook links are counted on their owner's row.

The two-stage consolidation review uses the same event selection and current
scope applicability as the write path. For scope-free purposes the comparison
aligns current blocks by definition UUID and purpose revision. The published
applicability start must match the recorded block, including the original
grant block retained by a standalone withdrawal. The consequence view checks
the winning projection against that same window. Superseded projections
remain historical and cannot authorize a new revision. Both proposed and manually selected
pairs require an explicit direction. The review binds family membership,
links, access state, current publication, declaration identities and digests,
decision projections, relevant reviews and cleanup state. Stale state requires
comparison again. The survivor retains its own access eligibility, the other
root retires, and existing family credentials are invalidated. Historical
evidence remains on its original UUID.

An explicit CSRF-protected POST runs existing operational and duplicate
reconciliation under the department source lock in one transaction. Ordinary
operational auto-links follow the existing matching rules. Duplicate reviews
require an administrative decision. Confirmation and rejection compare the
persisted displayed fingerprint and conflict state. Explicit selection uses a
bounded department search and verifies the reviewed identity fingerprint under
the source lock. Selecting another record does not resolve a separate pending
case, which can be rejected explicitly. Correction can detach or replace a link
through the existing audited service. Consolidation requires selecting the
survivor and confirming the change. Correction and consolidation require recent
reauthentication and a new deliberate POST after any reauthentication redirect.
These workflows preserve operational lifecycle and historical consent evidence.

For enabled portals, admitted canonical members with a bound, unrevoked
address also owe an answer for each published scope-free block. The inventory
counts each member once across all missing answers. Individual attention
counts affected members. Unlinked operational records have only technical
expectations. Current EffectiveConsent events must match definition, revision,
empty scopes and publication window. For standalone withdrawals PostgreSQL
reads only the original block's applicability start at the event position.
Continuous publication preserves answers including refusals and withdrawals.
Removal ends continuity. These checks confer no operational permissions.

Person detail paginates linked records, cases and
declaration histories. Contextual preparation covers open responses and
the completed mixed responses described above. Unlinked sources use the same signed selection and
revision as matching detail. Only matching detail lists retired identities. History is retrieved from the original
subjects in the canonical family. Evidence detail and downloads verify the
stored SHA-256 digest and use the exact immutable declaration snapshot. The HTML
view renders escaped plain text. The TXT export preserves authored text and the
JSON attachment contains the canonical bytes used to compute the stored
digest. Access remains department-scoped and the exports use attachment,
no-store and nosniff headers.

## PM-06 Invitations, authentication and transactional revocation

Public pages are
reachable over HTTPS, and disabled departments cannot send invitations, issue
grants or authenticate. There is no production enablement override. The
administrator can publish templates before activation. Invitation preparation,
admission and queueing require an enabled portal.

### Official address and explicit admission

FireDash uses one individually assigned official email address per natural
person. Personnel admission uses the operational address, exposed as
`Person.email` since PM-08.1. PM-08.2 covers general synchronization.
`PrivacySubject.email` remains the current authentication address
and may be NULL after explicit release. Non-null addresses use the existing
normalization and Department-local uniqueness. An addressless identity retains
its UUID, operational links and immutable evidence. Existing subjects start
unadmitted and are never admitted by the schema migration.

### PRIVACY-16.2 preparation and confirmation

The [draft transaction](architecture.md#administrative-invitation-drafts)
is shared by initial invitations and resends. Legacy admission routes now
prepare draft entries only. Active personnel and personal contacts include
records without addresses. The picker default includes unlinked operational
candidates and uses the inventory open-answer predicate for linked people.
Explicit selections are revalidated independently of that display filter.
Including completed decisions never approves a resend. Clearing rotates
the draft revision and discards any review in one protected POST.
**Personen auswählen** combines the three disjoint inventory branches by
kind and UUID. **Personal** and **Telefonbuch** test current operational
representation independently. **Weitere Personen** includes eligible admitted
subjects with neither representation. **Alle** includes each established person
once and each unlinked source separately. A proposal, similar name, shared
station or even an identical address never groups records. Search includes
linked names and addresses. Declaration checks include consolidated predecessors.

Selection carries signed, revision-bound references through POST filters and
pagination. A linked person uses the active personnel target first, otherwise
the personal phonebook target with the lowest UUID. The choice is independent
of filters. The signature covers both the source fingerprint and subject
state. An admitted person without those links uses the subject reference.
Operational references retain the admission and conflict checks in planning.
A match in the picker never authorizes delivery.

Draft membership uses exact source IDs, confirmed links and subject IDs.
Manual and CSV rows contribute a subject ID only after planning establishes
a compatible owner. The picker shows **Bereits hinzugefügt** without a
selection control. Page and bulk counts exclude those rows. The server
recomputes membership under the draft mutation locks and applies the 500
limit after deduplication. No filter edits the draft. Current station codes
are presentation data and leave historical evidence unchanged.

For an unregistered recipient, planning overlays an unsaved subject on the
current identity inventory. It assesses the selected target with the same
evidence and conflict rules as admission. For a named manual admission it
also checks whether reconciliation would leave a proposal or conflict.
The overlay is private to one candidate. A matching name can contribute
evidence but never replaces a UUID or a reviewed assignment. Known conflicts
stay in the list for review. A change to the reviewed group invalidates the
entire confirmation.

The detail action carries a signed subject UUID and identity fingerprint
bound to the department, actor and login. The intermediate form also binds
the current draft revision. Both steps check current ownership and access.
Address changes require a fresh selection.

CSV accepts UTF-8 with optional BOM, comma or semicolon, at most 64 KiB and
100 data rows. Resolve optional station names and codes against active local
stations. Only validated fields and fingerprints survive parsing. Recheck
the staged rows on import within 15 minutes. Stale or invalid rows are skipped
with feedback. No address confirmation occurs during preparation.

The final preview pins a deterministic group, batch UUID, current addresses,
identity and relationship evidence, access and delivery status, individual
resend intent, domain policy, published version, provider, sender and rendered
message. A previous attempt requires explicit intent for that state. Unfinished
attempts cannot be resent. One address confirmation authorizes one group.
Any invalid member, quota failure or queue replay aborts all business changes
for the group. Successfully queued entries leave the draft. Excluded and
remaining entries stay available. Admission preserves existing consent and
cannot reactivate revoked access. Completing a missing address for an invitation
does not populate the operational record. Linking a record leaves identities
distinct. Consolidation requires the separate reviewed identity workflow.

### Protected access changes

Official address correction, former reservation release, access revocation and readmission use
deliberate CSRF-protected POSTs and recent reauthentication. Correction checks
the reviewed evidence under locks and updates the subject, linked active Person,
and linked personal phonebook entries that already carry an address. Conflicting
current assignments require review. D23 A restricts separate release to a retained
address on an open merged predecessor of a current same-department identity.
The locked mutation checks eligibility again and binds the displayed survivor
to confirmation. Current addresses require nonempty correction or offboarding.
Completed departure releases family reservations for clean admission.
Consolidation retains the old address on the retired identity until deliberately
released. A released or retired address never redirects authentication or
moves consent evidence to the next mailbox holder.

Before signing a correction, the same read-only checks used at commit
validate recipient policy, reservations, conflicting personnel and contact
addresses and compatibility of the linked records. A known conflict leaves
the proposal editable without a confirmation token or reauthentication.
The signed review expires after 15 minutes. Its digest binds actor, login,
department, operation, proposed address and reviewed person and record state.
The service rechecks the digest under the existing source and row locks.
Empty linked contacts count for ownership and stale review detection but
receive no address. A correction alone cannot restore revoked access.
Datenabgleich exposes readmission only for revoked people with a permitted
address and retains release for reserved predecessor addresses.

PM-06.1 routes these writes through address-only operational mutations that
reuse existing validation, authorization and audit behavior. Through PM-07.1
the personnel dataset depended on the official email. PM-08.1 removes that
dependency. Email-only changes are audited and leave both personnel and
phonebook publication sources clean. Operational changes, audit and
credential invalidation commit together. Invalid linked records must be
resolved before the correction can complete.

FireDash cannot detect a mailbox reassignment that was never reported to it.
Access proves control of the current mailbox, and an administrator is responsible
for releasing a known old assignment before admitting the new holder.
Report Transfer checks the current operational address against the issued
generation. A correction permanently revokes affected generations in the
operational update transaction. Reusing the previous address requires a new
generation.

### Delivery and rate limits

`PrivacyInvitation` stores a Department-scoped administrative batch/subject
identity, requested published version and finite delivery outcome. The subject
holds its latest admission, access and invitation state and timestamps.
Invitation sending is a separate, explicit action over at most 100 displayed
subjects. The published immutable invitation template is verified and pinned
when queued. [MAIL-01](MAIL-01.md) applies the category prefix before review,
digest calculation and delivery. Authored text is preserved in plain text and
escaped for HTML. The canonical general portal
URL is appended. The URL is derived solely from
validated `FIREDASH_PUBLIC_ORIGIN` and Django reversal, independently of request
headers. Both invitation and confirmation templates require a nonempty
single-line subject and a nonempty body. Their only permitted link is the
canonical Department portal URL. Publication preparation, final publication,
activation and delivery enforce these rules. Isolated recovery checks durable
content, subject integrity, digests and references independently of the current
origin and provider. Takeover disables restored portals. Publish a corrected
version before explicit reactivation if historical links no longer qualify.
The legacy portal URL cannot override routing. Department email settings
are the sole source of exact domain restrictions for Report Transfer and
portal admission, invitations and access. An absent or disabled restriction
allows otherwise eligible addresses. An enabled empty or invalid list denies
access. Review any discrepancy with historical privacy domains shown in
privacy settings before activation.

Invitation mail never generates a Magic Link. The same outbound provider
resolution and message boundary used by Report Transfer select the verified
Department provider. A queued attempt is claimed once. Known rejection has a
failed outcome, and ambiguous or abandoned sends become unknown. Deliberate
resend requires a new signed confirmation. The default separate administrative
ceiling is 2,000 invitations per Department per hour.

Public link requests perform no identity lookup and no provider I/O. Well-formed
addresses use the same path and neutral response. `PrivacyAccessRequest` holds
only an opaque keyed address fingerprint, tenant and short-lived timestamps.
The delivery worker resolves current subject admission and authorization using
that fingerprint. It reevaluates active Department status, exact canonical
URL, domain allowlist, current identity and address epoch before issuance.
Queued requests expire after 10 minutes. A limit of 2,000 accepted requests in
that window bounds pending work for a Department. Unknown addresses never
reach the provider. Missing or invalid client IPs use one shared key.

`PrivacyRateBucket` uses row-serialized sliding windows in PostgreSQL. All keys
are purpose-separated HMACs. Defaults are one request per minute and five per
hour per normalized address within the Department, 20 per minute per trusted
client IP, and 1,000 Magic-Link delivery attempts per Department per hour.
The configuration variables are `PRIVACY_MAGIC_EMAIL_MINUTE`,
`PRIVACY_MAGIC_EMAIL_HOUR`, `PRIVACY_MAGIC_IP_MINUTE`,
`PRIVACY_MAGIC_DEPARTMENT_HOUR` and `PRIVACY_INVITATION_DEPARTMENT_HOUR`.
The reverse-proxy client IP comes from the existing trusted proxy middleware.
Nginx also applies a coarse 120 requests per minute per socket peer, with a
60-request immediate burst, across HTTPS `/privacy/` paths. This leaves room for
normal navigation and clients that share a network while bounding bursts before
Django. It uses no forwarded header or identity data and inherits alongside
the existing anonymous entry limits. Proxy rejections use 429 and retain
no-store and no-referrer. The application's neutral responses and rate defaults
remain independent.
Technical cleanup removes bounded batches of expired queued requests and
rate records. Grant, session and invitation lifecycle retention is PM-12 work.

The `fire-privacy-delivery.timer` runs the bounded `deliver_privacy_mail` command
every 30 seconds. It uses the existing backend service identity, PostgreSQL and
application secret credential to resolve the Department provider. It does not
have Report Transfer or publication keys. Magic-link, invitation and confirmation
provider I/O runs after the claim commits. The worker never retries an unknown
provider outcome. An authorized handoff can finish after revocation and any
credential it carried remains invalid. Native throughput and provider behavior
are reviewed at practical acceptance.

### Grants, sessions and lock order

`PrivacyAccessGrant` holds the SHA-256 digest of a 256-bit randomly generated
token, a purpose-separated address HMAC, source request sequence, delivery
outcome, subject, tenant, issuance and 60-minute expiry, consumption and
revocation timestamps. The delivery process and the incoming link handler see the raw token. After
successful delivery, a newer request revokes older unused grants. A stale
completion cannot displace a newer successfully delivered grant. Failed or
uncertain replacement delivery preserves a previous valid grant. Consumed
grants and their independent sessions survive later delivery.

Opening an existing link is read-only. HEAD creates no handoff cookie. GET
returns a 303 to `/privacy/<department>/access/confirm/<operation>/`. The
signed cookie binds this browser operation to its origin, Department and
grant for up to ten minutes within the original 60-minute lifetime. Scanners
following the redirect cannot activate a session by GET. Reopen the original
link if confirmation expires. No JavaScript or additional email is required.
Redemption requires a valid CSRF-protected POST
and atomically consumes the grant while creating a server-side
`PrivacyPortalSession`. The browser receives a new opaque Secure, HttpOnly,
SameSite=Lax cookie scoped to `/privacy/`. Redemption also flushes the ambient
Django session and rotates the CSRF secret. Privacy cookies do not authorize
administrator, report or tablet actions. A session must match the subject,
current address fingerprint, canonical identity, current admission and active
Department and portal policy. The grant must have been consumed and remain
unrevoked. Sessions have a 30-minute idle timeout and do not inherit the
redemption expiry. Logout uses POST.

Administrative mutations, publication, credential redemption, member mutations
and worker claims follow the Department source advisory lock, Department,
subject, and credential or operational row order. Read-only member requests
check credentials and update session activity in a short session transaction.
They render and format evidence after releasing that transaction. Sensitive administrative actions also
recheck the persisted actor under the Department lock. Request enqueue uses
the shared advisory lock with independent bounded rate rows. Three database
triggers invalidate grants and sessions and discard affected pending access
requests in the same transaction as subject, Department status or relevant
privacy policy updates. Subject revocation and identity change also terminate
administrative invitation attempts for the old identity. Migration
`0008_invalidate_obsolete_invitations` adds Department and policy invitation
triggers. A Department status or portal enablement/URL change invalidates
outstanding invitations. The email settings service advances the access epoch
under the Department source lock for admitted subjects whose
addresses no longer qualify. Pending attempts become failed and claimed attempts
become unknown, with the subject's latest status updated in the same
transaction. Existing terminal outcomes and successful-delivery timestamps
remain historical. Delayed completion cannot overwrite a terminal attempt or
the status of a newer send. Restoration requires a fresh administrative send.
An already-claimed attempt may be in provider I/O when invalidated. Consolidation
advances the access epoch for both canonical families, including existing
survivor sessions. Composite foreign keys enforce subject/Department, portal
version/Department, and grant/subject/Department consistency. Restoring a
domain, an address or admission cannot restore an invalidated grant or session.
Replacement of the Django secret fails closed for address fingerprints. A
subsequent rollout of secret rotation needs an authorized procedure to rebind
currently admitted addresses.

### Public surface and next packages

Public pages reuse the authentication shell and published SystemImpressum
validation, with German copy, no external assets, no-store, no-referrer, HTTPS
and the report portal's request diagnostics and redaction. Secure public
routing, finite audit results and diagnostic suppression apply to malformed
and encoded credential paths as well. Production access logging omits the
request target and referrer. Gunicorn reuses the same credential log filter.
Public HTTP requests cannot bootstrap a member form or read consent evidence.

PM-07 must use the persisted member boundary again inside each declaration
transaction. Any presented-form context must be tied to the current session,
original immutable portal version, expected declaration sequence and identity
access epoch. PM-08.1 moves the general official email into the personnel
forms and import contract. PM-08.2 owns wider operational synchronization.
PM-12 owns final retention and cleanup for credentials,
invitation history and immutable privacy evidence.

Native HTTPS form navigation under `no-referrer` can omit the source origin or
send `Origin: null`. The privacy boundary supplies Django's origin input only
for a canonical-host POST with browser-controlled Fetch Metadata identifying the
navigation as exactly same-origin. Django still validates the CSRF cookie and
form token. Browsers without either an explicit valid Origin or this metadata
fail closed. See the [Fetch origin-serialization rules](https://fetch.spec.whatwg.org/#append-a-request-origin-header)
and [Django's CSRF checks](https://docs.djangoproject.com/en/5.2/ref/csrf/).
Practical acceptance on the Proxmox test server still needs Safari on iPadOS,
Firefox and Chromium coverage for Magic-Link navigation, deliberate native POST
redemption, and POST logout with the deployed HTTPS and no-referrer boundary.

Public admission limits charge the trusted IP before the Department queue
budget and address window. Rejected address attempts retain the IP charge and
do not spend a pending slot. Reserving queue capacity before minting an address
rate key bounds the number of transient address rows even during distributed
requests. The worker alternates access and invitation work within a bounded
runtime, so either delivery lane can progress when both are busy.

## PM-07 member declarations and evidence

The following approved decisions supersede conflicting text in PRD 2.1,
particularly sections 6, 12–14 and 17.

| Decision | PM-07 contract |
| --- | --- |
| D-20 | Both names are required and initially empty on every declaration. The authenticated identity supplies the read-only official email. Station is optional and a valid current assignment is preselected. An invalid previous assignment requires a deliberate choice. |
| D-21 | Only applicable existing decisions are preselected. New or materially changed purposes require explicit answers. Withdrawal remains distinct from rejection. |
| D-22 | The public entry is limited to the Magic-Link request, FireDash branding and the published Impressum. Privacy information and downloads are private. A disabled portal exposes neither a login form nor member functionality. Privacy contact details belong in the privacy information text. |
| D-23 | Administrative recording of externally declared withdrawals is out of scope. The organization must have an appropriate process for external withdrawal requests before release. |
| D-24 | Confirmation email has one automatic attempt. There is no separate resend or retry workflow. |
| D-25 | Current and historical privacy information and downloads require authenticated member access. |
| D-26 | A fresh confirmed declaration may repeat every previous answer. An exact POST replay returns its existing declaration without creating another event, audit entry or delivery attempt. |
| D-27 | Up to five confirmation attempts per rolling 24 hours are reserved across the entire canonical identity family in its Department. Quota exhaustion never prevents a declaration or access to evidence. |

The dedicated privacy session supplies the member identity and authenticating
grant. Each request checks the persisted Department, portal policy, canonical
identity, admission, address binding, grant, session and inactivity deadline.
Member mutations keep the Department source advisory lock, Department, policy,
subject, grant and session row locks through validation and recording. They
recheck authentication inside that transaction. The public request
path still avoids identity lookup and synchronous delivery. Native member POSTs
use the same CSRF and same-origin Fetch Metadata handling as link redemption.

Each presentation has a short-lived signed context containing Department and
canonical subject, session identifier and access epoch, publication ID and hash,
latest declaration, effective event-set digest and operation-specific target.
Submission additionally binds the active station choices, prior selection and
whether it is locked. PRIVACY-17.5.2 D19 A supersedes D-20 station preselection.
The authenticated email and current active station are read-only, including
during name correction. Missing assignments allow an active Department station
or no station. Inactive or retired assignments require an explicit choice
between those options. A newly assigned active station locks on subsequent
declarations. Member HTML uses the current Department timezone before date
extraction. Stored evidence and canonical UTC timestamps remain unchanged.
The idempotency key lives in the signed context. The request fingerprint covers
that context, explicit answers, station and confirmed names. Stale contexts
require a fresh GET and deliberate confirmation. An authorized exact replay
returns the original result before live-state conflict checks and cannot undo a
later decision. Nothing in the context acts as an authentication credential.

Under D-21 (R-31), editable declarations preselect a continuously applicable
grant as acceptance and a continuously applicable rejection or withdrawal as
rejection. The overview keeps the separate withdrawal label. Standalone
withdrawals have no publication of their own. Their applicability comes from the
verified original grant in the same Department and canonical identity family.
The grant and its publication must match the withdrawn definition version,
purpose revision and scopes. The publication must fall in the current
`applicable_since` window. Editorial changes preserve continuity. Removal and
reintroduction, semantic changes and scope reassignment require fresh answers.
A broken reference fails closed. Existing scope refusals retain their effect
independently of form preselection. The member approves the whole published
form, including scope-free blocks. Choosing the decline label for an applicable
prior grant records a withdrawal event, retains the actual selected label and
links the authentic original grant. Standalone withdrawal may target a current
or historical grant, including a scope-free grant. Complete withdrawal binds the
presented grant set. It preserves unanswered purposes and refusals. The existing
conservative scope projections also cover overlaps with historical grants.
A new grant only changes future applicability.

PRIVACY-16.4 counts unanswered applicable blocks once each. An applicable
refusal or withdrawal is an answer. For separate personnel and report blocks,
a missing applicable personnel grant also prevents displaying a report grant
as current. Changing personnel to refusal clears only an unsaved report grant.
A report refusal remains selectable. Regranting personnel never selects the
report answer. Combined blocks remain a single choice. Existing report-only
publications retain their historical checks. These presentation rules leave
the stored projections and D-40 eligibility policy unchanged.

Confirmed names and station, administrative review case refresh, evidence,
events, projections, audit and any eligible outbox row commit together.
Member identity confirmation opens or updates review cases without automatically
linking or changing operational records. The member’s own canonical family
authorizes bounded newest-first evidence access. Document views and downloads
use immutable, verified snapshots and verify declaration, original-subject,
Department, and form references. TXT uses the shared human-readable renderer.
Members can download TXT only. PM-08.3 defines the administrative V2 JSON
export and reduced evidence format. Authenticated privacy information
is taken from the verified latest publication or the relevant original evidence.

Under D-22 (R-32), administrators author contact details exclusively in
`privacy_information_content`. The separate field is removed from configuration,
new snapshots and human-readable documents. Published portal snapshots retain their original canonical bytes and hashes. The
PM-08.3 migration stops if an existing V1 declaration requires a conversion decision.

Migration `0009_member_confirmations` adds a one-attempt outbox with composite
foreign keys tying the declaration and authorizing grant to the same subject and
Department and the template to the same Department. The existing evidence
trigger additionally accepts a full-declaration withdrawal with authentic grant
evidence for the same canonical purpose and scopes. Existing evidence and
reviewed schema artifacts remain unchanged. Submission uses its exact displayed
publication for email. Standalone withdrawal uses the verified publication
current at confirmation, when one supplies a valid template. Historical grants
continue to supply withdrawal evidence independently of that template.

The existing delivery service resolves the Department provider after claiming
the outbox row. It checks the original grant and address under the source lock,
never persists a body or token, and appends only the canonical general portal URL
to both alternatives of the configured message. The body does not include personalized
evidence attachments or decisions. Nominal queue expiry is one hour. Reservations
and actual claims count conservatively toward quota, including failed and
ambiguous provider calls. Both counts follow retired family members after
consolidation and stay with the identity after address correction. Revoked
grants prevent pending work from sending after eligibility is restored. A
provider call already in progress cannot be recalled. Failed and uncertain
attempts are terminal. An expired claimed attempt becomes unknown and is never
retried. Quota and provider availability are independent of evidence recording.
Final retention and technical cleanup remain PM-12 work.

PM-08 through PM-12 retain the operational integration, report transfer,
publication enforcement, tablet and retention work. PM-13 includes practical
browser, mailbox, systemd and tablet acceptance on the Proxmox test server.
Browser checks must include native declaration, withdrawal and logout POSTs with
the deployed HTTPS, CSRF and no-referrer behavior. Production access remains
disabled.


## PM-08.1 official email, import identity and tablet data minimization

- **D-19.** One optional general official address per Person, stored in
  `Person.email`. A forward column rename preserves addresses, UUIDs,
  assignments and linked identities. Subject and personal phonebook addresses
  retain their respective existing fields.
- **D-28.** Address storage is independent of commander eligibility and
  report-recipient consent. The current report policy still needs active,
  eligible personnel, a valid address and an authorized domain when restricted.
  The server resolves this by personnel UUID.
- **D-29.** The personnel number is optional and empty values become NULL on
  operational writes. Active nonempty numbers retain Department-local
  uniqueness. CSV proposes matches using normalized official email and both
  complete normalized names. Uncertain identities need explicit review, and
  a number alone supplies collision evidence only. The staged normalized
  contract is versioned. Apply compares a roster, linked identity, HOME
  assignment and station fingerprint under the source lock, verifies source
  bytes and age, and rejects stale or obsolete previews. Batch-only duplicate
  evidence must be resolved by skipping overlapping rows before Apply.
- **D-35.** Newly generated tablet personnel schema 2 contains personnel UUID,
  display name and commander eligibility. Both phonebook scopes continue to
  exclude email. Existing signed schema 1 publications remain intact.
  Coordinate app schema support and local dataset replacement before producing
  schema 2 publications. See the [tablet personnel format](tablet-api.md#station_personnel-artifact_format-json).

Phonebook forms and CSV can capture optional official addresses for named
contacts. An absent CSV value preserves the existing address. Duplicate review
surfaces contradictory addresses without changing which operational signals
qualify a pair for review. Changing an assigned linked address requires the reauthenticated privacy
correction. Clearing it through ordinary operational edits is prohibited. The specialized operational synchronization helpers accept only
the address currently established on the linked subject, within the same
transaction as credential and invitation invalidation. An empty linked record
can be filled with the same existing subject address without changing its
authentication address.

PM-08.2 owns operational consent, reconciliation and broader synchronization.
PM-08.3 provides offboarding and clean-slate readmission. Report Transfer
permanent revocation is described in PM-09. Successor publication cleanup,
native tablet acceptance, retention and production activation remain in PM-10
through PM-13.

## PM-08.2 operational consent and identity

D-28 keeps the official address independent of report consent. D-36 allows
ordinary processing and eligibility assignment when no decision is recorded.
The Department's expectations affect administrative attention. An explicit
refusal or withdrawal blocks the affected scope even with a disabled portal.
An administrative transfer from the portal requires a current applicable grant.

D-40 treats report receipt as an additional personnel function. The scopes and
their evidence remain separate. The eligibility gate rejects a refusal in
either scope. A historical personnel refusal requires a later explicit and
still applicable report grant within the same canonical identity family. The
report grant must postdate the latest personnel refusal. Regranting either scope
never assigns commander eligibility. An administrator must deliberately assign
eligibility after the requirements are satisfied. This rule uses existing
immutable events and scope projections, including publication continuity, and
creates no implied withdrawals. A currently invalid eligibility is removed and
audited inside the consent or identity transaction, with current Home and
temporary personnel publication scopes marked dirty. A report-only refusal
leaves ordinary personnel processing available. PM-09 permanently revokes
affected report access in the same mutation. General publication cleanup follows
in PM-10.

New forms assigning the report scope must also assign the personnel scope.
Separate purpose blocks retain their own text and answers. The report block
explains the dependency, and a declaration cannot grant the report function
while explicitly refusing personnel processing. Existing snapshots remain
immutable. Portal Builder and member display retain administrator-authored
content and continue using escaped plain text.

D-11 and D-32 apply under the Department source lock. Operational writes assess
the current identity and proposed evidence before persistence, using explicit
links and reviewed distinct-person decisions, canonical email, complete
normalized names and station context. A plausible identity refusal blocks
processing before a persisted review case exists. Exact conflict-free email
and name matches can be linked automatically. Name-only and contradictory
matches remain reviewable. An unreleased retired address contributes review
evidence for the canonical family without becoming an authentication alias. The operational permission to edit or reduce
processing remains independent of the consent result. Linked address
corrections are available from the operational details through the existing
reauthenticated privacy workflow. That workflow maintains synchronized official
addresses, revokes obsolete privacy credentials, and leaves phonebook entries
without an address unchanged. Address changes alone do not dirty email-free
tablet datasets.

D-33 stages identity and applicable consent fingerprints for import rows and
selected targets. Apply reevaluates permitted rows under the source lock.
Changed or blocked rows cannot be included and the existing review workflow
allows deliberate exclusion. A batch reuses one consent and matching index, then
reconciles affected records together. Older staged personnel and phonebook
previews must be recreated.

D-34 stores a unique subject and scope disposition for prospective personnel or
phonebook work, keyed to the current projected event marker. It suppresses only
the prospective attention category. It leaves the subject searchable and does
not change eligibility for transfer, consent evidence, identity conflicts or
missing decisions about actual processing. Changed decisions and identity or
operational context supersede the disposition. PRIVACY-16.1 keeps administrative navigation,
inventory, evidence and reconciliation available while disabled. D-37 continues
to suppress operational consent columns, admission, sending, transfer actions
and dashboard attention. Existing authorized compliance and security actions
remain accessible.

R-34 compares both source state and the current station-personnel schema in
bounded UI and SQL projections. Legacy staged and running attempts can be
obsoleted, and review-ready legacy attempts rejected, when requesting a current
build. A late worker cannot activate a legacy artifact. R-35 separates
historical readability and continued delivery of the active schema 1 generation
from eligibility for activation. Rollback and active deletion cannot select a
schema 1 successor. Signed historical artifacts and digests are unchanged.
The coordinated app transition and native storage verification remain R-36.
D-41 and final lifecycle changes remain PM-08.3. D-43 remains PM-12.

## PM-08.3 offboarding, refusal cleanup and reduced evidence

The three technical scopes and the PM-08.2 authorization matrix still apply.
A refusal or withdrawal leaves the identity and its evidence available. A
department administrator can permanently close an identity through **Endgültiges
Ausscheiden**. This action records an administrative audit event without
creating a declaration or consent event.

| Decision | Implemented contract |
| --- | --- |
| D-30 | A PERSONNEL refusal removes operative personnel and assignments and ends commander eligibility. PHONEBOOK refusal removes confirmed personal entries in that scope. REPORT_RECIPIENT refusal ends commander eligibility and preserves the general official email. Scope-free and undecided purposes do not initiate operational deletion. |
| D-31, D-39, D-50 | One offboarding service is available from the active personnel record, personal department and station phonebook entries, and the active canonical PrivacySubject only when its family has no operational records at preview and confirmation. Ordinary single-entry phonebook removal remains separate. Protected report references retain an inactive technical Person UUID. |
| D-38, D-49 | The confirmation's UTF-8 `Datenschutzinformationen.txt` contains the exact version labels and complete applicable published information texts. Historical withdrawals use the original grant's information. Identical label/content pairs appear once. Current information appears only when applicable. |
| D-41 | An immutable V2 core and an independently hashed immutable identity supplement commit together. Offboarding removes the supplement and replay digest. It preserves the exact core and its original digest. |
| D-42 | PM-12 must delete evidence and unnecessary individual identity history after the applicable retention period. The current schema separates the removable supplement from protected core declarations and events. |
| D-43 | The owner accepts a limited restore data-loss window with frequent, encrypted, short-retention backups. Recent offboarding or consent can be lost on restore. Final backup policy and credential invalidation remain PM-12. |
| D-44 | Department authority, recent reauthentication, a signed actor-bound confirmation valid for ten minutes, and explicit confirmation are required. The server re-reads the affected identity family and records under the source lock. |
| D-45 | Refusals, projections and exact cleanup targets commit together. Cleanup is attempted after commit and retried by the privacy maintenance worker. Authorized administrators see **Datenbereinigung nicht abgeschlossen** while any obligation remains open. |
| D-46, R-37 | Only confirmed conflict-free ownership permits deletion. The relationship set includes current matches, links, canonical families and persisted unresolved reviews. Ambiguity blocks affected processing and can remove commander eligibility. An unchanged distinct-person resolution discharges its corresponding target. |
| D-47 | Corrections preserve UUIDs. After PERSONNEL cleanup a new operational Person UUID can be created for the existing subject when allowed. After closure, admission creates a separate PrivacySubject with UNDECIDED states and, when needed, a new Person UUID. |
| D-48 | The forward upgrade removes former operational personnel and the obsolete retention policy. Only UUIDs protected by required references survive as technical personnel rows. |

Offboarding uses one transaction with the Department source lock, the
Department authorization lock, then stable ordering for family, personnel,
phonebook and assignment rows. The confirmation covers the records, assignment
history, identity evidence and declaration set visible at preview. A change
requires a new confirmation. The operation detaches operational links, removes
obsolete reviews and prospective need, releases the family's reserved email
addresses and invalidates access and pending delivery. Closed families remain
distinct from consolidated active families. Database guards reject reopening,
merges into a closed family, and new operational or declaration associations
to closed identities.

Cleanup intents name a Department-scoped identity, scope, original record UUID
and creation timestamp. Pending obligations block operational writes and
readmission for the affected scope, including after a regrant, and exclude the
exact affected records from new personnel and phonebook builds. Report-only
obligations suppress commander eligibility. Existing tablet publications can
still carry previous data until successor activation and tablet synchronization.
Failed attempts store a status and retry time without exception text. The
worker rechecks ownership, leaves unresolved records intact, and retries
independently of member authentication. Confirmation of a link or a
distinct-person decision schedules another attempt. The Overview links to
the outstanding obligations. The same list and the closed-family evidence
index are reachable through **Datenschutzeinstellungen** with the portal
disabled.

The original official email is in the V2 core. Names and the station identifier,
name and short code are in a separate supplement bound to the declaration
UUID. The active replay digest remains in the supplementary row and is removed
with it. Administrative and authenticated-member downloads verify the core
and any retained supplement. JSON wraps the exact hashed documents with their
separate digests and reduction status. The closed-family download verifies
the same core and explicitly indicates that names and station were removed.
Missing active supplements and damaged documents fail verification. Production
runtime privileges allow append and read on the supplementary table. Its
deletion function is restricted to a closed canonical family. Core evidence
and events retain their existing database immutability protections.

A confirmation mail is claimed durably after checking the original grant,
address and subject. Quota, replay and terminal delivery semantics apply.
No rendered body or attachment is persisted.

Reduced evidence is personal data while it contains the original email.
Retained technical UUIDs, report and audit references may be pseudonymous.
The existing report expiry (48 hours) and replay tombstones (96 hours) apply.
PM-10 and PM-11 cover fail-forward successor publications,
tablet synchronization and the M4 checkpoint. R-36 / PM-08.1-App remains the
Swift compatibility and local legacy-email work. PM-12 covers final evidence
deletion, residual logs and audits, obsolete publications and restore policy.
PM-13 prepares the integrated practical acceptance on the Proxmox test
server.


## PM-09 report access, revocation and processing boundaries

| Decision | Implemented behavior |
| --- | --- |
| D-51 | Use proportionate concurrency and short transactions for consistency and destructive state changes. An already authorized mail handoff, download or page response can finish after authorization changes. Downloads still enforce the known deadline. New requests enforce current authorization, and information already delivered to a browser cannot be recalled. |
| D-52 | Reuse existing domain services and data models. Centralize business rules and use shared, efficient pipelines across endpoints and inventory. |
| D-53 | Architectural and product decisions remain with the project owner and architect. The implementation agent resolves minor technical details independently and brings significant deviations back for approval. |

R-18 and R-24 use the same normalized identity matching and consent decisions for
delivery and inventory. The targeted inventory retains relevant home
assignments, direct links, normalized subject names, reserved family addresses
and persisted conflict or rejection evidence. It loads scope projections,
historical D-40 requirements, and pending cleanup for the candidate subjects
and the exact operational targets. The current report status is independent
of a standalone PHONEBOOK refusal and consent for unscoped purposes.

R-26 records permanent revocation through the original `ReportTransfer.revoked_at`.
Refusal records, cleanup intents and report access revocation commit together.
A later cleanup failure or consent grant cannot undo revocation. Operational
address and eligibility changes, offboarding, material identity restrictions,
recipient-domain exclusions and explicit installation, tablet or Department
revocations use the same marker. Bound `ReportPortalSession` rows lose access
through the revoked transfer. Technical replay still returns the stored
outcome to the authorized owning installation. The existing report retention
and content purge contracts continue to apply.

R-38 to R-41 release database locks before provider I/O, report cryptography
and read-only portal rendering. The existing source and row locks still protect
issuance, single-use redemption and the recipient-completion cutoff.
Confirmation finalization updates only a still-claimed attempt, preserving
cancellation and uncertain outcomes after credential revocation. Synchronous
and asynchronous JPEG streaming use the authorized request and known deadline,
with receipt publication and spool reconciliation on normal exhaustion.
See [Report Transfer](report-transfer.md).


## PM-10 consent-compliant publications and Fail Forward

The Dataset Registry defines the Fail-Forward types as `station_personnel`,
`department_phonebook` and `station_phonebook`. Each source uses a targeted
batch of the shared operational consent and identity inventory. It includes
direct links, plausible matching, persisted unresolved relationships, still
applicable distinct-person decisions, canonical identity families and pending
cleanup. Personnel schema 2 exposes the operational UUID, display name and
commander eligibility. Personnel refusal excludes the record. A report-only
refusal or D-40 reauthorization restriction masks commander eligibility while
retaining permitted personnel data. Phonebook refusal excludes affected
personal contacts. Functional contacts remain in the phonebook.

Effective decisions and cleanup intents invalidate affected sources in the
authoritative mutation transaction. Cleanup retries and identity resolution
also reconcile affected scopes. A failed physical cleanup leaves the source
restriction effective. Current Home and temporary assignments determine the
affected personnel scopes. Actual artifact content determines the fingerprint.
An official email change with identical publishable content leaves the
publication unchanged.

Source changes coalesce through the existing 00:05 UTC build schedule. An
administrator can still request an immediate build. The worker freezes the
current permitted source under the Department source lock followed by the
scope and job/attempt locks. Department phonebook follows the same order as
station datasets. The frozen source generates both the summary and artifact.
Encryption, signing and artifact writing run outside those locks. The final
activation transaction compares against the current source, including assignment
validity at that time. A stale build is retired and the current source remains
queued when it differs from the active publication. Legacy review candidates
must satisfy the same check. Personnel schema 1 remains ineligible for new
builds or activation.

The active Known-Good generation remains deliverable while a successor is
queued or fails, including when it still contains data covered by a subsequent
refusal. A successful current successor supersedes it and ends its server-side
manifest, download and key-grant eligibility. An empty collection is a normal,
signed and encrypted successor with its own publication ID and version.
Historical personal generations cannot be restored, and active personal
generations must be replaced before deletion. Regular maintenance removes
superseded ciphertext and unused terminal snapshots without a waiting period
or retained rollback predecessor. Technical version identities, signed
metadata and audit events remain. Physical deletion failures remain visible
and retryable. Native tablet replacement and offline behavior require acceptance
with the compatible Swift release.

R-42 snapshots the authorized administrative evidence family, core and
supplementary identity in a short transaction. Immutable evidence verification
and TXT, JSON or HTML generation run after the source lock is released. An
authorized read already in flight can finish with the captured evidence.
## PM-11 digital report recipient eligibility and tablet compatibility

**D-54.** Use focused local regression and integration tests. Run the full
local server suite when the actual changes give a concrete technical reason.
Hosted CI remains the full-suite release gate.

**D-55.** The schema 2 commander flag describes digital report recipient
eligibility at snapshot time. The personnel builder evaluates the shared
operational consent inventory and the authoritative report recipient policy,
loading the department policy once per non-empty snapshot. A missing, invalid
or disallowed email suppresses the published flag while retaining the
administrative flag and personnel row wherever PERSONNEL processing permits
it. Consent-related eligibility removal and D-40 still apply. The report
pipeline enforces fresh server-side authorization.

Email updates and recipient-domain policy changes recheck fingerprints for
affected current Home and temporary scopes inside the mutation transaction.
Eligible address replacements may leave the publication unchanged while
permanently revoking existing report access. Policy changes that leave the
artifact content identical create no successor. The manifest worker reuses
its authorized publication selection to prepare dataset grants. Independent
grant requests still authorize against current state.

Install the compatible tablet application before the server release. The
[tablet contract](tablet-api.md#station_personnel-artifact_format-json)
specifies schema 1 and 2 compatibility, legacy address removal and complete
dataset replacement, including empty successors. Native replacement and offline
acceptance are pending the separate Swift implementation.

### PM-12.1 retention and permanent deletion

| Decision | Category | Expiry and enforcement |
| --- | --- | --- |
| D-56 | Closed canonical privacy families | Three calendar years by default from the original offboarding timestamp, calculated in UTC. The Department can change the number of years. The current policy applies to every still-retained closed family. The existing privacy worker deletes eligible families atomically. |
| D-56 | Active consent, refusals and restrictions | Retained for ongoing processing and enforcement. Evidence age alone never expires an active identity or an active refusal. |
| D-57 | Privacy grants and sessions | Eligible 24 hours after consumption, expiry, revocation, closure or the session idle deadline, as applicable. A grant remains while a session or confirmation still refers to it. An unsuccessful grant without a terminal timestamp uses its expiry time. |
| D-57 | Completed privacy invitations, change notifications and confirmations | Seven days from the terminal delivery timestamp. The server-side invitation preview expires in 15 minutes. Current invitation state lives on the subject and declaration replay uses the declaration idempotency key. The rolling confirmation quota remains 24 hours. |
| D-57 | Personnel and phonebook imports | Applied, cancelled and unrecoverably failed imports release their source data. Pending previews remain available for the existing seven-day period. Database payloads are cleared in the terminal transaction. Files are unlinked after commit and remaining opaque staging keys allow retry. |
| D-58 | Unnecessary personal audit data | At 90 days from the event timestamp, remove actor and target identifiers, installation UUID, request correlation, source IP, user agent and metadata. Preserve the event action, time and Department or station context. |
| Existing | Reports and publications | The 48-hour report content deadline and 96-hour submission replay retention remain. Historical personal bundles follow Fail Forward. |

Shortening the period requires a signed ten-minute confirmation bound to
the administrator, Department, policy revision, both durations and the number
of newly due closed canonical families. The service rechecks this count with
the database clock under lock. Saving does not delete evidence.

Restricted, owner-executed PostgreSQL functions implement evidence deletion and
audit minimization. Family deletion rechecks Department ownership, the current
retention period, closure of every family member and outstanding dependencies.
It deletes the family together with its declarations, consent events and
technical privacy bindings. Shared definitions and published forms remain.
One transaction covers each family. Database ownership and scoped trigger
guards protect evidence and audit tables from direct runtime mutation. The
database clock determines eligibility. Function callers cannot supply a
cutoff. The administrative archive hides expired evidence even if maintenance
still has work to do.

Maintenance removes technical personnel UUIDs after the last protected
reference disappears. Report transfers can retain a minimal personnel UUID
for up to 96 hours from generation issuance. Report-Expiry deletes aged
generations and their sessions, then retries personnel cleanup. Assignment
history for active records remains under the existing
assignment lifecycle. Policies for the personal portions of durable safety
acknowledgments, domain-transition evidence and other required security
records depend on their continuing purpose. Audit minimization preserves
the bindings used for these decisions and report receipt evidence while its
related submission exists. Network and request-correlation fields are removed
from old events in both cases. Technical identifiers and hashes can remain pseudonymous.

Staged portal admissions use the existing short-lived signed workflow and
clear confirmed rows from the Django session. An abandoned admission preview
may remain in that session until the existing session cleanup. The import
history retains administrative attribution and aggregate results. The active
Known-Good bundle may remain deliverable until a current successor activates.
Signed manifests and key grants continue to follow publication maintenance and
authorization. External mail providers, administrator exports, tablet-local
history and backups have separate retention boundaries.

| Decision | Implemented policy |
| --- | --- |
| D-59 | One encrypted Restic point per hour at minute 15 UTC combines the PostgreSQL dump, durable files, publication artifacts, required configuration and application keys. |
| D-60 | Seven days from snapshot time against the current UTC clock. Retain the newest point in an outage and report the exception. Prune daily at 04:45 UTC. Legacy deletion requires explicit approval after a validated combined restore. |
| D-61 | Guided restore invalidates short-lived credentials and terminates uncertain delivery before release. Administrators review the accepted post-backup loss window. |
| D-62 / R-46 | Report transfer generations expire 96 hours from issuance. The original 48-hour content and 96-hour submission replay retention anchors still apply. |
| D-63 | Combine the database and immutable filesystem assets without application-wide backup locks. Use lowered CPU and best-effort I/O priority, one nonparallel dump and a shared backup/prune lock. Validation blocks recovery when referenced assets are missing. |
| D-64 | Use the interactive root command `fire-restore` for isolated validation, protected takeover, privacy preparation, operator review and separately confirmed release. |

R-47 preserves action-specific non-personal audit fields after 90 days. The
database retains standard report purge reasons, fixed delivery outcomes and
basic offboarding counters with validated types. Protected acknowledgment
and live report evidence retain their existing bindings. Reduced audit metadata
is not repeatedly selected for processing.

The accepted recovery window can include recent consent changes, offboarding
and authorizations. Recovery adds no personal deletion register. App backups
exclude report payloads, download receipts and import staging. Separate
retention boundaries cover external providers, tablet storage, exported
evidence, TLS, supplementary EULA evidence and operator infrastructure.
The implemented periods establish product policy.


## PM-13 integration and release gates

The Recovery Assistant validates the newly created encrypted rollback point
with the same isolated restore as the selected point (R-48). Before public
release it probes the backend over the private Gunicorn socket, including the
runtime database identity and credentials. Release verifies HTTPS health and
required systemd units while preserving a persistent maintenance fallback
(R-49). The private operator review displays restored administrative and
tablet authorization and any residual temporary access. Confirmed tenant
corrections use the existing audited revocation services and require current
Department administrator authentication and MFA (R-50). System role
corrections require supported account recovery. If a necessary correction
cannot be made safely, stop with maintenance active. The D-43/D-61
post-backup loss limitation still applies.

Alpha activation is approved for synthetic data and controlled recipients only.
Production remains gated by the
[Alpha acceptance checklist](acceptance.md#integrated-privacy-management-alpha-acceptance).

## Separate department feedback records

Feedback uses installation and station attribution and is not anonymous.
Before real use document purpose, lawful
basis, retention, notice, rights contact and handling of sensitive submissions.
Use the [PRD notice](FireDash-FEEDBACK-01-PRD-v1.1.md) and review open work
monthly. Deletion removes live content, retaining minimized keyed replay
evidence for 30 days and existing content-free audit records. PostgreSQL
pages, WAL and encrypted snapshots can retain earlier data. A restore can
bring deleted tickets back within the [recovery window](operations.md#feedback-operations).
