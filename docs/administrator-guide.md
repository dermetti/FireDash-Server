<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Administrator guide

This guide is for departmental application administrators. Server credentials,
systemd units, and cryptographic key files are operator responsibilities; see
[deployment.md](deployment.md) and [operations.md](operations.md).

## Scope and roles

Work only in departments and stations for which your account has the required
role. Administrative actions are audited. Sensitive actions can require a
fresh TOTP reauthentication; after it succeeds, return to the management page
and submit the action deliberately again.

## Safety and supplementary agreement

The installer records infrastructure safety and licensing information. System
administrators can check the installation's status and review the complete
supplementary agreement from **Legal**. The operator can accept later through
the [interactive installer](../deploy/EULA-acceptance.md). **Legal** is the
last entry in both administration navigation groups. System and department
Legal pages show the AGPL version and the released Section 7 revision.

The web onboarding form asks department administrators to take note of the
current operational safety notice personally and to acknowledge licensing
information for their department whenever its identity changes. A department
with applicable acceptance, including confirmed coverage by its infrastructure,
does not repeat contractual acceptance when an administrator joins. For a
new supplementary agreement revision, the department can review the new
agreement or explicitly continue without accepting it. That decision remains
current for the revision. The **Legal** page offers later review and acceptance
and links to complete documents and exact downloads. **Overview** and the
header attention count indicate missing or outdated supplementary acceptance.
System administrators also see an attention item linking to the designated
department when its infrastructure coverage needs confirmation. Accepted
infrastructure agreements open and download from verified local evidence.
Fresh supplementary agreement review requires provider access.

The designated department's scope confirmation shows the organization,
representative and position declared in the applicable infrastructure
acceptance, along with its original date and time and evidence reference.
Only system administrators can view these details in the confirmation
workflow. If they are unavailable, ask the infrastructure operator to verify
the retained evidence and repair its local projection. Existing valid
confirmed coverage remains in effect.

Station administrators acknowledge the notice within their own station scope.
They can open the notices from Overview and have no authority to make a
department's contractual decision.

FireDash is licensed under GNU AGPLv3 with the applicable Section 7 additional
terms in both equally functional modes. Only the voluntary supplementary EULA
requires express contractual acceptance. Factual acknowledgment conveys no
consent, waiver or readiness. German is authoritative for the safety and
additional terms documents.

Operating organizations should distribute the complete notices and communicate
independent fallback arrangements to tablet and emergency personnel before
assignment. The organization is responsible for realistic testing, fallback
testing, internal operational approval and risk-based repeat testing. Tablet
authentication and live emergency access remain available through their
existing channels. See [the approved notices](../legal/README.md).

## Stations, vehicles, and personnel

New Stations are active and appear in the default **Stations** list. Use the
Status filter to find inactive or retired records. Station details have
separate **Edit Data** and **Station lifecycle** sections. Department
Administrators confirm lifecycle changes after recent reauthentication.

- **Active** stations can receive operational assignments, vehicles and
  publications. Choose **Deactivate Station** to take one out of service or
  **Retire Station** to close it permanently.
- **Inactive** stations are out of operational service and can be reactivated
  or retired. Existing inactive stations remain inactive after the upgrade.
  Activation requires resolving retained live or scheduled assignments and any
  active or suspended Station Administrator authority. Reassign or grant new
  authority explicitly when needed. Previously revoked permission, ended
  assignments and withdrawn publications do not return on activation.
- **Retired** stations are permanent, read-only historical records. Station
  deletion has been removed. Retire a duplicate or mistaken station to keep its
  audit and related history.

Before deactivation or retirement, resolve the dependencies shown in the
confirmation dialog. Retire remaining active vehicles explicitly. Resolve
current and scheduled personnel and Tablet assignments through the appropriate
assignment or transfer workflow. Confirm or cancel unfinished imports and
resolve queued or running builds in Publications. Deactivation also requires
resolving active and suspended Station Administrator assignments. Retirement
revokes remaining Station Administrator assignments and applicable temporary
file access without removing accounts or unrelated authority.

