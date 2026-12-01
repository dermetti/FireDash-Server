<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Departmental legal evidence and service contract

Departmental legal services and dedicated portal pages implement voluntary decisions.
They do not restrict operational functionality. Login/MFA completion returns through
Overview, which presents explicitly pending new departments with the initial Legal
choice. Existing departments have no retroactive requirement; authentication, logout,
reauthentication and ordinary operational routes remain reachable.
AGPL-only departments retain identical functionality. Infrastructure acceptance
remains an installer operation with root-only filesystem evidence and a minimal
application-readable projection. No evidence is synchronized between these stores.

## Authoritative departmental records

`DepartmentAcceptance` is an append-only historical database record. It contains:

| Group | Retained evidence and purpose |
| --- | --- |
| Scope | Department FK, UUID, historical name and short code identify the application scope at acceptance. The declared legal organization is a separate explicit field. |
| Representative | Organization legal name, representative full name and organizational role establish the self-declared contracting identity. A stable account UUID records the authenticated actor without adding an account deletion-blocking FK. These declarations are not independently verified identity or authority. |
| Consent | Separate authority, complete Annex A and deliberate final confirmations. All must be literal `True`; arbitrary truthy strings are rejected. |
| Agreement | Version, agreement/provider revisions, effective date, German authoritative language, presentation language, both complete hashes, canonical agreement-set hash, manifest/key hashes. |
| Exact bytes | A bounded binary envelope retains the original manifest, trusted key, both templates, provider documents, detached signatures and complete assembled Markdown documents. Canonical identity bytes are reproduced by the shared assembly function. |
| Provenance | Server-generated UTC acceptance time, method `web`, evidence schema 1, unique review UUID and available trusted software commit. The server clock is not an independent trusted timestamp. |

The binary envelope is canonical JSON containing base64 artifacts, stored as
`bytea`, with a database-enforced 2 MiB maximum. Each decoded artifact is bounded
by the existing verifier/evidence limits. Document bytes are decoded without text
conversion, normalization or newline changes. This envelope is a storage format,
not a second agreement identity. Assembly and canonical agreement identity remain
the existing shared implementation.

Software provenance uses only a completed root-owned, non-writable installer
release under `/srv/firedash/releases/<commit>`. Development checkouts have an
empty commit value. No Git command, browser value or fabricated commit is used.

Department references are protected from cascading deletion once evidence exists.
Account anonymization/deactivation continues to work; representative declarations
remain historical contractual evidence. Existing audit-account retention rules
are unchanged. There is no unrestricted Django admin registration or generic API.

## Temporary review lifecycle

`DepartmentAgreementReview` binds a random UUID to the authenticated actor UUID,
department, HMAC of the authenticated server-side browser session key, decision
generation and exact live-verified evidence. It contains no representative inputs.
It expires after **30 minutes**; retrieval never extends that deadline.

`start_review()` requires an explicit POST and active department-administrator
scope, then performs a new live retrieval, verification and assembly. It rejects
an enclosing database transaction so network calls cannot hold database locks.
After retrieval it rechecks persisted authorization, session binding and current
release inputs before storing the review. Only one active review per actor and
department is permitted. A new review invalidates and removes that actor's older
temporary reviews for the same department, including consumed review state;
committed evidence retains its original review UUID independently.

`get_review()` rechecks authorization, actor/session/scope, expiration, state,
generation, envelope integrity, trusted release inputs and eligibility. Ordinary
refresh does not contact the provider. Both complete documents and the exact
shared `annex_a_statement()` are available from the returned immutable agreement
set. Exact Markdown downloads must use these bytes.

Cancellation changes only temporary state. Expired and abandoned reviews can be
removed in bounded batches through `cleanup_reviews(limit=100)` or
`manage.py cleanup_legal_reviews`. Each invocation removes at most 500 records
(the command uses 100). Review creation also performs one bounded cleanup batch.
No worker, scheduler or startup dependency is added. Neither cancellation nor
expiration creates an AGPL-only decision or acceptance.

## Final mutation and authorization

`accept_review()` requires the three identity fields, separate explicit authority,
Annex A and final confirmations, presentation language, bound review and a safe
local reauthentication return URL. It invokes the existing recent-reauthentication
mechanism itself. There is no bypass boolean. Missing/stale reauthentication stores
only the existing safe continuation, never the consent POST. After reauthentication
the representative must deliberately submit again; an expired review is rejected.

Final verification occurs outside transactions: reconstruct exact retained bytes,
check release inputs, eligibility, Annex A and both retained Minisign signatures.
Inside one transaction the service locks account, department, effective membership,
decision, then review. It rechecks persisted authorization, reauthentication,
session, expiration, generation, identical payload and current trust inputs before
inserting evidence, updating the decision/onboarding state, consuming the review
and auditing. Failure rolls back all these writes. Callers must not wrap review
creation or acceptance in another transaction (`ATOMIC_REQUESTS` is not enabled).

