# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.urls import path

from apps.file_library import explorer_views, views

urlpatterns = [
    path("stations/<uuid:station_id>/data/", views.station_hub, name="station-data-hub"),
    path("stations/<uuid:station_id>/files/", views.station_files, name="file-library-station"),
    path("files/", views.index, name="file-library-index"),
    path(
        "departments/<uuid:department_id>/files/",
        views.department_files,
        name="file-library-department",
    ),
    path(
        "files/station-access/activate/",
        views.retired_station_access,
        name="file-library-station-access-select",
    ),
    path(
        "files/station-access/<uuid:station_id>/activate/",
        views.retired_station_access,
        name="file-library-station-access-activate",
    ),
    path(
        "files/station-access/release/",
        views.retired_station_access,
        name="file-library-station-access-release",
    ),
    path(
        "files/<uuid:library_id>/explorer/", explorer_views.explorer, name="file-library-explorer"
    ),
    path(
        "files/<uuid:library_id>/explorer/actions/<slug:action>/",
        explorer_views.action,
        name="file-library-explorer-action",
    ),
    path(
        "files/<uuid:library_id>/choose-station/",
        explorer_views.choose_station,
        name="file-library-choose-station",
    ),
    path(
        "files/station-search/<uuid:department_id>/",
        explorer_views.station_search,
        name="file-library-station-search",
    ),
    path("files/<uuid:library_id>/", views.library_view, name="file-library"),
    path(
        "files/<uuid:library_id>/<uuid:entry_id>/pdf/", views.document, name="file-library-document"
    ),
]
