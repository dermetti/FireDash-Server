<!--
Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
-->

# Personnel v1

CSV imports are UTF-8 (BOM accepted) and use the existing 20 MiB and 20,000
row limits. Header order is flexible. The template includes all six columns.

| Column | Value |
| --- | --- |
| `personnel_number` | Optional column and value. Omit it or leave it blank to keep an existing number. |
| `first_name` | Required. |
| `last_name` | Required. |
| `home_station` | Active same-Department Station Short Code or full name. A blank preserves the matched person's HOME assignment. New personnel need a resolved HOME station. |
| `incident_commander_eligible` | CSV `true` or `false`. A blank means false. |
| `email` | Optional column and value. Individually assigned official email, normalized and validated. An omission or blank preserves an existing address. |

Earlier previews require a fresh upload. The former commander email column
is unsupported. Use the Edit Data workflow or, for a linked authentication
address, the authorized correction in Datenschutzübersicht for deliberate
address changes or release.

| Department-local evidence | Preview outcome |
| --- | --- |
| Unique active match on official email and both complete normalized names | Proposed update or unchanged record. |
| Matching email with a different name, complete name with missing/different email, or multiple plausible matches | Explicit identity review. An eligible existing record may be selected. Its established name, email and number are preserved. |
| No plausible match and no conflicting batch row or number | New-person candidate. |
| Active personnel number owned by an unrelated record, a historical-only match, or overlapping CSV rows | Review or skip. A number alone never identifies the target. |

Where a less certain candidate already has a distinct official address, a
reviewer can explicitly confirm a separate new person with its own address
and valid HOME station. Contradictory mailbox ownership or ambiguous missing
address evidence requires correction or a skip. The upload-level fallback
station applies to new personnel only. Ambiguous station references use the
existing Station selection review, and unknown or retired-only references
cannot create a Station.

Preview and review leave operational records unchanged. Apply rechecks the
current Department authorization, roster, links, station state, staged bytes
and preview age under the Department source lock. One batch applies once and
commits atomically. Stale or overlapping decisions require review or a new
preview. Existing UUIDs and lifecycle are preserved. Omitted personnel remain
in service.
