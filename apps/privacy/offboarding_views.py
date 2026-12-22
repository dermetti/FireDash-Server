# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import DatabaseError
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from apps.portal.views import _department_or_403
from apps.privacy.offboarding import offboard, preview_offboard


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters()
def confirmation(request, department_id, record_id, kind):
    department = _department_or_403(request, department_id)
    if kind == "person":
        back = reverse("personnel-detail", args=(department_id, record_id))
        destination = reverse("personnel-list", args=(department_id,))
    elif kind == "phonebook":
        back = reverse("reference-data-phonebook-detail", args=(record_id,))
        destination = reverse("reference-data-phonebook", args=(department_id,))
    else:
        back = reverse("privacy-matching-detail", args=(department_id, "subject", record_id))
        destination = reverse("privacy-compliance", args=(department_id,))
    error = ""
    if request.method == "POST":
        try:
            offboard(
                request=request,
                department=department,
                kind=kind,
                record_id=record_id,
                confirmation=request.POST.get("confirmation", ""),
                confirmed=request.POST.get("confirmed") == "on",
            )
        except ValidationError as exc:
            error = " ".join(exc.messages)
        except (DatabaseError, OSError, RuntimeError):
            return render(
                request,
                "privacy/offboard.html",
                {
                    "department": department,
                    "back": back,
                    "error": "Das endgültige Ausscheiden konnte nicht abgeschlossen werden.",
                },
                status=503,
            )
        else:
            messages.success(request, "Das endgültige Ausscheiden wurde abgeschlossen.")
            return redirect(destination)
    try:
        plan, token = preview_offboard(
            actor=request.user, department=department, kind=kind, record_id=record_id
        )
    except ValidationError as exc:
        plan, token = None, ""
        error = " ".join(exc.messages)
    return render(
        request,
        "privacy/offboard.html",
        {"department": department, "plan": plan, "token": token, "back": back, "error": error},
        status=409 if error else 200,
    )