The department lock serializes even first decision creation. A decision generation
invalidates competing older workflows; the unique review UUID on evidence prevents
double consumption. Retries and concurrent submissions cannot create duplicates.
There is deliberately no department/digest uniqueness constraint: a new explicit
review may record acceptance by a different legal operator, retaining earlier
records. The service never searches older evidence to conceal a conflicting or
superseding current record.

All sensitive services use actual active department-administrator membership.
Anonymous/inactive users, suspended/revoked memberships, inactive departments,
station-only administrators, tablet credentials, unrelated administrators and
global system administrators without department authority are rejected. Global
administration grants only the minimal `get_department_status()` projection.

## Decisions, onboarding and applicability

`DepartmentLegalDecision` separately stores NONE, explicit AGPL_ONLY or
SUPPLEMENTARY, the decision actor/time, current evidence reference, generation and
one-time onboarding state. Missing evidence, failed verification, cancellation and
declining are not AGPL-only decisions.

`select_agpl_only()` requires an explicit authenticated, recently reauthenticated
departmental POST. It needs no provider traffic, documents, review, representative
identity or verification tools. It preserves current and historical acceptance;
it is not termination, withdrawal or deletion of an earlier contract.

The sole production creation service, `authorization.services.create_department`,
creates pending onboarding state for new departments. The forward migration does
not create decisions or infer acceptance for existing departments. No dates are
used to distinguish legacy departments. `initial_selection_required()` returns
false for legacy departments, completed onboarding or currently confirmed
infrastructure coverage. `complete_infrastructure_onboarding()` durably completes
pending onboarding only after verifying that coverage; it creates no departmental
acceptance evidence. Successful web acceptance or explicit AGPL-only selection
also durably completes onboarding. Revision changes, administrator changes and
later infrastructure retirement/removal never reset completion or restrict work.

Independent current departmental evidence takes precedence over infrastructure
coverage, including when both exist. Valid independent evidence survives unrelated
projection loss. Its malformed/current conflicting state is not hidden by falling
back to older evidence or a potentially different infrastructure organization.
Otherwise only the designated own department with the exact applicable confirmed
infrastructure acceptance UUID is covered. Guest departments never inherit it.

Ordinary status reads only decision/evidence metadata, not document payloads or
representative identity. It checks current release inputs, approved/effective
metadata, consent flags, method/schema, digest formats and canonical identity.
Compatible software commit changes do not invalidate acceptance. Agreement or
provider revision changes produce NEW_REVISION; changed trust metadata produces
UNAVAILABLE. An explicit AGPL-only choice is reported separately, while an earlier
applicable acceptance reference/source and `supplementary_state` remain visible; that choice does not claim
the earlier contract ended.

Metadata status is a projection of previously verified committed evidence, not
fresh cryptographic proof. No provider request, root evidence access or Minisign
process is used during dashboard rendering. `historical_evidence()` requires
scoped authorization and recent reauthentication, checks envelope/metadata and
eligibility at the historical acceptance time, reconstructs exact bytes and verifies
both retained signatures against the independently trusted current public key.
Historical agreements may differ from current templates/revisions. A historical
key no longer present in the trusted release is explicitly unavailable; future
key-rotation support needs an independently reviewed historical trust source.
Historical evidence cannot be substituted into fresh review creation.

## Database protections, privacy and backup

Migration 0009 adds a statement trigger rejecting UPDATE and DELETE even by the
ordinary owning migration identity. The runtime role receives SELECT/INSERT only;
UPDATE/DELETE/TRUNCATE are revoked during migration and every privilege
reconciliation. The existing blanket-grant reconciliation ends with this explicit
revocation. Privilege verification checks effective table/column grants and the
enabled trigger. Backup access remains SELECT-only through existing reconciliation.
CI probes mutation denial and broken grants/disabled triggers.

Privileged owners/maintenance identities can explicitly disable triggers, truncate,
restore or alter schema. An INSERT-capable compromised runtime can fabricate new
records. These protections prevent ordinary application mutation mistakes; they
do not provide independent tamper-proof notarization against privileged compromise.
New schema, indexes, constraints, security function/trigger and ACLs are pinned in
the new forward contract; accepted historical evidence is not regenerated.

Representative identity is accessible only through appropriately scoped services,
not general system lists. Audit events contain actor/department/evidence UUIDs and
agreement metadata only. They do not capture representative inputs, organization
declarations, document bodies, IP addresses, browser fingerprints or user agents.
Records and private documents are not sent to the provider. HTTP requests fetch
only the four fixed approved provider/signature URLs.

Database backups contain confidential contractual identity and exact evidence.
Protect backup repositories, restored database access and operator exports using
the existing restricted backup/restore procedures. Reapply and verify privileges
after migration/restoration. No legally mandated retention duration is invented;
there is no automatic committed-evidence deletion. Privileged retention/deletion
requests require an authorized operational process that considers historical
evidence, audit and backups; routine runtime CRUD must not bypass protections.

