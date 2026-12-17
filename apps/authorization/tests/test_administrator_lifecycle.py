# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connections
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.tests.test_authentication_integration import _confirmed_device, _current_token
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.authorization.scopes import (
    active_department_ids,
    active_station_ids,
    orphaned_departments,
)
from apps.authorization.services import (
    grant_station_admin,
    permanently_remove_administrator,
    provision_department_admin,
    reinstate_department_admin,
    reinstate_station_admin,
    revoke_department_admin,
    revoke_station_admin,
    suspend_department_admin,
    suspend_station_admin,
)
from apps.organizations.models import Department, Station


@pytest.fixture
def admin_scope(db):
    actor = User.objects.create_user("actor@example.test", "Actor", "password")
    second = User.objects.create_user("second@example.test", "Second", "password")
    department = Department.objects.create(name="Alpha", short_code="ALP", created_by=actor)
    actor_membership = DepartmentMembership.objects.create(
        user=actor, department=department, created_by=actor
    )
    second_membership = DepartmentMembership.objects.create(
        user=second, department=department, created_by=actor
    )
    station = Station.objects.create(department=department, name="One", short_code="ONE")
    station_admin = User.objects.create_user("station@example.test", "Station", "password")
    assignment = StationAdminAssignment.objects.create(
        user=station_admin, station=station, created_by=actor
    )
    return actor, second, department, actor_membership, second_membership, assignment


@pytest.mark.django_db
def test_department_lifecycle_transitions_and_effective_scope(admin_scope):
    actor, second, department, _, membership, _ = admin_scope
    assert department.id in active_department_ids(second)
    suspend_department_admin(actor=actor, membership=membership)
    membership.refresh_from_db()
    assert membership.status == DepartmentMembership.Status.SUSPENDED
    assert department.id not in active_department_ids(second)
    reinstate_department_admin(actor=actor, membership=membership)
    membership.refresh_from_db()
    assert membership.status == DepartmentMembership.Status.ACTIVE
    revoke_department_admin(actor=actor, membership=membership)
    membership.refresh_from_db()
    assert membership.status == DepartmentMembership.Status.REVOKED
    with pytest.raises(ValueError):
        reinstate_department_admin(actor=actor, membership=membership)
    assert AuditEvent.objects.filter(action="authorization.department_admin_suspended").exists()
    assert AuditEvent.objects.filter(action="authorization.department_admin_reinstated").exists()
    assert AuditEvent.objects.filter(action="authorization.department_admin_revoked").exists()


@pytest.mark.django_db
def test_station_lifecycle_transitions_and_historical_scope(admin_scope):
    actor, _, _, _, _, assignment = admin_scope
    station_admin = assignment.user
    suspend_station_admin(actor=actor, assignment=assignment)
    assert not list(active_station_ids(station_admin))
    reinstate_station_admin(actor=actor, assignment=assignment)
    assert list(active_station_ids(station_admin)) == [assignment.station_id]
    revoke_station_admin(actor=actor, assignment=assignment)
    assignment.refresh_from_db()
    assert assignment.status == StationAdminAssignment.Status.REVOKED
    with pytest.raises(ValueError):
        reinstate_station_admin(actor=actor, assignment=assignment)


@pytest.mark.django_db
def test_last_effective_department_admin_cannot_be_lost(db):
    actor = User.objects.create_user("sole@example.test", "Sole", "password")
    department = Department.objects.create(name="Solo", short_code="SOL", created_by=actor)
    membership = DepartmentMembership.objects.create(
        user=actor, department=department, created_by=actor
    )
    for operation in (suspend_department_admin, revoke_department_admin):
        with pytest.raises(ValueError):
            operation(actor=actor, membership=membership)
    with pytest.raises(ValueError):
        permanently_remove_administrator(
            password="password",
            token=_current_token(_confirmed_device(actor)),
            actor=actor,
            user=actor,
            department=department,
        )
    actor.refresh_from_db()
    membership.refresh_from_db()
    assert actor.is_active
    assert actor.email == "sole@example.test"
    assert membership.status == "ACTIVE"


@pytest.mark.django_db
def test_system_admin_bootstraps_only_zero_effective_departments(db):
    system = User.objects.create_user("system@example.test", "System", "password")
    SystemRole.objects.create(user=system)
    department = Department.objects.create(name="Bootstrap", short_code="BSP", created_by=system)
    token = provision_department_admin(
        actor=system,
        department=department,
        email="first@example.test",
        display_name="First",
    )
    assert token
    first = User.objects.get(email="first@example.test")
    first.is_active = True
    first.save(update_fields=("is_active",))
    with pytest.raises(PermissionDenied):
        provision_department_admin(
            actor=system,
            department=department,
            email="second@example.test",
            display_name="Second",
        )


