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

## Approved follow-ups · deferred

- **17.3.3 · D24 A, D25 A, D26 A** One picker with origin filtering and one
  row per reliably established person. Keep unresolved records independent.
  Show existing draft recipients as **Bereits hinzugefügt** and disable their
  selection. Use station codes throughout selection and draft presentation.
- **17.4** retains the grouped matching decisions below. **17.5 · D18** owns
  member name confirmation and editing.
- **ADMIN-03 · D27 A, D28 B, D29 A** Use a yellow Attention control without
  a count when tasks exist, otherwise the neutral control. Include expected
  outstanding responses with all other relevant tasks. Share one compact
  dashboard card with contextual counts and links across modules, scoped to
  the authorized role and department.

## Approved matching decisions · deferred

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

## Practical review

The owner accepted the 17.1 card structure. Visual verification of 17.1.1
is **BLOCKED** locally. Check neutral badges, long individual titles, revised
purposes, picker defaults, Enter and reset after typing. Review complete, unlinked, disputed,
revised and historical records with long labels at 1440 × 900, 1024 × 768 and
768 × 1024. Check hierarchy, wrapping, keyboard focus, contextual links and
draft preparation without scripts. Product-owner approval is outstanding.
