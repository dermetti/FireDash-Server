# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from types import SimpleNamespace

from apps.authorization.services import classify_system_admin_state


def _role(is_active: bool):
    return SimpleNamespace(user=SimpleNamespace(is_active=is_active))


def test_classify_none():
    assert classify_system_admin_state([]) == "none"


def test_classify_single_active():
    assert classify_system_admin_state([_role(True)]) == "active"


def test_classify_single_inactive():
    assert classify_system_admin_state([_role(False)]) == "inactive"


def test_classify_multiple_wins_over_active():
    assert classify_system_admin_state([_role(True), _role(False)]) == "multiple"
    assert classify_system_admin_state([_role(True), _role(True)]) == "multiple"


def test_classify_multiple_wins_over_inactive():
    assert classify_system_admin_state([_role(False), _role(False)]) == "multiple"