@pytest.mark.django_db
def test_orphan_detection_and_permanent_removal_releases_email(admin_scope):
    actor, target, department, _, membership, _ = admin_scope
    orphan = Department.objects.create(name="Orphan", short_code="ORP", created_by=actor)
    assert orphan in orphaned_departments()
    permanently_remove_administrator(
        password="password",
        token=_current_token(_confirmed_device(actor)),
        actor=actor,
        user=target,
        department=department,
    )
    membership.refresh_from_db()
    target.refresh_from_db()
    assert membership.status == DepartmentMembership.Status.REVOKED
    assert not target.is_active
    assert target.email.endswith("@anonymized.invalid")
    replacement = User.objects.create_user("second@example.test", "Replacement", "password")
    assert replacement.pk != target.pk
    assert AuditEvent.objects.filter(
        action="authorization.administrator_permanently_removed"
    ).exists()


@pytest.mark.parametrize(
    "conflict",
    [
        "foreign",
        "foreign_suspended",
        "foreign_department",
        "foreign_department_suspended",
        "department",
        "department_suspended",
        "system",
        "pending_system",
        "station",
        "station_suspended",
        "unrelated",
    ],
)
def test_direct_station_grant_rejects_ineligible_targets_without_side_effects(
    admin_scope, conflict, client
):
    actor, _, department, _, _, assignment = admin_scope
    target = assignment.user
    station = assignment.station
    revoke_station_admin(actor=actor, assignment=assignment)
    foreign = Department.objects.create(name="Foreign", short_code="F", created_by=actor)
    other_station = Station.objects.create(
        department=foreign if conflict.startswith("foreign") else department,
        name="Other",
        short_code="O",
    )
    if conflict in {"system", "pending_system"}:
        SystemRole.objects.create(user=target)
        if conflict == "pending_system":
            target.is_active = False
            target.save(update_fields=("is_active",))
    elif "department" in conflict:
        DepartmentMembership.objects.create(
            user=target,
            department=foreign if conflict.startswith("foreign") else department,
            created_by=actor,
            status="SUSPENDED" if conflict.endswith("suspended") else "ACTIVE",
        )
    elif conflict != "unrelated":
        StationAdminAssignment.objects.create(
            user=target,
            station=other_station,
            created_by=actor,
            status="SUSPENDED" if conflict.endswith("suspended") else "ACTIVE",
        )
    else:
        target = User.objects.create_user("unrelated@example.test", "Unrelated", "password")
    client.force_login(actor)
    before = list(StationAdminAssignment.objects.values())
    audits = AuditEvent.objects.count()
    with pytest.raises(PermissionDenied):
        grant_station_admin(actor=actor, user=target, station=station)
    session = client.session
    session["recent_reauthentication_at"] = timezone.now().timestamp()
    session.save()
    response = client.post(
        reverse("portal-department-manage", args=(department.pk,)),
        {"action": "grant-station", "user_id": target.pk, "station_id": station.pk},
    )
    assert response.status_code == 403
    assert list(StationAdminAssignment.objects.values()) == before
    assert AuditEvent.objects.count() == audits


@pytest.mark.django_db(transaction=True)
def test_concurrent_cross_department_grants_serialize_on_target_account():
    target = User.objects.create_user("race-target@example.test", "Target", "password")
    scopes = []
    for index in range(2):
        actor = User.objects.create_user(f"race-{index}@example.test", "Actor", "password")
        department = Department.objects.create(
            name=f"Department {index}", short_code=str(index), created_by=actor
        )
        DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
        station = Station.objects.create(department=department, name="Station", short_code="S")
        StationAdminAssignment.objects.create(
            user=target,
            station=station,
            created_by=actor,
            status="REVOKED",
            revoked_at=timezone.now(),
            revoked_by=actor,
        )
        scopes.append((actor, station))
    start = Barrier(2, timeout=15)

    def grant(scope):
        actor, station = scope
        try:
            start.wait()
            grant_station_admin(actor=actor, user=target, station=station)
            return True
        except PermissionDenied:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(grant, scopes))
    assert sorted(results) == [False, False]
    assert StationAdminAssignment.objects.filter(user=target, status="ACTIVE").count() == 0
    assert StationAdminAssignment.objects.filter(user=target, status="REVOKED").count() == 2
    assert AuditEvent.objects.filter(action="authorization.station_admin_granted").count() == 0


def test_historical_station_authority_cannot_be_regranted(admin_scope):
    actor, _, _, _, _, assignment = admin_scope
    revoke_station_admin(actor=actor, assignment=assignment)
    with pytest.raises(PermissionDenied):
        grant_station_admin(actor=actor, user=assignment.user, station=assignment.station)
    assignment.refresh_from_db()
    assert assignment.status == "REVOKED"
    assert assignment.revoked_by == actor


