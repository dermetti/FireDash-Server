# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.urls import path, re_path

from apps.accounts.handoff import malformed_link
from apps.report_transfer import portal

urlpatterns = [
    path("access/<str:token>/", portal.access, name="report-portal-access"),
    path("access/<str:token>/redeem/", portal.legacy, name="report-portal-legacy-redeem"),
    path("access/<str:token>/revoke/", portal.legacy, name="report-portal-legacy-revoke"),
    path("access/confirm/<uuid:flow>/", portal.confirm, name="report-portal-confirm"),
    path("access/confirm/<uuid:flow>/redeem/", portal.redeem, name="report-portal-redeem"),
    path(
        "access/confirm/<uuid:flow>/revoke/", portal.revoke_token, name="report-portal-token-revoke"
    ),
    path("access/<str:token>", portal.access),
    re_path(r"^access/.*$", malformed_link),
    path("", portal.report_list, name="report-portal-list"),
    path("ended/", portal.ended, name="report-portal-ended"),
    path("logout/", portal.logout, name="report-portal-logout"),
    path("<uuid:report_id>/", portal.detail, name="report-portal-detail"),
    path("<uuid:report_id>/complete/", portal.complete, name="report-portal-complete"),
    path("<uuid:report_id>/photos/<uuid:attachment_id>/", portal.jpeg, name="report-portal-jpeg"),
    path(
        "<uuid:report_id>/photos/<uuid:attachment_id>/preview/",
        portal.jpeg,
        {"preview": True},
        name="report-portal-preview",
    ),
]
