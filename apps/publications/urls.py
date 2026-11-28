# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.urls import path

from apps.publications import views

urlpatterns = [
    path("system/publications/", views.system_publications, name="system-publications-list"),
    path(
        "departments/<uuid:department_id>/publications/",
        views.publications,
        name="publications-list",
    ),
    path(
        "departments/<uuid:department_id>/publications/stations/",
        views.publication_station_search,
        name="publications-station-search",
    ),
    path(
        "departments/<uuid:department_id>/publications/status/",
        views.publication_status,
        name="publications-status",
    ),
    path(
        "departments/<uuid:department_id>/publications/department-files/publish/",
        views.department_files_publish,
        name="publications-department-files-publish",
    ),
    path(
        "publications/scopes/<uuid:scope_id>/",
        views.publication_scope_detail,
        name="publications-scope-detail",
    ),
    path(
        "publications/scopes/<uuid:scope_id>/row/",
        views.publication_scope_row,
        name="publications-scope-row",
    ),
    path(
        "publications/scopes/<uuid:scope_id>/status/",
        views.publication_scope_status,
        name="publications-scope-status",
    ),
    path(
        "publications/scopes/<uuid:scope_id>/inspect-changes/",
        views.publication_inspect_changes,
        name="publications-inspect-changes",
    ),
    path(
        "departments/<uuid:department_id>/publications/rebuild-affected/",
        views.bulk_rebuild,
        name="publications-bulk-rebuild",
    ),
    path(
        "publications/<uuid:scope_id>/rebuild/",
        views.scope_rebuild,
        name="publications-scope-rebuild",
    ),
    path(
        "publications/<uuid:scope_id>/stage-update/",
        views.scope_stage_update,
        name="publications-scope-stage-update",
    ),
    path(
        "publications/<uuid:scope_id>/build-now/",
        views.scope_build_now,
        name="publications-scope-build-now",
    ),
    path(
        "publications/<uuid:publication_id>/review/",
        views.publication_review,
        name="publications-review",
    ),
    path(
        "publications/<uuid:publication_id>/<str:action>/",
        views.publication_lifecycle_modal,
        name="publications-lifecycle-modal",
    ),
]