def test_grant_cannot_bypass_station_suspension(admin_scope):
    actor, _, _, _, _, assignment = admin_scope
    suspend_station_admin(actor=actor, assignment=assignment)
    audits = AuditEvent.objects.count()
    with pytest.raises(PermissionDenied):
        grant_station_admin(actor=actor, user=assignment.user, station=assignment.station)
    assert AuditEvent.objects.count() == audits
    assert StationAdminAssignment.objects.filter(user=assignment.user).count() == 1
    reinstate_station_admin(actor=actor, assignment=assignment)
    assignment.refresh_from_db()
    assert assignment.status == "ACTIVE"


@pytest.mark.parametrize("inactive", ["station", "department"])
def test_station_grant_checks_persisted_operational_state(admin_scope, inactive):
    actor, _, department, _, _, assignment = admin_scope
    station = assignment.station
    if inactive == "station":
        Station.objects.filter(pk=station.pk).update(active=False)
    else:
        Department.objects.filter(pk=department.pk).update(status="SUSPENDED")
    audits = AuditEvent.objects.count()
    with pytest.raises(PermissionDenied):
        grant_station_admin(actor=actor, user=assignment.user, station=station)
    assert AuditEvent.objects.count() == audits


@pytest.mark.parametrize("kind", ["department", "station"])
@pytest.mark.parametrize("conflict", ["system", "department", "station", "foreign_suspended"])
def test_reinstatement_rechecks_target_eligibility(admin_scope, kind, conflict):
    actor, second, department, _, membership, assignment = admin_scope
    if kind == "department":
        target = second
        suspend_department_admin(actor=actor, membership=membership)
    else:
        target = assignment.user
        suspend_station_admin(actor=actor, assignment=assignment)
    foreign = Department.objects.create(name="Foreign", short_code="F", created_by=actor)
    if conflict == "system":
        SystemRole.objects.create(user=target)
    elif conflict == "department":
        DepartmentMembership.objects.create(user=target, department=foreign, created_by=actor)
    else:
        station = Station.objects.create(department=foreign, name="Other", short_code="O")
        StationAdminAssignment.objects.create(
            user=target,
            station=station,
            created_by=actor,
            status="SUSPENDED" if conflict == "foreign_suspended" else "ACTIVE",
        )
    audits = AuditEvent.objects.count()
    with pytest.raises(PermissionDenied):
        if kind == "department":
            reinstate_department_admin(actor=actor, membership=membership)
        else:
            reinstate_station_admin(actor=actor, assignment=assignment)
    row = membership if kind == "department" else assignment
    row.refresh_from_db()
    assert row.status == "SUSPENDED"
    assert AuditEvent.objects.count() == audits


@pytest.mark.parametrize("authority", ["department", "station", "pending_system"])
def test_permanent_removal_protects_unrelated_suspended_and_pending_system_authority(
    admin_scope, authority
):
    actor, target, department, _, membership, _ = admin_scope
    if authority == "pending_system":
        target.is_active = False
        target.save(update_fields=("is_active",))
        SystemRole.objects.create(user=target)
    else:
        foreign = Department.objects.create(name="Foreign", short_code="F", created_by=actor)
        if authority == "department":
            DepartmentMembership.objects.create(
                user=target, department=foreign, created_by=actor, status="SUSPENDED"
            )
        else:
            station = Station.objects.create(department=foreign, name="Other", short_code="O")
            StationAdminAssignment.objects.create(
                user=target, station=station, created_by=actor, status="SUSPENDED"
            )
    before = User.objects.filter(pk=target.pk).values().get()
    audits = AuditEvent.objects.count()
    with pytest.raises(PermissionDenied):
        permanently_remove_administrator(
            password="password",
            token=_current_token(_confirmed_device(actor)),
            actor=actor,
            user=target,
            department=department,
        )
    assert User.objects.filter(pk=target.pk).values().get() == before
    membership.refresh_from_db()
    assert membership.status == "ACTIVE"
    assert AuditEvent.objects.exclude(action="authentication.reauthenticated").count() == audits


