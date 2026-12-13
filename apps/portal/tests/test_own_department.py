# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import uuid
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from django.db import IntegrityError, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.urls import reverse

from apps.audit.models import AuditEvent
from apps.authorization import services
from apps.organizations.legal import DepartmentAcceptanceState
from apps.organizations.models import Department, InfrastructureDepartmentAssociation
from apps.portal import views
from apps.portal.tests import test_stage5_system_administration as fixtures
from deploy.lib.eula_status import (
    InfrastructureState,
    InfrastructureStatus,
    OperatingModel,
    ProjectedAcceptance,
    ProjectedAcceptanceIdentity,
)

system_scope = fixtures.system_scope


@pytest.fixture
def projected_identity(monkeypatch):
    identity = ProjectedAcceptanceIdentity("Synthetic Fire Authority", "Example Person", "Director")
    for module in (services, views):
        monkeypatch.setattr(module, "read_acceptance_identity", lambda acceptance: identity)
    return identity


def action_url(department, action):
    return reverse("portal-system-own-department-association", args=(department.pk, action))


def test_create_explicit_association_atomically_and_allow_guests(client, system_scope, monkeypatch):
    actor, _, _, existing, _ = system_scope
    assert not InfrastructureDepartmentAssociation.objects.exists()
    monkeypatch.setattr(
        views,
        "current_infrastructure_status",
        lambda: InfrastructureStatus(InfrastructureState.NOT_ACCEPTED, OperatingModel.SELF_HOSTED),
    )

    client.force_login(actor)
    url = reverse("portal-system-departments")
    response = client.post(url, {"name": "Own", "short_code": "OWN", "is_own_department": "on"})
    assert response.status_code == 302
    assert not Department.objects.filter(short_code="OWN").exists()
    assert "is_own_department" not in str(client.session["pending_reauth"])
    fixtures._reauthenticate(client)

    response = client.post(url, {"name": "Guest", "short_code": "EXT"})
    assert response.status_code == 302
    assert InfrastructureDepartmentAssociation.objects.count() == 0
    assert (
        client.post(
            url, {"name": "Own", "short_code": "OWN", "is_own_department": "on"}
        ).status_code
        == 302
    )
    own = Department.objects.get(short_code="OWN")
    association = InfrastructureDepartmentAssociation.objects.get()
    assert association.department == own
    assert association.confirmed_acceptance_id is None

    conflict = client.post(url, {"name": "Second", "short_code": "TWO", "is_own_department": "on"})
    assert conflict.context["form"].errors["is_own_department"]
    assert conflict.context["form"]["name"].value() == "Second"
    assert conflict.context["own_department"] == own
    assert not Department.objects.filter(short_code="TWO").exists()
    assert client.post(url, {"name": "Another guest", "short_code": "G2"}).status_code == 302
    assert Department.objects.filter(pk=existing.pk).exists()
    with pytest.raises(IntegrityError), transaction.atomic():
        InfrastructureDepartmentAssociation.objects.create(pk=2, department=existing)


def test_existing_association_authorization_reauth_and_explicit_correction(client, system_scope):
    actor, department_admin, station_admin, department, _ = system_scope
    guest = Department.objects.create(name="Guest", short_code="G", created_by=actor)
    url = action_url(department, "designate")
    for unauthorized in (department_admin, station_admin):
        client.force_login(unauthorized)
        assert client.get(url, HTTP_HX_REQUEST="true").status_code == 403
        assert client.post(url, {"confirmation": "on"}).status_code == 403

    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(actor)
    assert csrf_client.post(url, {"confirmation": "on"}).status_code == 403

    client.force_login(actor)
    assert client.get(url).templates[0].name == "portal/own_department_action.html"
    response = client.get(url, HTTP_HX_REQUEST="true")
    assert response.context["department"] == department
    assert response.templates[0].name == "portal/_own_department_modal.html"
    invalid = client.post(url, {}, HTTP_HX_REQUEST="true")
    assert invalid.status_code == 200 and invalid.context["form"].errors["confirmation"]
    reauth = client.post(url, {"confirmation": "on"}, HTTP_HX_REQUEST="true")
    assert reauth["HX-Redirect"].startswith(reverse("accounts-reauthenticate") + "?")
    assert not InfrastructureDepartmentAssociation.objects.exists()

    fixtures._reauthenticate(client)
    success = client.post(url, {"confirmation": "on"}, HTTP_HX_REQUEST="true")
    assert success.status_code == 204 and "HX-Redirect" in success
    assert (
        AuditEvent.objects.filter(
            action="organization.own_department_designated", department=department, actor_user=actor
        ).count()
        == 1
    )
    rejected = client.post(action_url(guest, "designate"), {"confirmation": "on"})
    assert rejected.context["form"].non_field_errors()
    assert rejected.context["form"]["confirmation"].value()
    assert client.post(action_url(department, "remove"), {"confirmation": "on"}).status_code == 302
    assert client.post(action_url(guest, "designate"), {"confirmation": "on"}).status_code == 302
    assert InfrastructureDepartmentAssociation.objects.get().department == guest


