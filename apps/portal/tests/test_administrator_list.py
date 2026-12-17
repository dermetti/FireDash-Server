# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Current-authority Administrator Accounts list regressions."""

from datetime import timedelta
from time import time

import pytest
from django.contrib.auth import authenticate
from django.urls import reverse
from django.utils import timezone
from pytest_django.asserts import assertContains, assertNotContains

from apps.accounts.models import AccountSetupToken, User
from apps.accounts.services import consume_setup_token, create_setup_token_for_user
from apps.authorization.models import DepartmentMembership, StationAdminAssignment
from apps.authorization.scopes import active_department_ids, active_station_ids
from apps.authorization.services import provision_department_admin, provision_station_admin
from apps.organizations.models import Department, Station

ONLY_ACTIVE_ADMIN_EXPLANATION = (
    "The only active Department Administrator cannot be suspended or offboarded."
)


@pytest.fixture
def administrator_list_scope(db):
    admin = User.objects.create_user("fhh@example.test", "FHH Admin", "password")
    station_admin = User.objects.create_user("olli@example.test", "olli", "password")
    historical = User.objects.create_user("history@example.test", "History", "password")
    department = Department.objects.create(name="Hamburg", short_code="FHH", created_by=admin)
    DepartmentMembership.objects.create(user=admin, department=department, created_by=admin)
    stations = {
        code: Station.objects.create(department=department, name=f"Station {code}", short_code=code)
        for code in ("F25", "F2921", "F3000", "F4000", "F5000")
    }
    StationAdminAssignment.objects.create(
        user=station_admin, station=stations["F2921"], created_by=admin
    )
    now = timezone.now()
    StationAdminAssignment.objects.create(
        user=historical,
        station=stations["F4000"],
        status=StationAdminAssignment.Status.SUSPENDED,
        created_by=admin,
        suspended_at=now,
        suspended_by=admin,
    )
    StationAdminAssignment.objects.create(
        user=historical,
        station=stations["F5000"],
        status=StationAdminAssignment.Status.REVOKED,
        created_by=admin,
        revoked_at=now,
        revoked_by=admin,
    )
    return admin, station_admin, historical, department, stations


def _list_response(client, admin, department, **params):
    client.force_login(admin)
    return client.get(reverse("portal-department-manage", args=(department.id,)), params)


@pytest.mark.django_db
def test_department_admin_list_is_one_sparse_current_authority_row(
    client, administrator_list_scope
):
    admin, _, _, department, stations = administrator_list_scope
    now = timezone.now()
    StationAdminAssignment.objects.create(user=admin, station=stations["F2921"], created_by=admin)
    StationAdminAssignment.objects.create(
        user=admin,
        station=stations["F3000"],
        status=StationAdminAssignment.Status.SUSPENDED,
        created_by=admin,
        suspended_at=now,
        suspended_by=admin,
    )
    StationAdminAssignment.objects.create(
        user=admin,
        station=stations["F4000"],
        status=StationAdminAssignment.Status.REVOKED,
        created_by=admin,
        revoked_at=now,
        revoked_by=admin,
    )

    response = _list_response(client, admin, department)
    assert response.status_code == 200
    rows = [row for row in response.context["administrators"] if row.administrator == admin]
    assert len(rows) == 1
    assert rows[0].scope == "Department"
    assert rows[0].lifecycle == DepartmentMembership.Status.ACTIVE
    assert rows[0].station_assignment is None

    # Other current station administrators remain visible in their own compact
    # rows; this assertion is about the Department Administrator's one row.


@pytest.mark.django_db
def test_station_admin_only_row_uses_current_short_code_and_omits_historical_users(
    client, administrator_list_scope
):
    admin, station_admin, historical, department, _ = administrator_list_scope
    response = _list_response(client, admin, department)
    rows = {row.administrator: row for row in response.context["administrators"]}

    assert rows[station_admin].scope == "Station"
    assert rows[station_admin].station_assignment.station.short_code == "F2921"
    assert rows[station_admin].lifecycle == StationAdminAssignment.Status.ACTIVE
    assert historical not in rows