def test_suspension_invalidates_sessions_and_preserves_credentials(admin_scope, client):
    from django.contrib.auth import authenticate
    from django.test import Client

    from apps.accounts.services import create_setup_token_for_user, pending_mfa_user
    from apps.accounts.tests.test_authentication_integration import _set_pending_mfa

    actor, user, department, _, membership, _ = admin_scope
    device = _confirmed_device(user)
    client.force_login(user)
    pending = Client()
    _set_pending_mfa(pending, user)
    assert pending_mfa_user(pending.session) == user
    suspend_department_admin(actor=actor, membership=membership)
    assert authenticate(username=user.email, password="password") is None
    assert pending_mfa_user(pending.session) is None
    with pytest.raises(ValueError):
        create_setup_token_for_user(user=user, actor=actor)
    with pytest.raises(ValueError):
        suspend_department_admin(actor=actor, membership=membership)
    reinstate_department_admin(actor=actor, membership=membership)
    assert pending_mfa_user(pending.session) is None
    assert client.get(
        reverse("portal-department-manage", args=[department.pk])
    ).wsgi_request.user.is_anonymous
    user.refresh_from_db()
    device.refresh_from_db()
    assert device.confirmed and user.mfa_enabled and user.check_password("password")
    assert not StationAdminAssignment.objects.filter(user=user).exists()
    with pytest.raises(ValueError):
        reinstate_department_admin(actor=actor, membership=membership)


@pytest.mark.parametrize("state", ["pending", "active", "suspended"])
def test_offboard_terminal_and_feedback_release(admin_scope, state):
    from django_otp.plugins.otp_totp.models import TOTPDevice

    from apps.accounts.services import (
        DuplicateEmailError,
        consume_setup_token,
        create_setup_token_for_user,
        validate_new_account_email,
    )
    from apps.feedback.models import FeedbackNotification, FeedbackTicket

    actor, user, department, _, membership, assignment = admin_scope
    if state == "pending":
        raw = provision_department_admin(
            actor=actor, department=department, email="pending@example.test", display_name="New"
        )
        user = User.objects.get(email="pending@example.test")
        membership = DepartmentMembership.objects.get(user=user)
        with pytest.raises(ValueError):
            suspend_department_admin(actor=actor, membership=membership)
    else:
        _confirmed_device(user)
        ticket = FeedbackTicket.objects.create(
            department=department,
            station_id=assignment.station_id,
            installation_id=user.pk,
            count=0,
            size=0,
            subject="retained",
            assignee=user,
            status="IN_PROGRESS",
        )
        job = FeedbackNotification.objects.create(ticket=ticket, recipient=user, due=timezone.now())
    if state == "suspended":
        suspend_department_admin(actor=actor, membership=membership)

    email = user.email
    with pytest.raises(DuplicateEmailError):
        validate_new_account_email(email.upper())
    TOTPDevice.objects.create(user=user, confirmed=False, name="pending")
    permanently_remove_administrator(
        actor=actor,
        user=user,
        department=department,
        password="password",
        token=_current_token(_confirmed_device(actor)),
    )
    user.refresh_from_db()
    assert user.offboarded_at and not user.is_active and not user.has_usable_password()
    assert validate_new_account_email(email.upper()) == email
    assert not TOTPDevice.objects.filter(user=user).exists()
    with pytest.raises(ValueError):
        create_setup_token_for_user(user=user, actor=actor)
    if state == "pending":
        assert not user.setup_tokens.filter(used_at=None).exists()
        user.setup_tokens.update(used_at=None)
        assert consume_setup_token(raw_token=raw, password="other") is None
    else:
        ticket.refresh_from_db()
        job.refresh_from_db()
        assert ticket.subject == "retained" and ticket.status == "OPEN" and ticket.assignee is None
        assert job.state == "suppressed"
    with pytest.raises(ValueError):
        reinstate_department_admin(actor=actor, membership=membership)


@pytest.mark.parametrize("suspended", [False, True])
def test_scope_move_is_atomic_and_preserves_state(admin_scope, suspended):
    from apps.authorization.services import change_station_scope

    actor, _, department, _, _, assignment = admin_scope
    user = assignment.user
    other = Department.objects.create(name="Foreign", short_code="F", created_by=actor)
    foreign = Station.objects.create(department=other, name="Foreign", short_code="F")
    destination = Station.objects.create(
        department=department, name="New", short_code="N", active=False
    )
    if suspended:
        suspend_station_admin(actor=actor, assignment=assignment)
        Station.objects.filter(pk=assignment.station_id).update(active=False)
        with pytest.raises(ValueError):
            reinstate_station_admin(actor=actor, assignment=assignment)
    user.refresh_from_db()
    version = user.security_version
    for invalid in [destination, foreign, assignment.station]:
        with pytest.raises((PermissionDenied, ValueError)):
            change_station_scope(actor=actor, assignment=assignment, station=invalid)
        assert StationAdminAssignment.objects.get(user=user).status == (
            "SUSPENDED" if suspended else "ACTIVE"
        )
    Station.objects.filter(pk=destination.pk).update(active=True)
    change_station_scope(actor=actor, assignment=assignment, station=destination)
    assignment.refresh_from_db()
    user.refresh_from_db()
    assert user.email == "station@example.test"
    assert user.security_version > version and user.is_active != suspended
    assert assignment.status == "REVOKED" and assignment.revoked_by == actor
    replacement = StationAdminAssignment.objects.exclude(status="REVOKED").get(user=user)
    assert replacement.station == destination
    if suspended:
        assert replacement.status == "SUSPENDED" and not list(active_station_ids(user))
        reinstate_station_admin(actor=actor, assignment=replacement)
        user.refresh_from_db()
    assert list(active_station_ids(user)) == [destination.pk]


