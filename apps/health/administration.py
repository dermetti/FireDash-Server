# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""System Settings integration for the installation-local monitoring token."""

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.debug import sensitive_variables

from apps.accounts.reauth import require_recent_reauthentication
from apps.audit.services import record_event
from apps.health import tokens

ACTIONS = frozenset({"monitoring-generate", "monitoring-renew", "monitoring-revoke"})
RECOVERY = "Ask the host operator to repair the protected monitoring state before retrying."


def settings_context(request: HttpRequest) -> dict[str, str]:
    endpoint = reverse("health-application")
    context = {"endpoint": settings.FIREDASH_PUBLIC_ORIGIN.rstrip("/") + endpoint}
    try:
        state = tokens.read_state()
    except (OSError, tokens.StateUnavailable):
        return {**context, "status": "unavailable"}
    if state.digest is None:
        return {**context, "status": "disabled", "generation": state.generation}
    confirmation = request.GET.get("confirm_monitoring", "")
    return {
        **context,
        "status": "enabled",
        "generation": state.generation,
        "confirmation": confirmation if confirmation in ("renew", "revoke") else "",
    }


@sensitive_variables()
def change_token(request: HttpRequest, action: str) -> HttpResponse:
    """Run an allowlisted action after the System Settings role and CSRF checks."""
    request.__dict__["sensitive_monitoring_action"] = True
    destination = reverse("portal-system-settings")
    operation = action.removeprefix("monitoring-")
    if operation != "generate" and request.POST.get("confirm") != "yes":
        messages.error(request, "Confirm the monitoring token change before submitting it.")
        return redirect(destination)
    require_recent_reauthentication(request, return_url=destination)
    warning = ""
    try:
        with tokens.management_lock() as (directory, state):
            if request.POST.get("generation") != state.generation or (state.digest is None) != (
                operation == "generate"
            ):
                messages.error(
                    request, "Monitoring configuration has changed. Review it and try again."
                )
                return redirect(destination)
            try:
                # The durable block must commit before any credential replacement.
                with transaction.atomic(durable=True):
                    attempt = record_event(
                        action=f"monitoring.token.{operation}.attempted",
                        actor_user=request.user,
                        target_type="monitoring_token",
                    )
            except Exception:
                messages.error(
                    request, "Audit recording is unavailable. The token was not changed."
                )
                return redirect(destination)
            try:
                token, synced = tokens.replace_token(directory, revoke=operation == "revoke")
            except (OSError, tokens.StateUnavailable):
                outcome = "failed"
            else:
                outcome = "succeeded" if synced else "durability_unconfirmed"
            try:
                with transaction.atomic(durable=True):
                    record_event(
                        action=f"monitoring.token.{operation}.{outcome}",
                        actor_user=request.user,
                        target_type="monitoring_token",
                        metadata={"attempt_id": str(attempt.id)},
                    )
            except Exception:
                warning = "The audit outcome could not be recorded. Notify the system operator."
    except tokens.LockBusy:
        messages.error(request, "A monitoring token change is already in progress. Try again.")
        return redirect(destination)
    except (OSError, tokens.StateUnavailable):
        messages.error(request, f"Monitoring credential state is unavailable. {RECOVERY}")
        return redirect(destination)
    if outcome == "failed":
        messages.error(request, f"The token change could not be saved. {RECOVERY}")
        if warning:
            messages.warning(request, warning)
        return redirect(destination)
    if outcome == "durability_unconfirmed":
        messages.warning(
            request,
            "The token change is active, but persistence after restart could not be confirmed. "
            "Ask the host operator to check storage and review the monitoring configuration.",
        )
    if warning:
        messages.warning(request, warning)
    if token is None:
        if outcome == "succeeded":
            messages.success(request, "Monitoring token revoked. The Monitoring API is disabled.")
        return redirect(destination)

    try:
        response = render(
            request,
            "portal/monitoring_token.html",
            {"monitoring_token": token, "renewed": operation == "renew"},
        )
        response["Referrer-Policy"] = "no-referrer"
        return response
    except Exception:
        # Rendering can fail after commit. Returning to settings must explain
        # that the replacement is active and only another renewal can recover.
        messages.error(
            request,
            "The new monitoring token is active, but it could not be displayed. "
            "Renew it in System Settings to obtain a replacement.",
        )
        return redirect(destination)
