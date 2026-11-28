# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# ruff: noqa: E501
from django.urls import path

from apps.ingestion import views

urlpatterns = [
    path(
        "system/data/dangerous-goods/",
        views.dangerous_goods,
        name="ingestion-dangerous-goods",
    ),
    path(
        "system/data/dangerous-goods/edit/",
        views.dangerous_goods_modal,
        name="ingestion-dangerous-goods-modal",
    ),
    path(
        "system/data/dangerous-goods/inspect/",
        views.dangerous_goods_inspect,
        name="ingestion-dangerous-goods-inspect",
    ),
    path(
        "system/data/dangerous-goods/imports/<uuid:batch_id>/apply/",
        views.dangerous_goods_apply,
        name="ingestion-dangerous-goods-apply",
    ),
    path(
        "departments/<uuid:department_id>/imports/hydrants/",
        views.import_hydrants,
        name="ingestion-import-hydrants",
    ),
    path(
        "departments/<uuid:department_id>/imports/personnel/",
        views.import_personnel,
        name="ingestion-import-personnel",
    ),
    path(
        "departments/<uuid:department_id>/imports/fire-plans/",
        views.import_fire_plans,
        name="ingestion-import-fire-plans",
    ),
    path(
        "departments/<uuid:department_id>/imports/klgv-plans/",
        views.import_klgv_plans,
        name="ingestion-import-klgv-plans",
    ),
    path(
        "departments/<uuid:department_id>/imports/stations-vehicles/",
        views.import_station_vehicles,
        name="ingestion-import-station-vehicles",
    ),
    path(
        "departments/<uuid:department_id>/imports/phonebook/",
        views.import_phonebook,
        name="ingestion-import-phonebook",
    ),
    path("departments/<uuid:department_id>/imports/", views.imports, name="ingestion-imports"),
    path(
        "departments/<uuid:department_id>/imports/<uuid:batch_id>/",
        views.preview,
        name="ingestion-preview",
    ),
    path(
        "departments/<uuid:department_id>/imports/<uuid:batch_id>/cancel/",
        views.cancel,
        name="ingestion-cancel",
    ),
    path(
        "departments/<uuid:department_id>/imports/<uuid:batch_id>/review/<str:key>/approve/",
        views.review_approve,
        name="ingestion-review-approve",
    ),
    path(
        "departments/<uuid:department_id>/imports/<uuid:batch_id>/review/<str:key>/skip/",
        views.review_skip,
        name="ingestion-review-skip",
    ),
    path(
        "departments/<uuid:department_id>/imports/<uuid:batch_id>/review/phonebook/<int:row_index>/",
        views.review_phonebook,
        name="ingestion-review-phonebook",
    ),
    path(
        "departments/<uuid:department_id>/imports/<uuid:batch_id>/review/<str:key>/station-resolution/",
        views.review_station_resolution,
        name="ingestion-review-station-resolution",
    ),
    path(
        "departments/<uuid:department_id>/imports/<uuid:batch_id>/review/<str:key>/personnel-home-station/",
        views.review_personnel_home_station_resolution,
        name="ingestion-review-personnel-home-station",
    ),
    path(
        "departments/<uuid:department_id>/imports/<uuid:batch_id>/review/coordinates/<int:row_index>/",
        views.review_coordinates,
        name="ingestion-review-coordinates",
    ),
    path(
        "departments/<uuid:department_id>/imports/<uuid:batch_id>/review/approve-all/",
        views.review_approve_all,
        name="ingestion-review-approve-all",
    ),
]
