# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from django.urls import path

from apps.privacy import member_views, public_views

urlpatterns = [
    path("<uuid:department_id>/", public_views.entry, name="privacy-public"),
    path(
        "<uuid:department_id>/access/<str:token>/", public_views.activate, name="privacy-activate"
    ),
    path(
        "<uuid:department_id>/access/confirm/<uuid:flow>/",
        public_views.confirm,
        name="privacy-confirm",
    ),
    path("<uuid:department_id>/portal/", member_views.overview, name="privacy-member"),
    path(
        "<uuid:department_id>/portal/erklaerung/",
        member_views.declaration,
        name="privacy-member-declaration",
    ),
    path(
        "<uuid:department_id>/portal/widerruf/",
        member_views.withdrawal,
        name="privacy-member-withdraw-all",
    ),
    path(
        "<uuid:department_id>/portal/widerruf/<uuid:definition_id>/<int:revision>/",
        member_views.withdrawal,
        name="privacy-member-withdraw",
    ),
    path(
        "<uuid:department_id>/portal/nachweise/",
        member_views.history,
        name="privacy-member-history",
    ),
    path(
        "<uuid:department_id>/portal/nachweise/<uuid:declaration_id>/",
        member_views.evidence,
        name="privacy-member-evidence",
    ),
    path(
        "<uuid:department_id>/portal/informationen/",
        member_views.information,
        name="privacy-member-information",
    ),
    path(
        "<uuid:department_id>/portal/informationen/<uuid:declaration_id>/",
        member_views.information,
        name="privacy-member-historical-information",
    ),
    path("<uuid:department_id>/logout/", public_views.logout, name="privacy-public-logout"),
    path("", public_views.unavailable),
    path("<path:path>", public_views.unavailable),
]
