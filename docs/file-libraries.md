<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# File libraries

`apps.file_library` owns department and station source libraries. The existing
persisted authorization scopes apply. An effective Department Administrator
manages the department library and each active station library in that
department without a Station Administrator assignment. A Station Administrator
manages only the single active station they are assigned to. Ambiguous
station-only assignments fail closed. System Administrators have no operational
library access. Inactive users, ineffective authority, inactive stations and
inactive departments are denied.

Station selection opens a library in its own URL. The selector does not store a
station in the session, change authority or require recent reauthentication.
Legacy Temporary Station Access records and related audit events are retained.
Legacy grants confer no access. The former activation and release POST endpoints return HTTP 410.
Existing lifecycle and maintenance hooks can still revoke and audit old records,
including when a station is deactivated or retired.

Authorized Department Administrators can use a retired Station detail page to
browse and download historical documents from an existing Station library after
recent reauthentication. Historical access is read-only. Source editing,
publication actions and tablet delivery are governed by their own existing
lifecycle rules. Retention and privacy rules continue to apply.

Libraries are created lazily on first authorized access. A library has exactly one
department or station owner. `Entry` gives folders and logical documents a shared,
case-insensitive sibling namespace, including at root. UUIDs survive renames,
moves and PDF replacements. PostgreSQL constraints and triggers enforce scope,
immutable identities/content metadata, parent kind, cycles and five folder levels.

Every source mutation goes through the services and locks its publication scope
before its library row. The transaction covers canonical entries, current usage,
one revision increment, the audit event and the coalesced publication intent.
The scope revision is synchronized to the library revision. Bulk uploads are independent per-file transactions with individual
feedback. Recursive deletion is one mutation and its audit records every removed
identity. No-op edits do not advance revisions. Current usage counts each logical
document's sanitized content size; historical/unreferenced content is excluded.

## Storage and configuration

- `FILE_LIBRARY_MAX_FILE_BYTES`: default 25 MiB, enforced on both input and output.
  The existing `MAX_PDF_INPUT_BYTES` / `MAX_PDF_OUTPUT_BYTES` remain upper bounds.
- `FILE_LIBRARY_DEPARTMENT_QUOTA_BYTES`: default 5,000,000,000 bytes (5 GB).
- `FILE_LIBRARY_STATION_QUOTA_BYTES`: default 2,000,000,000 bytes (2 GB per station).
  All stations in a department use its one shared station policy.
- `FILE_LIBRARY_QUOTA_BYTES` is a temporary internal 1 GiB constant for historical
  migration replay only; it is no longer read from the environment.
  Department/station defaults do not rewrite persisted department quota policies.
  Department administrators configure the department-files limit and shared
  per-station-library limit in System Settings.
- `FILE_LIBRARY_MAX_QUOTA_BYTES`: default 1 TiB, the server-side upper bound for
  administrator-configured quotas.
- Existing quarantine, broker, sanitizer-output and accepted-storage settings apply.
  Accepted keys are `file-libraries/<library UUID>/<content UUID>.pdf`, beneath the
  private `REFERENCE_DATA_ACCEPTED_ROOT`, never beneath static or public media.

Input and sanitized output undergo MIME, signature, strict PDF structure,
encryption and active-content validation. The existing Linux broker is mandatory;
there is no unsandboxed production fallback. Downloads/previews require live scope
authorization and verify size and SHA-256 before serving with private/no-store
headers. Client filenames never become storage paths.

Quota policy changes acquire the same department source lock used by uploads but do not
increment the source revision, queue publication work, or alter current usage.
A quota may be reduced below current usage. In that state, uploads and
replacements that increase usage are rejected; deletion, metadata changes, and
replacements that preserve or reduce usage remain available.

## Publication and retention

`department_files` and `station_files` are required, schema-2
`document-manifest-v2` datasets. The existing build worker discovers active
departments/stations lacking scopes, including libraries never opened in the
portal. Initial empty libraries publish normally. Existing source revisions
are preserved when their publication scopes are initialized. Source edits queue
the normal next nightly build window; Publish Now expedites the same intent.
Neither UI state nor a published generation confirms tablet receipt.