Retirement keeps historical vehicles, completed assignments, documents,
phonebook entries, publications, report submissions and audit records. Tablets
and app installations stay in their Department. Authorized Department
Administrators can open retained Station documents and publication history from
the retired Station detail page. Opening historical documents requires recent
reauthentication. Existing report recipients keep access
subject to the original expiry, revocation and authorization rules.

Station publications are withdrawn from online delivery when a Station leaves
operation. After activation, deliberately publish or restore applicable Station
data before it can be delivered again. Offline Tablets may still hold data
downloaded earlier. They reconcile when they reconnect, and their existing
signed authorization and expiry still apply while they are offline.

### Personnel station assignments

Department Administrators can open a person from **Personnel**. The detail
page stacks four full-width cards in order: **Data**, **Station Assignments**,
**Commander**, and **Lifecycle**. **Add person** and **Edit Data** accept an
optional email address regardless of commander status. To clear an address,
empty the field in **Edit Data** and save. The Personnel list shows
the current home station and the number of active temporary assignments.
The **Home station** filter follows the current home assignment.

- **Transfer** immediately ends the old home assignment and starts the new
  one. The person keeps their personnel number, personal data, commander
  eligibility, email address and unrelated temporary assignments. If the
  destination already has a conflicting temporary assignment, resolve it
  before transferring.
- **Add assignment** immediately adds the person to another active station
  in the same department while keeping their home station. Enter an explicit
  future expiry in the displayed department timezone. Times skipped or
  repeated during a daylight-saving transition must be entered as another
  valid local time. An optional reason can contain up to 512 characters.
- **End assignment** removes only the selected temporary assignment early.
  At its expiry, a temporary assignment stops being current even if automatic
  cleanup has yet to run. Historical assignments remain in the database.

Station Administrators retain their own-station Personnel view. Only Department
Administrators see the station assignment management card and report delivery
configuration. Current assignments appear on the detail page. Assignment changes
schedule station personnel publication work, and tablets receive them
asynchronously.

The **Commander** card shows persisted eligibility. Department Administrators
and scoped Station Administrators can confirm **Grant eligibility** or
**Remove eligibility**. Active, commander-eligible personnel can receive
incident reports when they have a valid address permitted by the department's
recipient-domain policy. Existing addresses that had no separate verification
are included when they meet these conditions. Removing eligibility retains the
email address. Department Administrators manage personnel contact data and can
review the **Report delivery** status in the Commander card.

Offboarding closes active assignments, removes commander eligibility and
clears the email address, and retains the historical person record. After the
department retention period, authorised anonymisation replaces personal
identifiers while retaining a stable historical record. Do not delete history
to work around retention.

## Reference data

Manage hydrants in the appropriate department and import them through the
provided validation workflow. Upload fire-plan PDFs only through the
quarantine and sanitisation workflow; an accepted file is the version used for
publication. Do not place PDFs directly into server storage.

## Canonical data imports

Imports use a deliberate **upload → preview → confirm** lifecycle. A preview
stores an exact source-file SHA-256 and shows adds, updates, deactivations,
unchanged rows, and bounded validation errors; it never changes canonical data
or starts publication work. Confirming applies that exact private staged source
once, atomically. If canonical data changed after preview, or staging is
missing or hash-mismatched, create a new preview instead of overwriting newer
work. **Import applied** means canonical data was committed; the existing
publication pipeline subsequently coalesces and publishes the affected scope.

Every data page provides **Add one** and **Import many**. Both create the same
one- or many-record `ImportBatch`; neither form writes a canonical record
directly. Hydrants accept a manual record or UTF-8 CSV and GeoJSON
Point data in EPSG:4326 (`longitude`, then `latitude`). GeoJSON is preferred
for exchange. Merge leaves absent hydrants unchanged. Deactivation requires an explicit
`status=INACTIVE` for the stable department-scoped External ID; no administrator
authoritative-snapshot import mode is offered.

Personnel accepts a manual person or UTF-8 CSV batch. It is add/update
only: absence never offboards a person or ends an assignment. A new manual or
batch person requires an explicit active home station. The optional
`incident_commander_email` CSV column can add or update valid contact data.
Omitting the column or leaving it blank preserves existing addresses.
If a Station identifier
also matches a retired Station, correct the source and create a new preview.
Imports cannot reactivate a retired Station or update its historical identity.