@pytest.mark.django_db(transaction=True)
def test_mutual_suspension_cannot_orphan_department(admin_scope):
    actor, user, department, first, second, _ = admin_scope
    barrier = Barrier(2, timeout=10)

    def attempt(pair):
        administrator, target = pair
        try:
            barrier.wait()
            suspend_department_admin(actor=administrator, membership=target)
            return True
        except PermissionDenied:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, [(actor, second), (user, first)])) == [False, True]
    assert (
        DepartmentMembership.objects.filter(
            department=department, status="ACTIVE", user__is_active=True
        ).count()
        == 1
    )


def test_email_conflict_consumes_code_and_throttles_replay(admin_scope, settings):
    from apps.accounts.services import DuplicateEmailError, is_throttled
    from apps.authorization.services import change_administrator_email

    actor, user, department, *_ = admin_scope
    settings.AUTH_THROTTLE_MAX_FAILURES = 1
    token = _current_token(_confirmed_device(actor))

    def change(email):
        change_administrator_email(
            actor=actor,
            user=user,
            department=department,
            new_email=email,
            confirm_email=email,
            password="password",
            token=token,
        )

    with pytest.raises(DuplicateEmailError):
        change(actor.email)
    with pytest.raises(ValueError, match="Invalid credentials"):
        change("replacement@example.test")
    assert is_throttled(scope="MFA", account=str(actor.pk), source_ip=None)
    with pytest.raises(ValueError, match="temporarily"):
        change("replacement@example.test")
    user.refresh_from_db()
    assert user.email == "second@example.test" and user.security_version == 0


@pytest.mark.parametrize("self_change", [True, False])
def test_fresh_email_change_and_login_boundary(admin_scope, client, self_change):
    from django.test import Client

    actor, target, department, *_ = admin_scope
    user = actor if self_change else target
    device = _confirmed_device(actor)
    if not self_change:
        _confirmed_device(target)
    existing = Client()
    existing.force_login(user)
    client.force_login(actor)
    session = client.session
    session["recent_reauthentication_at"] = timezone.now().timestamp()
    session.save()
    detail = reverse("portal-administrator-detail", args=[department.pk, user.pk])
    data = {
        "action": "email",
        "new_email": "NEW@Example.test",
        "confirm_email": "new@example.test",
        "password": "password",
    }
    assert client.post(detail, data).status_code == 200
    user.refresh_from_db()
    assert user.security_version == 0
    data["token"] = _current_token(device)
    response = client.post(detail, data)
    assert response.status_code == 302
    user.refresh_from_db()
    assert user.email == "new@example.test" and user.check_password("password") and user.mfa_enabled
    assert existing.get(detail).wsgi_request.user.is_anonymous
    assert client.get(detail).wsgi_request.user.is_anonymous == self_change
    event = AuditEvent.objects.get(action="authorization.administrator_email_changed")
    assert event.target_uuid == user.pk and not event.metadata


@pytest.mark.parametrize("actor_kind", ["system", "station", "foreign", "historical"])
def test_account_changes_deny_unrelated_authority(admin_scope, actor_kind):
    actor, user, department, _, membership, assignment = admin_scope
    if actor_kind == "system":
        SystemRole.objects.create(user=actor)
    elif actor_kind == "station":
        actor = assignment.user
    elif actor_kind == "foreign":
        actor = User.objects.create_user("elsewhere@example.test", "Other", "password")
        other = Department.objects.create(name="Elsewhere", short_code="E", created_by=actor)
        DepartmentMembership.objects.create(user=actor, department=other, created_by=actor)
    else:
        # The former department must not control an identity still in use elsewhere.
        other = Department.objects.create(name="Elsewhere", short_code="E", created_by=actor)
        station = Station.objects.create(department=other, name="Other", short_code="O")
        StationAdminAssignment.objects.create(user=user, station=station, created_by=actor)
        revoke_department_admin(actor=actor, membership=membership)
    with pytest.raises(PermissionDenied):
        permanently_remove_administrator(
            actor=actor,
            user=user,
            department=department,
            password="password",
            token=_current_token(_confirmed_device(actor)),
        )
    user.refresh_from_db()
    assert user.is_active and not user.offboarded_at


