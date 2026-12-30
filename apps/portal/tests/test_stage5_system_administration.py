# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import uuid
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import (
    ApiVersionCompatibilityPolicy,
    DepartmentMembership,
    StationAdminAssignment,
    SystemRole,
    VehicleRescueGuidesConfiguration,
)
from apps.organizations.models import Department, Station, SystemPresentationPolicy
from apps.outbound_mail.models import SystemMailConfiguration
from apps.portal.overview import department_attention
from apps.publications.models import DatasetPublication, DatasetScopeState, PublicationJob


@pytest.fixture
def system_scope(db):
    system_admin = User.objects.create_user("system@example.test", "System", "safe-password")
    department_admin = User.objects.create_user(
        "department@example.test", "Department", "safe-password"
    )
    station_admin = User.objects.create_user("station@example.test", "Station", "safe-password")
    SystemRole.objects.create(user=system_admin)
    department = Department.objects.create(
        name="Alpha Department", short_code="ALP", created_by=system_admin
    )
    station = Station.objects.create(department=department, name="Alpha Station", short_code="AS1")
    DepartmentMembership.objects.create(
        user=department_admin, department=department, created_by=system_admin
    )
    StationAdminAssignment.objects.create(
        user=station_admin, station=station, created_by=department_admin
    )
    return system_admin, department_admin, station_admin, department, station


def _reauthenticate(client):
    session = client.session
    session["recent_reauthentication_at"] = timezone.now().timestamp()
    session.save()


@pytest.mark.django_db
def test_system_departments_is_bounded_deterministic_filterable_and_system_only(
    client, system_scope
):
    system_admin, department_admin, _, department, _ = system_scope
    for index in range(101):
        Department.objects.create(
            name=f"Department {index:03d}", short_code=f"D{index:03d}", created_by=system_admin
        )
    client.force_login(system_admin)
    response = client.get(reverse("portal-system-departments"))
    assert response.status_code == 200
    page = response.context["page"]
    assert len(response.context["departments"]) == 100
    assert page.has_next
    assert list(response.context["departments"].values_list("name", flat=True)) == sorted(
        response.context["departments"].values_list("name", flat=True)
    )
    filtered = client.get(reverse("portal-system-departments"), {"q": department.short_code})
    assert list(filtered.context["departments"]) == [department]
    client.force_login(department_admin)
    assert client.get(reverse("portal-system-departments")).status_code == 403


@pytest.mark.django_db
def test_system_department_detail_has_no_lease_mutation(client, system_scope):
    system_admin, _, _, department, _ = system_scope
    client.force_login(system_admin)
    _reauthenticate(client)
    response = client.post(
        reverse("portal-system-department", args=(department.id,)),
        {"action": "tablet-lease", "tablet_lease_days": 14},
    )
    assert response.status_code == 403
    department.refresh_from_db()
    assert department.tablet_lease_days == 7
    assert not AuditEvent.objects.filter(
        action="authorization.department_tablet_lease_changed", target_uuid=department.id
    ).exists()

    department_url = reverse("portal-department-settings", args=(department.id,))
    assert (
        client.post(department_url, {"action": "tablet-lease", "tablet_lease_days": 14}).status_code
        == 403
    )
    DepartmentMembership.objects.create(
        user=system_admin, department=department, created_by=system_admin
    )
    overview = client.get(department_url)
    assert overview.status_code == 200
    assert "rückmeldung" not in overview.content.decode()
    assert (
        client.post(department_url, {"action": "tablet-lease", "tablet_lease_days": 14}).status_code
        == 302
    )
    department.refresh_from_db()
    assert department.tablet_lease_days == 14


def _compatibility_payload(version, major=1):
    return {"action": "app-compatibility", "api_major": major, "minimum_app_version": version}


