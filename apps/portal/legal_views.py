# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Private HTTP adapters for the approved departmental legal services."""

from datetime import datetime
from pathlib import Path
from uuid import UUID

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods

from apps.authorization.scopes import StationAdminContextError
from apps.authorization.services import require_system_admin
from apps.organizations import legal_services as services
from apps.organizations.legal import request_infrastructure_status
from apps.organizations.models import Department
from apps.portal import operational_safety
from apps.portal.legal_forms import AcceptanceForm, InitialChoiceForm
from apps.portal.views import _department_or_403
from deploy.lib.eula import (
    AssembledAgreementSet,
    EULAError,
    assemble_agreement_set,
    read_release_file,
    read_release_inputs,
    verify_document_set,
)
from deploy.lib.eula_acceptance import annex_a_statement, validate_eligibility
from deploy.lib.eula_status import read_accepted_documents


def _url(department_id: UUID) -> str:
    return reverse("portal-department-legal", args=(department_id,))


def _initial_url(department_id: UUID) -> str:
    return reverse("portal-legal-initial", args=(department_id,))


def _return_url(request: HttpRequest, department: Department) -> str:
    if operational_safety.department_onboarding(request, department).pending:
        return _initial_url(department.pk)
    return _url(department.pk)


def _department_return(request: HttpRequest, department: Department) -> dict[str, str]:
    url = _return_url(request, department)
    return {
        "return_url": url,
        "return_label": (
            "Return to legal onboarding"
            if url == _initial_url(department.pk)
            else "Return to Legal"
        ),
    }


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
    return _markdown_download(document.content, language)


