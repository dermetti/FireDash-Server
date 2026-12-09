# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# ruff: noqa: F811
import pytest
from django.core.exceptions import PermissionDenied
from django.urls import reverse

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership
from apps.authorization.services import set_department_tablet_lease, suspend_department_admin
from apps.file_library import services
from apps.file_library.models import TemporaryStationAccess
from apps.file_library.tests.helpers import legacy_grant
from apps.file_library.tests.test_libraries import (  # noqa: F401
    library_for,
    scope,
)
from apps.organizations.services import update_station

pytestmark = pytest.mark.django_db


def test_retired_endpoints_cannot_grant_or_release_access(client, scope):
    admin, _, _, _, _, station, _ = scope
    client.force_login(admin)
    for name, args in (
        ("activate", (station.id,)),
        ("select", ()),
        ("release", ()),
    ):
        url = reverse(f"file-library-station-access-{name}", args=args)
        assert client.get(url).status_code == 405
        assert client.post(url, {"confirm": "yes", "station_id": station.id}).status_code == 410
    assert not TemporaryStationAccess.objects.exists()
    grant = legacy_grant(admin, station)
    assert client.post(reverse("file-library-station-access-release")).status_code == 410
    grant.refresh_from_db()
    assert grant.revoked_at is None


@pytest.mark.parametrize("expired", [False, True])
def test_legacy_grant_never_authorizes_access(client, scope, expired):
    admin, _, other, _, _, station, _ = scope
    library = services.get_library(admin, station_id=station.id)
    folder = services.create_folder(actor=admin, library_id=library.id, name="Keep")
    grant = legacy_grant(other, station, expired=expired)
    for permission in ("read", "manage", "delete"):
        with pytest.raises(PermissionDenied):
            services.require_library_access(other, library, permission=permission)
    client.force_login(other)
    assert client.get(reverse("file-library", args=(library.id,))).status_code == 404
    assert (
        client.post(
            reverse("file-library-explorer-action", args=(library.id, "delete")),
            {"entry": folder.id, "confirm": "yes"},
        ).status_code
        == 404
    )
    assert library.entries.filter(pk=folder.id).exists()
    assert TemporaryStationAccess.objects.filter(pk=grant.id).exists()


def test_department_library_mutation_clears_access(scope):
    admin, _station_admin, _other, _department, _outside, station, _second = scope
    library = library_for(scope)
    access = legacy_grant(admin, station)
    services.rename_library(actor=admin, library_id=library.id, name="Renamed")
    access.refresh_from_db()
    assert access.revocation_reason == "department_mutation"


def test_authority_lifecycle_immediately_revokes_and_audits_access(scope):
    actor, _station_admin, _other, department, _outside, station, _second = scope
    target = User.objects.create_user("temporary@example.test", "Temporary", "password")
    membership = DepartmentMembership.objects.create(
        user=target, department=department, created_by=actor
    )
    access = legacy_grant(target, station)

    suspend_department_admin(actor=actor, membership=membership)

    access.refresh_from_db()
    assert access.revocation_reason == "authority_revoked"
    event = AuditEvent.objects.get(
        action="file_library.temporary_access_authority_revoked", target_uuid=access.id
    )
    assert event.actor_user == actor
    assert event.metadata["access_user_id"] == str(target.id)


def test_expired_history_cleanup_leaves_normal_access_intact(scope):
    admin, _, _, _, _, station, _ = scope
    library = services.get_library(admin, station_id=station.id)
    grant = legacy_grant(admin, station, expired=True)
    assert services.create_folder(actor=admin, library_id=library.id, name="Before cleanup")
    assert services.active_temporary_access(admin, lock=True) is None
    grant.refresh_from_db()
    assert grant.revocation_reason == "expired"
    assert AuditEvent.objects.filter(
        action="file_library.temporary_access_expired", target_uuid=grant.id
    ).exists()
    assert services.create_folder(actor=admin, library_id=library.id, name="After cleanup")


def test_successful_settings_mutation_revokes_but_noop_and_failure_do_not(scope):
    admin, _station_admin, _other, department, _outside, station, _second = scope
    first = legacy_grant(admin, station)
    set_department_tablet_lease(
        actor=admin,
        department=department,
        tablet_lease_days=department.tablet_lease_days,
    )
    first.refresh_from_db()
    assert first.revoked_at is None

    with pytest.raises(ValueError):
        set_department_tablet_lease(actor=admin, department=department, tablet_lease_days=1)
    first.refresh_from_db()
    assert first.revoked_at is None

    set_department_tablet_lease(
        actor=admin,
        department=department,
        tablet_lease_days=department.tablet_lease_days + 1,
    )
    first.refresh_from_db()
    assert first.revocation_reason == "department_mutation"


def test_successful_station_configuration_revokes_but_noop_does_not(scope):
    admin, _station_admin, _other, _department, _outside, station, _second = scope
    access = legacy_grant(admin, station)
    values = {
        "name": station.name,
        "short_code": station.short_code,
        "street": station.street,
        "house_number": station.house_number,
        "postal_code": station.postal_code,
        "city": station.city,
    }
    update_station(actor=admin, station=station, **values)
    access.refresh_from_db()
    assert access.revoked_at is None

    update_station(actor=admin, station=station, **(values | {"name": "Changed"}))
    access.refresh_from_db()
    assert access.revocation_reason == "department_mutation"


def test_successful_administrator_provisioning_revokes_access(scope):
    from apps.authorization.services import provision_station_admin

    admin, _station_admin, _other, _department, _outside, station, _second = scope
    access = legacy_grant(admin, station)
    provision_station_admin(
        actor=admin, station=station, email="new-station@example.test", display_name="New admin"
    )
    access.refresh_from_db()
    assert access.revocation_reason == "department_mutation"