@pytest.mark.django_db
def test_multiple_current_station_scopes_are_compact_deterministic_and_not_duplicated(
    client, administrator_list_scope
):
    admin, station_admin, _, department, stations = administrator_list_scope
    StationAdminAssignment.objects.create(
        user=station_admin, station=stations["F25"], created_by=admin
    )

    response = _list_response(client, admin, department)
    rows = [row for row in response.context["administrators"] if row.administrator == station_admin]
    assert len(rows) == 1
    assert rows[0].scope == "Station"
    assert response.context["total_count"] == 2


@pytest.mark.django_db
def test_scope_filter_uses_current_scope_and_department_overrides_station_scope(
    client, administrator_list_scope
):
    admin, station_admin, _, department, stations = administrator_list_scope
    StationAdminAssignment.objects.create(user=admin, station=stations["F2921"], created_by=admin)

    department_response = _list_response(client, admin, department, scope="department")
    assert [row.administrator for row in department_response.context["administrators"]] == [admin]

    station_response = _list_response(client, admin, department, scope="station", station="F2921")
    assert [row.administrator for row in station_response.context["administrators"]] == [
        station_admin
    ]


@pytest.mark.django_db
def test_administrator_detail_rejects_inconsistent_historical_station_authority(
    client, administrator_list_scope
):
    admin, _, historical, department, _ = administrator_list_scope
    client.force_login(admin)
    response = client.get(
        reverse("portal-administrator-detail", args=(department.id, historical.id))
    )
    assert response.status_code == 404
    assert historical.email.encode() not in response.content


@pytest.mark.django_db
def test_only_effective_administrator_has_protection_in_list_and_detail(
    client, administrator_list_scope
):
    admin, _, _, department, _ = administrator_list_scope
    raw_token = provision_department_admin(
        actor=admin, department=department, email="pending@example.test", display_name="Pending"
    )
    pending = User.objects.get(email="pending@example.test")
    list_url = reverse("portal-department-manage", args=(department.id,))
    protected_url = reverse("portal-administrator-detail", args=(department.id, admin.id))
    pending_url = reverse("portal-administrator-detail", args=(department.id, pending.id))
    client.force_login(admin)

    responses = (
        client.get(list_url, {"q": admin.email}),
        client.get(list_url, {"q": admin.email}, HTTP_HX_REQUEST="true"),
        client.get(protected_url),
    )
    for response in responses:
        assertContains(response, "Only active admin", count=1)
        assertContains(response, ONLY_ACTIVE_ADMIN_EXPLANATION, count=1)
        for action in ("suspend", "revoke", "permanent-remove"):
            assertNotContains(response, f'name="action" value="{action}"')

    pending_list = client.get(list_url, {"q": pending.email})
    pending_detail = client.get(pending_url)
    consume_setup_token(raw_token=raw_token, password="new-password")
    eligible_list = client.get(list_url, {"q": admin.email})
    eligible_detail = client.get(protected_url)
    for response in (pending_list, pending_detail, eligible_list, eligible_detail):
        assertNotContains(response, ONLY_ACTIVE_ADMIN_EXPLANATION)
        assertNotContains(response, 'name="action" value="suspend"')
        assertNotContains(response, 'name="action" value="revoke"')
        assertNotContains(response, 'name="action" value="permanent-remove"')
    assertContains(pending_detail, 'name="action" value="offboard"')
    assertNotContains(eligible_detail, 'name="action" value="offboard"')
    assertContains(eligible_detail, 'name="action" value="email"')


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["suspend", "revoke", "permanent-remove"])
def test_direct_lifecycle_posts_cannot_remove_the_only_effective_administrator(
    client, administrator_list_scope, action
):
    admin, _, _, department, _ = administrator_list_scope
    membership = DepartmentMembership.objects.get(user=admin, department=department)
    url = reverse("portal-administrator-detail", args=(department.id, admin.id))
    data = {"action": action, "membership_id": membership.id, "confirmation": "REMOVE"}
    client.force_login(admin)

    redirect = client.post(url, data)
    if action == "suspend":
        assert redirect.status_code == 302
        assert redirect["Location"].startswith(reverse("accounts-reauthenticate"))
    else:
        assert redirect.status_code == 403
    session = client.session
    session["recent_reauthentication_at"] = time()
    session.save()

    response = client.post(url, data)
    if action == "suspend":
        assertContains(response, "You cannot suspend or offboard yourself.")
        assertNotContains(response, f'name="action" value="{action}"')
    else:
        assert response.status_code == 403
    membership.refresh_from_db()
    admin.refresh_from_db()
    assert membership.status == DepartmentMembership.Status.ACTIVE
    assert admin.is_active
    assert admin.email == "fhh@example.test"


