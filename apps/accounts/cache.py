# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from http import HTTPStatus

from apps.health.tokens import APPLICATION_PATH


class AuthenticatedNoStoreMiddleware:
    """Prevent caching of authenticated and forbidden HTML responses."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path_info == APPLICATION_PATH:
            return response
        # Django rejects CSRF failures before the target view can set cache headers.
        if response.get("Content-Type", "").startswith("text/html") and (
            response.status_code == HTTPStatus.FORBIDDEN or request.user.is_authenticated
        ):
            response["Cache-Control"] = "no-store, private, must-revalidate"
            response["Pragma"] = "no-cache"
        return response
