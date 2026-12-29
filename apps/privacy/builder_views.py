# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from base64 import b64encode
from typing import Any, cast
from urllib.parse import urlencode
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from apps.accounts.models import User
from apps.accounts.reauth import require_recent_reauthentication
from apps.portal.views import _department_or_403
from apps.privacy import notifications
from apps.privacy.builder import (
    MAX_BLOCKS,
    DraftBlock,
    StructureAction,
    get_builder_draft,
    get_portal_publication,
    list_portal_publications,
    publish_builder_draft,
    replace_stale_draft,
    review_builder_publication,
    save_builder_draft,
)
from apps.privacy.builder_forms import BlockForm, DraftForm, builder_forms
from apps.privacy.models import PrivacyChangeNotification
from apps.privacy.portal_versions import (
    InformationRevision,
    _digest,
    _normalize_lines,
    canonical_portal_bytes,
    information_revision,
    verified_portal_snapshot,
)
from apps.privacy.services import get_privacy_policy
from apps.privacy.templatetags.privacy_display import privacy_label
from apps.privacy.types import ConsentVersionChange, DataScope

BUILDER = "privacy-portal-builder"
CONFIRM = "privacy-portal-publish"
STRUCTURE_ACTIONS = {"add_block", "move_up", "move_down", "remove_block"}
SECTIONS = (
    ("general", "Allgemeine Informationen", ("title", "preamble")),
    (
        "information",
        "Datenschutzinformationen",
        ("privacy_information_content",),
    ),
    ("blocks", "Einwilligungsblöcke", ()),
    ("confirmation", "Bestätigung und Widerruf", ("confirmation", "withdrawal")),
    (
        "email",
        "E-Mail-Vorlagen",
        (
            "invitation_email_subject",
            "invitation_email_markdown_body",
            "confirmation_email_subject",
            "confirmation_email_markdown_body",
        ),
    ),
)


def _post_action(request: HttpRequest) -> tuple[str, str] | None:
    actions = [
        (key, value)
        for key in STRUCTURE_ACTIONS | {"action"}
        for value in request.POST.getlist(key)
    ]
    if len(actions) == 1 and not {"portal_enabled", "controller"}.intersection(request.POST):
        return actions[0]
    return None


def _apply_errors(
    error: ValidationError, draft_form: DraftForm, block_forms: list[BlockForm]
) -> None:
    if not hasattr(error, "error_dict"):
        draft_form.add_error(None, error)
        return
    by_id = {str(form.cleaned_data.get("block_id")): form for form in block_forms}
    for key, errors in error.error_dict.items():
        if key.startswith("block."):
            _, block_id, field = key.split(".")
            by_id[block_id].add_error(field, errors)
        elif key in draft_form.fields:
            draft_form.add_error(key, errors)
        else:
            draft_form.add_error(None, errors)


def _warning_scopes(policy, mapped: set[str]):
    return [privacy_label(scope) for scope in policy.expected_consent_scopes if scope not in mapped]


def _confirm_url(department_id: UUID, digest: str) -> str:
    return reverse(CONFIRM, args=(department_id,)) + "?" + urlencode({"draft": digest})


def _information_context(draft, form):
    text = form["privacy_information_content"].value() or ""
    change = form["information_change"].value() or ""
    revision = information_revision(
        draft.base, text, change if change in ConsentVersionChange.values else ""
    )
    return {
        "section_id": "information",
        "draft_form": form,
        "choice": form["information_change"],
        "revision": revision,
        "information_text_digest": signing.Signer(salt="privacy.information." + draft.digest).sign(
            _digest(_normalize_lines(text))
        ),
        "classify": revision is None or revision.change in ConsentVersionChange.values,
        "prior": draft.base,
    }


def _block_context(form, prior):
    changed = forced = False
    if prior:
        # Bound values remain available even after publication validation
        # removes invalid fields from cleaned_data.
        block = DraftBlock(
            block_id=str(form["block_id"].value()),
            **{
                name: form[name].value() or ""
                for name in ("title", "markdown_body", "accept_label", "decline_label")
            },
            scopes=tuple(sorted(form["scopes"].value() or ())),
        )
        block = block.against(prior)
        changed = not block.matches(prior)
        forced = block.forced(prior)
    return {
        "section_id": form.prefix,
        "block": form,
        "prior": prior,
        "choice": form["change"],
        "classify": changed,
        "forced": forced,
    }