Fire Plans and KLGV support either one PDF plus its metadata form or one ZIP
with a manifest and the declared PDFs. A Fire Plan ZIP uses
`fire-plans-manifest-v1.csv`; a KLGV ZIP uses `manifest.csv`. A Fire Plan uses a nonblank
`external_identifier` as its logical identity, or its exact address when no
External ID is available; a filename identifies a ZIP member only. Every PDF follows
quarantine, validation, and the sanitizer before it can become canonical. A
blank optional metadata field never erases curated metadata; coordinate
differences are shown in preview. KLGV is optional and remains disabled for
tablet distribution until its department feature is enabled. Download the
versioned plain-text templates from each import page; no spreadsheet or
proprietary GIS format is supported.

The upload page links directly to the exact UTF-8 schemas: `hydrants-v1.geojson`
(preferred) and `hydrants-v1.csv`; `personnel-v1.csv` and
`fire-plans-manifest-v1.csv`; and
`klgv-plans-manifest-v1.csv`. PDF batch ZIPs are manifest + PDF files:
place the Fire Plan manifest (`fire-plans-manifest-v1.csv`) or KLGV manifest
(`manifest.csv`) and every declared PDF at the root of one ZIP. Fire Plan
columns are `external_identifier`, `filename`, `object_name`, `address`,
`postal_code`, `city`, `longitude`, `latitude`, `fsd_location`, `bmz_location`,
`rwa_info`, and `action`; KLGV uses
`external_identifier`, `filename`, `object_name`, `address`, `postal_code`,
`city`, `longitude`, `latitude`, and `action`. `action` is
`upsert` or explicit `deactivate`; absence from a ZIP never deactivates a
document.

Raw uploads are private, bounded, and retained only for the configured staging
period; their contents are never copied into audit events.

## Administrator accounts

Administrator authority is a lifecycle, not a profile flag. Department and
Station Administrator authority can be **Active**, **Suspended**, or
**Revoked**. Suspended authority has no effective access and can be
**Reinstated**; revocation is terminal for that authority record and a new
provisioning action is required if access is needed again. These transitions
are server-side, require an effective Department Administrator in the owning
department, and are audited.

Before suspending, revoking, or permanently removing a Department
Administrator, FireDash verifies that the department retains another effective
Department Administrator. It rejects an action that would leave the department
without one. Department Administrators are never given a Station scope; Station
Administrator authority is a separate, station-specific assignment.

## Publications

The Publications page is organised as:

1. **Scheduled updates** — coalesced source changes waiting for the nightly
   00:05 build. Use **Build & publish now** to expedite valid work.
2. **Building / publishing** — active work. Do not submit another build while
   a scope is already building.
3. **Attention / failures** — safe build error information and the previous
   known-good publication, where one exists. A failed update does not remove
   a working tablet dataset.
4. **Current publications** — active datasets and their human-visible
   attempt version.
5. **History** — superseded publications and useful failed or obsolete
   attempts, including scheduled/manual/bulk origin.

Normal successful, current builds publish automatically. Build versions are
immutable attempt identifiers, so gaps are expected after failed or obsolete
attempts. **Build & publish now** promotes existing work instead of creating a
second source change or duplicate job. The department bulk action does the
same for affected eligible scopes. Use **Rollback** only as an explicit
recovery action to a known-good historical publication. Only a usable
superseded publication can be restored, and rollback is unavailable while a
newer attempt is staged or building.

The current publication is the scope's one authoritative distributed version.
Deleting it first atomically activates a usable predecessor; FireDash rejects
the deletion when there is no safe predecessor or newer work would make the
operation ambiguous. Deleting a successful historical version makes it
**Obsolete** rather than removing its permanent attempt identity. Artifact
cleanup is scheduled only after the transaction commits.

After Station reactivation, publish a new generation for operational delivery.
Publications from before reactivation are ineligible for rollback or as
replacement versions when deleting the current publication.