@pytest.mark.django_db
@pytest.mark.parametrize("station_scope", [False, True])
def test_pending_administrator_is_visible_scoped_and_cannot_authenticate(
    client, administrator_list_scope, station_scope
):
    admin, _, _, department, stations = administrator_list_scope
    email = "pending@example.test"
    raw_token = (
        provision_station_admin(
            actor=admin, station=stations["F2921"], email=email, display_name="Pending"
        )
        if station_scope
        else provision_department_admin(
            actor=admin, department=department, email=email, display_name="Pending"
        )
    )
    user = User.objects.get(email=email)
    assert not user.is_active and not user.has_usable_password()
    assert authenticate(email=email, password="password") is None
    assert not list(active_department_ids(user))
    assert not list(active_station_ids(user))

    scope = "station" if station_scope else "department"
    response = _list_response(client, admin, department, q="pending", scope=scope)
    assert response.context["total_count"] == 1
    row = response.context["administrators"][0]
    assert row.administrator == user
    assert row.scope == ("Station" if station_scope else "Department")
    assert row.lifecycle == "PENDING_SETUP"
    wrong_scope = "department" if station_scope else "station"
    assert (
        _list_response(client, admin, department, q="pending", scope=wrong_scope).context[
            "total_count"
        ]
        == 0
    )

    other = Department.objects.create(name="Other", short_code="OTHER", created_by=admin)
    other_admin = User.objects.create_user("other@example.test", "Other", "password")
    DepartmentMembership.objects.create(user=other_admin, department=other, created_by=admin)
    assert _list_response(client, other_admin, other, q="pending").context["total_count"] == 0
    client.force_login(user)
    denied = client.get(reverse("portal-department-manage", args=(department.id,)))
    assert denied.status_code == 302
    assert denied.wsgi_request.user.is_anonymous

    # Only completing the existing setup flow activates the account and changes
    # the list's lifecycle label. Listing the account never grants authority.
    assert consume_setup_token(raw_token=raw_token, password="new-password") == user
    assert authenticate(email=email, password="new-password") == user
    response = _list_response(client, admin, department, q="pending", scope=scope)
    assert response.context["administrators"][0].lifecycle == "ACTIVE"


@pytest.mark.django_db
@pytest.mark.parametrize("station_scope", [False, True])
def test_pending_list_requires_unconsumed_setup_but_keeps_expired_pending_accounts(
    client, administrator_list_scope, station_scope
):
    admin, _, _, department, stations = administrator_list_scope
    if station_scope:
        provision_station_admin(
            actor=admin,
            station=stations["F2921"],
            email="pending@example.test",
            display_name="Pending",
        )
    else:
        provision_department_admin(
            actor=admin, department=department, email="pending@example.test", display_name="Pending"
        )
    user = User.objects.get(email="pending@example.test")
    token = AccountSetupToken.objects.get(user=user)
    token.expires_at = timezone.now() - timedelta(hours=1)
    token.save(update_fields=("expires_at",))
    assert _list_response(client, admin, department, q="pending").context["total_count"] == 1
    token.used_at = timezone.now()
    token.save(update_fields=("used_at",))
    assert _list_response(client, admin, department, q="pending").context["total_count"] == 0
    token.delete()
    assert _list_response(client, admin, department, q="pending").context["total_count"] == 0


@pytest.mark.django_db
def test_pending_administrators_participate_in_pagination_without_duplicate_rows(
    client, administrator_list_scope
):
    admin, _, _, department, _ = administrator_list_scope
    for index in range(98):
        user = User.objects.create_user(f"page{index:03}@example.test", "Page", "password")
        DepartmentMembership.objects.create(user=user, department=department, created_by=admin)
    provision_department_admin(
        actor=admin, department=department, email="zzpending@example.test", display_name="Pending"
    )
    pending = User.objects.get(email="zzpending@example.test")
    create_setup_token_for_user(user=pending, actor=admin)
    first = _list_response(client, admin, department)
    assert first.context["total_count"] == 101
    assert len(first.context["administrators"]) == 100
    second = _list_response(client, admin, department, page=2)
    assert second.context["page"].paginator.num_pages == 2
    assert [row.administrator for row in second.context["administrators"]] == [pending]