@pytest.mark.django_db
def test_app_compatibility_is_validated_reauthenticated_audited_and_clearable(client, system_scope):
    system_admin, _, _, _, _ = system_scope
    client.force_login(system_admin)
    url = reverse("portal-system-settings")
    ApiVersionCompatibilityPolicy.objects.create(
        api_major=1, minimum_app_version="1.0.0", updated_by=system_admin
    )
    (row,) = client.get(url).context["compatibility_rows"]
    assert row["form"]["minimum_app_version"].value() == "1.0.0"

    invalid = client.post(url, _compatibility_payload("not-a-version"))
    (row,) = invalid.context["compatibility_rows"]
    assert row["form"].has_error("minimum_app_version")
    assert row["form"]["minimum_app_version"].value() == "not-a-version"
    assert not invalid.context["locale_time_form"].is_bound
    assert client.post(url, _compatibility_payload("1.2.3")).status_code == 302
    assert client.session["pending_reauth"]["return_url"] == url
    assert ApiVersionCompatibilityPolicy.objects.get(api_major=1).minimum_app_version == "1.0.0"

    _reauthenticate(client)
    assert client.post(url, _compatibility_payload(" 1.2.3 ")).url == url
    assert ApiVersionCompatibilityPolicy.objects.get(api_major=1).minimum_app_version == "1.2.3"
    assert client.post(url, _compatibility_payload("")).url == url
    assert ApiVersionCompatibilityPolicy.objects.get(api_major=1).minimum_app_version is None
    assert list(
        AuditEvent.objects.filter(action="api_compatibility_policy.updated")
        .order_by("timestamp")
        .values_list("metadata", flat=True)
    ) == [
        {"api_major": 1, "old_minimum": "1.0.0", "new_minimum": "1.2.3"},
        {"api_major": 1, "old_minimum": "1.2.3", "new_minimum": None},
    ]
    assert not SystemPresentationPolicy.objects.exists()


@pytest.mark.django_db
def test_app_compatibility_uses_supported_generations_and_preserves_history(
    client, system_scope, monkeypatch
):
    from apps.tablets import versions

    system_admin, _, _, _, _ = system_scope
    client.force_login(system_admin)
    _reauthenticate(client)
    url = reverse("portal-system-settings")
    historical = ApiVersionCompatibilityPolicy.objects.create(
        api_major=9, minimum_app_version="9.9.9", updated_by=system_admin
    )
    assert [row["api_major"] for row in client.get(url).context["compatibility_rows"]] == [1]
    assert client.post(url, _compatibility_payload("3.0.0", major=9)).status_code == 403
    assert client.post(url, _compatibility_payload("3.0.0", major=2)).status_code == 403

    monkeypatch.setattr(versions, "SUPPORTED_API_MAJORS", (versions.API_V1, 2))
    assert [
        (row["api_major"], row["minimum"]) for row in client.get(url).context["compatibility_rows"]
    ] == [
        (1, None),
        (2, None),
    ]
    assert client.post(url, _compatibility_payload("1.2.3", major=1)).url == url
    assert client.post(url, _compatibility_payload("2.0.0", major=2)).url == url
    assert [
        (row["api_major"], row["minimum"]) for row in client.get(url).context["compatibility_rows"]
    ] == [
        (1, "1.2.3"),
        (2, "2.0.0"),
    ]
    historical.refresh_from_db()
    assert historical.minimum_app_version == "9.9.9"


@pytest.mark.django_db
def test_system_audit_is_bounded_newest_first_filtered_safe_and_system_only(client, system_scope):
    system_admin, department_admin, _, department, _ = system_scope
    for index in range(101):
        AuditEvent.objects.create(
            actor_user=system_admin,
            department=department,
            action=f"system.test_{index:03d}",
            target_type="test",
            target_uuid=uuid.uuid4(),
            request_id=uuid.uuid4(),
            metadata={"secret": "must-not-render"},
        )
    client.force_login(system_admin)
    response = client.get(reverse("portal-system-audit"), {"department": department.id})
    assert response.status_code == 200
    assert len(response.context["events"]) == 100
    events = list(response.context["events"])
    assert events[0].action == "system.test_100"
    content = response.content.decode()
    assert "must-not-render" not in content
    filtered = client.get(reverse("portal-system-audit"), {"action": "system.test_100"})
    assert filtered.context["total_count"] == 1
    client.force_login(department_admin)
    assert client.get(reverse("portal-system-audit")).status_code == 403