@pytest.mark.django_db(transaction=True)
def test_concurrent_email_changes_preserve_losing_account_and_otp(monkeypatch):
    from apps.accounts.services import DuplicateEmailError
    from apps.authorization import services

    attempts = []
    for index in range(2):
        actor = User.objects.create_user(f"admin{index}@example.test", "Actor", "password")
        department = Department.objects.create(
            name=f"Department {index}", short_code=f"D{index}", created_by=actor
        )
        DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
        attempts.append((actor, department, _confirmed_device(actor)))
    barrier = Barrier(2, timeout=15)
    validate = services.validate_new_account_email

    def synchronized_validation(email):
        result = validate(email)
        barrier.wait()
        return result

    monkeypatch.setattr(services, "validate_new_account_email", synchronized_validation)

    def change(attempt):
        actor, department, device = attempt
        try:
            return services.change_administrator_email(
                actor=actor,
                user=actor,
                department=department,
                new_email="shared@example.test",
                confirm_email="shared@example.test",
                password="password",
                token=_current_token(device),
            )
        except DuplicateEmailError:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(change, attempts))
    assert sorted(results) == [False, True]
    for (actor, _, device), won in zip(attempts, results, strict=True):
        original = actor.email
        actor.refresh_from_db()
        device.refresh_from_db()
        assert actor.email == ("shared@example.test" if won else original)
        assert actor.security_version == int(won)
        assert device.last_t >= 0
    assert (
        AuditEvent.objects.filter(action="authorization.administrator_email_changed").count() == 1
    )


def test_suspended_email_change_retains_suspension(admin_scope):
    from apps.authorization.services import change_administrator_email

    actor, user, department, _, membership, _ = admin_scope
    suspend_department_admin(actor=actor, membership=membership)
    change_administrator_email(
        actor=actor,
        user=user,
        department=department,
        new_email="new@example.test",
        confirm_email="NEW@example.test",
        password="password",
        token=_current_token(_confirmed_device(actor)),
    )
    user.refresh_from_db()
    assert user.suspended_at and not user.is_active
    assert user.email == "new@example.test"
    reinstate_department_admin(actor=actor, membership=membership)
    user.refresh_from_db()
    assert user.is_active and user.check_password("password")


def test_session_hash_uses_rotated_keys_but_never_previous_versions(admin_scope, settings):
    user = admin_scope[1]
    user.security_version = 1
    old = user.get_session_auth_hash()
    settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
    settings.SECRET_KEY = "rotated-test-key"
    assert old != user.get_session_auth_hash()
    assert old in user.get_session_auth_fallback_hash()
    user.security_version += 1
    assert old not in user.get_session_auth_fallback_hash()


def test_offboard_password_failures_lock_even_with_valid_otp(admin_scope, settings):
    from apps.accounts.services import is_throttled

    actor, user, department, *_ = admin_scope
    settings.AUTH_THROTTLE_MAX_FAILURES = 1
    device = _confirmed_device(actor)
    for password, reason in [("wrong", "Invalid credentials"), ("password", "temporarily")]:
        with pytest.raises(ValueError, match=reason):
            permanently_remove_administrator(
                actor=actor,
                user=user,
                department=department,
                password=password,
                token=_current_token(device),
            )
    device.refresh_from_db()
    user.refresh_from_db()
    assert device.last_t == -1 and user.is_active
    assert is_throttled(scope="PASSWORD", account=actor.email, source_ip=None)


@pytest.mark.parametrize("confirmation", ["SECOND@example.test", "different@example.test"])
def test_email_confirmation_and_normalized_noop(admin_scope, confirmation):
    from apps.authorization.services import change_administrator_email

    actor, user, department, *_ = admin_scope
    token = _current_token(_confirmed_device(actor))

    def change():
        return change_administrator_email(
            actor=actor,
            user=user,
            department=department,
            new_email=user.email,
            confirm_email=confirmation,
            password="password",
            token=token,
        )

    if confirmation.casefold() == user.email:
        assert change() is False
    else:
        with pytest.raises(ValueError):
            change()
    user.refresh_from_db()
    assert user.security_version == 0
    assert not AuditEvent.objects.filter(
        action="authorization.administrator_email_changed"
    ).exists()