def _markdown_download(content: bytes, language: str) -> HttpResponse:
    response = HttpResponse(content, content_type="text/markdown; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="EULA.{language}.md"'
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "no-store, private, must-revalidate"
    return response


@never_cache
@login_required
@sensitive_post_parameters()
@require_http_methods(["GET", "POST"])
def initial_choice(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    state = operational_safety.department_onboarding(request, department)
    bundle = operational_safety.notice_bundle()
    if bundle is None or state.licensing is None:
        return HttpResponse(
            "Legal information unavailable. Restore the trusted release.", status=503
        )
    if not state.pending:
        if request.method == "POST":
            return HttpResponse("Legal information changed. Reload this page.", status=409)
        return redirect(_url(department_id))
    _, notice = bundle
    actor = services._actor(request)
    form = InitialChoiceForm(
        request.POST if request.method == "POST" else None,
        initial={
            "identity": signing.dumps(
                state.claims(actor, notice), salt="department-legal-onboarding"
            )
        },
        safety_required=state.safety_required,
        licensing_required=state.licensing_required,
        choice_required=state.choice_required,
    )
    if request.method == "POST" and form.is_valid():
        action = form.cleaned_data.get("action")
        try:
            operational_safety.record_department_facts(
                request,
                department,
                token=form.cleaned_data["identity"],
                notice=notice,
                safety_confirmed=form.cleaned_data.get("safety_confirmed", False),
                licensing_confirmed=form.cleaned_data.get("licensing_confirmed", False),
                select_without_eula=action == "agpl",
            )
        except EULAError as error:
            form.add_error(None, str(error))
        else:
            if action != "review":
                return redirect("dashboard")
            try:
                review_id = services.start_review(request=request, department_id=department_id)
            except EULAError:
                messages.warning(
                    request,
                    "Agreement verification is unavailable. Try again or continue "
                    "without the supplementary EULA.",
                )
                return redirect(_initial_url(department_id))
            return redirect("portal-legal-review", department_id, review_id)
    return render(request, "portal/legal_initial.html", {"department": department, "form": form})


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def department_legal(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    state = operational_safety.department_onboarding(request, department)
    status = state.legal_status
    if request.method == "POST":
        if request.POST.get("action") != "review":
            return HttpResponse("Choose an explicit legal action.", status=400)
        if status.is_accepted:
            return redirect(_url(department_id))
        try:
            review_id = services.start_review(request=request, department_id=department_id)
        except EULAError:
            messages.warning(
                request, "Agreement verification is unavailable. You may continue using FireDash."
            )
            return redirect(_url(department_id))
        return redirect("portal-legal-review", department_id, review_id)
    accepted_url = ""
    if status.acceptance_id:
        if status.acceptance_source == "infrastructure":
            accepted_url = reverse(
                "portal-department-accepted-infrastructure",
                args=(department_id, status.acceptance_id),
            )
        else:
            accepted_url = reverse(
                "portal-legal-evidence", args=(department_id, status.acceptance_id)
            )
    safety = state.safety.get("safety_acknowledgment")
    license_info = operational_safety.licensing_bundle()
    return render(
        request,
        "portal/legal_department.html",
        {
            "department": department,
            "eula": _eula_row(
                status.eula_state, status.version, status.revision, status.accepted_at, accepted_url
            ),
            "coverage": status.is_accepted and status.acceptance_source == "infrastructure",
            "licensing_revision": license_info[2] if license_info else None,
            "licensing_date": None
            if state.licensing_required
            else state.decision.licensing_acknowledged_at,
            "safety_date": getattr(safety, "timestamp", None),
            "safety_revision": state.safety.get("safety_revision"),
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
                request,
                "Review cancelled. No supplementary acceptance or legal-mode choice was recorded.",
            )
            return redirect(_return_url(request, department))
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
            **_department_return(request, department),
        )
        return render(request, "portal/legal_review.html", context)
    except EULAError as error:
        messages.error(
            request,
            f"{error}. Return to Legal to start a new review or choose AGPLv3 with applicable "
            "Section 7 terms without the supplementary EULA.",
        )
        return redirect(_return_url(request, department))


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
        return redirect(_return_url(request, _department_or_403(request, department_id)))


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
        context.update(
            department=department,
            acceptance_id=acceptance_id,
            historical=True,
            **_department_return(request, department),
        )
        return render(request, "portal/legal_review.html", context)
    except EULAError as error:
        messages.error(request, str(error))
        return redirect(_return_url(request, department))


@never_cache
@login_required
@require_http_methods(["GET"])
def system_legal(request: HttpRequest) -> HttpResponse:
    require_system_admin(request.user)
    infrastructure = request_infrastructure_status(request)
    acceptance = infrastructure.acceptance if infrastructure.applicable_acceptance_id else None
    return render(
        request,
        "portal/legal_system.html",
        {
            "eula": _eula_row(
                infrastructure.state,
                acceptance.agreement_version if acceptance else None,
                acceptance.agreement_revision if acceptance else None,
                datetime.fromisoformat(acceptance.accepted_at) if acceptance else None,
                reverse("portal-system-accepted-agreement", args=(acceptance.acceptance_id,))
                if acceptance
                else "",
            ),
            **operational_safety.infrastructure_acknowledgments(request),
        },
    )


def _eula_row(
    state: str,
    version: str | None,
    revision: int | None,
    accepted_at: datetime | None,
    url: str,
) -> dict[str, object]:
    if not version:
        try:
            manifest = read_release_inputs(settings.BASE_DIR / "legal")[0]
            version, revision = manifest.agreement_version, manifest.agreement_revision
        except EULAError:
            pass
    label, color = {
        "accepted": ("Accepted", "success"),
        "not_accepted": ("Not accepted", "danger"),
        "new_revision": ("New revision available", "warning"),
        "unconfirmed_scope": ("Not accepted", "danger"),
    }.get(state, ("Verification unavailable", "warning"))
    return {
        "accepted": state == "accepted",
        "label": label,
        "color": color,
        "version": version,
        "revision": revision,
        "date": accepted_at,
        "url": url,
    }


@never_cache
@login_required
@sensitive_variables()
@require_http_methods(["GET"])
def accepted_infrastructure(
    request: HttpRequest, acceptance_id: UUID, department_id: UUID | None = None
) -> HttpResponse:
    department = None
    if department_id is None:
        require_system_admin(request.user)
        navigation = {"return_url": reverse("portal-system-legal")}
    else:
        department = _department_or_403(request, department_id)
        status = operational_safety.department_onboarding(request, department).legal_status
        if status.acceptance_source != "infrastructure" or status.acceptance_id != acceptance_id:
            raise Http404
        navigation = _department_return(request, department)
    infrastructure = request_infrastructure_status(request)
    accepted = infrastructure.acceptance
    if infrastructure.applicable_acceptance_id != acceptance_id or accepted is None:
        raise Http404
    language = "en" if request.GET.get("language") == "en" else "de"
    try:
        german, english = read_accepted_documents(accepted)
        content = english if language == "en" else german
        document = content.decode("utf-8")
        manifest = read_release_inputs(settings.BASE_DIR / "legal")[0]
    except (OSError, ValueError, KeyError):
        return render(
            request,
            "portal/legal_notice.html",
            {
                **navigation,
                "title": "Accepted supplementary agreement",
                "unavailable": True,
                "acceptance_id": acceptance_id,
            },
            status=503,
        )
    if request.GET.get("download") == "1":
        return _markdown_download(content, language)
    return render(
        request,
        "portal/legal_review.html",
        {
            **navigation,
            "agreements": accepted,
            "effective_date": manifest.effective_date,
            "english" if language == "en" else "german": document,
            "language": language,
            "historical": True,
            "infrastructure_document": True,
            "department": department,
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
    if action not in ("preview", "review", "de", "en"):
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
        context.update(preview=True, historical=True, return_url=reverse("portal-system-legal"))
        return render(request, "portal/legal_review.html", context)
    except EULAError as error:
        messages.error(request, str(error))
        return redirect("portal-system-legal")


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def safety_acknowledgment(request: HttpRequest) -> HttpResponse:
    scope = _require_safety_scope(request)
    if scope.department is None:
        return redirect("portal-system-legal")
    if scope.station is None:
        return redirect(_initial_url(scope.department.pk))
    bundle = operational_safety.notice_bundle()
    if bundle is None:
        return HttpResponse("Safety notice unavailable. Restore the trusted release.", status=503)
    context = operational_safety.acknowledgment_context(request, scope, bundle)
    if context.get("safety_saved"):
        return redirect("dashboard")
    return render(request, "portal/legal_safety_initial.html", context)


def _require_safety_scope(request: HttpRequest) -> operational_safety.SafetyScope:
    try:
        scope = operational_safety.request_safety_scope(request)
    except StationAdminContextError as error:
        raise PermissionDenied(str(error)) from error
    if scope is None:
        raise PermissionDenied("Active administration scope is required.")
    return scope


def _local_document(
    request: HttpRequest, path: Path, title: str, language: str, *, markdown: bool = True
) -> HttpResponse:
    scope = _require_safety_scope(request)
    department = scope.department
    department_query = ""
    if department is not None and scope.station is None and request.GET.get("department"):
        try:
            department_id = UUID(request.GET["department"])
        except ValueError:
            raise Http404 from None
        if department_id != department.pk:
            department = _department_or_403(request, department_id)
        department_query = f"department={department.pk}"
    if department is None:
        navigation = {"return_url": reverse("portal-system-legal")}
    elif scope.station is None:
        navigation = _department_return(request, department)
    elif not operational_safety.acknowledgment_status(request, scope).get("safety_acknowledgment"):
        navigation = {
            "return_url": reverse("portal-safety-acknowledgment"),
            "return_label": "Return to safety acknowledgment",
        }
    else:
        navigation = {"return_url": reverse("dashboard"), "return_label": "Return to Overview"}
    is_safety = path.name.startswith("SAFETY-NOTICE")
    context = {
        **navigation,
        "language": language,
        "title": title,
        "markdown": markdown,
        "department_query": department_query,
        "is_safety": is_safety,
    }
    try:
        if is_safety:
            bundle = operational_safety.notice_bundle()
            if bundle is None:
                raise EULAError("Invalid safety notice")
            content = bundle[0][language]
            context["safety_revision"] = bundle[1]["revision"]
        elif markdown:
            license_info = operational_safety.licensing_bundle()
            if license_info is None:
                raise EULAError("Invalid Section 7 additional terms")
            content = license_info[0][language]
            context["licensing_revision"] = license_info[2]
        else:
            content = read_release_file(path, 64 * 1024)
        context["notice"] = content.decode("utf-8")
    except (EULAError, UnicodeError):
        return render(
            request, "portal/legal_notice.html", {**context, "unavailable": True}, status=503
        )
    if request.GET.get("download") == "1":
        media_type = "text/markdown" if markdown else "text/plain"
        response = HttpResponse(content, content_type=f"{media_type}; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{path.name}"'
        response["X-Content-Type-Options"] = "nosniff"
        return response
    return render(request, "portal/legal_notice.html", context)


@never_cache
@login_required
@require_http_methods(["GET"])
def safety_notice(request: HttpRequest, language: str) -> HttpResponse:
    if language not in ("de", "en"):
        raise Http404
    return _local_document(
        request,
        settings.BASE_DIR / "legal" / f"SAFETY-NOTICE.{language}.md",
        "Operational safety notice",
        language,
    )


@never_cache
@login_required
@require_http_methods(["GET"])
def license_document(request: HttpRequest, document: str) -> HttpResponse:
    if document == "agpl":
        return _local_document(
            request, settings.BASE_DIR / "LICENSE", "GNU AGPLv3", "en", markdown=False
        )
    if document in ("de", "en"):
        return _local_document(
            request,
            settings.BASE_DIR / "legal" / f"AGPL-ADDITIONAL-TERMS.{document}.md",
            "Applicable Section 7 additional license terms",
            document,
        )
    raise Http404
