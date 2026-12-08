# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# ruff: noqa: F811
from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.file_library import services
from apps.file_library.models import CapacityReview, Entry, Library
from apps.file_library.tests.helpers import tablet_for
from apps.file_library.tests.test_libraries import (  # noqa: F401
    library_for,
    pdf,
    pdf_pipeline,
    scope,
)
from apps.file_library.tests.test_management_ux import reauth

pytestmark = pytest.mark.django_db


def url(library, action=None):
    return (
        reverse("file-library-explorer-action", args=(library.id, action))
        if action
        else reverse("file-library-explorer", args=(library.id,))
    )


def normal(scope, role):
    actor = scope[0] if role == "department" else scope[1]
    library = (
        library_for(scope)
        if role == "department"
        else services.get_library(actor, station_id=scope[5].id)
    )
    return actor, library


@pytest.mark.parametrize("role", ["department", "station"])
def test_same_parent_explorer_navigation_and_full_operations(client, scope, role, pdf_pipeline):
    actor, library = normal(scope, role)
    client.force_login(actor)
    parent = client.get(reverse("file-library", args=(library.id,)))
    assert parent.status_code == 200
    assert client.get(reverse("file-library-index")).url == reverse(
        "file-library", args=(library.id,)
    )
    response = client.get(url(library))
    assert response.status_code == 200
    for action in ("upload", "new-folder"):
        for headers in ({}, {"HTTP_HX_REQUEST": "true"}):
            page = client.get(url(library, action), **headers)
            assert page.status_code == 200
    assert client.post(url(library, "new-folder"), {"name": "Plans"}).status_code == 302
    folder = library.entries.get(name="Plans")
    uploaded = client.post(url(library, "upload"), {"folder": str(folder.id), "pdfs": [pdf()]})
    assert uploaded.status_code == 302 and uploaded.url == url(library) + "?folder=" + str(
        folder.id
    )
    document = library.entries.get(is_folder=False)
    doc_id = document.id
    listing = client.get(url(library), {"folder": folder.id})
    assert [entry.id for entry in listing.context["page"]] == [document.id]
    for action in ("rename", "move", "replace", "delete"):
        modal = client.get(url(library, action), {"entry": document.id}, HTTP_HX_REQUEST="true")
        assert modal.status_code == 200
    renamed = client.post(
        url(library, "rename"), {"entry": doc_id, "name": "Map.pdf"}, HTTP_HX_REQUEST="true"
    )
    assert renamed.status_code == 204 and renamed["HX-Redirect"] == url(library)
    assert (
        client.post(url(library, "move"), {"entry": doc_id, "destination": ""}).status_code == 302
    )
    assert (
        client.post(
            url(library, "replace"), {"entry": doc_id, "pdf": pdf("replacement.pdf", pages=2)}
        ).status_code
        == 302
    )
    document.refresh_from_db()
    assert document.id == doc_id and document.name == "Map.pdf" and document.parent_id is None
    for suffix in ("", "?download=1"):
        response = client.get(reverse("file-library-document", args=(library.id, doc_id)) + suffix)
        assert response.status_code == 200
        assert b"%PDF" in b"".join(response.streaming_content)
        assert response["Cache-Control"] == "private, no-store"
    missing = client.post(url(library, "delete"), {"entry": doc_id})
    assert missing.status_code == 200
    assert Entry.objects.filter(pk=doc_id).exists()
    assert (
        client.post(url(library, "delete"), {"entry": doc_id, "confirm": "yes"}).status_code == 302
    )
    assert not Entry.objects.filter(pk=doc_id).exists()
    library.refresh_from_db()
    assert library.source_revision == 6 and library.usage_bytes == 0
    events = AuditEvent.objects.filter(action__startswith="file_library.")
    assert events.count() == 6 and all(event.actor_user_id == actor.id for event in events)
    assert all(event.station_id == library.station_id for event in events)


