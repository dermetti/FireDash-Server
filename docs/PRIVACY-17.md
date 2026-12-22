# PRIVACY-17 · Administrative simplification

The [UI style guide](FireDash_UI_Styleguide.md#6-cards-and-administrative-task-ownership)
governs new administrative UI. Give each area one task, show relevant facts once,
group related actions and link directly to the responsible area. Keep exceptions
and consequences visible.

## 17.1 · Person detail reference

- **D5** uses Personen & Einwilligungen → Einladungen → Datenabgleich in both
  sidebars and the module header. The inventory remains the landing page.
- **D6 revised** shows all three technical decisions, operational links and family evidence in
  compact information cards. The inventory keeps its fixed comparison columns.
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
  Broader source defaults remain for 17.3.
- **D16 A** applies live filtering to the inventory and pickers. Enter is
  safe, manual filtering appears without JavaScript and native picker actions
  preserve selection during reset. With HTMX alone missing, use Enter.

## 17.2 · Approved responsibilities awaiting implementation

- **D1 A** Personnel owns master data, assignments, functions and official
  addresses. Phonebook owns contact maintenance. Existing linked correction
  links remain. Coordinated updates with consequence review are pending.
- **D2 A** Provide controlled privacy-only address correction in Datenabgleich.
- **D3 A** Operational records own departure. Provide exceptional privacy-only
  departure in Datenabgleich. Routine manual revocation is no longer intended.

Ordinary detail no longer provides correction, release, revocation, readmission
or departure controls. Protected endpoints and automatic invalidation remain.
There is temporarily no dedicated detail entry for privacy-only correction or
departure, restoring previously revoked access or releasing reserved addresses
including retired identities. Resolve these transitions in 17.2. Invitation
and matching redesigns are deferred.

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