def test_administrator_filters_and_constant_queries(client, administrator_list_scope):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.authorization.services import suspend_station_admin

    admin, station_admin, _, department, stations = administrator_list_scope
    assignment = StationAdminAssignment.objects.get(user=station_admin)
    suspend_station_admin(actor=admin, assignment=assignment)
    client.force_login(admin)
    url = reverse("portal-department-manage", args=[department.pk])
    assert (
        client.get(
            url, {"scope": "station", "station": "station F29", "status": "suspended"}
        ).context["total_count"]
        == 1
    )
    assert client.get(url, {"scope": "station", "station": "f25"}).context["total_count"] == 0
    assert (
        client.get(url, {"scope": "department", "station": "f25", "status": "active"}).context[
            "total_count"
        ]
        == 1
    )
    assert client.get(url, {"status": "active", "scope": "station"}).context["total_count"] == 0
    with CaptureQueriesContext(connection) as small:
        assert len(client.get(url).context["administrators"]) == 2
    for index in range(98):
        user = User.objects.create_user(f"more{index}@example.test", "More")
        StationAdminAssignment.objects.create(user=user, station=stations["F25"], created_by=admin)
    with CaptureQueriesContext(connection) as large:
        assert len(client.get(url).context["administrators"]) == 100
    assert len(large) <= len(small)


def test_offboard_history_is_read_only(client, administrator_list_scope):
    from apps.accounts.tests.test_authentication_integration import (
        _confirmed_device,
        _current_token,
    )

    actor, user, _, department, _ = administrator_list_scope
    client.force_login(actor)
    url = reverse("portal-administrator-detail", args=[department.pk, user.pk])
    assertContains(client.get(url), "Change scope")
    assert client.post(url, {"action": "offboard"}).status_code == 200
    response = client.post(
        url,
        {
            "action": "offboard",
            "password": "password",
            "token": _current_token(_confirmed_device(actor)),
        },
    )
    assert response.status_code == 302
    assert (
        _list_response(client, actor, department, status="deactivated").context["total_count"] == 1
    )
    assert _list_response(client, actor, department, status="all").context["total_count"] == 2
    assert _list_response(client, actor, department).context["total_count"] == 1
    detail = client.get(url)
    assertContains(detail, "Deactivated")
    assertNotContains(detail, user.email)
    assertNotContains(detail, 'name="action"')
    assert client.post(url, {"action": "reinstate"}).status_code == 403


def test_historical_only_account_in_another_department_is_private(client, administrator_list_scope):
    actor, _, former, department, _ = administrator_list_scope
    StationAdminAssignment.objects.filter(user=former, status="SUSPENDED").update(
        status="REVOKED", revoked_by=actor, revoked_at=timezone.now()
    )
    other = Department.objects.create(name="Other", short_code="OTH", created_by=actor)
    DepartmentMembership.objects.create(user=former, department=other, created_by=actor)
    response = _list_response(client, actor, department, status="all", q=former.email)
    assert response.context["total_count"] == 0
    url = reverse("portal-administrator-detail", args=[department.pk, former.pk])
    assert client.get(url).status_code == 404
    assert client.post(url, {"action": "offboard"}).status_code == 404


def test_suspended_incomplete_setup_guidance(client, administrator_list_scope):
    actor, _, user, department, _ = administrator_list_scope
    user.is_active = False
    user.suspended_at = timezone.now()
    user.set_unusable_password()
    user.save()
    assertContains(_list_response(client, actor, department, status="suspended"), user.email)
    response = client.get(reverse("portal-administrator-detail", args=[department.pk, user.pk]))
    assertContains(response, "Initial setup was never completed")
    assertContains(response, 'name="action" value="offboard"')
    assertNotContains(response, 'name="action" value="reinstate"')
    assertNotContains(response, 'name="action" value="email"')
