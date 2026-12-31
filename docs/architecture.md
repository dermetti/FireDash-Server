<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Architecture

## Request and processing paths

```mermaid
flowchart LR
    Browser[Admin and portal browsers] --> Edge[Nginx]
    Tablet[Tablet] --> Edge
    Edge --> Web[Gunicorn and Django]
    Web --> DB[(PostgreSQL and PostGIS)]
    Web --> Broker[PDF broker]
    Broker --> Sandbox[Isolated PDF worker]
    Workers[Publication workers] <--> DB
    Workers --> Files[Protected artifacts]
    Edge --> Files
    Mail[Privacy and feedback workers] <--> DB
    Mail --> Provider[Configured mail provider]
    Web --> Provider
```

Nginx terminates HTTPS and forwards application requests through the
backend socket. Django resolves persisted authority before serving
administrative pages, portal content or tablet responses. Artifact downloads
require an internal redirect after authorization. Uploaded PDFs cross the
[isolated ingestion boundary](security.md#pdf-sanitisation) before acceptance.

PostgreSQL holds canonical records, work state and audit data. Filesystem
assets have a separate lifetime. A database dump alone cannot restore the
service. [Timers and workers](operations.md#schedulers-and-workers) process
queued work and expiry. A failed publication can leave the last authorized
generation in service. A committed mail job does not prove receipt. Use
[controlled recovery](operations.md#guided-application-recovery) to reconcile
data, service credentials and restored access before reopening ingress.

See [deployment](deployment.md#supported-target) for host requirements and
[security](security.md#trust-boundaries) for the service identities.

## Product and tenancy boundary

FireDash Server provisions reference data for fire departments and their
stations. It also accepts encrypted, structured report submissions from
authenticated tablets. Report Transfer temporarily stores encrypted packages
and provides controlled recipient access through the report portal. It is
separate from publication and reference-data ingestion. Department and station
scope are enforced in application queries, permissions, and database constraints.

The primary domain records are departments, stations, vehicles, personnel,
historical assignments, tablets and installations, hydrants, accepted fire
plans, dataset publications, and append-only audit events.

## Product requirements for safety and licensing

FireDash Server is always licensed under AGPLv3 with its valid applicable
Section 7 additional terms. The two equally functional choices are:

1. AGPLv3 + applicable Section 7 terms + supplementary EULA (recommended,
   with review and deliberate contractual acceptance).
2. AGPLv3 + applicable Section 7 terms without the supplementary EULA.

Neither is preselected. Declining the supplementary EULA leaves the AGPLv3
license conditions and applicable Section 7 terms in place. Under AGPLv3
Sections 7, 9 and 10, applicable license conditions are distinct from express
contractual acceptance. Receiving or running the software requires no separate
declaration accepting AGPLv3 or the applicable additional terms. Only the
supplementary EULA requires deliberate contractual acceptance. The installer
and web administration provide the complete license and both versions of the
additional terms, with German authoritative for the additional terms.

The installer collects the operator's factual acknowledgment of the current
operational safety notice before fresh configuration and on interactive
updates when the record is missing or outdated. Interactive onboarding also
presents AGPLv3 and the applicable additional terms for factual acknowledgment
and obtains an explicit supplementary decision when required. Installer state
records each decision independently. Notice revision and exact bilingual
hashes, the license version and three exact license-document hashes, and the
trusted agreement inputs identify their respective records. An ordinary update
with unchanged legal inputs and current records asks no legal questions.
Established unattended maintenance and recovery remain available.

Infrastructure acknowledgment and contractual acceptance belong to the
installer. Departmental web onboarding requires personal safety acknowledgment
for the actor and department, acknowledgment of current licensing information
for the department, and a supplementary decision scoped to the current
agreement identity unless applicable acceptance already covers the department.
Station administrators acknowledge the notice personally in their station
scope. System administrators view infrastructure status and may review the
agreement from Legal. Only the operator's interactive installer can record
infrastructure acceptance.

Factual acknowledgments apply in both modes. They convey no contractual consent,
waiver or operational readiness and are independent of AGPL rights. Recipients
retain the freedom to modify the software, including acknowledgment interfaces.
German is authoritative for the safety notice and additional terms.
Authentication and local document access stay reachable. Installation-authenticated
tablet APIs and token-authenticated emergency report access have separate
boundaries. Until individual non-emergency client onboarding is available,
operating organizations must obtain factual acknowledgment before assigning
those duties, outside the live emergency workflow. Testing, independent fallbacks
and internal operational approval remain organizational responsibilities. FireDash
does not manage internal approval or certify readiness. Historical audit
entries from earlier releases remain intact.

## Platform

The server uses Django 5.2, Django REST Framework, PostgreSQL 17 with PostGIS,
Gunicorn behind Nginx, and hardened systemd units on Debian 13 amd64. PostgreSQL is
the authoritative work queue and state store. FireDash does not use Redis,
Celery, Docker, Kubernetes, or a separate queue broker.

## Tenant administrator accounts

A Department Administrator operates across the department through one
DepartmentMembership. A Station Administrator has one current
StationAdminAssignment. A station change revokes the old assignment before
creating its replacement in the same transaction. Revoked rows preserve
provenance and confer no management rights. Internal revocation also supports
station retirement and recovery review.

Legacy active Department Administrators may also have active station grants
in the same department. The upgrade retains the department membership and
retires every redundant grant with reason `legacy_redundant_department_scope`.
Only this reason permits a revoked station row with a timestamp and no human
actor. Each retirement has a corresponding system audit event. Ordinary
revocations still require the responsible administrator.

Account transitions lock the department and account rows, recheck persisted
actor and target authority, and serialize removal with the last effective
administrator check. Pending setup requires an inactive account with an
unused setup credential. Suspension disables authentication and preserves
the current scope. Offboarding is terminal. Its timestamp identifies the
authority revoked at termination for the read-only historical view.
Neither operation links records by email.

A legacy suspension before setup retains its authority and suspension
provenance. It cannot be reinstated because setup credentials are invalidated.
Internal final revocation disables login and invalidates sessions, setup links
and temporary access for tenant-only identities. In the same transaction it
replaces the unique login email with `revoked-<UUID hex>@anonymized.invalid`.
The permanent UUID retains audit references, legal evidence and other identity
data without recording an offboarding. The internal domain is reserved.
Fresh provisioning always creates a new UUID. Revoked history alone
never makes an identity visible in administrator management. Atomic scope
replacement does not invoke final revocation.

Django session hashes include the account security version after the first
transition. Version zero retains Django's original hash. The same version
binds pending MFA to password authentication. Changes invalidate sessions
without a session scan. Password and OTP checks for email changes and
offboarding run before the mutation transaction so replay and throttle state
survives a rejected change. Feedback eligibility hooks release assignments
and suppress pending notifications when authority ends.

## Assignments

Assignments preserve history. `valid_from` is inclusive and `valid_until` is
exclusive, so an assignment is effective at time *t* when
`valid_from <= t < valid_until`; an unset end is open-ended. Ended rows are
historical rather than deleted. A person has exactly one current HOME
assignment; transfers close the prior HOME assignment before opening the new
one. Temporary assignments remain distinct, expire by their effective end,
and do not replace the HOME assignment.

## Publications

Station lifecycle keeps the existing operational `active` field for tablet
compatibility and records permanent retirement in `retired_at`. Only active
Stations enter operational authorization and delivery. Department-scoped
mutations that can change assignments, source data, imports or publication
state serialize with Station transitions through the existing Department source
lock. Transitions recheck current and future dependencies under that lock.
Retirement retains protected relationships and audit events, revokes remaining
Station administrator and temporary access, and withdraws Station publication
delivery and key grants. Existing Department resources and historical Report
Transfer grants retain their scope and expiry rules.

Publication scopes are first-class persisted identity: `SYSTEM` has no department or station, `DEPARTMENT` has a department only, and `STATION` has both a department and station. A SYSTEM publication has one global lifecycle and is never copied per department. Scope ownership is deliberately separate from tablet exposure: a usable publication still requires the dataset exposure policy and installation/department authorization before it enters a manifest.

SYSTEM-managed configuration is distinct from SYSTEM-published datasets. Vehicle Rescue Guides is the first such configuration: one system-administered Euro RESCUE HTTPS web URL is delivered as a signed tablet capability to every authorized installation. It has no publication, artifact, build, or per-department copy. SYSTEM datasets retain their own globally authored publication lifecycle; Dangerous Goods is an implemented SYSTEM dataset (`dangerous_goods`, schema 1,
encrypted JSON) with explicit system exposure; SYSTEM ownership alone grants no
distribution authorization. Vehicle Rescue Guides provides a web link only.

Publication work is split into three operational lanes:

1. **Delivery** is a persistent worker that polls at roughly two seconds and
   generates `DatasetKeyGrant` and `SignedManifest` records only.
2. **Build** processes dataset builds only. Source changes coalesce into one
   queued intent per scope for the [nightly build window](operations.md#publication-retention-policy-and-audit). An
   authorised Build & publish action can promote that same intent and wake the build
   service through a narrow Unix socket.
3. **Maintenance** performs credential-free retention and artifact cleanup.

`source_revision` tracks internal source changes. A queued intent always means
“build the latest source for this scope”; changes while a build is running
coalesce into one follow-up intent. Fail-Forward and file library builds check
current source at activation. Failed or obsolete work leaves the Known-Good
publication active.

Each build attempt receives one immutable, monotonically increasing version
within its dataset scope. The version is cryptographically bound to that
attempt, including failed and obsolete attempts, so successful/current
versions may contain gaps. Scheduled, manual, and bulk-expedited origins are
recorded separately. `DatasetScopeState.current_published_publication` is the
one authoritative active version. Rollback is an audited, atomic recovery
action to a usable superseded version; active deletion first activates a safe
predecessor and otherwise fails closed. Retention always protects the current
version and live operations. Its default policy protects two newest
READY-metadata superseded rows, not necessarily restorable generations. Opt-in
strict selection uses `PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED=True`; see
[configuration](configuration.md#publications) and the
[approval/audit runbook](operations.md#publication-retention-policy-and-audit).
Retirement marks older successful versions `OBSOLETE`, while failed/cancelled
attempts only lose aged snapshots. Historical database identities remain intact.

The registry marks `station_personnel`, `department_phonebook` and
`station_phonebook` as Fail Forward. These types project the applicable
operational data and commander eligibility through the shared consent gate.
The worker uses the same frozen source for both artifact and summary and
compares against the current consent-compliant source before activation.
Administrators can rebuild a new generation or remove a superseded one.
Maintenance removes superseded ciphertext and terminal source snapshots
without rollback protection or an extra waiting period. The current generation
remains deliverable until a current successor activates. A successor with an
empty collection uses the normal signed and encrypted delivery contract.
See [privacy publication rules](privacy-consent-domain.md#consent-compliant-publications-and-fail-forward).

The personnel snapshot shares the live report recipient policy.
The published commander flag reflects digital report eligibility at snapshot
time. The manifest worker resolves the authorized publication set once and
uses it to prepare its key grants. Standalone grant requests still authorize
independently. See [recipient eligibility](privacy-consent-domain.md#digital-report-recipient-eligibility-and-tablet-compatibility).

All four PDF datasets (`department_fire_plans`, `department_klgv_plans`,
`department_files`, `station_files`) use the generic Document Generation v2
service and schema 2. A signed complete generation references immutable,
individually encrypted document artifacts. Generic generation keys and
installation-bound HPKE grants authorize the common `/document-generations/`
manifest and download endpoints. Dataset adapters own frozen metadata, source
membership and accepted-PDF lookup; encryption and delivery remain shared.
There are no document ZIPs or publication-level companion artifacts.

A compatible client verifies the signed generation and compares it with the
local generation. It can reuse identical verified artifacts. It must download,
verify and decrypt changed or missing artifacts before atomic activation.
Only then may it collect obsolete documents. Download, decryption or import
failure preserves the previous complete generation within its authorization limits. Deterministic keys/nonces are never
derived for deduplication; deduplication reuses already-built immutable artifacts
when sanitized content is unchanged.

## Source fingerprints, frozen identity and restore

Logical source fingerprints are distinct from revision counters and immutable
publication identities. For File Libraries, equality excludes `source_revision`
and internal `content_id`, but includes stable library/folder/document UUIDs,
names, hierarchy, sanitized PDF hashes and sizes. Frozen snapshots retain the
internal fields needed by pinning/worker validation. Only equality with the
**active** publication cancels redundant ordinary work. Reverting to a
superseded snapshot still requires a new generation; eligible artifacts may be
reused without reusing its generation identity.

Compatibility comparisons derive logical fingerprints from retained active
snapshots, retaining the active publication's original fingerprint as a scope
alias where needed. Missing/incomplete historical snapshots remain conservatively
dirty; counts or revisions cannot establish equality. Immutable publications
are not backfilled. A confirmed Rebuild persists `allow_clean_rebuild=True` on
the existing job model. Ordinary Build Now/bulk requests do not acquire it.
Timeout recovery and source-change replacement retain that intent; successful
activation supersedes normally. Terminal obsolete attempts are not resurrected.

File Library workers freeze complete source under the source/scope/library locks
and pin immutable content before BUILDING commits. Current source mutation cannot
mix revisions into a frozen build. Publication rollback checks exact scope,
dataset, owner, schema and READY state, plus frozen membership, manifest, keys,
references and cryptographic metadata for document generations. Direct rollback and active-delete predecessor
selection validate strictly under lifecycle locks; UI metadata checks do not
replace them. Historical Fire Plan/KLGV validation does not depend on mutable
accepted files retaining old hashes; complete empty generations remain valid.
Neither strict restore eligibility nor retention selection reads physical
ciphertext or freshly verifies signatures, so storage recovery still requires
independent integrity/backup evidence.

### Publication validation during disaster recovery

Durable integrity binds each retained generation to its original signed
manifest, frozen source identities, references, keys and physical ciphertext.
Recovery uses the persisted storage representation and checks signed metadata
against the corresponding frozen values. An obsolete unsigned snapshot field
is opaque when it serves no delivery, authorization, filesystem or activation
purpose.

Operational compatibility checks the supported wire contract for current
scope generations and File Library predecessors still eligible for delivery
under the existing lifecycle rules. Request authorization still checks the
installation and its entitlement. Publication eligibility remains a separate
decision. New builds, review, activation and rollback continue to apply their
current strict requirements.

Future dataset metadata changes must preserve recovery validation for retained
signed generations. Keep interpreters for the persisted storage and wire
contracts while those generations are retained.

## Canonical data ingestion

Canonical source changes enter through persistent import batches rather than
publication code. An uploaded source is bounded, parsed and (for PDFs)
sanitized into a side-effect-free preview. A human confirmation rechecks the
exact staged SHA-256 and baseline, commits canonical rows atomically, then
marks each unique affected dataset scope dirty once. Imports never create
artifacts, publication attempts, grants, manifests, encryption, or signatures.
The normal build/delivery lanes remain responsible for those steps.

## Tablet cryptography

Conventional datasets deliver a single artifact per publication attempt,
encrypted with a random AES-256-GCM content encryption key protected by the
publication KEK. Authorised installations receive HPKE-wrapped key grants.
Document Generation v2 delivers a signed generation manifest and individually
encrypted document artifacts. An installation-bound HPKE grant delivers the
generation key, which wraps the document keys with AES-KW. Ed25519 authenticates
the signed delivery metadata for both paths.

Gunicorn authorises tablet requests but does not receive the publication KEK
or Ed25519 private signing key. Those credentials are supplied only to the
`fire_publication` worker boundary. The web service has the signing public
key needed to publish verification information. The detailed tablet contract
is in [tablet-api.md](tablet-api.md); service boundaries are in
[Security](security.md) and design policy is in the
[cryptographic architecture](FireDash_Cryptographic_Architecture.md).

## Encrypted Report Transfer

See the authoritative [Report Transfer guide](report-transfer.md) and
[tablet wire contract](tablet-api.md#encrypted-report-transfer).

Report Transfer is a separate application and storage boundary. Tablets submit
encrypted reports and attachments. A transfer snapshots eligible reports for a
recipient authorized from persisted same-department personnel state. The web
process validates and renders content and mediates access through the report
portal. Report content expires at most 48 hours after server acceptance.
Recipient confirmation can end access earlier. The shared deletion service
commits the cutoff, purges the spool, then records audit and minimizes the
submission identity for bounded 96-hour replay protection.
Outbound mail delivers the one-use access link through the shared mail
infrastructure. See the [security boundary](security.md#report-transfer-trust-boundary).

## Encrypted application recovery

When configured, FireDash schedules one combined Restic backup per hour and separates daily
repository pruning from snapshot creation. The read-only PostgreSQL backup
role produces a durable logical dump. Immutable file references enable the
recovery assistant to detect cross-storage inconsistencies during an isolated
restore. Backup does not quiesce application services.

The recovery assistant shares the installer lock and quiescence pipeline.
Persistent systemd recovery overrides keep ingress and workers stopped through
a reboot after interrupted takeover. A separately confirmed release follows
privacy preparation and operator review of the interval since the selected
backup. Repository, TLS and supplemental legal evidence recovery remain
separate. See [Operations](operations.md#backup-and-restore).

## Department privacy administration

The department shell maps named routes to three subsections of
**Administration → Datenschutzverwaltung**. Configuration remains in System Settings.
The sidebar and horizontal links share one navigation definition. Opening an
unrelated page requires no inventory queries. The module stays available when
member access is disabled.

Navigation resolves the effective administrative
scope before rendering. The first consumer of general Attention triggers
the calculation. The shell and Overview reuse the list and numeric total
within that request. Fragments without a consumer skip this work. Full
responses, including history restores, keep the normal topbar. Mandatory
authorization, safety and legal checks run independently.

Only the Department Administrator dashboard with member access enabled
adds the **Datenschutz** group. Its overlapping counts stay outside the
general badge. No privacy attention state persists between requests.

The [privacy inventory](privacy-consent-domain.md#inventory-and-consent)
combines canonical people and unlinked operational records. Matching derives
connected cases from this inventory. Search and paging use protected POSTs
with full-page fallback. An explicit reconciliation action can establish
links without admitting someone to the member portal.

### Administrative identity reconciliation

Duplicate comparison and consequence review are read-only. Django signatures
expire after 15 minutes and bind the actor, login, department, ordered pair,
review, current evidence and displayed state. Only the consequence review
issues a signature for the selected survivor. The final POST checks recent
reauthentication, takes the existing department source and lifecycle locks,
locks the families and their records in domain order, then locks the live
login. It rebuilds the review under those locks before calling the existing
consolidation service in the same transaction. The original domain fingerprint
still protects the normalized pair. The source ceases to be a canonical
identity on success, preventing replay.

### Administrative invitation drafts

The unified people picker, CSV import, manual entry and contextual detail
actions share one draft per active administrator login
and department. Preparation writes only temporary session data. The existing
database session backend stores a separately signed record in a reserved key
namespace. Django's ordinary authentication session never contains draft data.
The key is derived on the server and the signature also binds the full owner.
A draft cannot authenticate a browser. Each operation checks current authority,
activation, the persisted login and its authentication hash.

List and selection reads check persisted authority and activation, then briefly
lock the live login and draft for first creation or an expiry-only update.
They release both locks before planning, filtering or rendering. A delayed
response cannot write back its snapshot. The CSV template download checks
the login without opening a draft.

Mutations take the department source lock, department and actor lifecycle
locks, policy, live login and draft row in that order. The login lock serializes
even the first insert. Logout locks the login before discarding its drafts and
flushing the session, without acquiring department locks. Every draft edit
requires the current random revision and rotates it. Replacement sessions get
a different namespace. Expiry is the earlier of two hours of draft inactivity
and login expiry.

The final POST checks a 15-minute server-side review of at most 100 recipients.
A single transaction covers current authorization, group revalidation, admission,
identity linking, audit, queue insertion, review consumption and draft removal.
A failed validation rolls back business writes and requires a fresh review.
The worker uses the same published message rendering and canonical portal URL
as the preview. Only the worker contacts the provider.

## Department member portal

`PrivacyPolicy.portal_enabled` is the single activation state. The administrator
reviews an explicit transition under the same locks used for publication and
member access. Publishing alone never enables access. PostgreSQL invalidates
sessions, grants, requests and outstanding invitations on transitions. The
[consent evaluator](privacy-consent-domain.md#policy-evaluator) remains independent.
Isolated validation verifies the restored current publication for each enabled
portal without contacting a provider. Quiesced takeover disables restored portals
before public release and audits recovery as the source.

Authenticated member declarations and saved administrative draft previews
share one Django template. The member form uses the [locally pinned CSP
build](frontend-dependencies.md) for transient interaction. Only the authenticated
form response opts into the [script hash policy](security.md#member-declaration-browser-boundary).
The preview uses the existing administrative runtime and synthetic data.
It has no signed presentation or submission form. Immutable administrative
publications have their own read-only rendering. Member writes retain the
signed, session-bound presentation and transactional consent service.

## Department feedback

The [feedback contract](feedback.md) shares ReportDocument validation, JWE
primitives and report presentation. PostgreSQL holds separately authenticated
application-secret envelopes for title, original package and closing note.
Associated data uses feedback:v1, department UUID, ticket UUID and field
(subject, payload or note), joined with colons. The immutable package retains
exact finalized bytes. Only encryption rotation replaces its envelope.
A department policy lock serializes envelope byte accounting and deletion.
The installation lock serializes submissions before policy locking.
Ticket mutations lock policy then ticket and check version. The mail worker
commits a claim before taking ticket and job locks for provider handoff.
See [operational limits](operations.md#feedback-operations).