Maintenance always protects the current publication. With the default
`PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED=False`, it also protects the two
newest superseded publications with READY artifact metadata, which need not be
restorable. With separately approved `True`, it selects up to two strictly
restorable predecessors instead (the count is configurable). Selection is
metadata-based, not a physical ciphertext audit. Enabling the policy can expose
previously protected invalid generations to the next cleanup; turning it off
cannot recover removed payloads or references. Operators must review the
[read-only retention audit](operations.md#publication-retention-policy-and-audit)
and backups before separate owner approval. Deployed flag values are unknown
from the repository. Older successful superseded publications become
**Obsolete** and their operational payloads can be removed. After the terminal
snapshot retention period, **Failed** and **Cancelled** attempts have only
their retained source snapshot purged; their terminal status and immutable
attempt identity do not change. Do not treat a retained history row as proof
that its artifact or source snapshot remains available.

## Publication detail and explicit Rebuild

Scope detail presents ownership/status, a persistent Publication actions card,
paginated history (25 rows per page), and a conditional danger zone. Active work
polls for status. History distinguishes delivery availability from a stored READY
flag and explains blocked rollback. System, Department and Station ownership are
shown independently of delivery mode; current version always means the
scope's authoritative active version, not the newest attempt.

**Rebuild publication** requires explicit confirmation and a scoped CSRF POST.
It creates a new attempt from accepted current source even when unchanged.
It is available for eligible current, unpublished or failed scopes; queued,
staged, running or review-ready attempts disable it with an explanation. The
service rechecks under locks and rejects stale/duplicate requests. A source
error is a controlled failure; existing published content remains authoritative
until success. **Build & publish now** expedites ordinary pending work; it does
not independently grant clean-rebuild intent.

Rollback requires a supported-schema superseded publication in the exact same
scope with READY metadata. Documents additionally require a complete signed/keyed
generic generation with valid frozen membership and encryption metadata. A legacy
ZIP/path or incomplete generation cannot be activated, even if marked READY.
Complete empty generations are valid. Historical validation uses frozen metadata
and pinned references rather than mutable accepted-PDF hashes. The UI check is
only a preflight; locked service validation remains authoritative. Active deletion
chooses the newest strictly eligible predecessor below the current version,
skipping incompatible ones, and refuses when none exists or newer live work
conflicts. Deleting historical successful versions does not require that they
be restorable; it retires their payload, preserving identity and audit history.

## Shared File Explorer

Open **File Management** from the role-specific sidebar or Station Data Hub,
then **Open File Explorer**. Department Administrators manage the department
library and active station libraries in their department. On the department
page, select **Choose station…**, search by name or short code, select a station
and choose **Open station library**. The standalone selector includes a search
form and native station list for browsers with JavaScript disabled.

The station page shows the current station and the **Station file publication**
panel. Use **Choose another station…** to switch, or **Back to Department Files**
to return to the owning department. The Explorer also provides that return link.
Each tab keeps its own station URL. Station Administrators use the same
management tools in their own active station library. Department navigation and
station switching are available to the owning Department Administrator.

Browse folders with breadcrumbs, search the whole authorized library, sort and
paginate. The Explorer supports PDF upload, folder creation, rename, move,
replacement that keeps the document's identity, and explicitly confirmed
recursive deletion. Storage quotas and PDF sanitizer checks apply. Rename the
library from File Management. Use **Publish Now** on that page to request a
station publication. Department Publications continues to provide publication
administration and history. Publication status does not establish tablet receipt.

Retired Station details link to retained historical documents for authorized
Department Administrators. Viewing or downloading them requires recent
reauthentication. [File Libraries](file-libraries.md#shared-explorer-routes-and-permissions)

## Overview and attention

Overview is an operational landing page, in this order: attention requiring
action, a small read-only operational state, then direct management
destinations. It is not an analytics dashboard or notification inbox. The
top-bar Attention indicator and Overview use the same request-cached,
authoritative result.

Department attention can show unassigned Tablets, stale installations, lost
Tablets, valid pending adoptions, and publication scopes that are not
published, have unpublished changes, are ready to publish, or have failed.
Each actionable publication scope counts once even if it has historical,
current, and candidate publication attempts. Scheduled and healthy building
work does not add attention. Station Administrators see only destinations valid
for their fixed station context. System administrators see infrastructure
recovery and legal attention. Supplementary acceptance remains voluntary. When there is no attention, Overview presents a
quiet positive status rather than an empty warning block.

## Tablets

A Tablet is the physical organisational asset (for example `FD-014`). It is
identified by its display name and optional asset number, and its **asset
state** is one of **Active**, **Inactive**, **Lost**, or **Retired**:

- **Inactive** — a known asset not currently in service (newly registered,
  stock/spare, temporarily withdrawn, or a recovered Lost tablet awaiting
  inspection). A valid current installation may remain attached and can sync a
  normal signed **empty** manifest so the app removes reference-data scope, but
  it cannot access operational datasets until the asset is activated again.
- **Active** — intentionally in operational service.
- **Lost** — the hardware cannot currently be accounted for. Recovery returns a
  Lost tablet to **Inactive**, never directly to Active.
- **Retired** — permanently withdrawn from service. Retired is normally terminal.

The Tablet asset is separate from its **installation** (the FireDash app
provisioned onto the device) and from installation **health** (Healthy or
Stale). A Tablet can be Active while its current installation is Stale. Assign
the tablet to an operational vehicle and issue an adoption invitation; the iPad
completes the adoption protocol and receives an installation credential. Do not
record that credential in tickets or audit notes. Then explicitly activate the
Tablet when it is ready for service. Department administrators set the
maximum offline lease under **System Settings → Tablet authorization**. The
default is seven days, with an allowed range of 3–365 days.

An ordinary successful check-in always records activity but renews the lease
only when 48 hours or less remain. A current Stale installation automatically
returns to Active when it reconnects with its durable credential and the Tablet
is Active with a valid assignment. The iPad's **Refresh tablet** action calls
the authenticated refresh endpoint to top up an active, authorised tablet to
the department maximum, then performs its existing configuration, manifest,
and conditional-download synchronisation. Refresh cannot reactivate stale,
expired, replaced, revoked, or inactive installations.

## Vehicle retirement and unassigned Tablet recovery

Retiring a Vehicle ends each current or scheduled Tablet assignment with the recorded
`vehicle retired` reason. The Tablet is not unprovisioned or replaced: its
physical asset and installation history remain intact, while distribution
grants for the former assignment are revoked. The Tablet becomes explicitly
unassigned and appears in the Department Overview attention list.

Open the unassigned Tablet from Overview or Tablets, choose **Assign**, and
select an active Vehicle in the same department. This creates the new
assignment without inventing a replacement Vehicle or discarding the existing
installation. A retired Vehicle cannot receive a reassignment.

## Transfer a tablet

Use **Transfer** when the physical Tablet stays the same but its station or
vehicle assignment changes. A transfer changes assignment and therefore the
server-derived data scope, but it does **not** create a new installation:

    same Tablet
    same AppInstallation
    new assignment
    new server-derived data scope

Department Administrators use **Assign** for unassigned tablets and **Transfer**
to move tablets between vehicles anywhere in the department. They also manage
registration, adoption, asset state, and installation lifecycle.

Station Administrators open **Devices / Tablets** from the sidebar. The list,
filters and summary cover tablets currently assigned to operational vehicles in
their active station. Open a tablet to see its current vehicle, installation
status and health, last contact and app version. Installation history and
detailed API activity require Department Administrator authority.

To move an Active or Inactive tablet, choose **Transfer** on the row or detail
page, check the current vehicle and station, and select another active vehicle
in the same station. **Cancel** leaves the assignment unchanged. A successful
transfer keeps the tablet's asset number, current installation and assignment
history. FireDash derives access from the new assignment and revokes existing
dataset key grants.

## Re-provision FireDash

Use **Re-provision FireDash** when the **same physical tablet** needs a fresh
FireDash installation — for example after a factory reset, an app reinstall, or
lost/corrupted installation credentials. It does **not** change assignment and
must not be used to swap one physical iPad for another:

    same Tablet
    same assignment
    new AppInstallation

The re-provisioning workflow reuses the hardened adoption lifecycle:

1. An administrator chooses **Re-provision FireDash** and reauthenticates.
2. A fresh, one-time adoption invitation is created for the logical tablet.
3. The currently active installation **stays active and operational** while the
   invitation remains unused.
4. The new installation completes adoption with the invitation.
5. A successful adoption activates the new installation and marks the previous
   installation **REPLACED**. It preserves the physical Tablet asset state.
6. The previous installation's grants are revoked, and it receives
   `purge_provisioned_data=true` on its next status request.

There is never more than one active installation for a logical tablet. If the
invitation expires before adoption completes, the working tablet is unaffected;
generate a new invitation if needed.

## Physical replacement

A different physical iPad is a different Tablet asset. Retire the old Tablet and
create a new Tablet asset for the new device, then assign/transfer and provision
it as appropriate. Do **not** use **Re-provision FireDash** to overwrite a
physical asset's identity.

## System Settings

System administrators use **System Settings** for **Outbound Email**,
**FireDash App Compatibility**, **Locale and time display**, **Monitoring API**, and **Impressum**. Department
administrators use their department's **System Settings** for department
information and Legal, file storage quotas, tablet authorization, personnel
retention, tablet asset numbering, locale and time display, and outbound email.
Save each inline group independently. The Outbound Email card shows saved
status and links to a dedicated configuration page. **Back to System Settings**
returns to the same administrative scope.

The **Monitoring API** card shows the configured endpoint and whether an
external monitor can authenticate. Generate a token, complete MFA
reauthentication if requested, and submit the action again. Copy the token
from the one-time response and select **Done**. Renew the token when replacing
or recovering a lost credential and update the polling system immediately.
Revoke the token to disable the API. See [monitoring operations](operations.md#application-health-api).

### Impressum

The **Impressum** card configures provider identification for this installation.
**Not configured** is the default and hides the link. **External Impressum URL**
links directly to an HTTPS page for the responsible operator. **Locally hosted
Impressum** publishes plain text and a clickable contact email at `/impressum/`,
accessible without signing in. Replace or remove all placeholders from the German
example before saving. Only the login page displays the link.

Select **Save Impressum settings** to publish the chosen mode. If prompted for
MFA reauthentication, return to System Settings and submit the changes again.
Switching modes retains previously saved content and the external URL for later use.

### Outbound Email

System administrators configure server-wide Email API (Brevo) or SMTP delivery
and verify the active provider. Department administrators can disable delivery,
select the FireDash managed service when eligible, or use their own SMTP server.
The department card shows whether the managed service is currently available.
On the dedicated page, an empty approved-domain list leaves recipients
unrestricted by domain. A saved list restricts recipients to those exact domains.
When editing SMTP settings, leave the password blank to keep saved credentials.
Configuration verification checks the provider without sending a message.

### FireDash App Compatibility

System administrators can save an independent minimum FireDash app version for
each API generation supported by the installed server. API v1 is currently the
only supported generation. Leave a minimum blank to impose no additional version
requirement for that generation. Apps below a configured minimum receive
**Upgrade Required**. Only set a minimum after the required app update is
available to affected tablets. The policy applies across all departments.

### Locale and time display

The system presentation policy applies to all system administrators and defaults
to **de-DE** and **Europe/Berlin**. Department administrators manage a separate
policy for their department and its stations using the same supported choices.
Locale affects date formatting. Stored UTC timestamps, API and canonical
representations, legal evidence, signatures, and security calculations keep
their existing semantics.

## Tablet storage telemetry disabled

Tablet storage telemetry is currently disabled. The iPad app manages device
storage locally, checks available space before downloading and activating updates,
and preserves previously verified data when an update cannot fit. Offline lease
and authorization requirements still apply. The server receives no automatic
device-capacity measurements or derived insufficient-storage reports. No diagnostic
report API is provided by this change. Future MDM-based inventory or capacity
monitoring is a separate project.

Source-library quotas, department/station quota policies, PDF size restrictions,
source usage accounting, and server filesystem safeguards still apply.

Capacity review pages and approval controls have been removed. Historical database
fields/tables and audit records are retained without active reads or writes; no
cleanup migration or live data edit is required. Deploy the application and restart
all publication workers together to avoid old workers continuing capacity checks.
Previously capacity-blocked PENDING jobs proceed on their existing schedule using
current source snapshots at claim time. Clean source is reconciled without forcing
rebuilds; explicit rebuild requests and scope authorization remain enforced. Normal
source-library quotas remain configurable in System Settings. See
[file-libraries.md](file-libraries.md#device-storage-is-managed-locally).