@pytest.mark.parametrize("role", ["department", "station"])
def test_search_sort_pagination_and_breadcrumbs_are_shared(client, scope, role):
    actor, library = normal(scope, role)
    root = services.create_folder(actor=actor, library_id=library.id, name="Plans")
    child = services.create_folder(
        actor=actor, library_id=library.id, parent_id=root.id, name="Nested"
    )
    for index in range(30):
        services.create_folder(
            actor=actor, library_id=library.id, parent_id=child.id, name=f"Result {index:02}"
        )
    client.force_login(actor)
    response = client.get(url(library), {"folder": child.id})
    assert [entry.name for entry in response.context["page"]] == [
        f"Result {i:02}" for i in range(25)
    ]
    assert response.context["page"].paginator.count == 30
    assert [entry.id for entry in response.context["breadcrumbs"]] == [root.id, child.id]
    second = client.get(
        url(library),
        {"q": "Result", "sort": "name", "direction": "desc", "page": 2},
        HTTP_HX_REQUEST="true",
    )
    assert [entry.name for entry in second.context["page"]] == [
        f"Result {i:02}" for i in range(4, -1, -1)
    ]
    assert second.context["page"].number == 2
    assert not client.get(url(library), {"q": "no match"}).context["items"]
    for sort in ("name", "size", "modified"):
        assert client.get(url(library), {"sort": sort, "direction": "desc"}).status_code == 200
    for query in (
        {"folder": "invalid"},
        {"folder": root.id, "page": 999},
        {"page": 0},
        {"page_size": 101},
        {"sort": "invalid"},
        {"direction": "invalid"},
    ):
        assert client.get(url(library), query).status_code in (400, 404)


@pytest.mark.parametrize("role", ["department", "station"])
def test_action_errors_preserve_values_and_move_browser(client, scope, role, pdf_pipeline):
    actor, library = normal(scope, role)
    folder = services.create_folder(actor=actor, library_id=library.id, name="Folder")
    child = services.create_folder(
        actor=actor, library_id=library.id, parent_id=folder.id, name="Child"
    )
    client.force_login(actor)
    for index in range(27):
        services.create_folder(actor=actor, library_id=library.id, name=f"Destination {index:02}")
    move = client.get(url(library, "move"), {"entry": folder.id})
    assert len(move.context["destinations"]) == 25
    assert (
        client.get(url(library, "move"), {"entry": folder.id, "page": 2})
        .context["destinations"]
        .paginator.count
        == 27
    )
    denied = client.post(url(library, "move"), {"entry": folder.id, "destination": child.id})
    assert denied.status_code == 200 and denied.context["form"].errors
    folder.refresh_from_db()
    assert folder.parent_id is None
    document = services.upload_pdf(actor=actor, library_id=library.id, upload=pdf())
    renamed = client.post(
        url(library, "rename"), {"entry": document.id, "name": "invalid"}, HTTP_HX_REQUEST="true"
    )
    assert renamed.status_code == 200
    assert renamed.context["form"].errors
    invalid = client.post(
        url(library, "upload"),
        {"pdfs": [pdf("accepted.pdf"), SimpleUploadedFile("bad.txt", b"bad")]},
    )
    assert invalid.status_code == 200
    assert library.entries.filter(name="accepted.pdf").exists()
    empty = client.post(url(library, "upload"))
    assert empty.status_code == 200 and empty.context["form"].errors
    tablet_for(scope, free=100, total=1000)
    accepted = client.post(url(library, "upload"), {"pdfs": [pdf("capacity.pdf")]})
    assert accepted.status_code == 302
    assert not CapacityReview.objects.filter(library=library).exists()
    assert library.entries.filter(name="capacity.pdf").exists()