def test_only_current_explicitly_confirmed_acceptance_covers_own_department(
    system_scope, client, monkeypatch, projected_identity
):
    actor, _, _, department, _ = system_scope
    guest = Department.objects.create(name="Guest", short_code="G", created_by=actor)
    current = ProjectedAcceptance(
        str(uuid.uuid4()),
        "1.0-beta",
        3,
        1,
        "a" * 64,
        "b" * 64,
        "c" * 64,
        datetime.now(UTC).isoformat(),
        datetime.now(UTC).isoformat(),
    )
    status = InfrastructureStatus(InfrastructureState.ACCEPTED, OperatingModel.HOSTED, current)
    monkeypatch.setattr(views, "current_infrastructure_status", lambda: status)
    monkeypatch.setattr(services, "current_infrastructure_status", lambda: status)

    def detail(dep):
        url = reverse("portal-system-department", args=(dep.pk,))
        return client.get(url).context["legal_status"]

    client.force_login(actor)
    fixtures._reauthenticate(client)
    assert (
        client.post(action_url(department, "designate"), {"confirmation": "on"}).status_code == 302
    )
    assert detail(department).can_confirm_scope
    assert detail(department).version is None
    url = action_url(department, "confirm")
    review = client.get(url)
    assert review.context["acceptance_identity"] == projected_identity
    payload = {
        "confirmation": "on",
        "acceptance_id": current.acceptance_id,
        "scope_reference": review.context["form"]["scope_reference"].value(),
    }
    assert client.post(url, payload).status_code == 302
    assert detail(department).version == current.agreement_version
    assert detail(guest).version is None
    assert (
        AuditEvent.objects.filter(
            action="organization.own_department_acceptance_scope_confirmed", department=department
        ).count()
        == 1
    )
    status = replace(status, state=InfrastructureState.NEW_REVISION)
    assert detail(department).version is None
    assert detail(department).state is DepartmentAcceptanceState.NEW_REVISION
    status = replace(status, state=InfrastructureState.UNAVAILABLE, acceptance=None)
    assert detail(department).version is None
    status = replace(
        status,
        state=InfrastructureState.ACCEPTED,
        acceptance=replace(current, acceptance_id=str(uuid.uuid4())),
    )
    assert detail(department).can_confirm_scope
    assert client.post(action_url(department, "confirm"), payload).context["confirmation_notice"]
    assert detail(department).version is None
    assert str(InfrastructureDepartmentAssociation.objects.get().confirmed_acceptance_id) == (
        current.acceptance_id
    )