@pytest.mark.parametrize("station", [False, True])
def test_incomplete_suspension_requires_offboarding(admin_scope, station):
    actor, user, department, _, membership, assignment = admin_scope
    row = assignment if station else membership
    user = row.user
    user.set_unusable_password()
    user.is_active = False
    user.suspended_at = timezone.now()
    user.save()
    row.status = "SUSPENDED"
    row.suspended_at = user.suspended_at
    row.suspended_by = actor
    row.save()
    with pytest.raises(ValueError, match="Initial setup"):
        if station:
            reinstate_station_admin(actor=actor, assignment=row)
        else:
            reinstate_department_admin(actor=actor, membership=row)
    user.refresh_from_db()
    assert not user.is_active and user.suspended_at
    permanently_remove_administrator(
        actor=actor,
        user=user,
        department=department,
        password="password",
        token=_current_token(_confirmed_device(actor)),
    )
    user.refresh_from_db()
    row.refresh_from_db()
    assert user.offboarded_at and row.status == "REVOKED"
    assert user.email.startswith("deleted-")
    assert not User.objects.filter(
        email="station@example.test" if station else "second@example.test"
    ).exists()


@pytest.mark.parametrize("station", [False, True])
def test_final_revocation_invalidates_authentication(admin_scope, client, station):
    from django.contrib.auth import authenticate
    from django.test import Client
    from django_otp.plugins.otp_totp.models import TOTPDevice

    from apps.accounts.services import consume_setup_token, pending_mfa_user
    from apps.accounts.tests.test_authentication_integration import _set_pending_mfa
    from apps.authorization.services import provision_station_admin
    from apps.feedback.models import FeedbackTicket
    from apps.file_library.models import TemporaryStationAccess

    actor, user, department, _, membership, assignment = admin_scope
    if station:
        user = assignment.user
    _confirmed_device(user)
    client.force_login(user)
    pending = Client()
    _set_pending_mfa(pending, user)
    assert pending_mfa_user(pending.session) == user
    original_email = user.email
    old_hash = user.get_session_auth_hash()
    if station:
        revoke_station_admin(actor=actor, assignment=assignment)
    else:
        revoke_department_admin(actor=actor, membership=membership)
    user.refresh_from_db()
    assert not user.is_active and not user.offboarded_at
    with pytest.raises(PermissionDenied):
        permanently_remove_administrator(
            actor=actor,
            user=user,
            department=department,
            password="password",
            token=_current_token(_confirmed_device(actor)),
        )
    user.refresh_from_db()
    assert not user.is_active and not user.offboarded_at
    assert user.email == f"revoked-{user.pk.hex}@anonymized.invalid"
    assert user.check_password("password") and user.get_session_auth_hash() != old_hash

    raw = provision_station_admin(
        actor=actor, station=assignment.station, email=original_email.upper(), display_name="New"
    )
    replacement = User.objects.get(email=original_email)
    assert replacement.pk != user.pk and not replacement.is_active
    assert not replacement.has_usable_password() and not replacement.mfa_enabled
    assert not TOTPDevice.objects.filter(user=replacement).exists()
    assert not replacement.department_memberships.exists()
    assert not TemporaryStationAccess.objects.filter(user=replacement).exists()
    assert not FeedbackTicket.objects.filter(assignee=replacement).exists()
    assert consume_setup_token(raw_token=raw, password="fresh") == replacement
    replacement.refresh_from_db()
    assert list(active_station_ids(replacement)) == [assignment.station_id]
    assert authenticate(username=original_email, password="password") is None
    assert authenticate(username=user.email, password="password") is None
    assert pending_mfa_user(pending.session) is None
    assert client.get(
        reverse("portal-department-manage", args=[department.pk])
    ).wsgi_request.user.is_anonymous


def test_revoked_pending_setup_cannot_be_reissued_or_consumed(admin_scope):
    from apps.accounts.services import consume_setup_token, create_setup_token_for_user

    actor, _, department, *_ = admin_scope
    raw = provision_department_admin(
        actor=actor, department=department, email="new@example.test", display_name="New"
    )
    user = User.objects.get(email="new@example.test")
    revoke_department_admin(actor=actor, membership=user.department_memberships.get())
    fresh = provision_department_admin(
        actor=actor, department=department, email=user.email.upper(), display_name="New"
    )
    assert fresh != raw and User.objects.get(email=user.email).pk != user.pk
    assert not user.setup_tokens.filter(used_at=None).exists()
    with pytest.raises(ValueError):
        create_setup_token_for_user(user=user, actor=actor)
    user.setup_tokens.update(used_at=None)
    assert consume_setup_token(raw_token=raw, password="other") is None