@pytest.mark.django_db
def test_system_settings_authority_and_legacy_routes(client, system_scope):
    system_admin, department_admin, station_admin, _, _ = system_scope
    url = reverse("portal-system-settings")
    old_url = reverse("portal-system-api-compatibility")
    client.force_login(system_admin)
    _reauthenticate(client)
    settings = client.get(url)
    assert settings.status_code == 200
    assert b'type="search"' in settings.content
    assert "überwachung" in settings.content.decode()
    assert client.get(old_url).url == url
    assert client.post(old_url, _compatibility_payload("1.0.0")).status_code == 405
    assert client.post(f"{old_url}1/edit/", _compatibility_payload("1.0.0")).status_code == 404
    assert not ApiVersionCompatibilityPolicy.objects.exists()
    for actor in (department_admin, station_admin):
        client.force_login(actor)
        assert client.get(url).status_code == 403
        assert client.get(old_url).status_code == 403
        assert client.post(url, _compatibility_payload("1.0.0")).status_code == 403
        assert (
            client.post(
                url, {"action": "locale-time", "locale": "de-DE", "timezone": "Europe/Berlin"}
            ).status_code
            == 403
        )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "payload",
    [
        _compatibility_payload("1.2.3"),
        {"action": "locale-time", "locale": "en-GB", "timezone": "Europe/London"},
    ],
)
def test_system_settings_mutations_require_csrf(system_scope, payload):
    system_admin, _, _, _, _ = system_scope
    url = reverse("portal-system-settings")
    client = Client(enforce_csrf_checks=True)
    client.force_login(system_admin)
    assert client.get(url).status_code == 200
    assert client.post(url, payload).status_code == 403


@pytest.mark.django_db
def test_system_locale_time_is_persistent_validated_and_audited(client, system_scope):
    system_admin, department_admin, _, department, _ = system_scope
    client.force_login(system_admin)
    url = reverse("portal-system-settings")
    form = client.get(url).context["locale_time_form"]
    assert form.initial == {"locale": "de-DE", "timezone": "Europe/Berlin"}
    assert not SystemPresentationPolicy.objects.exists()

    invalid = client.post(url, {"action": "locale-time", "locale": "en-US", "timezone": "UTC"})
    for field in ("locale", "timezone"):
        assert invalid.context["locale_time_form"].has_error(field)
    valid = {"action": "locale-time", "locale": "en-GB", "timezone": "Europe/London"}
    assert client.post(url, valid).status_code == 302
    assert client.session["pending_reauth"]["return_url"] == url
    assert not SystemPresentationPolicy.objects.exists()

    mail_before = list(
        SystemMailConfiguration.objects.values_list("id", "delivery_mode", "updated_at")
    )
    _reauthenticate(client)
    assert client.post(url, valid).url == url
    assert client.post(url, valid).url == url
    assert not ApiVersionCompatibilityPolicy.objects.exists()
    assert (
        list(SystemMailConfiguration.objects.values_list("id", "delivery_mode", "updated_at"))
        == mail_before
    )
    assert SystemPresentationPolicy.objects.count() == 1
    assert AuditEvent.objects.get(
        action="authorization.system_locale_time_policy_changed"
    ).metadata == {
        "old_locale": "de-DE",
        "new_locale": "en-GB",
        "old_timezone": "Europe/Berlin",
        "new_timezone": "Europe/London",
    }
    second_system = User.objects.create_user(
        "other-system@example.test", "Other system", "safe-password"
    )
    SystemRole.objects.create(user=second_system)
    client.force_login(second_system)
    assert client.get(url).context["locale_time_form"].initial == {
        "locale": "en-GB",
        "timezone": "Europe/London",
    }
    client.force_login(department_admin)
    assert client.get(reverse("portal-department-settings", args=(department.id,))).context[
        "locale_time_form"
    ].initial == {"locale": "de-DE", "timezone": "Europe/Berlin"}


