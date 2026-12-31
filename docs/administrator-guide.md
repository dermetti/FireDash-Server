<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Administrator guide

This guide covers the web interface for system, department and station administrators. Server credentials,
systemd units, and cryptographic key files are operator responsibilities; see
[deployment.md](deployment.md) and [operations.md](operations.md).
Coordinate a [managed hostname change](tls-management.md#migrate-a-managed-http-01-hostname)
with the server operator. FireDash prepares backups during migration. Keep
the previous domain available until active tablets have acknowledged the new
address and the operator explicitly finalizes the change.

Entering the Report Portal replaces the current authentication session in the
same browser, including across tabs. Previously opened administrator forms may
need to be reloaded. If FireDash cannot verify a submission, use **Open
administrator sign-in** and sign in again before returning to the form.

- [Set up a department](#bring-a-department-online) · [Administrator accounts](#administrator-accounts) · [Settings and search](#system-settings)
- [Stations, vehicles and personnel](#stations-vehicles-and-personnel) · [Tablets](#tablets) · [Report Transfer](#report-transfer)
- [Reference data](#reference-data) · [Imports](#canonical-data-imports) · [File Explorer](#shared-file-explorer) · [Publications](#publications)
- [Privacy](#department-privacy-administration) · [Member portal](#configure-the-member-portal) · [Email](#outbound-email) · [Feedback](#administration--feedback--tickets)

## Scope and roles

Work only in departments and stations for which your account has the required
role. Administrative actions are audited. Sensitive actions can require a
fresh TOTP reauthentication; after it succeeds, return to the management page
and submit the action deliberately again.

| Your role | Start here |
| --- | --- |
| System Administrator | Manage departments and server-wide settings. Provision an initial administrator where needed. System access alone gives no authority to handle department records. |
| Department Administrator | Manage [accounts](#administrator-accounts), [stations and personnel](#stations-vehicles-and-personnel), [tablets](#tablets), [publications](#publications), [privacy](#department-privacy-administration) and [feedback](#administration--feedback--tickets). |
| Station Administrator | Use your station's Personnel, [tablet transfers](#transfer-a-tablet) and [file library](#shared-file-explorer). Check the displayed station before changing records. |

### Bring a department online

1. As System Administrator open **Departments**, choose **Create Department**
   and check **Department information** and **Department lifecycle** on the
   detail page. Status changes affect administrative access. Managed outbound
   email eligibility only permits selection of the central service.
2. In an operational department without an effective administrator, use
   **Provision Department Administrator**. Deliver the setup link privately.
   Use [Administrator Accounts](#administrator-accounts) for subsequent access.
3. As Department Administrator review the safety and legal prompts. Check
   department information and timezone under [System Settings](#system-settings).
   Set up stations and vehicles before assigning tablets.
4. Add or import records through the [Data Hub](#reference-data). Monitor
   [publication status](#publications) and verify delivery on an authorized
   tablet. If a scope is missing, check assignment, eligibility and the
   current publication before starting another build.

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

As Department Administrator open **Stations** and enter a name and short code
under **Create Station**. The address is optional. For a batch, choose
**Import Stations and Vehicles** and follow the [CSV format](formats/station-vehicles-v1.md).

New stations are active and appear in the default **Stations** list. Use the
Status filter to find inactive or retired records. Station details have
separate **Edit Data** and **Station lifecycle** sections. Department
Administrators confirm lifecycle changes after recent reauthentication.

- **Active** stations can receive operational assignments, vehicles and
  publications. Choose **Deactivate Station** to take one out of service or
  **Retire Station** to close it permanently.
- **Inactive** stations are out of operational service and can be reactivated
  or retired. Existing inactive stations remain inactive after the upgrade.
  Activation requires resolving retained live or scheduled assignments and any
  active or suspended Station Administrator authority. Use **Change scope** or
  **Offboard** to resolve remaining administrators. Previously revoked permission, ended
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

Station publications are withdrawn from online delivery when a station leaves
operation. After reactivation, publish a new generation. Older generations
cannot be restored for that station. Offline Tablets may still hold data
downloaded earlier. They reconcile when they reconnect, and their existing
signed authorization and expiry still apply while they are offline.

### Create a vehicle

As Department Administrator open the active station and select **Create Vehicle**.
Enter a display name and optionally a call sign and asset identifier. Check
**Active** for operational use. Save and verify the vehicle under **Vehicles**
before [assigning a tablet](#tablets).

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

Open **Endgültiges Ausscheiden** on the active personnel record or personal
phonebook entry. For people with neither, open **Mitgliedschaft beenden** in person details. A Department
Administrator must reauthenticate, review the affected records, and explicitly
confirm. The action removes personnel data, assignments and confirmed personal
phonebook entries, ends commander eligibility, and closes the linked privacy
identity family. A later admission starts with new identifiers. Ordinary
phonebook **Eintrag löschen** removes only the selected entry.

In **Datenschutzeinstellungen**, use **Datenbereinigung und Nachweise** to review
outstanding refusal cleanup and the retained evidence of closed identities.
An open identity conflict requires reconciliation before the associated data can
be deleted. A closed identity's reduced evidence retains the original official
email and remains personal data. Required report references can retain an
inactive technical UUID.

Under **Datenschutz-Aufbewahrung**, review the evidence retention period even
while the member portal is disabled. The default is three calendar years
from permanent offboarding. Confirm a shorter period explicitly and
reauthenticate before saving. The current period also applies to identities
already closed. Expired evidence disappears from the archive and scheduled
maintenance permanently deletes the family. Treat prior downloads as
separate personal records and apply the Department's handling policy.

## Department privacy administration

Open **Administration → Datenschutzverwaltung**. The default **Personen &
Einwilligungen** page lists people, including unlinked personnel and personal
phonebook records. Search by name or email, optionally choose a station, then
use a count to narrow the results. Counts can overlap. Selecting one keeps the
search and station, clears other criteria and returns to page one. Open a name
for the address, current decisions, linked records, reviews and evidence.
A grant without a record does not transfer data. Check report eligibility
separately. Open individual reviews under **Handlungsbedarf**. Under **Zugeordnete
Datensätze**, open the record name to edit source data or choose **Zuordnung
korrigieren** to review the relationship. Use **Aktionen → Weitere Identität
suchen und vergleichen** for protected comparison. Historical family evidence stays with the person.
Person detail always shows Personal, Telefonbuch and Berichtsempfänger,
then current individual purposes. Gray **Nicht erforderlich** means no
answer is required. Earlier versions remain in **Erklärungen und Nachweise**.
Search and paging use POST. Filters update automatically. Use Enter if
HTMX is unavailable or **Filter anwenden** with JavaScript disabled.

The columns show Person, Wache (all relevant codes), Status and
Einwilligungen. Combine status with consent to distinguish **Teilweise**
with answers still due from a completed mix of grants and negative decisions.
**Vollständig** means positive answers throughout. With no grant, any refusal
takes precedence over withdrawals. A dash means no applicable answer.
Dashboard links can add criteria shown under **Aktiv**. **Zurücksetzen**
clears all criteria.

- **Personen** counts separate rows, even with shared names or addresses.
- **Geantwortet** counts submitted, complete responses including those from
  merged records. An active or failed repeat attempt can take display priority.
- **Antworten offen** includes missing addresses, people awaiting their first
  invitation, outstanding replies and newly required answers. Active members
  also need current individual purposes. Refusals and withdrawals count as answers.
- **Versandprobleme** covers relevant failed or uncertain attempts. Check
  uncertain delivery before explicitly authorizing another send.

A completed mixed response offers **Erneute Einladung planen** on detail.
It opens the usual preparation flow. The person stays out of automatic
open-answer selection. Follow specific review links for conflicts and
**Blockierte Datenbereinigung prüfen** for cleanup issues.

Open **Einladungen** to prepare up to 500 recipients. The list belongs to
your current login and department. It expires on logout or after two hours
without activity, and never outlives the login. Reload if another tab changed it.

1. Choose **Personen auswählen**, **Manuell hinzufügen** or **CSV importieren**.
   **Manuell hinzufügen** opens a dialog or a separate page without scripts.
   Correct any field errors there. **Zur Liste hinzufügen** returns to the
   updated draft without sending. **Abbrechen** closes the dialog without adding anyone.

   In the picker, **Herkunft** starts at **Alle**. **Personal** includes active
   personnel and **Telefonbuch** includes personal contacts. Someone in both
   appears under either filter and once in **Alle**. **Weitere Personen** covers
   admitted people with neither kind of record. Separate records with matching
   names or addresses remain separate until a link is confirmed in
   **Datenabgleich**.
   **Antwort offen** includes unlinked records and people with outstanding
   questions, even after an earlier declaration. For deliberate reinvitations
   choose **Alle, auch vollständig beantwortet**.
   Checkboxes survive filter changes, reset and paging. **Auswahl aufheben**
   clears the checks. **Bereits hinzugefügt** identifies people already on the
   list. They count as results but cannot be checked again. Page and bulk
   counts show how many people can be added. Remove a draft entry to select
   that person again. Adding all filtered results spans all pages. Narrow
   the filter if the entire selection will not fit.
   When **Antwort offen** applies, **Einladung planen** on a person’s detail
   page adds an unlinked operational record directly to the draft. Complete
   missing addresses there. Resolve open identity reviews first.
   For an existing privacy identity choose **Einladung planen**, check the
   displayed identity and choose **Zur Liste hinzufügen**. If the address
   or access has changed, reopen the detail page and verify the person.
   Use **Eintrag aktualisieren** to refresh a detail reference in place.
   Bulk selection keeps the existing detail binding.
   After an identity change, approve any required resend again.
2. Download the CSV template and replace the example. Use UTF-8, semicolons
   or commas, up to 64 KiB and 100 data rows. Include `email` and optionally
   `station` (active station name or code). Review skipped rows and choose
   **Gültige Zeilen übernehmen**.
3. Check **Geplante Einladungen**. Fill in missing addresses here. Completion
   leaves personnel and phonebook addresses unchanged. Use the protected
   address correction or **Datenabgleich** to resolve conflicts. Removing
   one entry affects only that recipient. **Liste leeren** immediately clears
   the whole temporary list, including hidden results. **Zurücksetzen** only
   resets filters. Search runs automatically or with Enter. For a previous attempt
   explicitly choose **Erneut einladen** for that person. An uncertain outcome
   means another message could arrive twice.
4. Choose **Versand prüfen**. This reviews the first 100 ready entries across
   the whole list, including any hidden by filters. Review excluded entries
   in the list and follow **Datenabgleich** for identity conflicts. Excluded
   entries remain after confirmation. Check recipients, sender,
   version, subject, text and general portal address. Confirm the personal
   assignment of the addresses once and submit within 15 minutes. A stale
   group requires a new review. Review remaining groups separately.

Only successful confirmation admits new identities, establishes reviewed
links, permits portal access and queues the group. It cannot restore revoked
access. The worker sends later. **Versendet** means provider acceptance.
Receipt and reading are unknown. Members request their own login links.
An invitation does not submit a declaration or grant consent.

For deliberate repeat invitations use the central invitation workflow.
The picker, list and review show distinct station codes such as **F25**.
Filtering by one station still shows the person's other codes.
In **Personen & Einwilligungen**, **Zurücksetzen** reloads the first page
and clears search, filters and contextual restrictions together.

### Correct an address or restore access

Choose **Dienstliche E-Mail-Adresse ändern** on the linked personnel or
personal phonebook record. For a person without either record, choose the same
action under **Adresse und Zugang** in person details.
Enter the address and choose **Änderung prüfen**. Check the portal address,
personnel record and each contact before confirming. Empty phonebook addresses
stay empty. Reauthenticate when prompted and review again. Previous sign-in
links and sessions expire. Never use an invitation to change master data.

Address correction checks reservations and conflicting personnel and contact
addresses before confirmation. Follow the link to the affected record or
**Datenabgleich** to verify ownership. Submit a corrected proposal. A new
conflict still blocks final confirmation.

Keep current addresses assigned until correction or **Endgültiges Ausscheiden**.
Completed departure releases the family's addresses. A new holder needs a new
person record. For a conflict with an address retained after consolidation,
check both people and the affected address before choosing **Frühere
Adressreservierung aufheben** from the conflict or **Adresse und Zugang**.
Reauthenticate and confirm. The current address and access stay unchanged.
Historical evidence stays with the original holder. For previously revoked
access, check the address first and choose **Portalzugang wieder zulassen**.
This sends no mail and cannot reopen a permanently closed membership.

### Review identities in Datenabgleich

**Offen** lists one case per related set of records. A name or station
filter finds the whole case. Open the name to see every relevant station,
function and address. A missing link alone needs no action. Use
**Manuell vergleichen** to select records across searches, including
different spellings or stations. Select records with the checkboxes. Every name
opens details independently of selection. Both lists use the same person details.
Use **Zurück zum manuellen Vergleich** after paging through details. The link
returns to manual mode without restoring searches or checked rows. **Wache**
shows only the identity’s own assignment. Check **Zugeordnete Datensätze**
for personnel home stations and telephone coverage.
Unlinked records offer **Identität suchen**. Opening a record does not link it.

Select at least two different people or independent records. Confirmed
links share one selectable row. Search any linked name or address and use
the linked name for protected corrections. Matching names alone keep separate
rows. For an open conflict, compare the displayed values. Even when current
details agree, a previous discrepancy may still require explicit confirmation.

Choose **Gleiche Person** or **Verschiedene Personen** for a pair. In larger
comparisons give entries for the same person the same number. Active personnel
have separate fixed numbers. Assign every remaining entry before choosing
**Zuordnung bestätigen**. Numbers apply only to this comparison. Correct
conflicting addresses at their source first. A missing phonebook address is
allowed. Matching never admits or invites anyone.

**Automatisch abgleichen** refreshes proposals and can link unique, conflict-free
matches with identical personal email and complete names. A shared name alone
only suggests review. Use **Entschieden** to revisit decisions, including
rejections. To undo a link open **Bestehende Zuordnungen prüfen und korrigieren**
and check the specific entry before detaching or replacing it.

Use **Weitere Datenschutzidentität suchen** and select **Vergleichen** beside
a result. For a proposed duplicate or a manually selected second identity, compare
addresses, stations, access, records, earlier identities and decisions. Choose
the identity to keep and select **Folgen prüfen**. Reauthenticate if prompted,
then repeat the selection. Two active personnel records block consolidation. Open both people
and verify their personnel assignments first. Only a current automatic proposal
offers **Als verschiedene Personen markieren**, even when consolidation is blocked.
Cancel a manual comparison if the people differ.
Check which links move and which refusals or withdrawals apply. Confirm only
if both identities belong to the same person. Existing credentials become
invalid. Historical evidence retains its original ownership. If the review
expires or the underlying state changes, start again.

The individual purpose rows show the form position, title and
purpose revision on each side and the expected result under **Folgen prüfen**.
Check the revision even when titles match. Earlier decisions outside the
current publication period appear as a count. Open **Nachweise öffnen** to
inspect them. Each signed step expires after 15 minutes. Reauthentication
does not extend a review.

With the portal disabled, inventory, evidence and reconciliation remain accessible
to authorized Department Administrators. Admission and invitation sending are
locked. Use **Datenschutzeinstellungen** in System Settings for activation,
publication, expectations and retention.

## Configure the member portal

Use synthetic identities and controlled recipients for [acceptance](acceptance.md#privacy-management).
Production activation requires separate approval. Under Department
System Settings → **Datenschutzeinstellungen**, open **Portal-Konfiguration**.
Write the complete privacy information in plain text, including the responsible
organization and contact details. Review any older separate entry and transfer
it manually. Saving removes the separate entry. If you reword the information,
confirm the transfer once in the builder. Paragraphs and Unicode are preserved.
HTML and Markdown stay literal.

FireDash assigns the department’s privacy information version on publication.
The first version is **1.0**. When the text differs from the published version, choose
**Redaktionelle Änderung** for corrections that preserve the meaning (1.0 → 1.1)
or **Inhaltliche Änderung** for substantive changes such as recipients,
responsibilities or retention periods (1.1 → 2.0). Review the projected version
while editing. **Formularversion** counts complete publications. **Version der
Datenschutzinformationen** identifies the information text in each publication.

For both information and published consent blocks, the selection stays active
during further edits and clears on returning to the published content. Changed
data scopes always require a substantive change. Restoring those scopes removes
this requirement. Classify any remaining text change separately. If live updates
are unavailable, save and reopen the changed section to classify it.

**Auf veröffentlichte Fassung zurücksetzen** restores just the information text
or one block including answers and scopes after confirmation. Other edits stay
in the form. Save explicitly to update the draft. Saving, previewing
and failed publication attempts consume no numbers.

Other form fields, consent blocks and mail templates leave the information
version unchanged. Existing manual labels remain until the text changes.
Canonical numbers continue from their old value. Other labels start from
a calculation baseline of 1.0. Past declarations retain the original wording
and label. Information edits alone require no new decisions. A changed consent
purpose can require a new decision for that purpose.

Save the draft and open **Vorschau des gespeicherten Entwurfs**. Try the
answer labels, disclosures, progress and summary with the example member.
For separate purposes, grant personnel consent before selecting report receipt.
Declining personnel processing clears a pending report grant. A combined
purpose takes one answer. Submission is disabled in this preview.

Known names appear read-only. Members can complete missing names directly
or choose **Name korrigieren** and confirm the declaration as usual. Check
the spelling in the receipt after a change. Earlier declarations, personnel
and phonebook names stay unchanged.

Members see their authenticated portal email and active station as text. Only members
without an active station can choose an active Department station or
**Keine Wachzuordnung**. An inactive or retired assignment requires a choice.
Portal dates and times use the current Department timezone. Original evidence
timestamps remain in UTC.

Members use **Meine Entscheidungen** to submit or revise the whole declaration
and to confirm individual or complete withdrawals. Older grants remain under
**Weitere widerrufbare Einwilligungen**. **Meine Nachweise** lists original
evidence and TXT downloads. **Datenschutz** shows today's published information.
Canonical JSON remains available through authorized administrative exports.

Drafts can be incomplete. Before publication, both email templates need a
single-line subject and a message. The Department portal address is appended
automatically and is the only permitted link in either template. After recovery,
correct outdated links and publish again before explicitly reactivating.
Publish the form and check the version, date and address. Publishing a later
version updates the form for an active portal immediately.

Before confirming, check the estimated email count and the number needing a
new decision. Confirmation also queues the messages. FireDash checks the
current official address, access, Department recipient policy and previous
successful invitation. A disabled portal queues nothing. Activation does
not send missed announcements.

A substantive information change sends an update. A new purpose for a
respondent or a substantive change to an answered purpose (including its
data scopes) asks for a decision. A refusal or withdrawal counts as an
answer. A first invitation awaiting a response triggers no decision reminder.
The two reasons share one message per person and publication. The fixed
messages link to the general portal. Members sign in as usual.

In **Veröffentlichte Versionen**, **ausstehend** includes delivery in
progress. **Versendet** means the provider accepted the message. Mailbox
receipt is unknown. **Entfallen** means delivery no longer applies. For
**fehlgeschlagen**, check the provider configuration, open **Versandprobleme
prüfen** and confirm an individual retry. **Versandstatus unklar** cannot be
retried. Counts cover retained attempts. Completed records expire after seven
days. Older releases recorded no change mail history.

The active Department needs a complete verified publication, a published
Impressum, valid HTTPS origin and usable delivery under **E-Mail-Einstellungen**.
An intentionally unrestricted list allows all otherwise eligible domains.
Repair a damaged enabled restriction before proceeding. Choose **Portal aktivieren**,
reauthenticate if requested and confirm. Use **Portal öffnen** or copy the general
address. Prepare invitations under **Datenschutzverwaltung → Einladungen**.

**Portal deaktivieren** ends sessions, invalidates links and stops waiting
invitations. Mail already in transit may arrive. Review and explicitly reactivate
after recovery. Refusals and withdrawals continue to block affected processing.
Undecided members retain ordinary eligibility subject to other authorization.
An expected decision flags follow-up. Portal transfers require an applicable grant.

## Reference data

Open **Data Hub** in the intended scope. Use the module for the source
records and [Publications](#publications) to investigate delivery. Department
users see system-provided information read-only. System Administrators use
**System Data Hub** for the Vehicle Rescue Guides HTTPS destination and the
[Dangerous Goods import](dataset-ingest.md#import-formats-versus-generated-delivery).
The former is a signed configuration link. The latter is a published dataset.

Manage hydrants in the appropriate department and import them through the
provided validation workflow. Upload fire-plan PDFs only through the
quarantine and sanitisation workflow; an accepted file is the version used for
publication. Do not place PDFs directly into server storage.

## Canonical data imports

Use **Add one** or **Import many**, download the template from the import
page, review the preview and explicitly confirm. If staging is missing,
mismatched or stale, create a new preview. The [ingestion guide](dataset-ingest.md)
owns input formats, identity rules and staging behavior.

## Administrator accounts

Open **Administrator Accounts** as a Department Administrator. **Current**
shows Active, Pending Setup and Suspended accounts. Use **All** or
**Deactivated** for former administrators. Select Station scope to narrow
the list by station name or short code.

- **Provision Department Admin** grants department-wide management, including
  all stations. **Provision Station Admin** grants access to one station.
  Share the one-time setup link securely. Setup activates the account and
  the first login requires MFA enrollment. To replace a pending link or
  correct a pending address, offboard the pending account and provision again.
- **Suspend** signs the administrator out and stops access immediately.
  **Reinstate** requires a new login and MFA using the existing credentials.
  File library access follows the [current role and station](file-libraries.md).
  Older installations may show **Suspended** accounts whose initial setup
  never finished. Their setup links are invalid and there is no password
  to restore. Use **Offboard** and provision a new account.
- **Change scope** replaces a station assignment with another active station
  in this department. If the original station is unavailable, change scope
  before reinstating. Changing scope preserves suspension.
- **Change email** signs the account out everywhere. When changing your own
  address, sign in again with the new address. Password and MFA stay the same.
  Check the address carefully. FireDash sends no verification email.
- **Offboard** permanently disables the account, anonymizes its name and email,
  removes credentials and releases assigned Feedback tickets for other
  administrators. History is retained under the old account ID. Provision a
  new account for a returning administrator, even when reusing the address.

Pending Setup, Active and Suspended accounts reserve their login email.
Offboarding and final revocation of tenant-only access release it. Each new
account gets a new UUID and fresh setup. Reusing an address transfers no
privileges, credentials, Feedback assignments or legal acceptance records.

Confirm suspension, reinstatement and station changes after recent
reauthentication. For every email change and offboarding, enter your own
current password and a fresh TOTP code. You cannot suspend or offboard
yourself. Another effective Department Administrator must remain in service.
Pending and suspended administrators do not count toward that requirement.

## Publications

Use these sections of **Publications** to track work.

1. **Scheduled updates** — source changes grouped for the
   [nightly build](operations.md#publication-retention-policy-and-audit). Use **Build & publish now** to expedite valid work.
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
same for affected eligible scopes. On datasets that support rollback, use
**Rollback** to recover a known-good historical publication. Only a usable
superseded publication can be restored, and rollback is unavailable while a
newer attempt is staged or building.

The current publication is the scope's one authoritative distributed version.
For datasets that support rollback, deleting it first activates a usable predecessor; FireDash rejects
the deletion when there is no safe predecessor or newer work would make the
operation ambiguous. Deleting a successful historical version makes it
**Obsolete** rather than removing its permanent attempt identity. Artifact
cleanup is scheduled only after the transaction commits.

Station personnel and both phonebooks use Fail Forward. To correct an active
publication, update the source records and publish a new version. These
datasets offer historical deletion once a successor activates. A previous
version stays deliverable while a successor is queued or a build fails. A
successor with no remaining people or entries is still a normal publication.
Regular maintenance clears superseded content and terminal build snapshots
for these datasets without reserving rollback versions.

After Station reactivation, publish a new generation for operational delivery.
Publications from before reactivation are ineligible for rollback or as
replacement versions when deleting the current publication.

For datasets that support rollback, maintenance protects the current
publication and a limited set of predecessors. An entry in history does
not guarantee its artifact or source snapshot is still available. Check
the displayed rollback status. Operators manage [retention and restore
eligibility](operations.md#publication-retention-policy-and-audit).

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

### PDF uploads and plan imports

FireDash disables ordinary external page links automatically (HTTP, HTTPS,
FTP, FTPS, file including absolute local paths, mailto, tel, sms, fax and geo).
This includes ordinary links referenced by accessibility tags when FireDash
can identify the same link on the page. Internal page navigation is preserved.
FireDash also handles spaces and German umlauts or ß in HTTP and HTTPS
paths, encoded CRLF line breaks in mailto message bodies, and a local
font named `/URI` in a valid page font map. A font name alone does not
trigger a cleanup notice. Ambiguous links, additional actions and control
characters in email addresses or headers can still cause rejection.
The confirmation identifies cleaned uploads. Plan previews count cleaned PDFs.
Visible addresses, phone numbers and page graphics remain on the page. Verify
the normalized copy before publication. Rewriting can invalidate digital signatures.

For a rejected document, remove password protection and attachments, or export
a static PDF without scripts, dynamic forms, multimedia or unsupported actions.
Re-export unreadable files from the original application. Renaming a file does
not convert it. Split or reduce files that exceed the displayed page or size
limit, including after processing. For a full library, free space or request
a quota increase. A timeout or unavailable processor calls for a retry and,
if it persists, a check by the system administrator.

## Overview and attention

The top-bar **Attention** count sums general administrative items for your
current scope on every page. **Requires attention** on Overview uses the same
request-cached list. When the member portal is enabled, Department Administrators
also see one **Datenschutz** group if their Department has privacy items.
Follow each count and label to review that category. **Hinweis** marks an
informational opportunity. Categories can overlap and do not contribute
to the badge. The control stays neutral when only privacy work remains. Operational state and management links follow.

Only an active Tablet in the ACTIVE state generates a stale installation
warning. An INACTIVE Tablet keeps its technical health visible in tablet
management and can still be unassigned. Reactivation restores the warning
if the installation is still stale. A healthy installation clears it.
Lost Tablets have an independent warning. These display rules leave access,
revocation, lifecycle transitions and manifest delivery unchanged.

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

### Register the hardware

As Department Administrator choose **Register tablet**. Enter a unique display
name for this department. If automatic numbering is enabled, the read-only
asset number is a preview. Check the allocated number after saving. Otherwise
leave it blank or supply a unique department asset number. Use **Assign** to
select an operational vehicle. For a new installation on existing hardware
use [re-provisioning](#re-provision-firedash).

### Adopt and check an installation

1. As Department Administrator open the tablet, verify its vehicle and use
   **Start adoption**. Keep the invitation private. Complete setup on the
   intended device and check the current installation before activating it.
2. Check **Last contact**, **Health** and **App version**. A build appears
   only when known. **Installation history** is available to department
   administrators. It records detected version or build changes, including
   updates reported during a compatibility rejection. The time records when
   the server saw the change.
3. If the device reports **Upgrade Required**, compare the version with
   [the system minimum](#firedash-app-compatibility). Update the app and
   check in again. A higher build alone cannot meet a version minimum.
   Use [re-provisioning](#re-provision-firedash) for a replacement installation.

### Asset state and authorization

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

An ordinary successful check-in records contact. For an active operational
installation it renews the lease when 48 hours or less remain. An inactive
tablet can report contact without renewal. A current Stale installation automatically
returns to Active when it reconnects with its durable credential and the Tablet
is Active with a valid assignment. On a compatible device, **Refresh tablet** requests an explicit top-up
to the department lease and starts [synchronization](tablet-api.md#lease-check-in-refresh-tablet). Refresh cannot reactivate stale,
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

Use **Search settings** with an English or German keyword to narrow the
visible cards. The filter runs locally on predefined terms. Cards with
validation errors remain visible. **Clear search** restores the list.
Without Alpine, browse the cards directly.

System administrators use **System Settings** for **Outbound Email**,
**FireDash App Compatibility**, **Locale and time display**, **Monitoring API**, and **Impressum**. Department
administrators use their department's **System Settings** for department
information and Legal, file storage quotas, tablet authorization, privacy
settings, tablet asset numbering, locale and time display, and outbound email.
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
example before saving. Check the public login page after saving.

Select **Save Impressum settings** to publish the chosen mode. If prompted for
MFA reauthentication, return to System Settings and submit the changes again.
Switching modes retains previously saved content and the external URL for later use.

### Outbound Email

System administrators configure server-wide Email API (Brevo) or SMTP delivery
and verify the active provider. Department administrators can disable delivery,
select the FireDash managed service when eligible, or use their own SMTP server.
The department card shows whether the managed service is currently available.
On the dedicated page, an unrestricted policy allows all otherwise eligible
addresses. Saving approved domains limits report recipients and privacy
portal access to those exact domains. A damaged enabled restriction blocks
both. Correct it or explicitly choose **Domainbeschränkung aufheben und speichern**
only if unrestricted access is intended. Feedback alerts use administrator
account addresses independently.
When editing SMTP settings, leave the password blank to keep saved credentials.
Configuration verification checks the provider without sending a message.

### Change a Brevo sender

1. Confirm the new sender is authorized in Brevo. Retain the former sender.
   Plan for managed delivery to be unavailable until verification succeeds.
2. As System Administrator open **System Settings → Outbound Email**.
   Choose **Email API** and **Brevo** in provider settings. Enter the authorized
   **Sender name** and **Sender email** (for example `admin@example.org`).
   Select **Save API sender**. Leave the API key unchanged.
3. Saving clears verification and keeps the delivery mode. Active Brevo needs
   no reactivation. If delivery is disabled and enabling it is intended,
   select Email API and Brevo under Delivery status and **Activate delivery**
   before verification. Editing settings alone does not switch an active SMTP service.
4. Select **Verify active provider** and check success and **Active sender**.
   This checks account access without sending mail. Verify sender acceptance
   separately with [controlled mail](acceptance.md#transactional-email). Review pending
   invitation approvals again. Department SMTP retains its own sender.

For invitations and confirmations enter the authored subject only, for example
`Einladung` or `Bestätigung deiner Entscheidungen`. The invitation review
shows the actual prefixed subject. A product or category prefix alone selects
the corresponding wording above. Tabs count toward the 255-character limit
and become spaces for delivery. See [Transactional email](transactional-email.md).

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

## Tablet storage

Tablets manage device storage locally. Source-library quotas are
administered separately in System Settings. See
[File libraries](file-libraries.md#device-storage-is-managed-locally).

## Report Transfer

Check **Commander** and **Report delivery** on the personnel record.
Verify current eligibility, the individually assigned official email,
[privacy restrictions](privacy-consent-domain.md#operational-consent-and-identity)
and [outbound settings](#outbound-email). A consent grant alone never
assigns the role. The sender selects the recipient on the tablet and requests
access mail separately from uploading. Later reports need a new snapshot.

Use a separate browser session for recipient access. Open the personal link
and confirm deliberately. Protect downloaded files independently. For a missing
report check the recipient, current grant, revocation and
[expiry](report-transfer.md#retention-and-cleanup). Provider acceptance
does not prove mailbox delivery.

## Administration → Feedback / Tickets

Active department administrators can review all tickets in their department.
System administrators (including dual roles) and superusers are excluded.
Filter by status, open a reference, claim or assign a ticket, release it or
close it with an optional note of up to 2,000 characters. Claim or assignment
starts work. Release returns it to open. Loss of eligibility can release
assigned work. Reload after a conflict. Reopening clears
the note and previous deadline. Review open work monthly, especially the
90-day flags. Investigate delivery warnings even if the ticket is visible.

The list shows encrypted storage against 1 GiB. Free space by confirming
deletion against a reference. Manage downloaded copies separately. Closing
starts a 30-day default period. Choose 1–365 days in Department System Settings →
**Feedback und Tickets**. A shorter
period requires confirmation after reviewing the immediate deletion count.
The current period applies to all closed tickets from their last closure.
See [ticket handling, notifications and deletion](feedback.md) and
[recovery limitations](operations.md#feedback-operations).

## Portal address changes

The operator reviews estimated recipients before activation. After a successful
switch, previously invited members with current eligible access receive one
automatic address notice, independent of consent. Decisions stay unchanged.
Check **Versandprobleme beim Adresswechsel prüfen** in the publication history.
Only definite failures permit a confirmed retry after reauthentication.
Unknown outcomes may already have reached the provider. Sent means provider
handoff. Terminal details expire after seven days. Review explicit addresses
in public texts and drafts and publish any necessary corrections yourself.
