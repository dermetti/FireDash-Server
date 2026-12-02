# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import connections
from django.db.utils import DatabaseError
from django.http import JsonResponse
from django.http.request import HttpRequest
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET


@require_GET
def live(request: HttpRequest) -> JsonResponse:
    return JsonResponse({"status": "ok"})


@require_GET
def ready(request: HttpRequest) -> JsonResponse:
    # Keep the application evaluator import off the liveness path.
    from apps.health.services import check_postgis

    try:
        check_postgis(connections["default"])
    except DatabaseError:
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "ok"})


def _application_error(status: int, code: str, **headers: str) -> JsonResponse:
    return JsonResponse(
        {"error": code}, status=status, headers={"Cache-Control": "no-store", **headers}
    )


@csrf_exempt
@sensitive_variables()
def application(request: HttpRequest) -> JsonResponse:
    from apps.health import tokens
    from apps.health.services import evaluate_health

    if request.method != "GET":
        return _application_error(405, "method_not_allowed", Allow="GET")
    try:
        state = tokens.read_state()
    except (OSError, tokens.StateUnavailable):
        return _application_error(404, "not_found")
    if state.digest is None:
        return _application_error(404, "not_found")
    if request.META.get("QUERY_STRING") or not tokens.authorized(
        state, request.META.get("HTTP_AUTHORIZATION", "")
    ):
        return _application_error(401, "unauthorized", **{"WWW-Authenticate": "Bearer"})
    try:
        with tokens.evaluation_guard():
            result = evaluate_health(liveness="ok")
        return JsonResponse(
            result,
            status=200 if result["status"] in ("ok", "degraded") else 503,
            headers={"Cache-Control": "no-store"},
        )
    except tokens.LockBusy:
        return _application_error(429, "too_many_requests")
    except Exception:
        # Never pass unexpected evaluator exceptions to diagnostic handlers.
        return _application_error(503, "unavailable")