The worker freezes the complete source tree under the publication scope lock,
then creates `PublicationContent` protected references before committing its
BUILDING transition. Source edits take that lock first, so a frozen tree cannot
combine revisions. In-progress builds and retained successful generations pin
immutable sanitized content independently of current entries. A source revision
change during encryption retires the candidate without activating it and queues
a fresh intent. Failures preserve the current successful generation.

The generic document adapter uses frozen logical UUIDs, metadata and pinned
content, never a current-document lookup. Unchanged document/hash pairs reuse
the existing per-document encrypted artifact. Library/folder/name changes still
produce new signed authoritative manifests. PostgreSQL guards validate scope,
frozen references, ready-generation completeness and immutable source/crypto
metadata. No monolithic archive is created. The wire contract is specified in
`docs/tablet-api.md`.

Publication retention always protects the current generation. With default
`PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED=False`, it protects the newest two
superseded READY-metadata rows (`PUBLICATION_RETAINED_ROLLBACK_PREDECESSORS=2`),
even if strict restore validation would reject them. With separately approved
`True`, only genuinely restorable predecessors consume protected slots; fewer
than two can qualify. Terminal unsuccessful attempts do not count. Enabling
the flag can retire previously protected invalid generations at the next
maintenance run. Disabling it cannot recover removed ciphertext or references.
Review the [read-only audit and backups](operations.md#publication-retention-policy-and-audit)
before separate owner approval; repository defaults do not prove deployed values. Retiring a generation releases its content
pins and standard encrypted-artifact references; the existing artifact cleanup
infrastructure handles final-reference removal. Historical file-library downloads
and grants remain usable while retained, but every request rechecks the current
installation/department/station entitlement. Station reassignment immediately
denies old station-library identifiers. Administrative scope checks also apply
to direct generic publication lifecycle URLs and services.

Replacements create new immutable `Content` objects. Deletion unlinks logical
documents immediately. For exceptional collection, use the [installed service environment](operations.md#administration-cli).
**This command removes unreferenced content and its files.** Verify retention,
backups and the age cutoff before running it.

```sh
python manage.py collect_library_content --older-than-days 7
```

Collection locks content and uses Django's protected-reference deletion plus
database foreign keys; physical removal happens only after commit. Publication
content pins reference `Content` with `on_delete=PROTECT`. Current document
references use this same rule. Do not delete files independently of that lifecycle.
Content may be shared by multiple documents within a library; quota counts logical
current content, not unique physical bytes. Uploads are not deduplicated.

## Accepted-storage reconciliation

Filesystem promotion still precedes database commit. Ordinary failures remove
newly promoted files; crashes, an enclosing transaction rollback, or failed
post-commit unlink can leave an orphan. The daily staging service reconciles these files automatically.
For investigation as the accepted-storage owner, review the dry run first.
**The second command deletes eligible orphan files.**

```sh
python manage.py reconcile_library_storage --older-than-days 7 --dry-run
python manage.py reconcile_library_storage --older-than-days 7
```

It scans only `file-libraries/<UUID>/<UUID>.pdf`, skips symlinks and noncanonical
paths, and keeps every file with a durable `Content` row, whether current,
unreferenced, building or retained. It requires at least one day's grace (seven
days by default), rechecks references while holding the same per-library
PostgreSQL transaction advisory lock as promotion, and is idempotent. This lock
also protects an uncommitted library/content insertion: cleanup waits for commit
or rollback, even if the library row itself is not yet visible. It safely handles
directories left by rolled-back library creation. Quarantine and sanitizer output
remain governed by their existing cleanup lifecycle. Unknown layouts are ignored.

Use the [staging maintenance runbook](operations.md#canonical-import-staging)
for execution and permissions. Drain any legacy upload workers without the
promotion lock before the first cleanup pass. Retained plaintext and encrypted artifacts remain outside the
current-source quota, so physical disk capacity still needs ordinary monitoring.

## Device storage is managed locally

Tablet storage telemetry is disabled. Clients must manage storage locally,
check available space before downloading and activating updates, and preserve
[verified data](tablet-api.md#device-storage-and-file-library-quotas) when an update cannot fit. Offline lease
and authorization requirements still apply. The server receives no automatic
device-capacity measurements or derived insufficient-storage reports.

Source-library quotas, department/station quota policies, PDF size restrictions,
source usage accounting, and server filesystem safeguards still apply.

Valid sanitized PDFs enter the canonical source library subject to authorization,
validation, integrity and source quotas. Authorized `department_files` and
`station_files` publications use the normal publication lifecycle without storage
projections, a 20% threshold, unknown-capacity warnings or department capacity
approval. Queueing, claiming, building, promotion and finalization do not consult
device capacity. Tablet check-ins and lifecycle changes do not reassess publications.

Source mutations and quota updates retain their department advisory lock before
scope/library locks. Frozen snapshots, source revisions and fingerprints, logical
clean-source reconciliation, explicit rebuild intent, job coalescing, encryption,
signatures, key grants, retention and artifact-reference protection remain in force.

Historical storage fields, `StorageImpact` and `CapacityReview` records are
retained for compatibility and audit history. Pending jobs previously blocked
for capacity follow the normal schedule. Claiming freezes current source under
the existing locks. Clean-source reconciliation preserves explicit rebuild
intent.

Clients must render the configured department root name with the display-only
suffix ` (global)`. The suffix is excluded from stored names and signed source
metadata. See [Tablet API](tablet-api.md) for client compatibility and
[Acceptance](acceptance.md#document-generation-v2-acceptance) for host and
tablet evidence.

## Department quota policies

Each department has exactly two source-storage limits, stored in bytes: one for
its department library, and one shared per-library limit for all its station
libraries, including future stations. These limits are independent across
departments and independent of tablet capacity. Settings accept decimal MB
(1,000,000 bytes) or GB (1,000,000,000 bytes), with exact whole-byte conversion
and the existing maximum bound. Quota changes neither revise sources nor publish.

Migration 0008 preserves the existing department-library quota. If existing
station quotas differ, it selects their **minimum**, reports the department UUID
and legacy limits in migration output, and applies that shared limit to every
station library. Review this output before activation: some libraries may become
over quota, but existing files remain intact and only growth is blocked. A scope
with no existing library uses the configured default. Reversing the migration
copies the current shared policies to legacy library columns; it cannot restore
the discarded per-station differences. Retain a database backup before migration
if restoration of the original individual limits is required.

See [Deployment](deployment.md#legacy-file-library-quotas) for established
database upgrade and rollback constraints.

`publications-department-files-publish` remains a POST-only Department-admin
compatibility endpoint using `publish_now`, recent reauthentication and CSRF.
It coalesces normal jobs and redirects to Publications (`HX-Redirect` for HTMX).
It is not an extra button on scope detail. Legacy authorized file-mutation POSTs
on the parent remain supported; the obsolete department publish action is denied.

## Shared File Management and File Explorer

`file-library` is one shared, compact parent page for department and station
administrators. It displays scope, storage usage and an Open File Explorer link.
The department parent includes **Station File Management** and **Choose station…**.
The shared selector supports keyboard and pointer input, validates the selected
active station in the owning department, and ignores stale search responses.
Without JavaScript, the standalone selector supports search and a native select
with up to 25 options. The enhanced search returns up to 20 results. Selection
opens the canonical station File Management URL through a regular redirect or
`HX-Redirect`. Independent browser tabs retain the station in their own URLs.

On a station parent, Department Administrators can choose another station or
return through **Back to Department Files**. The Explorer links to the current
station's File Management page and provides the department return link. Active
station detail also links to File Management. Station-only administrators use
their own station parent and Explorer.

### Manual publication controls

Department Publications continues to administer department and station
publication scopes, with department-scoped filtering, counts and pagination.
File scope details offer **Build now** for eligible staged candidates. Both
authorized roles use **Publish Now** in the station File Management panel.
Running builds still disable that control. Existing services enforce lifecycle
and access checks independently of the page's controls.

## Logical reverts and clean rebuild intent

Logical comparison ignores source revision counters and internal content-row
IDs, while stable library/folder/document identities, names, hierarchy, sanitized
hashes and sizes remain significant. Frozen snapshots retain content IDs for
pinning and worker checks. Only a match with the active publication is redundant;
a match with superseded history requires a new generation and tablet update.
Unchanged document/hash pairs may reuse ciphertext without reusing generation
identity. Missing/incomplete historical snapshots fail conservatively dirty.
No immutable publication fingerprint backfill is required.

Explicit confirmed Rebuild persists `allow_clean_rebuild=True`; ordinary bulk
requests and Build Now do not acquire that intent. Timeout recovery and replacement
of changed-source attempts preserve it. Running builds finish/recover normally;
terminal obsolete attempts require a new explicit Rebuild. See the
[reconciliation runbook](operations.md#file-publication-logical-revert-reconciliation)
for read-only inspection and separately authorized repair.

## Shared Explorer routes and permissions

| Route | Purpose |
| --- | --- |
| `GET /files/` | Authorized-library dispatcher: redirect for one library, picker for multiple. |
| `GET /files/<library_id>/` | Scope/usage, library-name management, Open Explorer and role-specific controls. |
| `GET /files/<library_id>/explorer/` | Shared folder/search/list view for normal and historical access. |
| `GET/POST /files/<library_id>/explorer/actions/<action>/` | Action form or scoped mutation: `upload`, `new-folder`, `rename`, `move`, `replace`, `delete`. |
| `GET /files/<library_id>/<entry_id>/pdf/` | Authorized preview; `?download=1` downloads the validated PDF. |
| `GET /departments/<department_id>/files/` | Opens the owning department's canonical File Management page. |
| `GET/POST /files/<library_id>/choose-station/` | Authorized station selector from a department or active station library, including the no-JavaScript fallback. |
| `GET /files/station-search/<department_id>/` | Authorized active-station name and short-code search, at most 20 results. |
| `GET /stations/<station_id>/files/` | Opens the station's canonical File Management page. |
| `GET /stations/<station_id>/data/` | Station Data Hub for authorized administrators of an active station. |

The shared Explorer shows the complete management workflow in normal access
mode. Historical access is limited to preview and download. Department
Publications keeps its existing lifecycle controls for department and authorized
station publication scopes. Legacy department `action=publish` on File
Management is denied.

Every list, dialog GET, mutation POST, preview and download independently checks
current user/library/entry scope. Posted UUIDs and display operation hints are
untrusted. Denials must not reveal foreign names or paths. Mutation POSTs require
CSRF, and recursive deletion requires explicit confirmation. GET action forms
only display forms. Malformed nonempty folder IDs are rejected. Locked mutation
services recheck current authority and station lifecycle before changing source
or requesting publication.

Explorer query parameters are `folder`, `q`, `sort` (`name`, `modified`, `size`),
`direction` (`asc`, `desc`), `page`, and `page_size` (default 25, range 1-100).
Search is trimmed/capped at 255 characters and spans the entire library; ordinary
browsing lists direct children. Results are folder-first with UUID tie-breaking;
search results include ancestor paths. Invalid folder/page values fail explicitly.
Pagination preserves search/sort/folder; new searches reset page. Move dialogs
browse a bounded page of destinations, never all folders per row. Services reject
cross-library moves, cycles, excessive depth, duplicate sibling names and unsafe
paths. Replacement preserves document UUID and name with new immutable content.

HTMX enhances real navigation/form URLs. Without JavaScript, standalone action
forms and station search/select remain usable. Errors remain visible without
closing/replacing the selected action; upload results remain per-file. Recursive
delete requires confirmation and warns about grant consumption. Keep labels,
keyboard access, focus return, current breadcrumbs, live selection/error messages
and non-color status text; see [UI conventions](FireDash_UI_Styleguide.md#file-management-and-file-explorer).
