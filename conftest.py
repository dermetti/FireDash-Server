# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Project-wide pytest safety hooks."""

import os
import shutil
import stat
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent
TEST_TEMP_PREFIXES = (".test-tmp", ".pytest-cache-", ".pytest-ws4")


def _is_repository_test_scratch(path: Path) -> bool:
    """Return whether ``path`` is one generated pytest scratch directory at root."""
    return path.parent == PROJECT_ROOT and path.name.startswith(TEST_TEMP_PREFIXES)


def _restore_cleanup_access(function, path, _exc_info) -> None:
    """Let pytest remove a test-created read-only child during teardown.

    Permission assertions still run before this callback.  It is deliberately
    limited to a known test scratch tree, and only restores owner write/traverse
    access long enough for ``shutil.rmtree`` to finish.
    """
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        function(path)
    except OSError:
        # The normal test process may not be the ACL owner of an abandoned tree.
        # Leave it for an operator rather than widening any unrelated ACL.
        pass


def remove_repository_test_scratch(path: Path) -> None:
    """Remove only a known generated root scratch directory, if present."""
    resolved = path.resolve()
    if not _is_repository_test_scratch(resolved):
        raise ValueError("Refusing to remove a non-test repository path.")
    shutil.rmtree(resolved, onerror=_restore_cleanup_access, ignore_errors=False)


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    """Sweep abandoned explicit root bases left by an interrupted prior run."""
    for candidate in PROJECT_ROOT.iterdir():
        if candidate.is_dir() and _is_repository_test_scratch(candidate.resolve()):
            remove_repository_test_scratch(candidate)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Remove an explicitly supplied repository-local pytest base directory.

    The external Windows test harness sometimes invokes pytest with
    ``--basetemp=.test-tmp<N>`` (and earlier ``.pytest-*`` variants). Pytest
    intentionally retains explicit bases, so restrict cleanup to generated
    root paths rather than letting artifacts accumulate in the working tree.
    """

    configured_base = session.config.getoption("basetemp")
    if not configured_base:
        return

    base_path = Path(configured_base).resolve()
    if _is_repository_test_scratch(base_path):
        remove_repository_test_scratch(base_path)


@pytest.fixture
def prepare_safety_acknowledgment():
    """Prepare current persisted evidence for returning test administrators."""
    from django.conf import settings
    from django.utils import timezone

    from apps.audit.services import record_event
    from apps.authorization.scopes import StationAdminContextError
    from apps.organizations.models import DepartmentLegalDecision
    from apps.portal import operational_safety
    from deploy.lib.safety_notice import supplementary_decision_identity

    def prepare(user):
        try:
            scope = operational_safety.safety_scope(user)
        except StationAdminContextError:
            return
        if scope is None or scope.department is None:
            return
        bundle = operational_safety.notice_bundle()
        if bundle is not None:
            identity = bundle[1]
            if not operational_safety.current_acknowledgment(user, scope, identity):
                record_event(
                    action=operational_safety.ACKNOWLEDGED,
                    actor_user=user,
                    department=scope.department,
                    station=scope.station,
                    target_type="safety_notice",
                    metadata={**identity},
                )
        if scope.station is not None:
            return
        licensing = operational_safety.licensing_identity()
        if licensing is None:
            return
        agreement = supplementary_decision_identity(settings.BASE_DIR / "legal") or "unavailable"
        now = timezone.now()
        decision, created = DepartmentLegalDecision.objects.get_or_create(
            department=scope.department,
            defaults={
                "mode": "AGPL_ONLY",
                "decision_identity": agreement,
                "decided_at": now,
                "actor_id": user.pk,
                "licensing_identity": licensing,
                "licensing_acknowledged_at": now,
            },
        )
        if not created and not decision.onboarding_required and decision.licensing_identity is None:
            decision.licensing_identity = licensing
            decision.licensing_acknowledged_at = now
            decision.save(update_fields=("licensing_identity", "licensing_acknowledged_at"))

    return prepare


@pytest.fixture(autouse=True)
def onboarded_admin_test_sessions(request, monkeypatch):
    """Direct test logins represent returning administrators by default."""
    if request.node.get_closest_marker("safety_onboarding"):
        return
    from django.test import Client

    prepare = request.getfixturevalue("prepare_safety_acknowledgment")
    force_login = Client.force_login

    def onboarded_login(client, user, backend=None):
        prepare(user)
        force_login(client, user, backend)

    monkeypatch.setattr(Client, "force_login", onboarded_login)
