# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import timedelta
from io import StringIO
from uuid import uuid4

import pytest
from django.core.management.base import CommandError
from django.utils import timezone
from django_otp.oath import totp
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.accounts.models import User
from apps.authorization.models import DepartmentMembership, SystemRole
from apps.authorization.tests.test_administrator_lifecycle import (
    admin_scope as authorized_admin_fixture,
)
from apps.organizations.models import Department
from apps.privacy.management.commands import review_firedash_recovery as review
from apps.report_transfer.models import ReportTransfer
from apps.report_transfer.tests.fixtures import request_context as report_context_fixture

pytestmark = pytest.mark.django_db
admin_scope = authorized_admin_fixture
report_scope = report_context_fixture


@pytest.fixture
def local_review(monkeypatch):
    stdout = StringIO()
    monkeypatch.setattr(review.os, "isatty", lambda fd: True)
    system = User.objects.create_user("system@example.test", "System admin", "test-password")
    system.mfa_enabled = True
    system.save(update_fields=["mfa_enabled"])
    TOTPDevice.objects.create(user=system, name="default", confirmed=True)
    role = SystemRole.objects.create(user=system)
    return review.Command(stdout=stdout), stdout, role


def test_private_recovery_review_requires_confirmation_and_preserves_role_boundaries(
    local_review,
    admin_scope,
    monkeypatch,
):
    command, stdout, system = local_review
    actor, _, department, actor_membership, membership, assignment = admin_scope
    foreign = Department.objects.create(name="Foreign", short_code="FOR", created_by=system.user)
    outsider = User.objects.create_user("outside@example.test", "Outside", "password")
    foreign_membership = DepartmentMembership.objects.create(
        department=foreign, user=outsider, created_by=system.user
    )
    actions, usable = command.inventory()
    assert usable == 1
    choices = {target.pk: number for number, (target, _) in actions.items()}
    assert system.pk not in choices
    prompts = iter(
        (
            choices[assignment.pk],
            "",  # Skip confirmation.
            choices[foreign_membership.pk],
            "REVOKE ACCESS",  # Reject cross-tenant access.
            choices[membership.pk],
            "REVOKE ACCESS",
            next(
                number
                for number, (target, _) in actions.items()
                if target.pk == actor_membership.pk
            ),
            "REVOKE ACCESS",  # Refuse the last Department administrator after revocation.
            "REVIEW COMPLETE",
        )
    )
    monkeypatch.setattr("builtins.input", lambda prompt: next(prompts))
    monkeypatch.setattr(review, "authenticate_reviewer", lambda: actor)
    command.handle()
    for target in (membership, foreign_membership, assignment, actor_membership, system):
        target.refresh_from_db()
    assert membership.status == "REVOKED" and membership.revoked_by_id == actor.pk
    assert foreign_membership.status == assignment.status == actor_membership.status == "ACTIVE"
    assert system.active and system.user.is_active
    assert "Temporary access remaining" in stdout.getvalue()


def test_recovery_review_stops_when_no_usable_system_admin_or_temporary_access_remains(
    local_review, monkeypatch
):
    command, stdout, system = local_review
    monkeypatch.setattr(review, "temporary_access_counts", lambda: {"report access": 1})
    with pytest.raises(CommandError, match="Temporary access remains"):
        command.handle()
    monkeypatch.setattr(review, "temporary_access_counts", lambda: {})
    system.user.set_unusable_password()
    system.user.save(update_fields=["password"])
    with pytest.raises(CommandError, match="System administrator review failed"):
        command.handle()
    assert "another validated point" in stdout.getvalue()


def test_recovery_correction_uses_real_password_and_replay_protected_mfa(
    admin_scope,
    monkeypatch,
):
    actor = admin_scope[0]
    actor.mfa_enabled = True
    actor.save(update_fields=["mfa_enabled"])
    device = TOTPDevice.objects.create(user=actor, name="default", confirmed=True)
    token = str(totp(device.bin_key)).zfill(device.digits)
    answers = iter((actor.email, "password", token) * 2)
    monkeypatch.setattr(review, "getpass", lambda prompt: next(answers))
    assert review.authenticate_reviewer() == actor
    assert review.authenticate_reviewer() is None


def test_recovery_review_revokes_restored_installation_and_report_access(report_scope):
    installation, person, _ = report_scope
    department = installation.tablet.department
    actor = department.created_by
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    now = timezone.now()
    transfer = ReportTransfer.objects.create(
        installation=installation,
        recipient=person,
        transfer_request_id=uuid4(),
        request_digest="a" * 64,
        recipient_email_digest="b" * 64,
        token_digest="c" * 64,
        issued_at=now,
        token_expires_at=now + timedelta(hours=1),
    )
    review.revoke_selection(installation, actor)
    installation.refresh_from_db()
    transfer.refresh_from_db()
    assert installation.status == "REVOKED" and installation.revoked_at
    assert transfer.revoked_at