@login_required
@never_cache
@require_POST
def builder_section(request: HttpRequest, department_id: UUID, section: str) -> HttpResponse:
    department = _department_or_403(request, department_id)
    draft = get_builder_draft(actor=request.user, department=department)
    data = request.POST
    if not draft.base or draft.stale_base or data.getlist("expected_digest") != [draft.digest]:
        return HttpResponse("Entwurf veraltet. Laden Sie die Seite neu.", status=409)
    reset = data.getlist("reset") == ["1"]
    allowed = {"csrfmiddlewaretoken", "expected_digest", "reset"}
    multiple = ""
    if section == "information":
        name = "privacy_information_content"
        allowed.update((name, "information_change"))
        if reset:
            form = DraftForm(initial={name: draft.base.content_snapshot["content"][name]})
        else:
            form = DraftForm(data)
            # Validate just the fields transmitted by this section.
            form.fields = {key: form.fields[key] for key in (name, "information_change")}
            if name not in data or not form.is_valid():
                return HttpResponseBadRequest()
        context = _information_context(draft, form)
    else:
        original = next((b for i, b in enumerate(draft.blocks) if section == f"blocks-{i}"), None)
        if not original or data.getlist(section + "-block_id") != [original.block_id]:
            return HttpResponseBadRequest()
        prior = next(
            (
                b
                for b in draft.base.content_snapshot["blocks"]
                if b["definition_id"] == original.definition_id
            ),
            None,
        )
        if not prior:
            return HttpResponseBadRequest()
        block = BlockForm(
            None if reset else data,
            prefix=section,
            initial={**prior, "block_id": original.block_id, "change": ""},
        )
        allowed.update(field.html_name for field in block)
        multiple = block["scopes"].html_name
        if not reset and (
            not block.is_valid()
            or any(
                block[name].html_name not in data
                for name in ("title", "markdown_body", "accept_label", "decline_label")
            )
        ):
            return HttpResponseBadRequest()
        context = _block_context(block, prior)
    if set(data) - allowed or any(len(data.getlist(k)) != 1 for k in data if k != multiple):
        return HttpResponseBadRequest()
    # Fragments need no navigation or other page context processors.
    template = "privacy/_builder_section.html" if reset else "privacy/_classification.html"
    return HttpResponse(
        render_to_string(template, {**context, "department": department, "draft": draft})
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def builder(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    actor = cast(User, request.user)
    draft = get_builder_draft(actor=actor, department=department)
    builder_url = reverse(BUILDER, args=(department.id,))
    data = request.POST.copy() if request.method == "POST" else None
    # A signed projection permits continued editing within this draft only.
    # Rebind the explicit radio choice to the final submitted text even if
    # the last debounced response has not yet arrived. Keep raw digest posts exact.
    if (
        data is not None
        and data.get("expected_digest") == draft.digest
        and len(data.getlist("information_text_digest")) == 1
    ):
        token = data.getlist("information_text_digest")[0]
        if ":" in token:
            try:
                signing.Signer(salt="privacy.information." + draft.digest).unsign(token)
            except signing.BadSignature:
                return HttpResponseBadRequest("Ungültige Änderungsvorschau.")
            data["information_text_digest"] = _digest(
                _normalize_lines(data.get("privacy_information_content", ""))
            )
    draft_form, formset = builder_forms(draft, data)
    block_forms = formset.forms
    if data is not None:
        action = _post_action(request)
        if action is None or (
            action[0] == "action" and action[1] not in {"save", "prepare-publish", "replace-stale"}
        ):
            return HttpResponseBadRequest("Wählen Sie eine verfügbare Aktion aus.")
        key, value = action
        digests = data.getlist("expected_digest")
        # A stale POST retains its submitted values for reference. It cannot
        # be saved with a fresh digest without reloading the current draft.
        if len(digests) != 1 or digests[0] != draft.digest:
            draft_form.add_error(
                None,
                "Der Entwurf oder die Veröffentlichung hat sich geändert. Laden Sie die Seite neu.",
            )
        elif action == ("action", "replace-stale"):
            try:
                replace_stale_draft(
                    actor=actor,
                    department=department,
                    expected_digest=digests[0],
                )
            except ValidationError as error:
                _apply_errors(error, draft_form, block_forms)
            else:
                messages.success(
                    request, "Die aktuelle Veröffentlichung wurde als Entwurf übernommen."
                )
                return redirect(builder_url)
        else:
            allowed_fields = {
                "csrfmiddlewaretoken",
                key,
                "information_text_digest",
                *draft_form.fields,
                *(f"blocks-{name}" for name in formset.management_form.fields),
                *(field.html_name for form in block_forms for field in form),
            }
            scope_fields = {form["scopes"].html_name for form in block_forms}
            choices = {form["change"].html_name for form in block_forms}
            if (
                any(len(data.getlist(name)) > 1 for name in choices)
                or data.getlist("controller_transferred") not in ([], ["on"])
                or any(
                    len(data.getlist(name)) > 1
                    for name in ("information_change", "information_text_digest")
                )
                or set(data) - allowed_fields
                or any(
                    len(data.getlist(name)) != 1
                    for name in allowed_fields
                    - scope_fields
                    - choices
                    - {
                        "csrfmiddlewaretoken",
                        "controller_transferred",
                        "information_change",
                        "information_text_digest",
                        "blocks-MIN_NUM_FORMS",
                        "blocks-MAX_NUM_FORMS",
                    }
                )
            ):
                return HttpResponseBadRequest("Ungültige Formularfelder.")
            if draft_form.is_valid() and formset.is_valid():
                try:
                    draft = save_builder_draft(
                        actor=actor,
                        department=department,
                        expected_digest=digests[0],
                        content=draft_form.content(),
                        information_change=draft_form.cleaned_data["information_change"],
                        information_text_digest=data.get("information_text_digest", ""),
                        controller_transferred=draft_form.cleaned_data.get(
                            "controller_transferred", False
                        ),
                        blocks=tuple(form.block() for form in block_forms),
                        structure=(cast(StructureAction, key), value)
                        if key in STRUCTURE_ACTIONS
                        else None,
                        prepare_publish=value == "prepare-publish",
                    )
                except ValidationError as error:
                    _apply_errors(error, draft_form, block_forms)
                else:
                    if value == "prepare-publish":
                        return redirect(_confirm_url(department.id, draft.digest))
                    messages.success(request, "Entwurf gespeichert.")
                    if key in STRUCTURE_ACTIONS:
                        return redirect(f"{builder_url}?section=blocks#builder-blocks")
                    return redirect(builder_url)

    # Metadata comes only from the saved baseline, never from posted identifiers.
    prior = (
        {block["definition_id"]: block for block in draft.base.content_snapshot["blocks"]}
        if draft.base
        else {}
    )
    block_rows = [
        _block_context(
            form,
            prior.get(draft.blocks[index].definition_id or "")
            if index < len(draft.blocks)
            else None,
        )
        for index, form in enumerate(block_forms)
    ]
    text = draft_form["privacy_information_content"].value() or ""
    text_digest = _digest(_normalize_lines(text))
    change = draft_form["information_change"].value() or ""
    if data is not None and (
        data.get("information_text_digest") != text_digest
        or change not in ConsentVersionChange.values
    ):
        draft_form.data = data.copy()
        draft_form.data["information_change"] = ""
    info = _information_context(draft, draft_form)
    revision = info["revision"]
    sections = [
        {
            "id": key,
            "title": title,
            "fields": [draft_form[field] for field in names],
            "open": request.GET.get("section") == key
            or (key == "general" and data is None and not request.GET.get("section"))
            or (
                key == "information"
                and (
                    draft_form["information_change"].errors
                    or (revision is None and not request.GET.get("section"))
                )
            )
            or any(draft_form[field].errors for field in names)
            or (
                key == "blocks"
                and (
                    any(formset.errors)
                    or formset.non_form_errors()
                    or formset.management_form.errors
                )
            ),
        }
        for key, title, names in SECTIONS
    ]
    policy = get_privacy_policy(actor=actor, department=department)
    versions = list_portal_publications(actor=actor, department=department)
    latest_blocks = draft.latest.content_snapshot["blocks"] if draft.latest else []
    return render(
        request,
        "privacy/builder.html",
        {
            "department": department,
            "draft": draft,
            **info,
            "portal_active": policy.portal_enabled,
            "block_formset": formset,
            "block_rows": block_rows,
            "sections": sections,
            "draft_matches_publication": draft.matches_publication,
            "page": notifications.history(
                Paginator(versions, 10).get_page(request.GET.get("page"))
            ),
            "max_blocks": MAX_BLOCKS,
            "builder_url": builder_url,
            "missing_scopes": _warning_scopes(
                policy, {s for b in latest_blocks for s in b["scopes"]}
            ),
        },
        status=400 if data is not None else 200,
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def confirm_publication(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    actor = cast(User, request.user)
    builder_url = reverse(BUILDER, args=(department.id,))
    expected = request.GET.get("draft", "")
    try:
        draft, plan = review_builder_publication(
            actor=actor, department=department, expected_digest=expected
        )
        if request.method == "POST":
            if _post_action(request) != ("action", "publish") or request.POST.getlist(
                "expected_digest"
            ) != [expected]:
                return HttpResponseBadRequest("Bestätigen Sie ausdrücklich die Veröffentlichung.")
            require_recent_reauthentication(
                request, return_url=_confirm_url(department.id, expected)
            )
            portal = publish_builder_draft(
                actor=actor, department=department, expected_digest=expected
            )
            messages.success(
                request,
                f"Formularversion {portal.version_number} wurde veröffentlicht.",
            )
            return redirect(builder_url)
    except ValidationError as error:
        return render(
            request,
            "privacy/confirm_publication.html",
            {
                "department": department,
                "builder_url": builder_url,
                "errors": error.messages,
            },
            status=409,
        )
    return render(
        request,
        "privacy/confirm_publication.html",
        {
            "department": department,
            "builder_url": builder_url,
            "revision": information_revision(
                draft.base, draft.content.privacy_information_content, draft.information_change
            ),
            "draft_digest": expected,
            "next_version": (draft.latest.version_number if draft.latest else 0) + 1,
            "mail": notifications.estimate(department, draft, plan),
            "semantic_changes": any(item.change == ConsentVersionChange.SEMANTIC for item in plan),
            "missing_scopes": _warning_scopes(
                get_privacy_policy(actor=actor, department=department),
                {s for item in plan for s in item.block.scopes},
            ),
        },
    )


@login_required
@never_cache
@require_safe
def preview(request: HttpRequest, department_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    actor = cast(User, request.user)
    draft = get_builder_draft(actor=actor, department=department)
    if draft.saved is None:
        raise Http404("Speichern Sie den Entwurf vor der Vorschau.")
    return render(
        request,
        "privacy/member_preview.html",
        {
            "department": department,
            "revision": information_revision(
                draft.base, draft.content.privacy_information_content, draft.information_change
            ),
            "stale": draft.stale_base,
            "matching_version": draft.latest if draft.matches_publication else None,
            "next_version": (draft.latest.version_number if draft.latest else 0) + 1,
            "content": draft.content,
            "blocks": [{"block": block} for block in draft.blocks],
            "personnel_position": next(
                (
                    index
                    for index, block in enumerate(draft.blocks, 1)
                    if DataScope.PERSONNEL in block.scopes
                ),
                None,
            ),
        },
    )


@login_required
@never_cache
@require_safe
def publication(request: HttpRequest, department_id: UUID, version_id: UUID) -> HttpResponse:
    department = _department_or_403(request, department_id)
    actor = cast(User, request.user)
    portal = get_portal_publication(actor=actor, department=department, version_id=version_id)
    if portal is None:
        raise Http404("Veröffentlichtes Formular nicht gefunden.")
    snapshot = verified_portal_snapshot(portal)
    context = {
        "department": department,
        "version": portal,
        "snapshot": snapshot,
        "revision": InformationRevision(**snapshot["information_revision"])
        if "information_revision" in snapshot
        else None,
        "content": snapshot["content"],
        "blocks": snapshot["blocks"],
    }
    download = request.GET.get("download")
    if download is None:
        return render(request, "privacy/publication.html", context)
    filename = f"privacy-form-v{portal.version_number}-{portal.id}"
    if download == "json":
        response = HttpResponse(canonical_portal_bytes(snapshot), content_type="application/json")
        digest = b64encode(bytes.fromhex(portal.content_digest)).decode("ascii")
        response.headers["Content-Digest"] = f"sha-256=:{digest}:"
    elif download == "txt":
        response = HttpResponse(
            _publication_text(snapshot, portal.content_digest),
            content_type="text/plain; charset=utf-8",
        )
    else:
        raise Http404("Unbekanntes Downloadformat.")
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}.{download}"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _publication_text(snapshot: dict[str, Any], digest: str) -> str:
    content = snapshot["content"]
    sections = [
        f"Datenschutzformular, Version {snapshot['version_number']}",
        f"Veröffentlichungs-ID: {snapshot['id']}",
        f"Department-ID: {snapshot['department_id']}",
        f"Veröffentlicht am: {snapshot['published_at']}",
        f"ID der veröffentlichenden Person: {snapshot['published_by_id']}",
        f"Kanonischer SHA-256-Prüfwert: {digest}",
        "",
        f"Formulartitel\n{content['title']}",
        f"Einleitung\n{content['preamble']}",
        *([f"Verantwortliche Stelle\n{content['controller']}"] if content["controller"] else []),
        f"Datenschutzinformationen ({content['privacy_information_version']})\n"
        f"{content['privacy_information_content']}",
    ]
    for block in snapshot["blocks"]:
        scopes = ", ".join(block["scopes"]) or "Keine"
        sections.extend(
            (
                "",
                f"Einwilligung: {block['title']}",
                f"Definition: {block['definition_id']}",
                f"Textversion: {block['version_number']}, "
                f"Zweckrevision: {block['purpose_revision']}",
                f"SHA-256 der Definition: {block['fingerprint']}",
                f"Technische Datenbereiche: {scopes}",
                block["markdown_body"],
                f"Zustimmung: {block['accept_label']}",
                f"Ablehnung: {block['decline_label']}",
            )
        )
    sections.extend(
        (
            "",
            f"Bestätigung\n{content['confirmation']}",
            f"Hinweise zum Widerruf\n{content['withdrawal']}",
            f"Betreff der Einladung\n{content['invitation_email']['subject']}",
            f"Einladungstext\n{content['invitation_email']['markdown_body']}",
            f"Betreff der Bestätigungs-E-Mail\n{content['confirmation_email']['subject']}",
            f"Text der Bestätigungs-E-Mail\n{content['confirmation_email']['markdown_body']}",
        )
    )
    return "\n".join(sections) + "\n"


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def delivery_problems(
    request: HttpRequest, department_id: UUID, version_id: UUID | None = None
) -> HttpResponse:
    department = _department_or_403(request, department_id)
    actor = cast(User, request.user)
    version = (
        get_portal_publication(actor=actor, department=department, version_id=version_id)
        if version_id
        else None
    )
    if version_id and not version:
        raise Http404
    target = version_id or department_id
    signer = signing.TimestampSigner(
        salt=f"privacy.change.{actor.pk}.{request.session.session_key}.{target}"
    )
    if request.method == "POST":
        require_recent_reauthentication(request, return_url=request.path)
        if request.POST.getlist("confirm") != ["yes"] or len(request.POST.getlist("retry")) != 1:
            return HttpResponseBadRequest("Bestätigung fehlt.")
        try:
            pk, attempt = signer.unsign_object(request.POST["retry"], max_age=900)
        except signing.BadSignature:
            return HttpResponseBadRequest("Die Bestätigung ist ungültig oder abgelaufen.")
        if notifications.prepare(
            pk,
            department_id,
            actor=actor,
            publication_id=version_id,
            expected_attempt=attempt,
        ):
            messages.success(request, "Erneuter Versand eingeplant.")
        else:
            messages.warning(request, "Dieser Versand ist nicht mehr möglich.")
        return redirect(request.path)
    problems = PrivacyChangeNotification.objects.filter(
        department=department, publication=version, delivery__in=["FAILED", "UNKNOWN"]
    ).order_by("pk")
    page = Paginator(problems, 25).get_page(request.GET.get("page"))
    rows = [
        (item, signer.sign_object([item.pk, item.attempt]) if item.delivery == "FAILED" else None)
        for item in page
    ]
    return render(
        request,
        "privacy/delivery_problems.html",
        {
            "department": department,
            "version": version,
            "page": page,
            "rows": rows,
            "builder_url": reverse(BUILDER, args=(department.id,)),
        },
    )