@pytest.mark.django_db
def test_audit_presentation_uses_page_scope_and_leaves_event_and_canonical_time_intact(
    client, system_scope
):
    from apps.tablets.services import canonical_protocol_datetime

    system_admin, department_admin, _, department, _ = system_scope
    timestamp = datetime(2026, 7, 15, 12, tzinfo=UTC)
    SystemPresentationPolicy.objects.create(locale="en-GB", timezone="Europe/London")
    with patch("django.utils.timezone.now", return_value=timestamp):
        events = [
            AuditEvent.objects.create(
                actor_user=system_admin,
                department=department,
                action=f"test.presentation_{index}",
                target_type="test",
                request_id=uuid.uuid4(),
            )
            for index in range(2)
        ]

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.organizations.presentation import format_admin_datetime, format_department_datetime

    # Both views render the same event using their own scope's policy.
    client.force_login(system_admin)
    with patch(
        "apps.portal.templatetags.department_presentation.format_admin_datetime",
        wraps=format_admin_datetime,
    ) as formatter:
        detail = client.get(reverse("portal-system-audit-detail", args=(events[0].id,)))
        assert detail.context["system_scope"]
        value, policy = formatter.call_args.args
        assert value == timestamp
        assert (policy.locale, policy.timezone) == ("en-GB", "Europe/London")
    with CaptureQueriesContext(connection) as captured:
        assert client.get(reverse("portal-system-audit"), HTTP_HX_REQUEST="true").status_code == 200
    assert sum('FROM "organizations_systempresentationpolicy"' in q["sql"] for q in captured) == 1

    client.force_login(department_admin)
    with patch(
        "apps.portal.templatetags.department_presentation.format_department_datetime",
        wraps=format_department_datetime,
    ) as formatter:
        detail = client.get(
            reverse("portal-department-audit-detail", args=(department.id, events[0].id))
        )
        assert detail.status_code == 200
        assert formatter.call_args.args == (timestamp, department)
    events[0].refresh_from_db()
    assert events[0].timestamp == timestamp
    assert canonical_protocol_datetime(events[0].timestamp) == "2026-07-15T12:00:00Z"


@pytest.mark.django_db
def test_system_data_hub_vehicle_rescue_guides_is_system_only_and_uses_audited_service(
    client, system_scope
):
    system_admin, department_admin, _, department, _ = system_scope
    hub_url = reverse("portal-system-data-hub")
    configuration_url = reverse("portal-system-vehicle-rescue-guides")

    client.force_login(system_admin)
    hub = client.get(hub_url)
    assert hub.status_code == 200
    assert [module["id"] for module in hub.context["modules"]] == [
        "dangerous_goods",
        "system_vehicle_rescue_guides",
    ]

    invalid = client.post(configuration_url, {"web_url": "http://example.test"})
    assert invalid.status_code == 200
    assert VehicleRescueGuidesConfiguration.objects.count() == 1

    _reauthenticate(client)
    saved = client.post(configuration_url, {"web_url": "https://rescue.euroncap.com/app?locale=de"})
    assert saved.status_code == 302
    assert saved.url == configuration_url
    assert VehicleRescueGuidesConfiguration.objects.get().web_url.endswith("locale=de")
    assert AuditEvent.objects.filter(action="vehicle_rescue_guides_configuration.updated").exists()
    assert DatasetPublication.objects.count() == 0
    assert DatasetScopeState.objects.filter(department=department).count() == 0
    assert PublicationJob.objects.count() == 0
    assert department_attention(department) == []

    client.force_login(department_admin)
    assert client.get(hub_url).status_code == 403
    assert client.get(configuration_url).status_code == 403


@pytest.mark.django_db
def test_department_data_hub_renders_vehicle_rescue_guides_as_read_only_system_configuration(
    client, system_scope
):
    _, department_admin, _, department, _ = system_scope
    client.force_login(department_admin)

    response = client.get(reverse("portal-data-hub", args=(department.id,)))

    assert response.status_code == 200
    assert [
        configuration["id"] for configuration in response.context["inherited_system_configurations"]
    ] == ["system_vehicle_rescue_guides", "dangerous_goods"]
    assert VehicleRescueGuidesConfiguration.objects.count() == 1
    assert DatasetPublication.objects.count() == 0
    assert DatasetScopeState.objects.filter(department=department).count() == 0
    assert PublicationJob.objects.count() == 0
