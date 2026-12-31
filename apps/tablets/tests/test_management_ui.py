# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Tablet management and adoption workflow tests (PostgreSQL-backed)."""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.assignments.models import TabletVehicleAssignment
from apps.audit.models import AuditEvent
from apps.audit.services import record_event
from apps.authorization.models import DepartmentMembership, StationAdminAssignment
from apps.organizations.models import Department, Station, Vehicle
from apps.publications.models import DatasetKeyGrant, DatasetPublication, DatasetScopeState
from apps.tablets.history import installation_history
from apps.tablets.models import (
    AdoptionInvitation,
    AppInstallation,
    InstallationVersionChange,
    Tablet,
)
from apps.tablets.queries import tablet_adoption_ready, tablet_status_counts
from apps.tablets.services import create_adoption_invitation, mark_tablet_lost


@pytest.fixture
def tablet_ui_scope(db):
    admin = User.objects.create_user("admin@example.test", "Admin", "safe-password")
    station_admin = User.objects.create_user("station@example.test", "Station", "safe-password")
    other_admin = User.objects.create_user("other@example.test", "Other", "safe-password")
    department = Department.objects.create(name="Alpha", short_code="ALP", created_by=admin)
    other_department = Department.objects.create(name="Bravo", short_code="BRV", created_by=admin)
    DepartmentMembership.objects.create(user=admin, department=department, created_by=admin)
    DepartmentMembership.objects.create(
        user=other_admin, department=other_department, created_by=admin
    )
    station = Station.objects.create(department=department, name="Station A", short_code="STA")
    other_station = Station.objects.create(
        department=department, name="Station B", short_code="STB"
    )
    vehicle = Vehicle.objects.create(
        department=department, station=station, display_name="Engine 1"
    )
    other_vehicle = Vehicle.objects.create(
        department=other_department,
        station=Station.objects.create(
            department=other_department, name="Bravo Station", short_code="BST"
        ),
        display_name="Bravo Engine",
    )
    StationAdminAssignment.objects.create(user=station_admin, station=station, created_by=admin)
    return SimpleNamespace(
        admin=admin,
        station_admin=station_admin,
        other_admin=other_admin,
        department=department,
        other_department=other_department,
        station=station,
        other_station=other_station,
        vehicle=vehicle,
        other_vehicle=other_vehicle,
    )


def _login_with_reauth(client, user):
    client.force_login(user)
    session = client.session
    session["recent_reauthentication_at"] = timezone.now().timestamp()
    session.save()


def _pending_tablet(department, **kwargs):
    values = {"display_name": "Command iPad", **kwargs}
    return Tablet.objects.create(department=department, **values)


def _assign(tablet, vehicle, actor):
    return TabletVehicleAssignment.objects.create(
        tablet=tablet, vehicle=vehicle, valid_from=timezone.now(), created_by=actor
    )


# --- query / status ---------------------------------------------------------


@pytest.mark.django_db
def test_tablet_status_counts_are_department_scoped(tablet_ui_scope):
    scope = tablet_ui_scope
    _pending_tablet(scope.department, status=Tablet.Status.INACTIVE, display_name="One")
    _pending_tablet(scope.department, status=Tablet.Status.ACTIVE, display_name="Two")
    _pending_tablet(scope.department, status=Tablet.Status.LOST, display_name="Three")
    _pending_tablet(scope.department, status=Tablet.Status.RETIRED, display_name="Four")
    _pending_tablet(scope.other_department, status=Tablet.Status.ACTIVE)

    counts = tablet_status_counts(Tablet.objects.filter(department=scope.department))
    assert counts == {
        "total": 4,
        "operational": 3,
        "active": 1,
        "inactive": 1,
        "lost": 1,
        "retired": 1,
    }


