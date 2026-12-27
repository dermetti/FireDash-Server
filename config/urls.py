# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.conf import settings
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from apps.accounts.views import public_impressum
from apps.feedback.views import feedback_settings
from apps.feedback.views import portal as feedback_portal

urlpatterns = [
    path(
        "departments/<uuid:department_id>/settings/feedback/",
        feedback_settings,
        name="feedback-settings",
    ),
    path("departments/<uuid:department_id>/feedback/", feedback_portal, name="feedback"),
    path(
        "departments/<uuid:department_id>/feedback/<uuid:ticket_id>/",
        feedback_portal,
        name="feedback-detail",
    ),
    path(
        "departments/<uuid:department_id>/feedback/<uuid:ticket_id>/<uuid:image_id>/",
        feedback_portal,
        name="feedback-image",
    ),
    path("privacy/", include("apps.privacy.public_urls")),
    path("reports/", include("apps.report_transfer.urls")),
    path("api/v1/", include("apps.tablets.api_urls")),
    path("accounts/", include("apps.accounts.urls")),
    path("impressum/", public_impressum, name="accounts-impressum"),
    path("", include("apps.file_library.urls")),
    path("", include("apps.reference_data.urls")),
    path("", include("apps.ingestion.urls")),
    path("", include("apps.portal.urls")),
    path("", include("apps.personnel.urls")),
    path("", include("apps.publications.urls")),
    path("", include("apps.tablets.urls")),
    path("health/", include("apps.health.urls")),
]

if settings.API_DOCUMENTATION_ENABLED:
    urlpatterns += [
        path("api/v1/schema/", SpectacularAPIView.as_view(), name="openapi-schema"),
        path(
            "api/v1/docs/",
            SpectacularSwaggerView.as_view(url_name="openapi-schema"),
            name="openapi-docs",
        ),
    ]
