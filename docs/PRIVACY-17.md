# PRIVACY-17 · Administrative simplification

The [UI style guide](FireDash_UI_Styleguide.md#6-cards-and-administrative-task-ownership)
governs new administrative UI. Give each area one task, show relevant facts once,
group related actions and link directly to the responsible area. Keep exceptions
and consequences visible.

## 17.1 · Person detail reference

- **D5** uses Personen & Einwilligungen → Einladungen → Datenabgleich in both
  sidebars and the module header. The inventory remains the landing page.
- **D6 revised** shows all three technical decisions, operational links and family evidence in
  compact information cards. See 17.3.2 for the current inventory.
  Review cases belong to matching. Settings own activation and configuration.
- **D4 A** uses Antwort offen for contextual preparation. Existing identities
  use a signed reference. Unlinked operational records use signed selection
  and draft revision. Einladungen owns review, resends and final confirmation.
  Personal decisions and withdrawals remain in the member portal.

## 17.1.1 · Consent and selection

- **D6 revised** fixes the order Personal, Telefonbuch, Berichtsempfänger.
  Gray **Nicht erforderlich** is neutral. Record presence and operational
  eligibility are separate from decisions.
- **D13 A** adds current individual purposes in published order on detail.
  Active portal members with unanswered purposes count once in Antwort offen.
  Applicable refusals and withdrawals count as answers. Historical revisions
  remain in evidence.
- **D10 A / D11 A** move bulk selection to Einladungen. Weitere Personen
  defaults to open answers and allows explicit inclusion of answered people.
- **D16 A** applies live filtering to the inventory and pickers. Enter is
  safe, manual filtering appears without JavaScript and native picker actions
  preserve selection during reset. With HTMX alone missing, use Enter.

## 17.2 · Implemented ownership and exceptions

- **D1 A** Personnel owns master data, functions, assignments and personnel
  addresses. Phonebook owns contact data. Both open one protected correction
  review for linked addresses. Empty phonebook addresses remain empty.
  Einladungen retains draft completion only.
- **D2 A** Datenabgleich restores the missing 17.1 entry points for correction
  without operational records, release of current and reserved former
  addresses, and recovery of previously revoked access with a valid address.
- **D3 A** Start permanent departure from personnel or a personal contact.
  Datenabgleich offers it only without operational records. The server checks
  ownership again at confirmation. Routine revocation stays out of the UI.
- **F01** Weitere Personen shows the same distinct station codes as inventory,
  including current home assignments and personal phonebook stations, even
  when filtered by a single station.

Browser review of [these workflows](acceptance.md#integrated-privacy-management-alpha-acceptance)
is outstanding.

## 17.3 · Invitation management

- **Empfänger hinzufügen** groups all five sources. **Geplante Einladungen**
  owns the temporary list, address completion, removal and individual resends.
- **D10 A** All three pickers default to **Antwort offen**. Operational
  sources also retain unlinked candidates. Include completed answers explicitly.
  Reset retains checked people. Only automatic filtering uses HTMX.
- **Liste leeren** clears the complete draft in one native POST. Dispatch
  still requires the separate 15-minute review of the message and exact group,
  with one address checkbox and up to 100 recipients.
- **F02** Address proposals now check operational conflicts before issuing a
  review. Final validation repeats under the existing locks.
- Browser and product-owner checks remain open. Grouped matching and D18
  member name confirmation and editing remain deferred.

## 17.3.2 · People inventory

- **D19 A / D20 A / D21 A** Person, Wache, Status and Einwilligungen separate
  administrative progress from the [current consent summary](privacy-consent-domain.md#pm-05-privacy-overview-and-administrative-identity-workflows).
  Individual decisions remain on detail. **D26 A** uses distinct station
  codes in the inventory, its selector and person detail.
- **D22 B** Inline counts retain search and station. The open count covers
  all expected missing answers. Delivery issues can overlap response counts.
  The Department dashboard retains its privacy attention and destinations.
- **D23 A** A completed mix of grants and refusals or withdrawals allows
  deliberate repeat preparation on detail. The open predicate, picker defaults,
  resend approval and dispatch confirmation remain unchanged.

## 17.3.3 · Unified invitation selection

- **D24 A** One **Personen auswählen** link opens the paginated inventory.
  **Alle** combines confirmed people and independent unlinked rows. **Personal**
  and **Telefonbuch** can both match a person. **Weitere Personen** requires
  neither source. Only established links group records. The open default,
  broader selection, signed detail actions and explicit resends remain separate.
- **D25 A** Already planned people stay visible as **Bereits hinzugefügt**.
  Only selectable rows count towards page and bulk actions. Reset retains
  checks, while **Auswahl aufheben** clears them. Removal and clearing restore
  selection subject to current eligibility.
- **D26 A** Current selectors, picker, list and review use distinct station
  short codes. CSV import still accepts names and codes.
- **F04** With HTMX alone the overview previously retained old search text
  after a result reset. A separate native POST now renders the controls and
  first page together. Ordinary live search retains the input and 300 ms delay.

See the [domain contract](privacy-consent-domain.md#privacy-162-preparation-and-confirmation)
and [outstanding browser checks](acceptance.md). Independent acceptance is pending.

### Local measurements

Synthetic Django client requests against disposable PostgreSQL/PostGIS.
The figures include request processing and rendering. Times are individual
observations in milliseconds. Browser and network latency are outside the test.

| Request | SQL statements | Elapsed ms |
| --- | ---: | ---: |
| Unified GET, 1 / 150 / 500 personnel | 29 / 29 / 29 | 76.7 / 93.0 / 86.9 |
| Linked people with multiple contacts, 1 / 100, station filter | 32 / 32 | 100.7 / 128.1 |
| Same filter via HTMX | 31 / 31 | 89.7 / 110.0 |
| Four people, linked and independent, one manual draft entry | 32 | 109.7 |
| Same population, name, station, origin, declaration and email | 33 | 150.5 |
| Explicit addition of 490 with many identical names | 38 | 1807.8 |
| Filter 500 with 490 already planned, HTMX | 30 | 132.8 |
| Add 10 new people among 20 matches to reach 500 | 39 | 1765.0 |
| Filtered addition of 500 distinct personnel from 2,000 sources | 38 | 263.7 |

Ordinary requests count and page the disjoint SQL branches, then load
representatives for at most 100 displayed people. Draft membership adds
bounded source lookups and a selectable count. Live reset measurements
from 16.5.3 covered single-source pickers. Native reset now used 29 statements,
and a simulated fragment used 28. The unified picker also evaluates the
subject open-answer policy and hydrates the selected page across sources.
No query assertion changed. The overview fragment still took exactly 19
statements. Mutations check up to 501 matches for overflow, then run the
existing planner over the draft and new references. Many equal names increase
the cost of identity assessments even when SQL counts stay bounded.

## Approved follow-ups · deferred

- **17.5 · D18** owns
  member name confirmation and editing.

## ADMIN-03.1 · D31 A

D31 A supersedes D27 A, D28 B and D29 A for Attention. The numeric control
counts general items only and stays neutral for privacy-only work. Rendering
uses the request-local general result on demand. The authorized Department
dashboard groups privacy items under **Datenschutz** with individual counts,
severity and links when member access is enabled. No status is stored across
requests. The people overview fragment budget is now exactly 12 statements
for pagination, individual purposes and mixed populations.

## 17.4 · Grouped matching decisions

- **D7 A / D8 A** Allow direct operational linkage before invitation.
  Automatic linkage requires a unique conflict-free match with identical
  normalized personal email and complete names.
- **D9 / D12 B / D15 A** Keep protected manual comparison available,
  including explicit cross-station linkage. Correct conflicting addresses first.
- **D14 C** Completed decisions including rejected links remain discoverable
  and correctable.
- **D17 A** Resolve two records as same or different people. For larger
  cases show one information card per record. Equal local numbers (Person 1,
  Person 2, …) group records. Active personnel form separate fixed groups.
  Offer more numbers as needed. Require complete grouping before confirmation.
  No permanent numbering or identity creation control. Keep protected
  consolidation and correction.

The worklist and matching attention links count connected cases. Search and
station filters retain all related cards. **Manuell vergleichen** opens
the same comparison for manual selections. **Entschieden** revisits resolved
cases. Unlinked negative decisions use the additive pair record described in
the [domain contract](privacy-consent-domain.md#privacy-174--grouped-administrative-review).
Operational links can precede admission. No sign-in or consent follows.

Local synthetic full-page measurements used 24 SQL statements for 1, 150
and 500 cases (32.9, 39.7 and 55.9 ms respectively). Statement counts
are bounded. In-memory grouping scales with the department inventory.
At 17.4 the overview HTMX regression measured 19 statements. Browser verification
is **BLOCKED** locally. See the [five practical checks](acceptance.md#privacy-174--practical-alpha-checks-blocked-locally).
Independent review, hosted CI and owner acceptance remain open.

## 17.5 · Member names and matching

- **D18** Prefill known portal names read-only. **Name korrigieren** enables
  editing. Missing values are immediately editable. The existing declaration
  confirmation covers corrections. Flag changed spellings on submission.
- **F05–F06** Require two independent manual candidates before expanding
  related records. Show confirmed links together and retain **Details**.
- **F07** Explain current differences or a pending earlier review. Use half
  widths for two cards on larger screens and omit single-person numbering.

17.5 passed independent source review and hosted CI #376 at
`ef040ba99682ace0f7884f91a62e9dbf8b04efd3`. The product owner accepted
the Alpha functionality and assigned the layout finding and final UI requests to 17.5.1.

## 17.5.1 · Final privacy UI corrections

- F08 separates **Name korrigieren** from the email label. Name handling and evidence are unchanged.
- UI-03/05 align the picker and manual actions alongside the CSV links.
  **Manuell hinzufügen** uses the shared modal or the same full-page form
  without scripts. Both paths check department access and draft revision.
  Success reloads the list. Only explicit confirmation initiates sending.
  UI-02 covers scrolling and wrapping in this new dialog only.
- UI-04 keeps **Manuell vergleichen** as navigation and **Automatisch abgleichen**
  as an explicit POST in **Datenabgleich**.

Independent source review and Hosted CI #377 passed for 17.5.1. Alpha review
identified F09–F11. ADMIN-03.1 passed independent source review and Hosted
CI #378. Its practical Alpha acceptance remains outstanding.

## 17.5.2 · Member portal and manual comparison

- F09 displays dates and times in the member Department's current timezone.
  Canonical evidence stays in UTC.
- F10 / D19 A displays official email and active station as text. Only missing,
  inactive or retired assignments allow station selection.
- F11 / D20 A opens existing protected details from linked names. Checkboxes
  select candidates independently.
- Both server shards now allow 15 minutes for PostgreSQL/PostGIS tests
  within the existing 20-minute job limit.

17.5.2 passed independent source review and Hosted CI #379 (3,554 server
tests). Practical Alpha review identified the following presentation changes.

## 17.5.3 · Manual navigation and personal information

- D21 B extends D20 A. Every manual candidate name opens an existing detail
  page. Confirmed families and standalone privacy identities retain protected
  matching details. Unlinked personnel and personal phonebook records open
  their own privacy details. Only checkboxes select candidates.
- F12 groups personal information in one neutral panel with smaller labels
  and emphasized values in both the declaration and its synthetic preview.

17.5.3 passed independent review and Hosted CI #380. Practical Alpha review
identified the refinements below.

## 17.5.4 · Shared person details and declaration cards

- **D22 B** Both detail routes render one card layout with contextual return
  navigation. Reviews, consent, linked records, evidence and eligible actions
  use the same Department-scoped data and permissions on both routes.
- **D23 A** supersedes routine current-address release in D2 A. Correct the
  current address or complete departure. Only retained former reservations
  after consolidation permit separate protected release.
- **F13** Live declarations and synthetic previews use bold personal labels,
  regular values, separate shaded purpose cards and one confirmation card.
  Its linked summary shows **Ja**, **Nein** or **Antwort fehlt** with Alpine.

17.5.4 passed independent source review, all seven jobs of Hosted CI #381
and practical product-owner Alpha acceptance.

## 17.5.5 · Matching navigation and identity review

- **F14** All manual candidate links and detail paginators retain the fixed
  manual origin. Searches and selections remain POST-only.
- **F15** Person details separate the assigned privacy station from operational
  home stations and telephone coverage.
- **F16** Contextual search cards lead to aligned comparison tables. Two active
  personnel records block consolidation. Only a current automatic duplicate
  proposal permits rejection. Direction review and explicit confirmation remain required.

17.5.5 passed independent source review and practical product-owner Alpha acceptance.
Hosted CI #382 was running at the last independent check. Its outcome is unverified.

## Practical review

The owner accepted the 17.1 card structure. Visual verification of 17.1.1
is **BLOCKED** locally. Check neutral badges, long individual titles, revised
purposes, picker defaults, Enter and reset after typing. Review complete, unlinked, disputed,
revised and historical records with long labels at 1440 × 900, 1024 × 768 and
768 × 1024. Check hierarchy, wrapping, keyboard focus, contextual links and
draft preparation without scripts. Product-owner approval is outstanding.