def test_temporary_parent_and_shared_explorer_restrict_consume_and_expire(
    client, scope, pdf_pipeline
):
    admin, station_admin, _, _, _, station, _ = scope
    library = services.get_library(station_admin, station_id=station.id)
    document = services.upload_pdf(actor=station_admin, library_id=library.id, upload=pdf())
    access = services.activate_temporary_access(actor=admin, station=station)
    client.force_login(admin)
    for action in ("upload", "new-folder", "rename", "move", "replace"):
        assert client.get(url(library, action), {"entry": document.id}).status_code == 403
        assert client.post(url(library, action), {"entry": document.id}).status_code == 403
    assert (
        client.post(reverse("file-library", args=(library.id,)), {"action": "publish"}).status_code
        == 403
    )
    failed = client.post(url(library, "delete"), {"entry": document.id, "confirm": "no"})
    assert failed.status_code == 200 and services.active_temporary_access(admin).id == access.id
    result = client.post(
        url(library, "delete"), {"entry": document.id, "confirm": "yes"}, HTTP_HX_REQUEST="true"
    )
    assert result.status_code == 204 and result["HX-Redirect"] == reverse("file-library-index")
    access.refresh_from_db()
    assert access.revoked_at is not None and not Entry.objects.filter(pk=document.pk).exists()
    assert client.get(url(library)).status_code == 403
    assert (
        client.get(reverse("file-library-document", args=(library.id, document.id))).status_code
        == 404
    )
    replacement = services.upload_pdf(actor=station_admin, library_id=library.id, upload=pdf())
    access = services.activate_temporary_access(actor=admin, station=station)
    access.activated_at = timezone.now() - timedelta(hours=1)
    access.expires_at = timezone.now() - timedelta(seconds=1)
    access.save(update_fields=("activated_at", "expires_at"))
    denied = client.post(url(library, "delete"), {"entry": replacement.id, "confirm": "yes"})
    assert denied.status_code == 404
    assert Entry.objects.filter(pk=replacement.id).exists()
    assert (
        client.get(reverse("file-library-document", args=(library.id, replacement.id))).status_code
        == 404
    )
    assert client.get(url(library)).status_code == 403
    access.refresh_from_db()
    assert access.revocation_reason == "expired"
    assert AuditEvent.objects.filter(
        action="file_library.temporary_access_expired", target_uuid=access.id
    ).exists()


def test_all_direct_routes_reauthorize_and_never_reveal_foreign_entries(
    client, scope, pdf_pipeline
):
    admin, station_admin, other, department, _, station, second = scope
    library = library_for(scope)
    document = services.upload_pdf(actor=admin, library_id=library.id, upload=pdf("secret.pdf"))
    system = User.objects.create_user("explorer-system@example.test", "System", "password")
    SystemRole.objects.create(user=system, role="SYSTEM_ADMIN", created_by=system)
    for actor in (station_admin, other, system):
        client.force_login(actor)
        assert client.get(url(library)).status_code == 403
        for action in ("upload", "new-folder", "rename", "move", "replace", "delete"):
            for response in (
                client.get(url(library, action), {"entry": document.id}),
                client.post(url(library, action), {"entry": document.id, "confirm": "yes"}),
            ):
                assert response.status_code == 404 and b"secret.pdf" not in response.content
        for suffix in ("", "?download=1"):
            assert (
                client.get(
                    reverse("file-library-document", args=(library.id, document.id)) + suffix
                ).status_code
                == 404
            )
        assert (
            client.get(reverse("file-library-station-search", args=(department.id,))).status_code
            == 403
        )
    station_library = services.get_library(station_admin, station_id=station.id)
    foreign_folder = services.create_folder(actor=admin, library_id=library.id, name="Foreign")
    client.force_login(station_admin)
    assert client.get(url(station_library), {"folder": foreign_folder.id}).status_code == 404
    assert client.get(url(station_library, "rename"), {"entry": document.id}).status_code == 404
    assert (
        client.post(
            url(station_library, "move"), {"entry": document.id, "destination": foreign_folder.id}
        ).status_code
        == 404
    )
    assert (
        client.get(reverse("file-library-station-access-choose", args=(library.id,))).status_code
        == 403
    )
    assert client.get(reverse("publications-list", args=(department.id,))).status_code == 403
    other_station = Library.objects.create(station=second)
    assert client.get(url(other_station)).status_code == 403
    StationAdminAssignment.objects.filter(user=station_admin).update(
        status="REVOKED", revoked_at=timezone.now(), revoked_by=admin
    )
    assert client.get(url(station_library)).status_code == 403
    client.force_login(admin)
    csrf = Client(enforce_csrf_checks=True)
    csrf.force_login(admin)
    assert csrf.post(url(library, "new-folder"), {"name": "Denied"}).status_code == 403
    DepartmentMembership.objects.filter(user=admin).update(status="SUSPENDED")
    assert client.post(url(library, "new-folder"), {"name": "Denied"}).status_code == 404
    client.logout()
    assert client.get(url(library)).status_code == 302


