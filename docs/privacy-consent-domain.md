<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Privacy consent domain

PM-02.1 implements the internal identity, consent definition, and policy foundation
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
the caller or verify which person controls a mailbox. Administrative identity
review, changes to portal email and operational associations remain deferred.

## Text versions and semantic purpose revisions

The first version and first purpose revision are both 1. Each append increments
the text version. An explicitly classified editorial change keeps the current
purpose revision and scope set. A semantic change increments the purpose
revision by one and may keep or change the scope set. A scope change always
requires a semantic change. Meaning is classified by the responsible
administrator. Automated text comparison cannot classify a purpose change.
The empty scope set is valid. Form-wide scope assignment and verification that
the wording covers every assigned scope belong to the future Portal Builder
and publication workflow.

The append trigger locks the parent and checks these numeric and scope
transitions against the latest version. PostgreSQL rejects updates to version
rows and definition identities, including bulk writes by the table owner.
Delete and truncate are blocked for non-owner roles. The database owner can
remove rows, so a future authorized retention workflow can remove eligible
history. Such a workflow must preserve the latest version of any continuing
definition for allocation, account for future evidence references, and define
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
cancel a refusal. The evaluator is pure and has no operational callers. Event
kinds are defined for future use. Declaration, event and effective consent
persistence, transaction design, authentication, reconciliation and
enforcement remain deferred.
