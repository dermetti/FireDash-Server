# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.urls import path

from apps.tablets import views

urlpatterns = [
    path("departments/<uuid:department_id>/tablets/", views.tablet_list, name="tablet-list"),
    path(
        "departments/<uuid:department_id>/tablets/status-summary/",
        views.tablet_status_summary,
        name="tablet-status-summary",
    ),
    path(
        "departments/<uuid:department_id>/tablets/new/",
        views.tablet_create,
        name="tablet-create",
    ),
    path(
        "departments/<uuid:department_id>/tablets/<uuid:tablet_id>/",
        views.tablet_detail,
        name="tablet-detail",
    ),
    path(
        "departments/<uuid:department_id>/tablets/<uuid:tablet_id>/activity/",
        views.tablet_api_activity,
        name="tablet-api-activity",
    ),
    path(
        "departments/<uuid:department_id>/tablets/<uuid:tablet_id>/assign/",
        views.tablet_assign,
        name="tablet-assign",
    ),
    path(
        "departments/<uuid:department_id>/tablets/<uuid:tablet_id>/adopt/",
        views.tablet_adopt,
        name="tablet-adopt",
    ),
    path(
        "departments/<uuid:department_id>/tablets/<uuid:tablet_id>/replace/",
        views.tablet_replace,
        name="tablet-replace",
    ),
    path(
        "departments/<uuid:department_id>/tablets/<uuid:tablet_id>/adopt-status/<uuid:invitation_id>/",
        views.tablet_adoption_status,
        name="tablet-adoption-status",
    ),
    path(
        "departments/<uuid:department_id>/tablets/<uuid:tablet_id>/activate/",
        views.tablet_activate,
        name="tablet-activate",
    ),
    path(
        "departments/<uuid:department_id>/tablets/<uuid:tablet_id>/deactivate/",
        views.tablet_deactivate,
        name="tablet-deactivate",
    ),
    path(
        "departments/<uuid:department_id>/tablets/<uuid:tablet_id>/mark-lost/",
        views.tablet_mark_lost,
        name="tablet-mark-lost",
    ),
    path(
        "departments/<uuid:department_id>/tablets/<uuid:tablet_id>/recover/",
        views.tablet_recover,
        name="tablet-recover",
    ),
    path(
        "departments/<uuid:department_id>/tablets/<uuid:tablet_id>/retire/",
        views.tablet_retire,
        name="tablet-retire",
    ),
    path(
        "departments/<uuid:department_id>/tablets/<uuid:tablet_id>/revoke-installation/",
        views.tablet_revoke_installation,
        name="tablet-revoke-installation",
    ),
]