def test_reserved_addresses_and_revocation_rollback(admin_scope, monkeypatch):
    from apps.authorization import services

    actor, user, department, _, membership, _ = admin_scope
    reserved = f"revoked-{user.pk.hex}@anonymized.invalid"
    with pytest.raises(ValueError, match="reserved"):
        provision_department_admin(
            actor=actor, department=department, email=reserved.upper(), display_name="Other"
        )
    with pytest.raises(ValueError, match="reserved"):
        services.change_administrator_email(
            actor=actor,
            user=user,
            department=department,
            new_email=reserved,
            confirm_email=reserved,
            password="password",
            token=_current_token(_confirmed_device(actor)),
        )

    def fail(**kwargs):
        raise RuntimeError("audit failure")

    monkeypatch.setattr(services, "record_event", fail)
    with pytest.raises(RuntimeError, match="audit failure"):
        revoke_department_admin(actor=actor, membership=membership)
    user.refresh_from_db()
    membership.refresh_from_db()
    assert membership.status == "ACTIVE" and user.is_active and user.email == "second@example.test"


def test_pending_feedback_stays_with_revoked_identity(admin_scope):
    from apps.accounts.services import consume_setup_token
    from apps.feedback import worker
    from apps.feedback.models import FeedbackNotification, FeedbackTicket

    actor, user, department, _, membership, assignment = admin_scope
    ticket = FeedbackTicket.objects.create(
        department=department,
        station_id=assignment.station_id,
        installation_id=user.pk,
        count=0,
        size=0,
        subject="History",
        assignee=user,
        status="IN_PROGRESS",
    )
    job = FeedbackNotification.objects.create(ticket=ticket, recipient=user, due=timezone.now())
    revoke_department_admin(actor=actor, membership=membership)
    raw = provision_department_admin(
        actor=actor, department=department, email=user.email, display_name="New"
    )

    replacement = consume_setup_token(raw_token=raw, password="fresh")
    assert replacement.pk != user.pk
    job.refresh_from_db()
    assert job.state == "suppressed"
    # Simulate a pending job restored from before revocation. Delivery rechecks the UUID.
    FeedbackNotification.objects.filter(pk=job.pk).update(state="pending", error="")
    assert worker.deliver()
    job.refresh_from_db()
    ticket.refresh_from_db()
    assert job.state == "suppressed" and job.recipient_id == user.pk
    assert ticket.assignee_id is None
    # Even a legacy active account in the reserved namespace cannot receive mail.
    User.objects.filter(pk=replacement.pk).update(email="legacy@anonymized.invalid")
    legacy = FeedbackNotification.objects.create(
        ticket=ticket, recipient=replacement, due=timezone.now()
    )
    assert worker.deliver()
    legacy.refresh_from_db()
    assert legacy.state == "suppressed"


def test_offboard_audit_failure_preserves_address_and_authority(admin_scope, monkeypatch):
    from apps.authorization import services

    actor, user, department, _, membership, _ = admin_scope

    def fail(**kwargs):
        raise RuntimeError("audit failure")

    monkeypatch.setattr(services, "record_event", fail)
    with pytest.raises(RuntimeError, match="audit failure"):
        permanently_remove_administrator(
            actor=actor,
            user=user,
            department=department,
            password="password",
            token=_current_token(_confirmed_device(actor)),
        )
    user.refresh_from_db()
    membership.refresh_from_db()
    assert membership.status == "ACTIVE" and user.is_active and not user.offboarded_at
    assert user.email == "second@example.test"


def test_conflicting_legacy_placeholder_aborts_revocation(admin_scope):
    actor, user, _, _, membership, assignment = admin_scope
    conflict = f"revoked-{user.pk.hex}@anonymized.invalid"
    User.objects.filter(pk=assignment.user_id).update(email=conflict)
    with pytest.raises(ValueError, match=f"{user.pk}: conflicting retired account address"):
        revoke_department_admin(actor=actor, membership=membership)
    user.refresh_from_db()
    membership.refresh_from_db()
    assert user.is_active and user.email == "second@example.test"
    assert membership.status == "ACTIVE"
    assert User.objects.get(email=conflict).pk == assignment.user_id


def test_station_revocation_requires_matching_provenance(admin_scope):
    from django.db import IntegrityError, transaction

    actor, _, _, _, _, assignment = admin_scope
    rows = StationAdminAssignment.objects.filter(pk=assignment.pk)
    reason = "legacy_redundant_department_scope"
    revoked = {"status": "REVOKED", "revoked_at": timezone.now()}
    for invalid in (
        {"revocation_reason": reason},
        {"status": "SUSPENDED", "revocation_reason": reason},
        revoked,
        {"status": "REVOKED", "revocation_reason": reason},
        {**revoked, "revocation_reason": "unknown"},
        {**revoked, "revoked_by": actor, "revocation_reason": reason},
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            rows.update(**invalid)
    assert rows.update(**revoked, revoked_by=actor) == 1
