# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from uuid import uuid4

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.file_library.models import Content, Entry, Library
from apps.organizations.models import Department, Station, Vehicle
from apps.personnel.models import Person
from apps.publications.models import DatasetScopeState, PublicationJob
from apps.tablets.models import Tablet


@pytest.fixture
def portal_data(db):
    system_admin = User.objects.create_user("system@example.test", "System", "safe-password")
    department_admin = User.objects.create_user(
        "department@example.test", "Department", "safe-password"
    )
    station_admin = User.objects.create_user("station@example.test", "Station", "safe-password")
    outsider = User.objects.create_user("outsider@example.test", "Outsider", "safe-password")
    SystemRole.objects.create(user=system_admin)
    department = Department.objects.create(
        name="Department", short_code="DEP", created_by=system_admin
    )
    station = Station.objects.create(department=department, name="Station", short_code="STA")
    vehicle = Vehicle.objects.create(department=department, station=station, display_name="Engine")
    DepartmentMembership.objects.create(
        user=department_admin, department=department, created_by=system_admin
    )
    StationAdminAssignment.objects.create(
        user=station_admin, station=station, created_by=department_admin
    )
    return system_admin, department_admin, station_admin, outsider, department, station, vehicle


@pytest.mark.django_db
def test_dashboard_requires_authenticated_user(client):
    assert client.get(reverse("dashboard")).status_code == 302


@pytest.mark.django_db
def test_logout_revokes_protected_pages_and_prevents_html_caching(client, portal_data):
    _, department_admin, _, _, department, _, _ = portal_data
    client.force_login(department_admin)

    dashboard = client.get(reverse("dashboard"))

    assert dashboard.status_code == 200
    assert dashboard["Cache-Control"] == "no-store, private, must-revalidate"
    assert dashboard["Pragma"] == "no-cache"

    logout_response = client.post(reverse("accounts-logout"))

    assert logout_response.status_code == 302
    assert "_auth_user_id" not in client.session

    protected_pages = (
        reverse("dashboard"),
        reverse("personnel-list", args=(department.id,)),
        reverse("portal-stations", args=(department.id,)),
        reverse("publications-list", args=(department.id,)),
        reverse("tablet-list", args=(department.id,)),
        reverse("portal-department-audit", args=(department.id,)),
    )
    for url in protected_pages:
        assert client.get(url).status_code == 302

    htmx_fragment = client.get(
        reverse("portal-scoped-selector", args=(department.id, "stations")),
        HTTP_HX_REQUEST="true",
    )

    assert htmx_fragment.status_code == 302


@pytest.mark.django_db
def test_system_pages_are_system_admin_only(client, portal_data):
    system_admin, department_admin, _, _, department, _, _ = portal_data
    client.force_login(system_admin)
    assert client.get(reverse("dashboard")).status_code == 200
    assert client.get(reverse("portal-system-departments")).status_code == 200
    assert client.get(reverse("portal-system-department", args=(department.id,))).status_code == 200
    client.force_login(department_admin)
    assert client.get(reverse("portal-system-departments")).status_code == 403


@pytest.mark.django_db
def test_department_pages_are_department_admin_only(client, portal_data):
    _, department_admin, station_admin, _, department, _, _ = portal_data
    client.force_login(department_admin)
    assert client.get(reverse("portal-department-manage", args=(department.id,))).status_code == 200
    assert client.get(reverse("portal-stations", args=(department.id,))).status_code == 200
    client.force_login(station_admin)
    assert client.get(reverse("portal-department-manage", args=(department.id,))).status_code == 403
    assert client.get(reverse("portal-stations", args=(department.id,))).status_code == 403


@pytest.mark.django_db
def test_station_pages_are_limited_to_assigned_station(client, portal_data):
    _, _, station_admin, outsider, _, station, vehicle = portal_data
    client.force_login(station_admin)
    assert client.get(reverse("portal-station-manage", args=(station.id,))).status_code == 200
    legacy = client.get(reverse("portal-vehicles", args=(station.id,)))
    assert legacy.status_code == 302
    assert legacy.url == reverse("portal-station-manage", args=(station.id,))
    assert client.get(reverse("portal-vehicle-manage", args=(vehicle.id,))).status_code == 200
    client.force_login(outsider)
    assert client.get(reverse("portal-station-manage", args=(station.id,))).status_code == 404
    assert client.get(reverse("portal-vehicles", args=(station.id,))).status_code == 404


@pytest.mark.django_db
def test_department_admin_grants_and_revokes_explicit_station_scope(client, portal_data):
    _, department_admin, station_admin, _, department, station, _ = portal_data
    client.force_login(department_admin)
    session = client.session
    session["recent_reauthentication_at"] = timezone.now().timestamp()
    session.save()

    assignment = StationAdminAssignment.objects.get(
        user=station_admin, station=station, status=StationAdminAssignment.Status.ACTIVE
    )
    response = client.post(
        reverse("portal-department-manage", args=(department.id,)),
        {"action": "revoke-station", "assignment_id": assignment.id},
    )
    assert response.status_code == 302
    assignment.refresh_from_db()
    assert assignment.status == StationAdminAssignment.Status.REVOKED
    assert AuditEvent.objects.filter(
        action="authorization.station_admin_revoked", target_uuid=assignment.id
    ).exists()

    client.force_login(station_admin)
    assert client.get(reverse("portal-station-manage", args=(station.id,))).status_code == 404

    client.force_login(department_admin)
    session = client.session
    session["recent_reauthentication_at"] = timezone.now().timestamp()
    session.save()
    response = client.post(
        reverse("portal-department-manage", args=(department.id,)),
        {"action": "grant-station", "user_id": station_admin.id, "station_id": station.id},
    )
    assert response.status_code == 302
    assert AuditEvent.objects.filter(action="authorization.station_admin_granted").exists()
    client.force_login(station_admin)
    assert client.get(reverse("portal-station-manage", args=(station.id,))).status_code == 200


