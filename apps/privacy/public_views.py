# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from urllib.parse import urlsplit
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.middleware.csrf import rotate_token
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.csrf import csrf_failure as default_csrf_failure
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST

from apps.accounts.handoff import INVALID, PRIVACY
from apps.accounts.views import published_impressum_url
from apps.organizations.models import Department
from apps.privacy.access import (
    COOKIE,
    CREDENTIAL,
    canonical_origin,
    canonical_portal_url,
    eligible,
    enqueue_magic_request,
    member_context,
    portal_available,
    redeem,
)
from apps.privacy.models import DeliveryState, PrivacyAccessGrant
from apps.privacy.services import _read_policy
from apps.privacy.validators import normalize_subject_email
from apps.report_transfer.transfers import digest


def set_browser_form_origin(request: HttpRequest) -> None:
    # Under no-referrer, browser form navigation can legitimately send a null
    # Origin. Fetch Metadata is browser-controlled and distinguishes exact
    # same-origin navigation from same-site and cross-site navigations. Keep
    # Django's mandatory CSRF cookie/token validation and all explicit Origins.
    if (
        request.method != "POST"
        or request.META.get("HTTP_ORIGIN") not in (None, "null")
        or request.META.get("HTTP_REFERER")
        or request.headers.get("Sec-Fetch-Site") != "same-origin"
        or request.headers.get("Sec-Fetch-Mode") != "navigate"
        or request.headers.get("Sec-Fetch-Dest") != "document"
    ):
        return
    try:
        origin = canonical_origin()
    except (RuntimeError, ValueError, ValidationError):
        return
    from apps.tablets.domain_transition import published_transition

    transition = published_transition(request)
    if transition and "https://" + request.get_host() == transition.previous_origin:
        origin = transition.previous_origin
    host_origin = "https://" + request.get_host().lower()
    if host_origin == origin or (urlsplit(origin).port is None and host_origin == origin + ":443"):
        request.META["HTTP_ORIGIN"] = host_origin


def page(
    request: HttpRequest, state: str, department_id: UUID | None = None, *, status: int = 200
) -> HttpResponse:
    return render(
        request,
        "privacy/public.html",
        {
            "state": state,
            "reentry": canonical_portal_url(department_id)
            if state == "invalid" and department_id
            else None,
            "department_id": department_id,
            "impressum_url": published_impressum_url(),
        },
        status=status,
    )


@require_http_methods(["GET", "HEAD", "POST"])
@csrf_protect
@sensitive_post_parameters()
@sensitive_variables()
def entry(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = Department.objects.filter(pk=department_id).first()
    available = department is not None and portal_available(department, _read_policy(department))
    if request.method == "POST":
        if available:
            try:
                email = normalize_subject_email(request.POST.get("email", "")[:255])
            except ValidationError:
                email = None
            enqueue_magic_request(department_id, email, getattr(request, "client_ip", None))
        return page(request, "neutral", department_id)
    return page(request, "entry" if available else "disabled", department_id)


@require_http_methods(["GET", "HEAD", "POST"])
@csrf_protect
@sensitive_variables()
def activate(request: HttpRequest, department_id: UUID, token: str) -> HttpResponse:
    if request.method == "HEAD":
        return HttpResponse(content_type="text/plain")
    if request.method == "POST":
        return page(request, "expired", department_id)
    if CREDENTIAL.fullmatch(token):
        grant = (
            PrivacyAccessGrant.objects.filter(
                department_id=department_id,
                token_digest=digest(token),
                revoked_at__isnull=True,
                consumed_at__isnull=True,
                delivery=DeliveryState.SENT,
            )
            .values_list("pk", "expires_at")
            .first()
        )
        if grant:
            return PRIVACY.start(request, *grant, department_id)
    return PRIVACY.invalid(department_id)


@require_http_methods(["GET", "HEAD", "POST"])
@csrf_protect
@sensitive_variables()
def confirm(request: HttpRequest, department_id: UUID, flow: UUID) -> HttpResponse:
    context = PRIVACY.read(request, flow, department_id)
    if context is None:
        return page(request, "invalid" if flow == INVALID else "expired", department_id)
    if request.method != "POST":
        candidate = (
            PrivacyAccessGrant.objects.select_related("subject", "department")
            .filter(
                pk=context.reference,
                department_id=department_id,
                revoked_at__isnull=True,
                consumed_at__isnull=True,
                expires_at__gt=timezone.now(),
                delivery=DeliveryState.SENT,
            )
            .first()
        )
        if (
            candidate is not None
            and candidate.subject.access_email_digest == candidate.email_digest
            and eligible(
                candidate.subject, candidate.department, _read_policy(candidate.department)
            )
        ):
            return page(request, "activate", department_id)
        return page(request, "invalid", department_id)

    with transaction.atomic():
        session_key = redeem(department_id, context)
        if session_key is None:
            return page(request, "invalid", department_id)
        # Clear an existing session for this Department and any ambient FireDash
        # Django session. The new key has a separate cookie and server namespace.
        member_context(request, department_id, logout=True)
        request.session.flush()
        rotate_token(request)
    response = redirect("privacy-member", department_id)
    response.set_cookie(
        COOKIE, session_key, path="/privacy/", secure=True, httponly=True, samesite="Lax"
    )
    return PRIVACY.finish(response, flow)


@require_POST
@csrf_protect
def logout(request: HttpRequest, department_id: UUID) -> HttpResponse:
    member_context(request, department_id, logout=True)
    response = redirect("privacy-public", department_id)
    response.delete_cookie(COOKIE, path="/privacy/", samesite="Lax")
    return response


def unavailable(request: HttpRequest, path: str = "") -> HttpResponse:
    return page(request, "invalid", status=404)


def csrf_failure(request: HttpRequest, reason: str = "") -> HttpResponse:
    if request.path_info.startswith("/privacy/"):
        return page(request, "csrf", status=403)
    return default_csrf_failure(request, reason=reason)
