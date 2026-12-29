# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Shared explorer and focused, progressively enhanced file dialogs."""

from typing import cast
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import InvalidPage, Paginator
from django.db.models import Q
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods

from apps.accounts.reauth import require_recent_reauthentication
from apps.file_library import services
from apps.file_library.explorer import Sort, read_explorer
from apps.file_library.forms import ExplorerActionForm, StationSelectionForm
from apps.file_library.models import Entry, Library
from apps.file_library.views import identifier, readable_library, station_department_context
from apps.organizations.models import Station
from apps.reference_data.pdf_feedback import pdf_error_message, upload_message
from apps.reference_data.pdf_sandbox import PdfSanitizerError
from apps.reference_data.pdf_validation import PdfValidationError
from apps.reference_data.storage import StorageError


def finish(request, url):
    if request.headers.get("HX-Request"):
        return HttpResponse(status=204, headers={"HX-Redirect": url})
    return redirect(url)


@login_required
@require_GET
def explorer(request, library_id):
    try:
        direction = request.GET.get("direction", "asc")
        if direction not in {"asc", "desc"}:
            return HttpResponseBadRequest("Invalid sort direction.")
        model = read_explorer(
            actor=request.user,
            library_id=library_id,
            folder_id=identifier(request.GET.get("folder")),
            query=request.GET.get("q", ""),
            sort=cast(Sort, request.GET.get("sort", "name")),
            descending=direction == "desc",
            page=int(request.GET.get("page", "1")),
            page_size=int(request.GET.get("page_size", "25")),
        )
    except (Library.DoesNotExist, services.LibraryError, InvalidPage, ValueError) as error:
        raise Http404("The requested folder or page is unavailable.") from error
    if model.access_mode == services.ACCESS_HISTORICAL:
        require_recent_reauthentication(request, return_url=request.get_full_path())
    query = request.GET.copy()
    query.pop("page", None)
    previous = query.copy()
    previous["page"] = str(model.page.number - 1)
    following = query.copy()
    following["page"] = str(model.page.number + 1)
    station_department_id = (
        station_department_context(request.user, model.library)
        if model.access_mode == services.ACCESS_NORMAL
        else None
    )
    context = {
        "library": model.library,
        "access_mode": model.access_mode,
        "department_files_url": (
            reverse("file-library-department", args=(station_department_id,))
            if station_department_id
            else None
        ),
        "current_folder": model.current_folder,
        "breadcrumbs": model.breadcrumbs,
        "items": model.items,
        "page": model.page,
        "query": model.query,
        "sort": model.sort,
        "direction": direction,
        "can_manage_files": model.access_mode == services.ACCESS_NORMAL,
        "can_delete_files": model.access_mode != services.ACCESS_HISTORICAL,
        "previous_querystring": previous.urlencode(),
        "next_querystring": following.urlencode(),
    }
    return render(
        request,
        "file_library/_explorer_listing.html"
        if request.headers.get("HX-Request")
        and not request.headers.get("HX-History-Restore-Request")
        else "file_library/explorer.html",
        context,
    )


ACTION_LABELS = {
    "upload": ("Upload PDFs", "Upload PDFs"),
    "new-folder": ("New folder", "Create folder"),
    "rename": ("Rename", "Save name"),
    "move": ("Move", "Move here"),
    "replace": ("Replace PDF", "Replace PDF"),
    "delete": ("Delete", "Delete"),
}


