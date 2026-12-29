# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import hashlib
import io
import uuid
from typing import cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404, HttpResponseGone
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from apps.accounts.reauth import require_recent_reauthentication
from apps.authorization.scopes import active_department_ids
from apps.file_library import services
from apps.file_library.models import Content, Entry, Library
from apps.file_library.publication import publication_state, publish_now
from apps.organizations.models import Station
from apps.reference_data.pdf_feedback import pdf_error_message, upload_message
from apps.reference_data.pdf_sandbox import PdfSanitizerError
from apps.reference_data.pdf_validation import PdfValidationError
from apps.reference_data.storage import StorageError


def identifier(value):
    try:
        return uuid.UUID(value) if value else None
    except (ValueError, AttributeError) as error:
        raise services.LibraryError("Invalid item identifier.") from error


def readable_library(user, library_id):
    library = get_object_or_404(Library, pk=library_id)
    try:
        access = services.require_library_access(user, library, permission="read")
    except PermissionDenied as error:
        raise Http404("No Library matches the given query.") from error
    return library, access


@login_required
@require_http_methods(["GET"])
def index(request):
    libraries = services.authorized_libraries(request.user)
    if len(libraries) == 1:
        return redirect("file-library", library_id=libraries[0].id)
    return render(request, "file_library/index.html", {"libraries": libraries})


@login_required
@require_http_methods(["GET"])
def station_hub(request, station_id):
    library = services.get_library(request.user, station_id=station_id)
    return render(request, "file_library/station_hub.html", {"library": library})


def station_department_context(user, library):
    if library.station_id:
        department_id = cast(Station, library.station).department_id
        if department_id in active_department_ids(user):
            return department_id
    return None


@login_required
@require_http_methods(["GET"])
def department_files(request, department_id):
    library = services.get_library(request.user, department_id=department_id)
    return redirect("file-library", library_id=library.id)


@login_required
@require_http_methods(["GET"])
def station_files(request, station_id):
    library = services.get_library(request.user, station_id=station_id)
    return redirect("file-library", library_id=library.id)


@login_required
@require_http_methods(["GET", "POST"])
def library_view(request, library_id):
    library, access = readable_library(request.user, library_id)
    if access == services.ACCESS_HISTORICAL:
        if request.method != "GET":
            raise PermissionDenied
        return redirect("file-library-explorer", library_id=library.id)
    current = None
    try:
        current = services.parent_entry(library, identifier(request.GET.get("folder")))
    except services.LibraryError as error:
        raise Http404 from error
    library_name_error = None
    library_name_value = library.name
    if request.method == "POST":
        try:
            action = request.POST.get("action")
            common = {"actor": request.user, "library_id": library.id}
            if action == "publish":
                if not library.station_id or access != services.ACCESS_NORMAL:
                    raise PermissionDenied
                publish_now(**common)
                messages.success(
                    request, "Publication requested. Tablet delivery is not confirmed."
                )
            elif action == "upload":
                uploads = request.FILES.getlist("pdfs")
                if not uploads:
                    raise services.LibraryError("Select at least one PDF.")
                for upload in uploads:
                    try:
                        _, links_removed = services.upload_pdf_with_feedback(
                            **common, upload=upload, parent_id=current.id if current else None
                        )
                        messages.success(
                            request,
                            upload_message(upload.name, links_removed, replaced=False),
                        )
                    except services.LibraryError as error:
                        messages.error(request, f"{upload.name}: {error}")
                    except (PdfValidationError, PdfSanitizerError, StorageError, OSError) as error:
                        messages.error(
                            request, f"{upload.name}: {pdf_error_message(error, library=True)}"
                        )
            elif action == "folder":
                services.create_folder(
                    **common,
                    name=request.POST.get("name", ""),
                    parent_id=current.id if current else None,
                )
            elif action == "library_name":
                services.rename_library(**common, name=request.POST.get("name", ""))
            elif action in {"rename", "move", "delete", "replace"}:
                entry_id = identifier(request.POST.get("entry"))
                if not entry_id:
                    raise services.LibraryError("Select an item.")
                if action == "rename":
                    services.edit_entry(
                        **common, entry_id=entry_id, name=request.POST.get("name", "")
                    )
                elif action == "move":
                    services.edit_entry(
                        **common,
                        entry_id=entry_id,
                        move=True,
                        parent_id=identifier(request.POST.get("destination")),
                    )
                elif action == "delete":
                    if request.POST.get("confirm") != "yes":
                        raise services.LibraryError("Confirm recursive deletion explicitly.")
                    services.delete_entry(**common, entry_id=entry_id)
                else:
                    upload = request.FILES.get("pdf")
                    if upload is None:
                        raise services.LibraryError("Select a replacement PDF.")
                    stored, links_removed = services.upload_pdf_with_feedback(
                        **common, upload=upload, replace_id=entry_id
                    )
                    messages.success(
                        request, upload_message(stored.name, links_removed, replaced=True)
                    )
            else:
                raise services.LibraryError("Unknown file operation.")
            if action not in {"upload", "replace", "publish"}:
                messages.success(
                    request, "Library renamed." if action == "library_name" else "Library updated."
                )
        except (services.LibraryError, ValidationError) as error:
            if action == "library_name":
                library_name_error = str(error)
                library_name_value = request.POST.get("name", "")
            else:
                messages.error(request, str(error))
        except (PdfValidationError, PdfSanitizerError, StorageError, OSError) as error:
            messages.error(request, pdf_error_message(error, library=True))
        if library_name_error is None:
            return redirect(request.path if action == "library_name" else request.get_full_path())
    department_admin = bool(library.department_id and access == services.ACCESS_NORMAL)
    station_admin = bool(library.station_id and access == services.ACCESS_NORMAL)
    station_department_id = station_department_context(request.user, library)
    return render(
        request,
        "file_library/library.html",
        {
            "library": library,
            "library_name_value": library_name_value,
            "library_name_error": library_name_error,
            "editing_library_name": request.GET.get("rename") == "1"
            or library_name_error is not None,
            "file_count": library.entries.filter(is_folder=False).count(),
            "publication": publication_state(library) if station_admin else None,
            "access_mode": access,
            "is_department_library_admin": department_admin,
            "is_station_library_admin": station_admin,
            "department_files_url": (
                reverse("file-library-department", args=(station_department_id,))
                if station_department_id
                else None
            ),
            "station_selector_url": (
                reverse("file-library-choose-station", args=(library.id,))
                if department_admin or station_department_id
                else None
            ),
        },
    )


@login_required
@require_http_methods(["GET"])
def document(request, library_id, entry_id):
    library, access = readable_library(request.user, library_id)
    if access == services.ACCESS_HISTORICAL:
        require_recent_reauthentication(request, return_url=request.get_full_path())
    entry = get_object_or_404(
        Entry.objects.select_related("content"), library=library, pk=entry_id, is_folder=False
    )
    try:
        data = services.content_path(entry.content).read_bytes()
    except (OSError, services.LibraryError) as error:
        raise Http404("PDF unavailable") from error
    if (
        len(data) != cast(Content, entry.content).size_bytes
        or hashlib.sha256(data).hexdigest() != cast(Content, entry.content).sha256
    ):
        raise Http404("PDF integrity verification failed")
    response = FileResponse(
        io.BytesIO(data),
        content_type="application/pdf",
        as_attachment=request.GET.get("download") == "1",
        filename=entry.name,
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "sandbox; default-src 'none'"
    return response


@login_required
@require_http_methods(["POST"])
def retired_station_access(request, station_id=None):
    return HttpResponseGone("Temporary station access has been retired.")
