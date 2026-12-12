# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from django.urls import path

from apps.privacy import public_views

urlpatterns = [
    path("<uuid:department_id>/", public_views.entry, name="privacy-public"),
    path(
        "<uuid:department_id>/access/<str:token>/", public_views.activate, name="privacy-activate"
    ),
    path("<uuid:department_id>/portal/", public_views.member, name="privacy-member"),
    path("<uuid:department_id>/logout/", public_views.logout, name="privacy-public-logout"),
    path("", public_views.unavailable),
    path("<path:path>", public_views.unavailable),
]
