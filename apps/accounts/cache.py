# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from apps.health.tokens import APPLICATION_PATH


class AuthenticatedNoStoreMiddleware:
    """Prevent browsers and intermediaries from reusing protected HTML after logout."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path_info == APPLICATION_PATH:
            return response
        if request.user.is_authenticated and response.get("Content-Type", "").startswith(
            "text/html"
        ):
            response["Cache-Control"] = "no-store, private, must-revalidate"
            response["Pragma"] = "no-cache"
        return response