@pytest.mark.django_db
def test_tablet_adoption_ready_requires_open_vehicle(tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    assert tablet_adoption_ready(tablet) is False
    _assign(tablet, scope.vehicle, scope.admin)
    assert tablet_adoption_ready(tablet) is True


# --- permissions ------------------------------------------------------------


@pytest.mark.django_db
def test_department_admin_can_view_tablet_pages(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    client.force_login(scope.admin)

    assert client.get(reverse("tablet-list", args=(scope.department.id,))).status_code == 200
    assert (
        client.get(reverse("tablet-detail", args=(scope.department.id, tablet.id))).status_code
        == 200
    )
    assert (
        client.get(reverse("tablet-status-summary", args=(scope.department.id,))).status_code == 200
    )


@pytest.mark.django_db
def test_station_admin_cannot_access_unassigned_tablet(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    client.force_login(scope.station_admin)

    args = (scope.department.id, tablet.id)
    assert client.get(reverse("tablet-detail", args=args)).status_code == 404
    assign_url = reverse("tablet-assign", args=args)
    assert client.get(assign_url).status_code == 404
    assert client.post(assign_url, {"vehicle_id": scope.vehicle.id}).status_code == 404
    assert not tablet.vehicle_assignments.exists()


@pytest.mark.django_db
def test_other_department_admin_is_denied(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.other_department)
    client.force_login(scope.admin)

    assert client.get(reverse("tablet-list", args=(scope.other_department.id,))).status_code == 404
    assert (
        client.get(
            reverse("tablet-detail", args=(scope.other_department.id, tablet.id))
        ).status_code
        == 404
    )


@pytest.mark.django_db
def test_unauthenticated_is_redirected(client, tablet_ui_scope):
    scope = tablet_ui_scope
    url = reverse("tablet-list", args=(scope.department.id,))
    response = client.get(url)
    assert response.status_code == 302
    assert "/accounts/" in response.url


# --- create tablet ----------------------------------------------------------


@pytest.mark.django_db
def test_create_tablet_via_service_requires_department_admin(client, tablet_ui_scope):
    scope = tablet_ui_scope
    _login_with_reauth(client, scope.admin)
    response = client.post(
        reverse("tablet-create", args=(scope.department.id,)),
        {"display_name": "Command iPad", "asset_number": "TAB-1"},
    )
    assert response.status_code == 302
    assert Tablet.objects.filter(display_name="Command iPad", department=scope.department).exists()


@pytest.mark.django_db
def test_create_tablet_requires_display_name(client, tablet_ui_scope):
    scope = tablet_ui_scope
    client.force_login(scope.admin)
    assert (
        client.get(
            reverse("tablet-create", args=(scope.department.id,)), HTTP_HX_REQUEST="true"
        ).status_code
        == 200
    )
    response = client.post(
        reverse("tablet-create", args=(scope.department.id,)),
        {"display_name": "  ", "asset_number": ""},
    )
    assert response.status_code == 200
    assert Tablet.objects.count() == 0


# --- vehicle assignment -----------------------------------------------------


@pytest.mark.django_db
def test_assign_vehicle_same_department(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    client.force_login(scope.admin)
    response = client.post(
        reverse("tablet-assign", args=(scope.department.id, tablet.id)),
        {"vehicle_id": str(scope.vehicle.id)},
    )
    assert response.status_code == 302
    assignment = tablet.vehicle_assignments.get(vehicle=scope.vehicle, ended_at__isnull=True)
    assert AuditEvent.objects.filter(
        action="tablet.vehicle_assigned",
        target_type="tablet_vehicle_assignment",
        target_uuid=assignment.pk,
    ).exists()


@pytest.mark.django_db
def test_assign_vehicle_cross_department_rejected(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    client.force_login(scope.admin)
    response = client.post(
        reverse("tablet-assign", args=(scope.department.id, tablet.id)),
        {"vehicle_id": str(scope.other_vehicle.id)},
    )
    assert response.status_code == 200
    assert not tablet.vehicle_assignments.exists()


# --- list / filter ----------------------------------------------------------


@pytest.mark.django_db
def test_tablet_list_filters(client, tablet_ui_scope):
    scope = tablet_ui_scope
    active = _pending_tablet(scope.department, status=Tablet.Status.ACTIVE, asset_number="CMD-01")
    _pending_tablet(scope.department, status=Tablet.Status.INACTIVE, display_name="Reserve")
    client.force_login(scope.admin)

    response = client.get(
        reverse("tablet-list", args=(scope.department.id,)), {"search": "CMD", "status": "ACTIVE"}
    )
    assert list(response.context["tablets"]) == [active]


@pytest.mark.django_db
@pytest.mark.parametrize("htmx", [False, True])
def test_station_tablet_list_applies_scope_before_filters(client, tablet_ui_scope, htmx):
    scope = tablet_ui_scope
    own = _pending_tablet(scope.department, display_name="Station tablet")
    lost = _pending_tablet(scope.department, display_name="Lost tablet", status=Tablet.Status.LOST)
    other = _pending_tablet(scope.department, display_name="Other station tablet")
    future = _pending_tablet(scope.department, display_name="Future tablet")
    nonoperational = _pending_tablet(scope.department, display_name="Nonoperational tablet")
    _pending_tablet(scope.department, display_name="Unassigned tablet")
    foreign = _pending_tablet(scope.other_department)
    other_station_vehicle = Vehicle.objects.create(
        department=scope.department, station=scope.other_station, display_name="Other engine"
    )
    inactive_vehicle = Vehicle.objects.create(
        department=scope.department, station=scope.station, display_name="Inactive", active=False
    )
    own_assignment = _assign(own, scope.vehicle, scope.admin)
    own_assignment.valid_until = timezone.now() + timedelta(days=1)
    own_assignment.save(update_fields=("valid_until",))
    _assign(lost, scope.vehicle, scope.admin)
    _assign(other, other_station_vehicle, scope.admin)
    _assign(foreign, scope.other_vehicle, scope.admin)
    _assign(nonoperational, inactive_vehicle, scope.admin)
    future_assignment = _assign(future, scope.vehicle, scope.admin)
    future_assignment.valid_from = timezone.now() + timedelta(days=1)
    future_assignment.save(update_fields=("valid_from",))
    client.force_login(scope.station_admin)
    url = reverse("tablet-list", args=(scope.department.id,))
    headers = {"HX-Request": "true"} if htmx else {}
    response = client.get(url, headers=headers)
    assert response.status_code == 200
    assert list(response.context["tablets"]) == [own]
    assert response.context["total_count"] == 2
    assert response.context["vehicle_options"] == [
        (str(scope.vehicle.id), scope.vehicle.display_name)
    ]
    assert response.context["station_context"] == scope.station
    summary = client.get(
        reverse("tablet-status-summary", args=(scope.department.id,)), headers=headers
    )
    assert summary.context["counts"] == {
        "total": 2,
        "operational": 2,
        "active": 0,
        "inactive": 1,
        "lost": 1,
        "retired": 0,
    }
    if not htmx:
        assert response.context["counts"] == summary.context["counts"]
    response = client.get(
        url,
        {
            "station": scope.other_station.id,
            "assignment": "unassigned",
            "vehicle": scope.vehicle.id,
        },
        headers=headers,
    )
    assert list(response.context["tablets"]) == [own]
    for filters in (
        {"search": other.display_name},
        {"vehicle": other_station_vehicle.id},
        {"vehicle": scope.other_vehicle.id},
        {"vehicle": "bad-id"},
    ):
        response = client.get(url, filters, headers=headers)
        assert response.status_code == 200
        assert not response.context["tablets"]

    for inaccessible in (other, foreign, future, nonoperational):
        args = (inaccessible.department_id, inaccessible.id)
        assert client.get(reverse("tablet-detail", args=args), headers=headers).status_code == 404
        assert client.get(reverse("tablet-assign", args=args), headers=headers).status_code == 404
        assert (
            client.post(
                reverse("tablet-assign", args=args),
                {"vehicle_id": scope.vehicle.id},
                headers=headers,
            ).status_code
            == 404
        )
    assert (
        client.get(reverse("tablet-detail", args=(scope.department.id, foreign.id))).status_code
        == 404
    )


# --- detail / secret exposure ----------------------------------------------


def _adopted_installation(tablet, credential_hash="f" * 64, fingerprint="b" * 64):
    now = timezone.now()
    return AppInstallation.objects.create(
        tablet=tablet,
        installation_uuid=uuid.uuid4(),
        credential_hash=credential_hash,
        app_version="9.9.9",
        adopted_app_version="9.9.9",
        app_version_seen_at=now,
        hpke_public_key=b"public",
        hpke_ciphersuite="DHKEM(P-256, HKDF-SHA256)",
        hpke_key_fingerprint=fingerprint,
        hpke_key_verified_at=now,
        adopted_at=now,
        authorization_valid_until=now + timedelta(days=7),
    )


def test_installation_history_pagination_and_scope(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department, status=Tablet.Status.ACTIVE)
    _assign(tablet, scope.vehicle, scope.admin)
    installation = _adopted_installation(tablet)
    installation.app_build = 1234
    installation.save(update_fields=["app_build"])
    other = _adopted_installation(_pending_tablet(scope.department, display_name="Other iPad"))
    now = timezone.now()
    InstallationVersionChange.objects.bulk_create(
        [
            InstallationVersionChange(
                id=uuid.UUID(int=i),
                installation=installation if i <= 11 else other,
                detected_at=now,
                previous_version=f"1.0.{i - 1}",
                new_version=f"1.0.{i}",
            )
            for i in range(1, 13)
        ]
    )
    for action, department, target in (
        ("tablet.became_stale", scope.department, installation),
        ("tablet.stale_auto_recovered", scope.department, installation),
        ("tablet.self_refreshed", scope.department, installation),
        ("tablet.installation_revoked", scope.other_department, installation),
        ("tablet.installation_revoked", scope.department, other),
    ):
        record_event(
            action=action,
            department=department,
            target_type="app_installation",
            target_uuid=target.id,
            metadata={"private": "hidden-detail"},
        )
    for department, target_type, target in (
        (scope.other_department, "tablet", tablet),
        (scope.department, "tablet", other.tablet),
        (scope.department, "app_installation", tablet),
    ):
        record_event(
            action="tablet.lost",
            department=department,
            target_type=target_type,
            target_uuid=target.pk,
        )
    record_event(
        action="tablet.installation_revoked",
        department=scope.department,
        target_type="tablet",
        target_uuid=installation.pk,
    )
    with CaptureQueriesContext(connection) as queries:
        page = installation_history(tablet, None)
    assert len(queries) == 2
    assert len(page) == 10
    assert [label for _, label in page][:2] == [
        "Installation recovered",
        "Installation became stale",
    ]
    url = reverse("tablet-detail", args=(scope.department.pk, tablet.pk))
    headers = {"HX-Request": "true", "HX-Target": "installation-history"}
    client.force_login(scope.admin)
    first = client.get(url, {"history_page": "bad"})
    assert first.context["history"].number == 1
    assert b"9.9.9 (Build 1234)" in first.content
    assert b"hidden-detail" not in first.content
    assert b'href="?history_page=2"' in first.content
    assert first.context["history"][-1][1] == "New app version detected · 1.0.3 → 1.0.4"
    params = {"history_page": 2, "installation": str(other.id)}
    partial = client.get(url, params, headers=headers)
    full = client.get(url, params)
    assert partial.status_code == full.status_code == 200
    assert b"Current installation" in full.content
    assert b"Current installation" not in partial.content
    assert partial.content.strip() in full.content
    assert [label for _, label in partial.context["history"]] == [
        f"New app version detected · 1.0.{i - 1} → 1.0.{i}" for i in (3, 2, 1)
    ]
    assert str(installation.pk).encode() not in partial.content
    client.force_login(scope.station_admin)
    station = client.get(url, params)
    assert station.status_code == 200
    assert b"installation-history" not in station.content
    assert b"New app version detected" not in station.content
    assert client.get(url, params, headers=headers).status_code == 403
    client.force_login(scope.other_admin)
    for department in (scope.department, scope.other_department):
        path = reverse("tablet-detail", args=(department.pk, tablet.pk))
        assert client.get(path, params, headers=headers).status_code == 404

    # Wrong department, target type or installation must not suppress the fallback.
    mark_tablet_lost(actor=scope.admin, tablet=tablet)
    installation.refresh_from_db()
    with CaptureQueriesContext(connection) as queries:
        page = installation_history(tablet, None)
    assert len(queries) == 2
    assert page.paginator.count == 15
    assert page[0][1] == "Tablet marked as lost"
    assert page[1] == (installation.revoked_at, "Installation revoked")
    assert installation_history(tablet, "2")[0][1] == "New app version detected · 1.0.4 → 1.0.5"


@pytest.mark.django_db
@pytest.mark.parametrize("htmx", [False, True])
def test_station_transfer_form_and_submission(tablet_ui_scope, htmx):
    scope = tablet_ui_scope
    status = Tablet.Status.ACTIVE if htmx else Tablet.Status.INACTIVE
    tablet = _pending_tablet(scope.department, status=status, asset_number="FD-0001")
    previous = _assign(tablet, scope.vehicle, scope.admin)
    installation = _adopted_installation(tablet)
    installation_before = AppInstallation.objects.values().get(pk=installation.pk)
    state = DatasetScopeState.objects.create(
        department=scope.department, dataset_type_code="department_hydrants"
    )
    publication = DatasetPublication.objects.create(
        department=scope.department,
        dataset_type_code=state.dataset_type_code,
        scope_state=state,
        version_number=1,
        schema_version=1,
        source_revision=1,
    )
    grant = DatasetKeyGrant.objects.create(publication=publication, app_installation=installation)
    target = Vehicle.objects.create(
        department=scope.department, station=scope.station, display_name="Target engine"
    )
    inactive = Vehicle.objects.create(
        department=scope.department, station=scope.station, display_name="Inactive", active=False
    )
    outside = Vehicle.objects.create(
        department=scope.department, station=scope.other_station, display_name="Other engine"
    )
    client = Client(enforce_csrf_checks=True)
    client.force_login(scope.station_admin)
    args = (scope.department.id, tablet.id)
    detail = client.get(reverse("tablet-detail", args=args))
    assert detail.status_code == 200
    assert detail.context["vehicle"] == scope.vehicle
    assert detail.context["current_installation"] == installation
    assert detail.context["can_transfer"] is True
    assert "installations" not in detail.context
    assert "activity" not in detail.context
    assert installation_before["credential_hash"].encode() not in detail.content
    url = reverse("tablet-assign", args=args)
    next_url = reverse("tablet-list", args=(scope.department.id,)) + "?search=FD-0001"
    headers = {"HX-Request": "true"} if htmx else {}
    audit_count = AuditEvent.objects.count()
    dialog = client.get(url, {"next": next_url}, headers=headers)
    assert dialog.status_code == 200
    assert list(dialog.context["vehicles"]) == [target]
    assert dialog.context["vehicle"] == scope.vehicle
    assert dialog.context["next"] == next_url
    assert not dialog.context["form"].is_bound
    assert client.post(url, {"vehicle_id": target.id}, headers=headers).status_code == 403
    csrf_token = client.cookies["csrftoken"].value
    for disallowed in (
        scope.vehicle.id,
        inactive.id,
        outside.id,
        scope.other_vehicle.id,
        "bad-id",
        "",
    ):
        rejected = client.post(
            url,
            {"vehicle_id": disallowed, "next": next_url, "csrfmiddlewaretoken": csrf_token},
            headers=headers,
        )
        assert rejected.status_code == 200
        assert "vehicle_id" in rejected.context["form"].errors
        assert rejected.context["next"] == next_url
        assert list(rejected.context["vehicles"]) == [target]

    previous.refresh_from_db()
    grant.refresh_from_db()
    assert previous.ended_at is None and previous.valid_until is None
    assert tablet.vehicle_assignments.count() == 1
    assert AppInstallation.objects.values().get(pk=installation.pk) == installation_before
    assert grant.status == DatasetKeyGrant.Status.PENDING and grant.revoked_at is None
    assert AuditEvent.objects.count() == audit_count

    response = client.post(
        url,
        {"vehicle_id": target.id, "next": next_url, "csrfmiddlewaretoken": csrf_token},
        headers=headers,
    )
    if htmx:
        assert response.status_code == 204
        assert response["HX-Redirect"] == next_url
    else:
        assert response.status_code == 302
        assert response["Location"] == next_url
    tablet.refresh_from_db()
    assert (tablet.status, tablet.asset_number) == (status, "FD-0001")
    assert list(AppInstallation.objects.filter(tablet=tablet).values()) == [installation_before]
    current = tablet.vehicle_assignments.get(ended_at__isnull=True)
    assert (current.vehicle_id, current.created_by_id) == (target.id, scope.station_admin.id)
    previous.refresh_from_db()
    assert previous.ended_by_id == scope.station_admin.id
    assert previous.valid_until == current.valid_from
    assert previous.end_reason == TabletVehicleAssignment.EndReason.REASSIGNED
    grant.refresh_from_db()
    assert grant.status == DatasetKeyGrant.Status.REVOKED and grant.revoked_at is not None
    assert AuditEvent.objects.filter(
        action="tablet.vehicle_assigned",
        target_uuid=current.pk,
        actor_user=scope.station_admin,
        station=scope.station,
        department=scope.department,
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("status", [Tablet.Status.LOST, Tablet.Status.RETIRED])
def test_station_cannot_open_or_post_transfer_for_ineligible_asset(client, tablet_ui_scope, status):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department, status=status, active=False)
    previous = _assign(tablet, scope.vehicle, scope.admin)
    client.force_login(scope.station_admin)
    args = (scope.department.id, tablet.id)
    detail = client.get(reverse("tablet-detail", args=args))
    assert detail.status_code == 200
    assert detail.context["can_transfer"] is False
    url = reverse("tablet-assign", args=args)
    assert client.get(url).status_code == 403
    assert client.post(url, {"vehicle_id": scope.vehicle.id}).status_code == 403
    assert list(tablet.vehicle_assignments.all()) == [previous]


@pytest.mark.django_db
def test_station_transfer_with_no_alternative_vehicle(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    _assign(tablet, scope.vehicle, scope.admin)
    client.force_login(scope.station_admin)
    url = reverse("tablet-assign", args=(scope.department.id, tablet.id))
    response = client.get(url, HTTP_HX_REQUEST="true")
    assert response.status_code == 200
    assert not response.context["vehicles"]


@pytest.mark.django_db
def test_station_cannot_access_lifecycle_invitation_or_activity(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department, status=Tablet.Status.ACTIVE)
    _assign(tablet, scope.vehicle, scope.admin)
    invitation, _ = create_adoption_invitation(actor=scope.admin, tablet=tablet)
    _login_with_reauth(client, scope.station_admin)
    args = (scope.department.id, tablet.id)
    audit_count = AuditEvent.objects.count()
    restricted_urls = [reverse("tablet-create", args=(scope.department.id,))]
    restricted_urls.extend(
        reverse(route, args=args)
        for route in (
            "tablet-adopt",
            "tablet-replace",
            "tablet-activate",
            "tablet-deactivate",
            "tablet-mark-lost",
            "tablet-recover",
            "tablet-retire",
            "tablet-revoke-installation",
        )
    )
    for url in restricted_urls:
        assert client.get(url, HTTP_HX_REQUEST="true").status_code == 403
        assert (
            client.post(url, {"display_name": "Denied"}, HTTP_HX_REQUEST="true").status_code == 403
        )
    assert client.get(reverse("tablet-api-activity", args=args)).status_code == 403
    for invitation_id in (invitation.pk, uuid.uuid4()):
        assert (
            client.get(reverse("tablet-adoption-status", args=(*args, invitation_id))).status_code
            == 403
        )
    assert Tablet.objects.count() == 1
    assert AdoptionInvitation.objects.count() == 1
    assert AuditEvent.objects.count() == audit_count


@pytest.mark.django_db
@pytest.mark.parametrize("state", ["suspended", "revoked", "ambiguous", "inactive_station"])
def test_station_tablet_access_requires_effective_authority(client, tablet_ui_scope, state):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    previous = _assign(tablet, scope.vehicle, scope.admin)
    client.force_login(scope.station_admin)
    list_url = reverse("tablet-list", args=(scope.department.id,))
    assert client.get(list_url).status_code == 200
    if state == "ambiguous":
        StationAdminAssignment.objects.create(
            user=scope.station_admin, station=scope.other_station, created_by=scope.admin
        )
    elif state == "inactive_station":
        Station.objects.filter(pk=scope.station.pk).update(active=False)
    else:
        StationAdminAssignment.objects.filter(user=scope.station_admin).update(
            status=state.upper(), **{f"{state}_at": timezone.now(), f"{state}_by": scope.admin}
        )
    expected = 403 if state == "ambiguous" else 404
    args = (scope.department.id, tablet.id)
    assert client.get(list_url).status_code == expected
    assert client.get(list_url, HTTP_HX_REQUEST="true").status_code == expected
    assert client.get(reverse("tablet-status-summary", args=args[:1])).status_code == expected
    assert client.get(reverse("tablet-detail", args=args)).status_code == expected
    assert (
        client.post(
            reverse("tablet-assign", args=args), {"vehicle_id": scope.vehicle.id}
        ).status_code
        == expected
    )
    assert list(tablet.vehicle_assignments.all()) == [previous]


@pytest.mark.django_db
def test_ordinary_pages_never_expose_device_secrets(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department, status=Tablet.Status.ACTIVE)
    _assign(tablet, scope.vehicle, scope.admin)
    _adopted_installation(tablet)
    _, token = create_adoption_invitation(actor=scope.admin, tablet=tablet)
    client.force_login(scope.admin)

    list_html = client.get(reverse("tablet-list", args=(scope.department.id,))).content.decode()
    detail_html = client.get(
        reverse("tablet-detail", args=(scope.department.id, tablet.id))
    ).content.decode()
    status_html = client.get(
        reverse("tablet-status-summary", args=(scope.department.id,))
    ).content.decode()

    for secret in ("f" * 64, token, "publication-kek", "credential"):
        assert secret not in list_html
        assert secret not in detail_html
        assert secret not in status_html


@pytest.mark.django_db
def test_tablet_list_installation_prefetch_remains_bounded(client, tablet_ui_scope):
    scope = tablet_ui_scope
    client.force_login(scope.admin)
    one = _pending_tablet(scope.department, status=Tablet.Status.ACTIVE, display_name="One")
    _adopted_installation(one)
    url = reverse("tablet-list", args=(scope.department.id,))
    with CaptureQueriesContext(connection) as first_queries:
        assert client.get(url).status_code == 200

    for index in range(8):
        tablet = _pending_tablet(
            scope.department,
            status=Tablet.Status.ACTIVE,
            display_name=f"Extra {index}",
        )
        _adopted_installation(tablet)
    with CaptureQueriesContext(connection) as many_queries:
        assert client.get(url).status_code == 200

    assert len(many_queries) == len(first_queries)


# --- adoption ---------------------------------------------------------------


@pytest.mark.django_db
def test_adoption_get_renders_confirmation_without_token(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    _assign(tablet, scope.vehicle, scope.admin)
    client.force_login(scope.admin)

    response = client.get(reverse("tablet-adopt", args=(scope.department.id, tablet.id)))
    assert response.status_code == 200
    assert AdoptionInvitation.objects.count() == 0


@pytest.mark.django_db
def test_adoption_post_requires_reauth(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    _assign(tablet, scope.vehicle, scope.admin)
    client.force_login(scope.admin)

    response = client.post(reverse("tablet-adopt", args=(scope.department.id, tablet.id)))
    assert response.status_code == 302
    assert "reauthenticate" in response.url
    assert client.session["pending_reauth"]["return_url"] == reverse(
        "tablet-adopt", args=(scope.department.id, tablet.id)
    )
    assert AdoptionInvitation.objects.count() == 0


@pytest.mark.django_db
def test_adoption_post_creates_invitation_and_shows_token_once(
    client, tablet_ui_scope, monkeypatch
):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    _assign(tablet, scope.vehicle, scope.admin)
    _login_with_reauth(client, scope.admin)

    captured: dict[str, str] = {}
    monkeypatch.setattr(
        "apps.tablets.views._qr_data_uri", lambda token: captured.update(token=token) or "FAKEQR"
    )

    response = client.post(reverse("tablet-adopt", args=(scope.department.id, tablet.id)))
    assert response.status_code == 200
    invitation = AdoptionInvitation.objects.get(tablet=tablet)
    assert invitation.used_at is None
    html = response.content.decode()

    assert response["Cache-Control"] == "private, no-store"
    assert response["Referrer-Policy"] == "origin"
    assert 'hx-history="false"' in html and "location.reload()" not in html
    assert "one-time-display.js" in html and "FAKEQR" in html
    # QR rendered and payload equals the raw text token.
    assert captured["token"] in html

    # Raw token is not in the invitation DB record (only its hash is).
    assert captured["token"] not in invitation.token_hash

    # The raw token appears only on the immediate show-once response.
    token = captured["token"]
    assert (
        token
        not in client.get(reverse("tablet-list", args=(scope.department.id,))).content.decode()
    )
    assert (
        token
        not in client.get(
            reverse("tablet-detail", args=(scope.department.id, tablet.id))
        ).content.decode()
    )
    assert (
        token
        not in client.get(
            reverse("tablet-status-summary", args=(scope.department.id,))
        ).content.decode()
    )
    assert token not in str(client.session)
    assert (
        token
        not in client.get(
            reverse("tablet-adopt", args=(scope.department.id, tablet.id))
        ).content.decode()
    )


@pytest.mark.django_db
def test_adoption_requires_vehicle_assignment(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)  # no vehicle
    _login_with_reauth(client, scope.admin)

    response = client.post(reverse("tablet-adopt", args=(scope.department.id, tablet.id)))
    assert response.status_code == 302  # redirect back to detail with error message
    assert AdoptionInvitation.objects.count() == 0


@pytest.mark.django_db
def test_adoption_status_polling_states(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    _assign(tablet, scope.vehicle, scope.admin)
    _login_with_reauth(client, scope.admin)
    client.post(reverse("tablet-adopt", args=(scope.department.id, tablet.id)))
    invitation = AdoptionInvitation.objects.get(tablet=tablet)

    url = reverse("tablet-adoption-status", args=(scope.department.id, tablet.id, invitation.id))
    waiting = client.get(url)

    invitation.expires_at = timezone.now() - timedelta(seconds=1)
    invitation.save(update_fields=("expires_at",))
    expired = client.get(url)

    invitation.expires_at = timezone.now() + timedelta(minutes=15)
    invitation.used_at = timezone.now()
    invitation.save(update_fields=("expires_at", "used_at"))
    completed = client.get(url)
    assert waiting.context["state"] == "waiting"
    assert expired.context["state"] == "expired"
    assert completed.context["state"] == "completed"


# --- stale installation guidance --------------------------------------------


# --- asset lifecycle ---------------------------------------------------------


@pytest.mark.django_db
def test_mark_lost_action(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    _login_with_reauth(client, scope.admin)

    response = client.post(
        reverse("tablet-mark-lost", args=(scope.department.id, tablet.id)),
        {"reason": "Lost on scene"},
    )
    assert response.status_code == 302
    tablet.refresh_from_db()
    assert tablet.status == Tablet.Status.LOST
    assert tablet.active is False
    assert [label for _, label in installation_history(tablet, None)] == ["Tablet marked as lost"]


@pytest.mark.django_db
def test_mark_lost_requires_reauth(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    client.force_login(scope.admin)

    response = client.post(
        reverse("tablet-mark-lost", args=(scope.department.id, tablet.id)),
        {"reason": ""},
    )
    assert response.status_code == 302
    assert "reauthenticate" in response.url
    tablet.refresh_from_db()
    assert tablet.status == Tablet.Status.INACTIVE


@pytest.mark.django_db
def test_htmx_tablet_mutation_uses_the_shared_reauthentication_redirect(client, tablet_ui_scope):
    scope = tablet_ui_scope
    tablet = _pending_tablet(scope.department)
    client.force_login(scope.admin)

    response = client.post(
        reverse("tablet-mark-lost", args=(scope.department.id, tablet.id)),
        {"reason": "Lost on scene"},
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 200
    assert response.content == b""
    assert response["HX-Redirect"].startswith(reverse("accounts-reauthenticate"))
    tablet.refresh_from_db()
    assert tablet.status == Tablet.Status.INACTIVE