@login_required
@require_http_methods(["GET", "POST"])
def action(request, library_id, action):
    if action not in ACTION_LABELS:
        raise Http404
    library, access = readable_library(request.user, library_id)
    if access == services.ACCESS_HISTORICAL:
        raise PermissionDenied
    data = request.POST if request.method == "POST" else request.GET
    try:
        current = services.parent_entry(library, identifier(data.get("folder")))
        breadcrumbs = services.folder_ancestry(library, current)
        entry = None
        if action not in {"upload", "new-folder"}:
            entry_id = identifier(data.get("entry"))
            if not entry_id:
                raise services.LibraryError("Select an item.")
            entry = services.scoped_entry(library, entry_id)
            if action == "replace" and entry.is_folder:
                raise services.LibraryError("Select a PDF document.")
        destination = services.parent_entry(library, identifier(data.get("destination")))
        destination_path = services.folder_ancestry(library, destination)
    except services.LibraryError as error:
        raise Http404 from error
    form = ExplorerActionForm(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        action=action,
        initial={"name": entry.name if entry else ""},
    )
    if request.method == "POST" and form.is_valid():
        common = {"actor": request.user, "library_id": library.id}
        try:
            if action in {"upload", "replace"}:
                uploads = (
                    form.cleaned_data["pdfs"] if action == "upload" else [form.cleaned_data["pdf"]]
                )
                for upload in uploads:
                    try:
                        stored, links_removed = services.upload_pdf_with_feedback(
                            **common,
                            upload=upload,
                            parent_id=current.id if current else None,
                            replace_id=entry.id if action == "replace" and entry else None,
                        )
                        messages.success(
                            request,
                            upload_message(
                                stored.name if action == "replace" else upload.name,
                                links_removed,
                                replaced=action == "replace",
                            ),
                        )
                    except (services.LibraryError, ValidationError) as error:
                        form.add_error(None, f"{upload.name}: {error}")
                    except (PdfValidationError, PdfSanitizerError, StorageError, OSError) as error:
                        form.add_error(
                            None, f"{upload.name}: {pdf_error_message(error, library=True)}"
                        )
            elif action == "new-folder":
                services.create_folder(
                    **common,
                    name=form.cleaned_data["name"],
                    parent_id=current.id if current else None,
                )
            elif action == "rename":
                if entry is None:
                    raise Http404("The selected item is unavailable in this library.")
                services.edit_entry(**common, entry_id=entry.id, name=form.cleaned_data["name"])
            elif action == "move":
                if entry is None:
                    raise Http404("The selected item is unavailable in this library.")
                services.edit_entry(
                    **common,
                    entry_id=entry.id,
                    move=True,
                    parent_id=destination.id if destination else None,
                )
            elif action == "delete":
                if entry is None:
                    raise Http404("The selected item is unavailable in this library.")
                services.delete_entry(**common, entry_id=entry.id)
            if not form.errors:
                if action not in {"upload", "replace"}:
                    messages.success(request, "Library updated.")
                url = reverse("file-library-explorer", args=(library.id,))
                if current and Entry.objects.filter(pk=current.id).exists():
                    url += "?" + urlencode({"folder": str(current.id)})
                return finish(request, url)
        except (services.LibraryError, ValidationError) as error:
            form.add_error("name" if action in {"rename", "new-folder"} else None, str(error))
    destinations = None
    if action == "move":
        if entry is None:
            raise Http404("The selected item is unavailable in this library.")
        try:
            destinations = Paginator(
                library.entries.filter(is_folder=True, parent=destination)
                .exclude(pk=entry.pk)
                .order_by("name", "id"),
                25,
            ).page(request.GET.get("page", 1))
        except InvalidPage as error:
            raise Http404 from error
    for name in form.errors:
        if name in form.fields:
            form.fields[name].widget.attrs.update(
                {"aria-invalid": "true", "aria-describedby": f"id_{name}_error"}
            )
    context = {
        "library": library,
        "entry": entry,
        "current_folder": current,
        "folder_display_path": " / ".join(["Files", *(folder.name for folder in breadcrumbs)]),
        "destination": destination,
        "destination_path": destination_path,
        "destinations": destinations,
        "form": form,
        "action": action,
        "modal_title": ACTION_LABELS[action][0],
        "is_modal": bool(request.headers.get("HX-Request")),
        "submit_label": ACTION_LABELS[action][1],
        "action_url": request.get_full_path(),
        "multipart": action in {"upload", "replace"},
        "max_file_bytes": min(settings.MAX_PDF_INPUT_BYTES, settings.FILE_LIBRARY_MAX_FILE_BYTES),
        "back_url": reverse("file-library-explorer", args=(library.id,))
        + ("?" + urlencode({"folder": str(current.id)}) if current else ""),
    }
    return render(
        request,
        "file_library/_action_dialog.html"
        if request.headers.get("HX-Request")
        else "file_library/action.html",
        context,
    )


@login_required
@require_http_methods(["GET", "POST"])
def choose_station(request, library_id):
    library = get_object_or_404(Library, pk=library_id)
    services.require_library(request.user, library)
    department_id = library.department_id or station_department_context(request.user, library)
    if department_id is None:
        raise PermissionDenied
    data = request.POST if request.method == "POST" else request.GET
    query = data.get("station_q", "").strip()[:255]
    form = StationSelectionForm(
        request.POST if request.method == "POST" else None,
        department_id=department_id,
        query=query,
        initial={"station_id": library.station_id} if not query else None,
    )
    if request.method == "POST" and form.is_valid():
        station_library = services.get_library(
            request.user, station_id=form.cleaned_data["station_id"].id
        )
        return finish(request, reverse("file-library", args=(station_library.id,)))
    selected = form["station_id"].value()
    selected_label = next((label for value, label in form.options if value == str(selected)), "")
    context = {
        "library": library,
        "department_id": department_id,
        "station_form": form,
        "is_modal": bool(request.headers.get("HX-Request")),
        "station_query": query,
        "selected_station": selected if selected_label else "",
        "selected_label": selected_label,
    }
    return render(
        request,
        "file_library/_station_access_dialog.html"
        if request.headers.get("HX-Request")
        else "file_library/station_access.html",
        context,
    )


@login_required
@require_GET
def station_search(request, department_id):
    services.require_scope(request.user, department_id=department_id)
    query = request.GET.get("q", "").strip()[:255]
    results = Station.objects.filter(
        department_id=department_id, active=True, retired_at__isnull=True
    )
    if query:
        results = results.filter(Q(name__icontains=query) | Q(short_code__icontains=query))
    return render(
        request,
        "file_library/_station_search_results.html",
        {"results": results.order_by("name", "id")[:20], "search_query": query},
    )