## Runtime prerequisites and portal integration

The existing application runs two synchronous Gunicorn workers with a 90-second
timeout and systemd PrivateTmp, UMask=0077 and AF_UNIX/AF_INET/AF_INET6 access.
Request-context verification uses private exception-safe scratch directories and
bounded subprocesses, without replacing Gunicorn signal handlers. It uses one
attempt per file, 3-second connection and 5-second transfer limits; installer
timeouts/retries and termination handlers remain unchanged. Forced process kill
cannot promise Python cleanup; systemd private temporary storage limits exposure.

Optional supplementary verification requires Debian curl >=8.4 and Minisign at
the existing fixed `/usr/bin` paths, trusted CA certificates, private scratch space
and outbound HTTPS to the existing approved origin. Missing prerequisites produce
safe verification-unavailable diagnostics. The app never installs packages or
elevates privileges. Imports/startup, AGPL-only selection and operational use do not
require these executables. Optional tools are checked by the existing verifier on
explicit review creation, never at startup. Native systemd/network validation remains
part of E.10; no new infrastructure is introduced here.

The dedicated server-rendered Legal pages use these services:

| UI operation | Backend |
| --- | --- |
| Minimal status | `get_department_status()` |
| One-time selection query | `initial_selection_required()` |
| Explicit live review | `start_review()` |
| Review and both exact documents | `get_review()` |
| Cancel | `cancel_review()` |
| Deliberate acceptance | `accept_review()` |
| Explicit AGPL-only | `select_agpl_only()` |
| Durable infrastructure onboarding | `complete_infrastructure_onboarding()` |
| Scoped history | `acceptance_history()` (paginate; no general system list) |
| Verified historical documents | `historical_evidence()` |

`StaleReview` means a fresh explicit review is required. `InvalidConsent` identifies an invalid identity/confirmation submission. Other
`EULAError` messages are safe verification or prerequisite diagnostics. `PermissionDenied` is an authorization
failure; `ReauthRedirect` uses the existing safe continuation flow. Success returns
an acceptance UUID, never a browser-controlled consent payload.

`apps.portal.legal_views` provides the department Legal page, explicit POST review
creation, bound review/cancellation/acceptance, exact bilingual Markdown downloads,
scoped historical evidence and a minimal system Legal page. History is paginated.
Complete documents and the exact Annex A are escaped text, with no Markdown HTML,
remote image loading or executable provider content. All mutations require CSRF
and ordinary POST; sensitive pages/downloads use no-store and disable HTMX history.
No identity or consent payload is put in URLs, sessions or browser storage. Recent
reauthentication returns to a fresh GET review with empty identity and unchecked
confirmations; the original acceptance POST is never replayed.
The existing exception-report filter redacts all local variables for legal HTTP
requests, including nested template rendering frames on GET evidence pages.

New departments choose review (recommended, without acceptance) or AGPL-only, with
neither selected by default. Confirmed applicable infrastructure coverage can
durably complete onboarding through its explicit completion action. Cancellation
records neither acceptance nor AGPL-only. Completed onboarding never resets for
revision, administrator or infrastructure changes. Restrained administrator-only
reminders link to Legal without blocking work, polling or contacting the provider.
Infrastructure scope-management actions use infrastructure applicability directly,
independently of departmental evidence precedence or explicit AGPL-only choice.

Initial selection has its own short radio-choice page, separate from Legal
management. `InitialLegalChoiceMiddleware` checks the existing explicit pending
onboarding state before departmental web administration views, including direct
links and HTMX mutations. Intercepted POST bodies are never saved or replayed.
Only active persisted department administrators are affected; legacy/completed
departments, station-only users, system management, accounts/MFA/reauthentication,
Legal/safety, health, tablet APIs and emergency report access remain reachable.
Confirmed infrastructure coverage completes onboarding through an explicit POST
to the existing service, without generating a new contractual acceptance.

Review/history show German initially, with an immediate English link and both
exact downloads at the top. Only the chosen complete language is displayed.
Annex A/acceptance has a sticky-header-aware anchor; invalid submissions and fresh
GET reauthentication continuations return there, without consent POST replay.
Explicit AGPL-only selection and earlier supplementary applicability are displayed
separately. Legal pages suppress duplicate shell reminders. Navigation/status reuse
is request-local only, never persistent and never used to bypass legal service
authorization or retained-evidence verification.

System administrators can explicitly POST to `/system/legal/preview/` for a
read-only live verified current agreement. Preview language changes and exact
downloads are explicit POSTs that verify again. No preview document is stored in
cookies, sessions, a new evidence store or a provider cache. This action never
creates infrastructure acceptance or reads root-only evidence.

Windows testing uses synthetic providers and mocked signature subprocesses.
Native Debian/PostgreSQL 17, genuine Minisign, HTTPS and systemd privilege validation
remain CI/production-readiness checks; do not describe mocked tests as cryptography.
