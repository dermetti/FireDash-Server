# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# ruff: noqa: F811
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.file_library import services
from apps.file_library.models import CapacityReview, Entry, Library, TemporaryStationAccess
from apps.file_library.tests.helpers import legacy_grant, tablet_for
from apps.file_library.tests.test_libraries import (  # noqa: F401
    library_for,
    pdf,
    pdf_pipeline,
    scope,
)
from apps.file_library.tests.test_management_ux import reauth
from apps.publications.models import DatasetScopeState

pytestmark = pytest.mark.django_db


def url(library, action=None):
    return (
        reverse("file-library-explorer-action", args=(library.id, action))
        if action
        else reverse("file-library-explorer", args=(library.id,))
    )


def normal(scope, role):
    actor = scope[1] if role == "station" else scope[0]
    library = (
        library_for(scope)
        if role == "department"
        else services.get_library(actor, station_id=scope[5].id)
    )
    return actor, library


@pytest.mark.parametrize("role", ["department", "station", "inherited_station"])
def test_same_parent_explorer_navigation_and_full_operations(client, scope, role, pdf_pipeline):
    actor, library = normal(scope, role)
    client.force_login(actor)
    parent = client.get(reverse("file-library", args=(library.id,)))
    assert parent.status_code == 200
    index_library = library_for(scope) if role == "inherited_station" else library
    assert client.get(reverse("file-library-index")).url == reverse(
        "file-library", args=(index_library.id,)
    )
    response = client.get(url(library))
    assert response.status_code == 200
    assert response.context["can_manage_files"] and response.context["can_delete_files"]
    if role == "inherited_station":
        department_files = reverse("file-library-department", args=(scope[3].id,))
        assert (
            parent.context["department_files_url"]
            == response.context["department_files_url"]
            == department_files
        )
        assert parent.context["station_selector_url"] == reverse(
            "file-library-choose-station", args=(library.id,)
        )
    elif role == "station":
        assert parent.context["department_files_url"] is None
        assert parent.context["station_selector_url"] is None
        assert response.context["department_files_url"] is None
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
    assert all(
        event.station_id == library.station_id and event.department_id == scope[3].id
        for event in events
    )


