# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.urls import path

from apps.portal import legal_views, views
from apps.privacy import (
    builder_views,
    identity_views,
    invitation_views,
    offboarding_views,
    overview_views,
    transfer_views,
)

urlpatterns = [
    path("legal/safety/", legal_views.safety_acknowledgment, name="portal-safety-acknowledgment"),
    path(
        "legal/license/<str:document>/",
        legal_views.license_document,
        name="portal-license-document",
    ),
    path("system/legal/preview/", legal_views.system_preview, name="portal-system-legal-preview"),
    path(
        "departments/<uuid:department_id>/legal/initial/",
        legal_views.initial_choice,
        name="portal-legal-initial",
    ),
    path("legal/safety/<str:language>/", legal_views.safety_notice, name="portal-legal-safety"),
    path(
        "system/legal/accepted/<uuid:acceptance_id>/",
        legal_views.accepted_infrastructure,
        name="portal-system-accepted-agreement",
    ),
    path(
        "departments/<uuid:department_id>/legal/accepted/<uuid:acceptance_id>/",
        legal_views.accepted_infrastructure,
        name="portal-department-accepted-infrastructure",
    ),
    path("system/legal/", legal_views.system_legal, name="portal-system-legal"),
    path(
        "departments/<uuid:department_id>/legal/",
        legal_views.department_legal,
        name="portal-department-legal",
    ),
    path(
        "departments/<uuid:department_id>/legal/reviews/<uuid:review_id>/",
        legal_views.review,
        name="portal-legal-review",
    ),
    path(
        "departments/<uuid:department_id>/legal/reviews/<uuid:review_id>/<str:language>/",
        legal_views.review_download,
        name="portal-legal-review-download",
    ),
    path(
        "departments/<uuid:department_id>/legal/history/<uuid:acceptance_id>/",
        legal_views.evidence,
        name="portal-legal-evidence",
    ),
    path(
        "departments/<uuid:department_id>/legal/history/<uuid:acceptance_id>/<str:language>/",
        legal_views.evidence,
        name="portal-legal-evidence-download",
    ),
    path("", views.dashboard, name="dashboard"),
    path("departments/<uuid:department_id>/data/", views.data_hub, name="portal-data-hub"),
    path("system/data/", views.system_data_hub, name="portal-system-data-hub"),
    path(
        "system/outbound-email/",
        views.system_outbound_email,
        name="portal-system-outbound-email",
    ),
    path(
        "system/data/vehicle-rescue-guides/",
        views.system_vehicle_rescue_guides,
        name="portal-system-vehicle-rescue-guides",
    ),
    path("system/departments/", views.system_departments, name="portal-system-departments"),
    path(
        "system/api-compatibility/",
        views.system_api_compatibility,
        name="portal-system-api-compatibility",
    ),
    path("system/settings/", views.system_settings, name="portal-system-settings"),
    path("system/audit/", views.system_audit, name="portal-system-audit"),
    path(
        "system/audit/<uuid:event_id>/",
        views.system_audit_detail,
        name="portal-system-audit-detail",
    ),
    path(
        "system/departments/<uuid:department_id>/",
        views.system_department_detail,
        name="portal-system-department",
    ),
    path(
        "system/departments/<uuid:department_id>/own-association/<str:action>/",
        views.system_department_association,
        name="portal-system-own-department-association",
    ),
    path(
        "departments/<uuid:department_id>/manage/",
        views.department_manage,
        name="portal-department-manage",
    ),
    path(
        "departments/<uuid:department_id>/settings/",
        views.department_settings,
        name="portal-department-settings",
    ),
    path(
        "departments/<uuid:department_id>/settings/privacy/",
        views.department_privacy,
        name="portal-department-privacy",
    ),
    path(
        "departments/<uuid:department_id>/privacy/",
        overview_views.overview,
        name="privacy-overview",
    ),
    path(
        "departments/<uuid:department_id>/privacy/invite/",
        invitation_views.invitations,
        name="privacy-invitations",
    ),
    path(
        "departments/<uuid:department_id>/privacy/matching/",
        overview_views.matching,
        name="privacy-matching",
    ),
    path(
        "departments/<uuid:department_id>/privacy/matching/<str:kind>/<uuid:record_id>/",
        overview_views.detail,
        name="privacy-matching-detail",
    ),
    path(
        "departments/<uuid:department_id>/settings/privacy/compliance/",
        overview_views.compliance,
        name="privacy-compliance",
    ),
    path(
        "departments/<uuid:department_id>/privacy/subject/<uuid:record_id>/offboard/",
        offboarding_views.confirmation,
        {"kind": "subject"},
        name="privacy-subject-offboard",
    ),
    path(
        "departments/<uuid:department_id>/privacy/subject/<uuid:subject_id>/need/",
        overview_views.operational_need,
        name="privacy-operational-need",
    ),
    path(
        "departments/<uuid:department_id>/privacy/transfer/<str:kind>/",
        transfer_views.transfer,
        name="privacy-transfer",
    ),
    path(
        "departments/<uuid:department_id>/privacy/transfer/<str:kind>/<uuid:subject_id>/",
        transfer_views.transfer,
        name="privacy-transfer-subject",
    ),
    path(
        "departments/<uuid:department_id>/privacy/add/",
        invitation_views.manual,
        name="privacy-admit-manual",
    ),
    path(
        "departments/<uuid:department_id>/privacy/csv/template/",
        invitation_views.csv_template,
        name="privacy-csv-template",
    ),
    path(
        "departments/<uuid:department_id>/privacy/csv/",
        invitation_views.csv_admission,
        name="privacy-admit-csv",
    ),
    path(
        "departments/<uuid:department_id>/privacy/select/<str:kind>/",
        invitation_views.select_records,
        name="privacy-admit-select",
    ),
    path(
        "departments/<uuid:department_id>/privacy/access/<uuid:subject_id>/<str:operation>/",
        invitation_views.access_action,
        name="privacy-access-action",
    ),
    path(
        "departments/<uuid:department_id>/privacy/invitations/",
        invitation_views.send_invitations,
        name="privacy-send-invitations",
    ),
    path(
        "departments/<uuid:department_id>/privacy/reconcile/",
        overview_views.reconcile,
        name="privacy-reconcile",
    ),
    path(
        "departments/<uuid:department_id>/privacy/records/<str:kind>/<uuid:record_id>/",
        overview_views.detail,
        name="privacy-detail",
    ),
    path(
        "departments/<uuid:department_id>/privacy/records/subject/<uuid:subject_id>/evidence/<uuid:declaration_id>/",
        overview_views.evidence,
        name="privacy-evidence",
    ),
    path(
        "departments/<uuid:department_id>/privacy/reviews/<uuid:case_id>/",
        identity_views.review_match,
        name="privacy-identity-review",
    ),
    path(
        "departments/<uuid:department_id>/privacy/identity/<str:operation>/<str:kind>/<uuid:record_id>/",
        identity_views.identity_action,
        name="privacy-identity-action",
    ),
    path(
        "departments/<uuid:department_id>/privacy/builder/",
        builder_views.builder,
        name="privacy-portal-builder",
    ),
    path(
        "departments/<uuid:department_id>/privacy/builder/preview/",
        builder_views.preview,
        name="privacy-portal-preview",
    ),
    path(
        "departments/<uuid:department_id>/privacy/builder/publish/",
        builder_views.confirm_publication,
        name="privacy-portal-publish",
    ),
    path(
        "departments/<uuid:department_id>/privacy/builder/versions/<uuid:version_id>/",
        builder_views.publication,
        name="privacy-portal-version",
    ),
    path(
        "departments/<uuid:department_id>/outbound-email/",
        views.department_outbound_email,
        name="portal-department-outbound-email",
    ),
    path(
        "departments/<uuid:department_id>/administrators/provision/",
        views.administrator_provision_modal,
        name="portal-administrator-provision",
    ),
    path(
        "departments/<uuid:department_id>/stations/<uuid:station_id>/administrators/provision/",
        views.administrator_provision_modal,
        name="portal-station-administrator-provision",
    ),
    path(
        "departments/<uuid:department_id>/administrators/<uuid:user_id>/",
        views.administrator_detail,
        name="portal-administrator-detail",
    ),
    path("departments/<uuid:department_id>/stations/", views.stations, name="portal-stations"),
    path(
        "departments/<uuid:department_id>/selectors/<str:kind>/",
        views.scoped_selector,
        name="portal-scoped-selector",
    ),
    path("stations/<uuid:station_id>/", views.station_manage, name="portal-station-manage"),
    path("stations/<uuid:station_id>/edit/", views.station_edit_modal, name="portal-station-edit"),
    path(
        "stations/<uuid:station_id>/activate/",
        views.station_lifecycle,
        {"action": "activate"},
        name="portal-station-activate",
    ),
    path(
        "stations/<uuid:station_id>/deactivate/",
        views.station_lifecycle,
        {"action": "deactivate"},
        name="portal-station-deactivate",
    ),
    path(
        "stations/<uuid:station_id>/retire/",
        views.station_lifecycle,
        {"action": "retire"},
        name="portal-station-retire",
    ),
    path(
        "stations/<uuid:station_id>/vehicles/create/",
        views.vehicle_create_modal,
        name="portal-vehicle-create",
    ),
    path("stations/<uuid:station_id>/vehicles/", views.vehicles, name="portal-vehicles"),
    path("vehicles/<uuid:vehicle_id>/", views.vehicle_manage, name="portal-vehicle-manage"),
    path("vehicles/<uuid:vehicle_id>/edit/", views.vehicle_edit_modal, name="portal-vehicle-edit"),
    path(
        "vehicles/<uuid:vehicle_id>/retire/",
        views.vehicle_retire_modal,
        name="portal-vehicle-retire",
    ),
    path(
        "departments/<uuid:department_id>/audit/",
        views.department_audit,
        name="portal-department-audit",
    ),
    path(
        "departments/<uuid:department_id>/audit/<uuid:event_id>/",
        views.department_audit_detail,
        name="portal-department-audit-detail",
    ),
]
