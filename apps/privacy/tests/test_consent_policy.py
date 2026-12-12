# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import pytest

from apps.privacy.consent_policy import ConsentAction, ConsentEligibility, evaluate_consent
from apps.privacy.types import ConsentEventKind, ConsentState, DataScope

ELIGIBLE = ConsentEligibility.ELIGIBLE
BLOCKED = ConsentEligibility.BLOCKED
UNAVAILABLE = ConsentEligibility.UNAVAILABLE
OPERATIONAL_SCOPES = (DataScope.PERSONNEL, DataScope.PHONEBOOK)
MATRIX = [
    (ConsentAction.MANUAL_WRITE, OPERATIONAL_SCOPES, (ELIGIBLE, ELIGIBLE, BLOCKED)),
    (ConsentAction.REGULAR_IMPORT, OPERATIONAL_SCOPES, (ELIGIBLE, ELIGIBLE, BLOCKED)),
    (
        ConsentAction.PORTAL_TRANSFER,
        OPERATIONAL_SCOPES,
        (ConsentEligibility.REQUIRES_GRANT, ELIGIBLE, BLOCKED),
    ),
    (ConsentAction.NEW_PUBLICATION, OPERATIONAL_SCOPES, (ELIGIBLE, ELIGIBLE, BLOCKED)),
    (
        ConsentAction.PUBLICATION_ROLLBACK,
        OPERATIONAL_SCOPES,
        (UNAVAILABLE, UNAVAILABLE, UNAVAILABLE),
    ),
    (ConsentAction.REPORT_RECEIPT, (DataScope.REPORT_RECIPIENT,), (ELIGIBLE, ELIGIBLE, BLOCKED)),
]


@pytest.mark.parametrize("expected", [False, True])
@pytest.mark.parametrize(
    ("action", "scope", "state", "eligibility"),
    [
        (action, scope, state, eligibility)
        for action, scopes, results in MATRIX
        for scope in scopes
        for state, eligibility in zip(
            (ConsentState.UNDECIDED, ConsentState.GRANTED, ConsentState.DECLINED),
            results,
            strict=True,
        )
    ],
)
def test_complete_consent_matrix(action, scope, state, expected, eligibility):
    result = evaluate_consent(action=action, scope=scope, state=state, expected=expected)
    assert result.eligibility == eligibility
    assert result.needs_attention == (expected and state == ConsentState.UNDECIDED)


@pytest.mark.parametrize(
    ("action", "scope"),
    [
        (ConsentAction.REPORT_RECEIPT, DataScope.PHONEBOOK),
        (ConsentAction.REPORT_RECEIPT, DataScope.PERSONNEL),
        (ConsentAction.PORTAL_TRANSFER, DataScope.REPORT_RECIPIENT),
    ],
)
def test_inapplicable_action_scope_pairs_are_rejected(action, scope):
    with pytest.raises(ValueError, match="does not apply"):
        evaluate_consent(action=action, scope=scope, state=ConsentState.GRANTED, expected=False)


def test_next_step_event_kind_contract():
    assert ConsentEventKind.values == ["CONSENT_GRANTED", "CONSENT_DECLINED", "CONSENT_WITHDRAWN"]


@pytest.mark.parametrize("expected", ["yes", 1, None])
def test_non_boolean_expectation_is_rejected(expected):
    with pytest.raises(ValueError, match="must be boolean"):
        evaluate_consent(
            action=ConsentAction.MANUAL_WRITE,
            scope=DataScope.PERSONNEL,
            state=ConsentState.UNDECIDED,
            expected=expected,
        )