@pytest.mark.parametrize("role", ["department", "station"])
def test_search_sort_pagination_and_breadcrumbs_are_shared(client, scope, role):
    actor, library = normal(scope, role)
    root = services.create_folder(actor=actor, library_id=library.id, name="Plans")
    child = services.create_folder(
        actor=actor, library_id=library.id, parent_id=root.id, name="Nested"
    )
    Entry.objects.bulk_create(
        [
            Entry(
                library=library,
                parent=child,
                name=f"Result {index:02}",
                is_folder=True,
                modified_by=actor,
            )
            for index in range(30)
        ]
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
    Entry.objects.bulk_create(
        [
            Entry(
                library=library,
                parent=None,
                name=f"Destination {index:02}",
                is_folder=True,
                modified_by=actor,
            )
            for index in range(27)
        ]
    )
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


def test_recursive_deletions_keep_normal_station_access(client, scope, pdf_pipeline):
    admin, _, _, department, _, station, _ = scope
    library = services.get_library(admin, station_id=station.id)
    grant = legacy_grant(admin, station, expired=True)
    root = services.create_folder(actor=admin, library_id=library.id, name="Root")
    nested = services.create_folder(
        actor=admin, library_id=library.id, name="Nested", parent_id=root.id
    )
    document = services.upload_pdf(
        actor=admin, library_id=library.id, upload=pdf(), parent_id=nested.id
    )
    spare = services.create_folder(actor=admin, library_id=library.id, name="Spare")
    client.force_login(admin)
    assert (
        client.post(url(library, "rename"), {"entry": root.id, "name": "Renamed"}).status_code
        == 302
    )
    assert (
        client.post(url(library, "move"), {"entry": nested.id, "destination": spare.id}).status_code
        == 302
    )
    failed = client.post(url(library, "delete"), {"entry": spare.id, "confirm": "no"})
    assert failed.status_code == 200 and library.entries.count() == 4
    for item in (spare, root):
        result = client.post(
            url(library, "delete"), {"entry": item.id, "confirm": "yes"}, HTTP_HX_REQUEST="true"
        )
        assert result.status_code == 204 and result["HX-Redirect"] == url(library)
        assert client.get(url(library)).context["access_mode"] == services.ACCESS_NORMAL
    assert not library.entries.exists()
    library.refresh_from_db()
    state = DatasetScopeState.objects.get(station=station, dataset_type_code="station_files")
    assert library.usage_bytes == 0 and state.source_revision == library.source_revision
    assert state.dirty_since is not None
    assert document.content_id and services.collect_content(document.content_id)
    event = AuditEvent.objects.get(action="file_library.deleted", target_uuid=spare.id)
    assert (event.actor_user_id, event.department_id, event.station_id) == (
        admin.id,
        department.id,
        station.id,
    )
    assert event.metadata["item_count"] == 3 and event.metadata["elevated"] is False
    grant.refresh_from_db()
    assert grant.revoked_at is None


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
    assert client.get(reverse("file-library-choose-station", args=(library.id,))).status_code == 403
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


def test_department_admin_cannot_read_or_mutate_foreign_station_files(client, scope, pdf_pipeline):
    admin, _, owner, department, outside, station, _ = scope
    foreign_station = outside.stations.create(name="Foreign station", short_code="FOREIGN")
    foreign = services.get_library(owner, station_id=foreign_station.id)
    foreign_file = services.upload_pdf(actor=owner, library_id=foreign.id, upload=pdf())
    foreign_folder = services.create_folder(
        actor=owner, library_id=foreign.id, name="Foreign folder"
    )
    foreign.refresh_from_db()
    own = services.get_library(admin, station_id=station.id)
    document = services.upload_pdf(actor=admin, library_id=own.id, upload=pdf())
    client.force_login(admin)
    parent = reverse("file-library", args=(foreign.id,))
    assert client.get(parent).status_code == 404
    assert client.get(url(foreign), {"folder": foreign_folder.id}).status_code == 403
    assert client.get(reverse("station-data-hub", args=(foreign_station.id,))).status_code == 403
    assert (
        client.get(reverse("file-library-station", args=(foreign_station.id,))).status_code == 403
    )
    for suffix in ("", "?download=1"):
        assert (
            client.get(
                reverse("file-library-document", args=(foreign.id, foreign_file.id)) + suffix
            ).status_code
            == 404
        )
    for action, data in (
        ("upload", {"pdfs": [pdf()]}),
        ("new-folder", {"name": "Denied"}),
        ("rename", {"entry": foreign_file.id, "name": "Denied.pdf"}),
        ("move", {"entry": foreign_file.id, "destination": foreign_folder.id}),
        ("replace", {"entry": foreign_file.id, "pdf": pdf()}),
        ("delete", {"entry": foreign_file.id, "confirm": "yes"}),
    ):
        assert client.get(url(foreign, action), {"entry": foreign_file.id}).status_code == 404
        assert client.post(url(foreign, action), data).status_code == 404
    for action in (
        "upload",
        "replace",
        "rename",
        "move",
        "delete",
        "folder",
        "library_name",
        "publish",
    ):
        assert client.post(parent, {"action": action, "entry": foreign_file.id}).status_code == 404
    assert client.get(url(own), {"folder": foreign_folder.id}).status_code == 404
    assert (
        client.post(
            url(own, "move"), {"entry": document.id, "destination": foreign_folder.id}
        ).status_code
        == 404
    )
    assert client.get(reverse("publications-list", args=(outside.id,))).status_code == 404
    assert client.get(reverse("publications-list", args=(department.id,))).status_code == 200
    assert Library.objects.get(pk=foreign.id).source_revision == foreign.source_revision


def test_station_dialog_full_navigation_and_independent_contexts(client, scope):
    admin, station_admin, _, department, _, station, second = scope
    library = library_for(scope)
    client.force_login(admin)
    department_parent = reverse("file-library", args=(library.id,))
    choose = reverse("file-library-choose-station", args=(library.id,))
    department_page = client.get(department_parent)
    assert department_page.context["station_selector_url"] == choose
    assert choose.encode() in department_page.content
    assert b"/station-access/" not in department_page.content
    modal = client.get(choose, HTTP_HX_REQUEST="true")
    assert modal.templates[0].name == "file_library/_station_access_dialog.html"
    assert not modal.context["selected_station"]
    assert b'name="confirm"' not in modal.content
    assert b"station-access/activate/" not in modal.content
    csrf = Client(enforce_csrf_checks=True)
    csrf.force_login(admin)
    assert csrf.post(choose, {"station_id": station.id}).status_code == 403
    for item in (station, second):
        assert client.get(reverse("station-data-hub", args=(item.id,))).status_code == 200
    selection = client.post(choose, {"station_id": station.id}, HTTP_HX_REQUEST="true")
    first = Library.objects.get(station=station)
    second_library = Library.objects.get(station=second)
    first_parent = reverse("file-library", args=(first.id,))
    second_parent = reverse("file-library", args=(second_library.id,))
    assert selection.status_code == 204 and selection["HX-Redirect"] == first_parent
    assert client.get(reverse("file-library-station", args=(station.id,))).url == first_parent
    parent = client.get(first_parent)
    assert parent.templates[0].name == "file_library/library.html"
    assert parent.context["library"].station == station
    assert (
        parent.context["is_station_library_admin"] and parent.context["publication"]["can_publish"]
    )
    switch = parent.context["station_selector_url"]
    assert switch == reverse("file-library-choose-station", args=(first.id,))
    fallback = client.get(switch)
    assert fallback.templates[0].name == "file_library/station_access.html"
    assert fallback.context["selected_station"] == station.id
    station_label = f"{station.name} ({station.short_code})"
    assert fallback.context["selected_label"] == station_label
    assert f'data-station-label="{station_label}"'.encode() in fallback.content
    assert f'value="{station_label}" disabled'.encode() in fallback.content
    assert f"Selected: {station_label}".encode() in fallback.content
    assert b'<select id="station-select-fallback" name="station_id"' in fallback.content
    assert any(
        template.name == "file_library/_station_combobox.html" for template in modal.templates
    )
    assert b"components/station_combobox.js" in department_page.content
    assert first_parent.encode() in fallback.content
    assert client.post(switch, {"station_id": second.id}).url == second_parent
    for target, expected in ((second_library, second), (first, station), (second_library, second)):
        page = client.get(url(target))
        assert page.templates[0].name == "file_library/explorer.html"
        assert page.context["library"].station == expected
        assert client.get(page.context["department_files_url"]).url == department_parent
    assert not StationAdminAssignment.objects.filter(user=admin).exists()
    assert not TemporaryStationAccess.objects.exists()
    assert "pending_reauth" not in client.session
    client.force_login(station_admin)
    assert client.get(choose).status_code == 403
    assert client.get(switch).status_code == 403
    assert client.get(second_parent).status_code == 404
    assert client.get(reverse("file-library-department", args=(department.id,))).status_code == 403


@pytest.mark.parametrize("role", ["department", "station", "inherited_station"])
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
    client.force_login(scope[1] if role == "department" else scope[2])
    assert (
        client.post(parent_url, {"action": "library_name", "name": "Wrong scope"}).status_code
        == 404
    )
    library.refresh_from_db()
    assert library.name == "New library" and library.source_revision == revision + 1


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
    former = Client()
    original_email = station_admin.email
    assert former.login(username=original_email, password="password")
    assignment = StationAdminAssignment.objects.get(user=station_admin, station=station)
    retire_station(actor=admin, station=station)
    assignment.refresh_from_db()
    station_admin.refresh_from_db()
    assert assignment.status == "REVOKED" and not station_admin.is_active

    client.force_login(admin)
    assert reverse("accounts-reauthenticate") in client.get(url(library)).url
    reauth(client)
    listing = client.get(url(library))
    assert listing.context["access_mode"] == services.ACCESS_HISTORICAL
    assert listing.context["department_files_url"] is None
    assert not listing.context["can_manage_files"] and not listing.context["can_delete_files"]
    assert client.get(reverse("station-data-hub", args=(station.id,))).status_code == 403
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
    outsider.refresh_from_db()
    assert outsider.is_active
    client.force_login(outsider)
    for path, denied in [(download, 404), (url(library), 403)]:
        response = client.get(path)
        assert response.status_code == denied
        assert b"%PDF" not in response.content and document.name.encode() not in response.content
        response = former.get(path)
        assert response.status_code == 302
        assert response["Location"] == f"{reverse('accounts-login')}?next={path}"
        assert response.wsgi_request.user.is_anonymous and not response.content
    assert not former.login(username=original_email, password="password")
    assert not former.login(username=station_admin.email, password="password")
