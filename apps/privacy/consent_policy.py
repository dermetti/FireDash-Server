# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from dataclasses import dataclass
from enum import StrEnum

from apps.privacy.types import ConsentState, DataScope


class ConsentAction(StrEnum):
    MANUAL_WRITE = "manual_write"
    REGULAR_IMPORT = "regular_import"
    PORTAL_TRANSFER = "portal_transfer"
    NEW_PUBLICATION = "new_publication"
    PUBLICATION_ROLLBACK = "publication_rollback"
    REPORT_RECEIPT = "report_receipt"


class ConsentEligibility(StrEnum):
    ELIGIBLE = "eligible"
    REQUIRES_GRANT = "requires_grant"
    BLOCKED = "blocked"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class ConsentEvaluation:
    eligibility: ConsentEligibility
    needs_attention: bool


def evaluate_consent(
    *, action: ConsentAction, scope: DataScope, state: ConsentState, expected: bool
) -> ConsentEvaluation:
    """Evaluate the consent gate. Operational authorization is still required."""
    action = ConsentAction(action)
    scope = DataScope(scope)
    state = ConsentState(state)
    if not isinstance(expected, bool):
        raise ValueError("The scope expectation must be boolean.")
    if (action == ConsentAction.REPORT_RECEIPT) != (scope == DataScope.REPORT_RECIPIENT):
        raise ValueError("The action does not apply to this consent scope.")

    if action == ConsentAction.PUBLICATION_ROLLBACK:
        eligibility = ConsentEligibility.UNAVAILABLE
    elif state == ConsentState.DECLINED:
        eligibility = ConsentEligibility.BLOCKED
    elif action == ConsentAction.PORTAL_TRANSFER and state == ConsentState.UNDECIDED:
        eligibility = ConsentEligibility.REQUIRES_GRANT
    else:
        eligibility = ConsentEligibility.ELIGIBLE
    return ConsentEvaluation(eligibility, expected and state == ConsentState.UNDECIDED)


def commander_consent_allowed(
    personnel: ConsentState,
    report: ConsentState,
    *,
    requires_fresh_report_grant: bool,
) -> bool:
    """D-40 applies to the report function without changing either underlying state."""
    return (
        personnel != ConsentState.DECLINED
        and report != ConsentState.DECLINED
        and not requires_fresh_report_grant
    )
