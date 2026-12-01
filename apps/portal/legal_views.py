# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Private HTTP adapters for the approved departmental legal services."""

from uuid import UUID

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods

from apps.authorization.scopes import (
    StationAdminContextError,
    active_department_ids,
    is_system_admin,
    station_admin_station,
)
from apps.authorization.services import require_system_admin
from apps.organizations import legal_services as services
from apps.organizations.legal import (
    _infrastructure_department_status,
    current_infrastructure_status,
    own_department_association,
)
from apps.organizations.models import DepartmentLegalDecision
from apps.portal import operational_safety
from apps.portal.legal_forms import AcceptanceForm, InitialChoiceForm
from apps.portal.views import _department_or_403
from deploy.lib.eula import (
    AssembledAgreementSet,
    EULAError,
    assemble_agreement_set,
    read_release_inputs,
    verify_document_set,
)
from deploy.lib.eula_acceptance import annex_a_statement, validate_eligibility


def _url(department_id: UUID) -> str:
    return reverse("portal-department-legal", args=(department_id,))


def _documents(agreements: AssembledAgreementSet, language: str) -> dict[str, object]:
    return {
        "agreements": agreements,
        "german": agreements.german.content.decode("utf-8"),
        "english": agreements.english.content.decode("utf-8"),
        "statement": annex_a_statement(agreements, language),
        "language": language,
    }