@pytest.mark.django_db
def test_department_admin_cannot_grant_cross_department_station_scope(client, portal_data):
    _, department_admin, _, outsider, _, _, _ = portal_data
    other_department = Department.objects.create(
        name="Other", short_code="OTHER", created_by=department_admin
    )
    other_station = Station.objects.create(
        department=other_department, name="Other station", short_code="OTH"
    )
    client.force_login(department_admin)
    session = client.session
    session["recent_reauthentication_at"] = timezone.now().timestamp()
    session.save()
    response = client.post(
        reverse("portal-department-manage", args=(other_department.id,)),
        {"action": "grant-station", "user_id": outsider.id, "station_id": other_station.id},
    )
    assert response.status_code == 404


@pytest.mark.parametrize(
    ("route", "target", "method", "payload"),
    [
        ("portal-department-manage", "department", "get", {}),
        (
            "portal-administrator-provision",
            "department",
            "post",
            {"email": "new@example.test", "display_name": "New Admin"},
        ),
        ("portal-station-manage", "station", "get", {}),
        ("portal-station-edit", "station", "post", {"name": "Changed", "short_code": "CHG"}),
        ("portal-administrator-detail", "administrator", "get", {}),
        ("portal-administrator-detail", "administrator", "post", {"action": "revoke"}),
        ("file-library", "library", "get", {}),
        ("file-library", "library", "post", {"action": "library_name", "name": "Changed"}),
        ("file-library-document", "document", "get", {}),
        ("file-library-explorer-action", "library_action", "get", {}),
        ("file-library-explorer-action", "library_action", "post", {"name": "Changed"}),
        ("publications-list", "department", "get", {}),
        ("publications-bulk-rebuild", "department", "post", {}),
        ("publications-scope-detail", "scope", "get", {}),
        ("publications-scope-rebuild", "scope", "post", {"confirm_rebuild": "yes"}),
        ("tablet-list", "department", "get", {}),
        (
            "tablet-create",
            "department",
            "post",
            {"display_name": "Changed", "asset_number": "NEW-01"},
        ),
        ("personnel-list", "department", "get", {}),
        ("personnel-create", "department", "post", {"first_name": "Changed"}),
        ("personnel-retention-policy", "department", "get", {}),
        ("personnel-retention-policy", "department", "post", {"retention_days": "42"}),
    ],
)
def test_foreign_web_objects_match_missing_objects(
    client, portal_data, route, target, method, payload
):
    system_admin, actor, _, foreign_admin, own_department, _, _ = portal_data
    foreign_department = Department.objects.create(
        name="Private Department", short_code="PRIVATE", created_by=system_admin
    )
    membership = DepartmentMembership.objects.create(
        user=foreign_admin, department=foreign_department, created_by=system_admin
    )
    station = Station.objects.create(
        department=foreign_department, name="Private Station", short_code="PRIVATE"
    )
    library = Library.objects.create(station=station, name="Private Library")
    content = Content.objects.create(
        library=library, storage_key="private.pdf", size_bytes=1, sha256="0" * 64
    )
    entry = Entry.objects.create(
        library=library, name="Private Document.pdf", content=content, modified_by=foreign_admin
    )
    scope = DatasetScopeState.objects.create(
        department=foreign_department,
        station=station,
        scope_type=DatasetScopeState.ScopeType.STATION,
        dataset_type_code="station_files",
    )
    missing_id = uuid4()
    ids = {
        "department": (foreign_department.id,),
        "station": (station.id,),
        "administrator": (own_department.id, foreign_admin.id),
        "library": (library.id,),
        "document": (library.id, entry.id),
        "library_action": (library.id, "new-folder"),
        "scope": (scope.id,),
    }
    missing_args = {
        "administrator": (own_department.id, missing_id),
        "document": (missing_id, entry.id),
        "library_action": (missing_id, "new-folder"),
    }
    client.force_login(actor)
    session = client.session
    session["recent_reauthentication_at"] = timezone.now().timestamp()
    session.save()
    audit_count = AuditEvent.objects.count()
    user_count = User.objects.count()
    if route == "portal-administrator-detail" and method == "post":
        payload = payload | {"membership_id": membership.id}
    if route == "personnel-create":
        payload = payload | {
            "home_station": station.id,
            "personnel_number": "42",
            "last_name": "Member",
        }

    request = getattr(client, method)
    missing = request(reverse(route, args=missing_args.get(target, (missing_id,))), payload)
    foreign = request(reverse(route, args=ids[target]), payload)

    assert missing.status_code == 404
    assert foreign.status_code == 404
    assert foreign.content == missing.content
    for private_value in (
        foreign_department.name,
        foreign_admin.email,
        station.name,
        library.name,
        entry.name,
    ):
        assert private_value.encode() not in foreign.content
    if method == "post":
        membership.refresh_from_db()
        station.refresh_from_db()
        library.refresh_from_db()
        assert membership.status == DepartmentMembership.Status.ACTIVE
        assert station.name == "Private Station"
        assert library.name == "Private Library"
        assert list(library.entries.all()) == [entry]
        assert not PublicationJob.objects.exists()
        assert not Tablet.objects.exists()
        assert not Person.objects.exists()
        assert not hasattr(foreign_department, "personnel_retention_policy")
        assert User.objects.count() == user_count
        assert AuditEvent.objects.count() == audit_count