def test_station_dialog_bounded_search_fallback_reauth_and_stale_choice(client, scope):
    admin, station_admin, _, department, outside, station, _ = scope
    library = library_for(scope)
    from apps.organizations.models import Station

    Station.objects.bulk_create(
        [
            Station(department=department, name=f"Similar {i:03}", short_code=f"S{i:03}")
            for i in range(120)
        ]
    )
    Station.objects.create(department=outside, name="Foreign station", short_code="FOREIGN")
    inactive = Station.objects.create(
        department=department, name="Inactive station", short_code="OFF", active=False
    )
    client.force_login(admin)
    choose = reverse("file-library-station-access-choose", args=(library.id,))
    response = client.get(choose, HTTP_HX_REQUEST="true")
    assert len(response.context["station_access_form"].options) == 25
    endpoint = reverse("file-library-station-search", args=(department.id,))
    result = client.get(endpoint, {"q": "Similar"})
    assert (
        "Foreign station" not in result.content.decode()
        and "Inactive station" not in result.content.decode()
    )
    result = client.get(choose, {"station_q": "S119"})
    assert len(result.context["station_access_form"].options) == 1
    post = reverse("file-library-station-access-select")
    assert client.post(
        post, {"department_id": department.id, "station_id": station.id, "confirm": "yes"}
    ).url.startswith(reverse("accounts-reauthenticate"))
    assert choose in client.session["pending_reauth"]["return_url"]
    reauth(client)
    result = client.post(
        post,
        {"department_id": department.id, "station_id": station.id, "confirm": "yes"},
        HTTP_HX_REQUEST="true",
    )
    assert result.status_code == 204 and result["HX-Redirect"] == reverse(
        "file-library", args=(Library.objects.get(station=station).id,)
    )
    result = client.post(
        post,
        {"department_id": department.id, "station_id": inactive.id, "confirm": "yes"},
        HTTP_HX_REQUEST="true",
    )
    assert result.status_code == 200 and result.context["station_access_form"].errors
    client.force_login(station_admin)
    assert client.get(choose).status_code == 403 and client.get(endpoint).status_code == 403


@pytest.mark.parametrize("role", ["department", "station"])
def test_library_rename_overview_form_and_authorization(client, scope, role):
    actor, library = normal(scope, role)
    parent_url = reverse("file-library", args=(library.id,))
    client.force_login(actor)
    library.refresh_from_db()
    revision, usage, original_name = library.source_revision, library.usage_bytes, library.name

    for invalid in ("", "../invalid", "x" * 256):
        response = client.post(parent_url, {"action": "library_name", "name": invalid})
        assert response.status_code == 200
        library.refresh_from_db()
        assert library.name == original_name and library.source_revision == revision
    response = client.post(
        parent_url, {"action": "library_name", "name": "New library"}, follow=True
    )
    assert response.status_code == 200
    assert response.redirect_chain == [(parent_url, 302)]
    library.refresh_from_db()
    assert library.name == "New library" and library.source_revision == revision + 1
    assert library.usage_bytes == usage
    event = AuditEvent.objects.get(action="file_library.library_renamed", target_uuid=library.id)
    assert event.actor_user_id == actor.id and event.station_id == library.station_id
    assert not library.entries.exists()
    # Saving the same name remains a no-op in the authoritative service.
    client.post(parent_url, {"action": "library_name", "name": "New library"})
    library.refresh_from_db()
    assert library.source_revision == revision + 1
    assert AuditEvent.objects.filter(action="file_library.library_renamed").count() == 1
    assert (
        Client(enforce_csrf_checks=True).post(parent_url, {"action": "library_name"}).status_code
        == 403
    )
    client.force_login(scope[2])
    assert client.get(parent_url, {"rename": "1"}).status_code == 404
    assert client.post(parent_url, {"action": "library_name", "name": "Foreign"}).status_code == 404
    client.force_login(scope[1] if role == "department" else scope[0])
    assert client.post(
        parent_url, {"action": "library_name", "name": "Wrong scope"}
    ).status_code == (404 if role == "department" else 403)
    library.refresh_from_db()
    assert library.name == "New library" and library.source_revision == revision + 1


def test_temporary_access_cannot_rename_library(client, scope):
    actor, library = normal(scope, "station")
    grant = services.activate_temporary_access(actor=scope[0], station=scope[5])
    client.force_login(scope[0])
    library.refresh_from_db()
    original_name, revision = library.name, library.source_revision
    for query in ({}, {"rename": "1"}):
        response = client.get(reverse("file-library", args=(library.id,)), query)
        assert response.status_code == 200
    assert (
        client.post(
            reverse("file-library", args=(library.id,)),
            {"action": "library_name", "name": "Denied"},
        ).status_code
        == 403
    )
    library.refresh_from_db()
    grant.refresh_from_db()
    assert library.name == original_name and library.source_revision == revision
    assert grant.revoked_at is None
    assert not AuditEvent.objects.filter(action="file_library.library_renamed").exists()