@pytest.mark.parametrize("htmx", [False, True])
def test_stale_scope_confirmation_refreshes_reference_and_requires_new_confirmation(
    system_scope, client, monkeypatch, htmx, projected_identity
):
    actor, _, _, department, _ = system_scope
    association = InfrastructureDepartmentAssociation.objects.create(department=department)
    previous = ProjectedAcceptance(
        str(uuid.uuid4()),
        "1.0-beta",
        3,
        1,
        "a" * 64,
        "b" * 64,
        "c" * 64,
        "2026-11-25T10:00:00+00:00",
        "2026-11-25T10:00:00+00:00",
    )
    current = replace(previous, acceptance_id=str(uuid.uuid4()))
    status = InfrastructureStatus(InfrastructureState.ACCEPTED, OperatingModel.HOSTED, current)
    # The view can read the old projection immediately before the service
    # sees the replacement. Its refreshed form must use a fresh status read.
    reads = iter((replace(status, acceptance=previous), status))
    monkeypatch.setattr(views, "current_infrastructure_status", lambda: next(reads, status))
    monkeypatch.setattr(services, "current_infrastructure_status", lambda: status)
    client.force_login(actor)
    fixtures._reauthenticate(client)
    url = action_url(department, "confirm")
    headers = {"HTTP_HX_REQUEST": "true"} if htmx else {}
    assert client.get(url, **headers).context["acceptance"] == previous
    response = client.post(
        url, {"confirmation": "on", "acceptance_id": previous.acceptance_id}, **headers
    )
    form = response.context["form"]
    assert response.context["confirmation_notice"]
    assert response.context["acceptance"] == current
    assert str(form["acceptance_id"].value()) == current.acceptance_id
    assert not form["confirmation"].value()
    association.refresh_from_db()
    assert association.confirmed_acceptance_id is None
    refreshed = {"acceptance_id": current.acceptance_id}
    assert client.post(url, refreshed, **headers).context["form"].errors["confirmation"]
    assert client.post(url, {**refreshed, "confirmation": "on"}, **headers).status_code == (
        204 if htmx else 302
    )
    association.refresh_from_db()
    assert str(association.confirmed_acceptance_id) == current.acceptance_id

    status = replace(status, state=InfrastructureState.UNAVAILABLE, acceptance=None)
    response = client.post(url, {**refreshed, "confirmation": "on"}, **headers)
    detail = reverse("portal-system-department", args=(department.pk,))
    assert response["HX-Redirect" if htmx else "Location"] == detail


def test_scope_form_is_stale_after_removal_and_redesignation(
    system_scope, client, monkeypatch, projected_identity
):
    actor, _, _, department, _ = system_scope
    current = ProjectedAcceptance(
        str(uuid.uuid4()),
        "1.0-beta",
        3,
        1,
        "a" * 64,
        "b" * 64,
        "c" * 64,
        "2026-11-25T10:00:00+00:00",
        "2026-11-25T10:00:00+00:00",
    )
    status = InfrastructureStatus(InfrastructureState.ACCEPTED, OperatingModel.HOSTED, current)
    for module in (services, views):
        monkeypatch.setattr(module, "current_infrastructure_status", lambda: status)
    client.force_login(actor)
    fixtures._reauthenticate(client)
    url = action_url(department, "confirm")
    services.change_own_department(actor=actor, department=department, action="designate")
    previous_reference = client.get(url).context["form"]["scope_reference"].value()
    services.change_own_department(actor=actor, department=department, action="remove")
    services.change_own_department(actor=actor, department=department, action="designate")
    response = client.post(
        url,
        {
            "confirmation": "on",
            "acceptance_id": current.acceptance_id,
            "scope_reference": previous_reference,
        },
    )
    assert response.context["confirmation_notice"]
    assert not response.context["form"]["confirmation"].value()
    assert response.context["form"]["scope_reference"].value() != previous_reference
    assert InfrastructureDepartmentAssociation.objects.get().confirmed_acceptance_id is None


@pytest.mark.django_db(transaction=True)
def test_association_migration_leaves_prior_departments_unassigned():
    from tools.migration_catalog import disposable_database

    previous = [("organizations", "0001_squashed_0007_beta")]
    target = [("organizations", "0008_infrastructure_department_association")]
    with disposable_database() as db:
        executor = MigrationExecutor(db)
        executor.migrate(previous)
        state = executor.loader.project_state(previous).apps
        creator = state.get_model("accounts", "User").objects.create(email="owner@example.test")
        department = state.get_model("organizations", "Department").objects.create(
            name="Prior Department",
            short_code="PRIOR",
            created_by_id=creator.pk,
        )
        MigrationExecutor(db).migrate(target)
        assert not InfrastructureDepartmentAssociation.objects.exists()
        MigrationExecutor(db).migrate(executor.loader.graph.leaf_nodes())
        assert Department.objects.get(pk=department.pk).short_code == department.short_code
        assert not InfrastructureDepartmentAssociation.objects.exists()