def _download(agreements: AssembledAgreementSet, language: str) -> HttpResponse:
    if language not in ("de", "en"):
        raise Http404
    document = agreements.german if language == "de" else agreements.english
    response = HttpResponse(document.content, content_type="text/markdown; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="EULA.{language}.md"'
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "no-store, private, must-revalidate"
    return response


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def initial_choice(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    decision = DepartmentLegalDecision.objects.filter(department=department).first()
    if not decision or not decision.onboarding_required or decision.onboarding_completed_at:
        return redirect(_url(department_id))
    destination = reverse("portal-legal-initial", args=(department_id,))
    form = InitialChoiceForm(request.POST if request.method == "POST" else None)
    covered = _infrastructure_department_status(
        department, own_department_association(), current_infrastructure_status()
    ).is_accepted
    if request.method == "POST":
        try:
            if covered:
                # The existing coverage is confirmed again transactionally. This
                # completes onboarding without creating contractual acceptance.
                services.complete_infrastructure_onboarding(
                    request=request, department_id=department_id
                )
                return redirect("dashboard")
            if form.is_valid():
                if form.cleaned_data["action"] == "agpl":
                    services.select_agpl_only(
                        request=request, department_id=department_id, return_url=destination
                    )
                    return redirect("dashboard")
                review_id = services.start_review(request=request, department_id=department_id)
                return redirect("portal-legal-review", department_id, review_id)
        except EULAError as error:
            messages.error(request, str(error))
    return render(
        request,
        "portal/legal_initial.html",
        {"department": department, "form": form, "infrastructure_covered": covered},
    )


@never_cache
@login_required
@sensitive_post_parameters("reference")
@require_http_methods(["GET", "POST"])
def department_legal(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    destination = _url(department_id)
    action = request.POST.get("action") if request.method == "POST" else None
    if request.method == "POST" and action not in (
        "safety_acknowledge",
        "safety_approval_record",
        "safety_approval_end",
    ):
        try:
            if action == "review":
                review_id = services.start_review(request=request, department_id=department_id)
                return redirect("portal-legal-review", department_id, review_id)
            if action == "agpl":
                services.select_agpl_only(
                    request=request, department_id=department_id, return_url=destination
                )
                messages.success(
                    request, "AGPL-only selection recorded. All functionality remains available."
                )
            elif action == "infrastructure":
                services.complete_infrastructure_onboarding(
                    request=request, department_id=department_id
                )
                messages.success(
                    request, "Initial selection completed using confirmed infrastructure coverage."
                )
            else:
                return HttpResponse("Choose an explicit legal action.", status=400)
            return redirect(destination)
        except EULAError as error:
            messages.error(request, str(error))
    safety = operational_safety.acknowledgment_context(request, department)
    if safety.get("safety_saved"):
        messages.success(request, "Safety acknowledgment recorded.")
        return redirect(destination + "#operational-safety")
    approval = operational_safety.approval_context(request, department)
    if approval.get("approval_saved"):
        messages.success(request, "Internal operational approval record updated.")
        return redirect(destination + "#internal-approval")
    status = services.get_department_status(request=request, department_id=department_id)
    infrastructure = _infrastructure_department_status(
        department, own_department_association(), current_infrastructure_status()
    )
    decision = DepartmentLegalDecision.objects.filter(department=department).first()
    current = None
    try:
        current = read_release_inputs(settings.BASE_DIR / "legal")[0]
    except EULAError:
        pass  # AGPL-only remains available even if release inputs are unavailable.
    return render(
        request,
        "portal/legal_department.html",
        {
            "department": department,
            "legal_status": status,
            "current_agreement": current,
            "onboarding_pending": bool(
                decision and decision.onboarding_required and not decision.onboarding_completed_at
            ),
            "infrastructure_covered": infrastructure.is_accepted,
            "history": Paginator(
                services.acceptance_history(request=request, department_id=department_id), 20
            ).get_page(request.GET.get("page")),
            **safety,
            **approval,
        },
    )


@never_cache
@login_required
@sensitive_post_parameters()
@sensitive_variables()
@require_http_methods(["GET", "POST"])
def review(request: HttpRequest, department_id: UUID, review_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    destination = reverse("portal-legal-review", args=(department_id, review_id))
    language = "en" if request.GET.get("language") == "en" else "de"
    try:
        if request.method == "POST" and request.POST.get("action") == "cancel":
            services.cancel_review(
                request=request, department_id=department_id, review_id=review_id
            )
            messages.info(
                request, "Review cancelled. No acceptance or AGPL-only decision was recorded."
            )
            return redirect(_url(department_id))
        documents = services.get_review(
            request=request, department_id=department_id, review_id=review_id
        )
        context = _documents(documents.agreements, language)
        form = AcceptanceForm(
            request.POST if request.method == "POST" else None, statement=str(context["statement"])
        )
        if request.method == "POST" and form.is_valid():
            try:
                services.accept_review(
                    request=request,
                    department_id=department_id,
                    review_id=review_id,
                    return_url=destination
                    + ("?language=en" if language == "en" else "")
                    + "#acceptance",
                    presentation_language=language,
                    **form.cleaned_data,
                )
            except services.InvalidConsent as error:
                form.add_error(None, str(error))
            else:
                messages.success(
                    request, "Supplementary acceptance recorded for the identified organization."
                )
                return redirect(_url(department_id))
        context.update(
            department=department,
            review_id=review_id,
            expires_at=documents.expires_at,
            form=form,
            focus_acceptance=request.method == "POST",
        )
        return render(request, "portal/legal_review.html", context)
    except EULAError as error:
        messages.error(
            request,
            f"{error}. Return to Legal and explicitly start a new review, or continue AGPL-only.",
        )
        return redirect(_url(department_id))


@never_cache
@login_required
@sensitive_variables()
@require_http_methods(["GET"])
def review_download(
    request: HttpRequest, department_id: UUID, review_id: UUID, language: str
) -> HttpResponse:
    try:
        documents = services.get_review(
            request=request, department_id=department_id, review_id=review_id
        )
        return _download(documents.agreements, language)
    except EULAError as error:
        messages.error(request, str(error))
        return redirect(_url(department_id))


@never_cache
@login_required
@sensitive_variables()
@require_http_methods(["GET"])
def evidence(
    request: HttpRequest, department_id: UUID, acceptance_id: UUID, language: str = ""
) -> HttpResponse:
    department = _department_or_403(request, department_id)
    destination = reverse("portal-legal-evidence", args=(department_id, acceptance_id))
    try:
        documents = services.historical_evidence(
            request=request,
            department_id=department_id,
            acceptance_id=acceptance_id,
            return_url=destination,
        )
        if language:
            return _download(documents.agreements, language)
        context = _documents(
            documents.agreements, "en" if request.GET.get("language") == "en" else "de"
        )
        context.update(department=department, acceptance_id=acceptance_id, historical=True)
        return render(request, "portal/legal_review.html", context)
    except EULAError as error:
        messages.error(request, str(error))
        return redirect(_url(department_id))


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def system_legal(request: HttpRequest) -> HttpResponse:
    require_system_admin(request.user)
    if request.method == "POST" and request.POST.get("action") != "safety_acknowledge":
        return HttpResponse("Choose an explicit safety action.", status=400)
    safety = operational_safety.acknowledgment_context(request)
    if safety.get("safety_saved"):
        messages.success(request, "Safety acknowledgment recorded.")
        return redirect(reverse("portal-system-legal") + "#operational-safety")
    infrastructure = current_infrastructure_status()
    return render(
        request,
        "portal/legal_system.html",
        {
            "infrastructure": infrastructure,
            "infrastructure_label": {
                "accepted": "Accepted",
                "not_accepted": "Not accepted",
                "new_revision": "New revision available",
                "verification_unavailable": "Verification unavailable",
            }.get(infrastructure.state, "Verification unavailable"),
            "operating_model_label": {
                "self_hosted": "Self-hosted",
                "hosted": "Hosted infrastructure",
            }.get(infrastructure.operating_model or "", "Not recorded"),
            "association": own_department_association(),
            **safety,
        },
    )


@never_cache
@login_required
@sensitive_variables()
@require_http_methods(["POST"])
def system_preview(request: HttpRequest) -> HttpResponse:
    """Explicit, request-local live verification. No evidence/cache/session store."""
    require_system_admin(request.user)
    action = request.POST.get("action", "preview")
    if action not in ("preview", "de", "en"):
        return HttpResponse("Choose a preview or an exact language download.", status=400)
    try:
        agreements = assemble_agreement_set(
            verify_document_set(settings.BASE_DIR / "legal", request_context=True)
        )
        validate_eligibility(agreements, timezone.now())
        if action in ("de", "en"):
            return _download(agreements, action)
        language = "en" if request.POST.get("language") == "en" else "de"
        context = _documents(agreements, language)
        context.update(preview=True, historical=True)
        return render(request, "portal/legal_review.html", context)
    except EULAError as error:
        messages.error(request, str(error))
        return redirect("portal-system-legal")


@never_cache
@login_required
@require_http_methods(["GET"])
def safety_notice(request: HttpRequest, language: str) -> HttpResponse:
    if not is_system_admin(request.user) and not active_department_ids(request.user).exists():
        try:
            if station_admin_station(request.user) is None:
                raise PermissionDenied("Active administration scope is required.")
        except StationAdminContextError as error:
            raise PermissionDenied("Active administration scope is required.") from error
    if language not in ("de", "en"):
        raise Http404
    try:
        content = operational_safety.notice_bytes(language)
        notice = content.decode("utf-8")
    except (OSError, UnicodeError):
        return HttpResponse("Safety notice unavailable; restore the trusted release.", status=503)
    if request.GET.get("download") == "1":
        response = HttpResponse(content, content_type="text/markdown; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="SAFETY-NOTICE.{language}.md"'
        response["X-Content-Type-Options"] = "nosniff"
        return response
    return render(request, "portal/legal_notice.html", {"notice": notice, "language": language})