@pytest.mark.parametrize("role", ["department", "station"])
def test_move_destination_pagination_and_mutation(client, scope, role):
    actor, library = normal(scope, role)
    item = services.create_folder(actor=actor, library_id=library.id, name="Test")
    plans = services.create_folder(actor=actor, library_id=library.id, name="Plans")
    child = services.create_folder(
        actor=actor, library_id=library.id, name="Subfolder", parent_id=plans.id
    )
    Entry.objects.bulk_create(
        [
            Entry(
                library=library, parent=plans, name=f"Folder {i}", is_folder=True, modified_by=actor
            )
            for i in range(26)
        ]
    )
    client.force_login(actor)
    params = {"entry": item.id, "destination": plans.id}
    page = client.get(url(library, "move"), params)
    assert page.context["destinations"].has_next()
    second = client.get(url(library, "move"), params | {"page": 2}, HTTP_HX_REQUEST="true")
    assert second.context["destinations"].number == 2
    selected = client.get(url(library, "move"), params | {"destination": child.id})
    assert selected.context["destination"].id == child.id
    response = client.post(
        url(library, "move"), params | {"destination": child.id}, HTTP_HX_REQUEST="true"
    )
    assert response.status_code == 204
    item.refresh_from_db()
    assert item.parent_id == child.id


@pytest.mark.parametrize("role", ["department", "station"])
@pytest.mark.parametrize("action", ["rename", "move", "delete"])
def test_actions_reject_missing_or_invalid_entries(client, scope, role, action):
    actor, library = normal(scope, role)
    deleted = services.create_folder(actor=actor, library_id=library.id, name="Deleted")
    services.delete_entry(actor=actor, library_id=library.id, entry_id=deleted.id)
    library.refresh_from_db()
    revision = library.source_revision
    client.force_login(actor)
    events = AuditEvent.objects.count()
    for entry_id in (None, "invalid", "00000000-0000-0000-0000-000000000001", str(deleted.id)):
        data = {"name": "New name", "confirm": "yes", "destination": ""}
        if entry_id is not None:
            data["entry"] = entry_id
        for method in (client.get, client.post):
            for headers in ({}, {"HTTP_HX_REQUEST": "true"}):
                response = method(url(library, action), data, **headers)
                assert response.status_code == 404
    library.refresh_from_db()
    assert library.source_revision == revision
    assert AuditEvent.objects.count() == events
    assert not library.entries.exists()


@pytest.mark.django_db(transaction=True)
def test_retired_station_documents_allow_scoped_historical_read_only(client, scope, pdf_pipeline):
    from apps.organizations.services import retire_station
    from apps.publications.models import PublicationJob
    from apps.publications.services import delete_staged_publication

    admin, station_admin, outsider, _, _, station, _ = scope
    library = services.get_library(station_admin, station_id=station.pk)
    document = services.upload_pdf(actor=station_admin, library_id=library.pk, upload=pdf())
    job = PublicationJob.objects.get(station=station, status=PublicationJob.Status.PENDING)
    assert job.build_publication is not None
    delete_staged_publication(actor=admin, publication=job.build_publication)
    retire_station(actor=admin, station=station)

    client.force_login(admin)
    assert reverse("accounts-reauthenticate") in client.get(url(library)).url
    reauth(client)
    listing = client.get(url(library))
    assert listing.context["access_mode"] == services.ACCESS_HISTORICAL
    assert [entry.id for entry in listing.context["page"]] == [document.pk]
    assert (
        client.post(url(library, "delete"), {"entry": document.pk, "confirm": "yes"}).status_code
        == 403
    )
    assert client.post(url(library, "new-folder"), {"name": "No"}).status_code == 403
    download = reverse("file-library-document", args=[library.pk, document.pk])
    response = client.get(download)
    assert response.status_code == 200 and b"%PDF" in b"".join(response.streaming_content)
    response.close()
    for unauthorized in (outsider, station_admin):
        client.force_login(unauthorized)
        assert client.get(download).status_code == 404
        assert client.get(url(library)).status_code == 403
