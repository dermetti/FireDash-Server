# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Small German Django portal; no general account authentication or public files."""

import io
import logging
from copy import deepcopy
from datetime import datetime
from functools import wraps
from uuid import uuid4

from asgiref.sync import sync_to_async
from django.db import DatabaseError, transaction
from django.http import HttpResponse, StreamingHttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from PIL import Image, ImageOps

from apps.accounts.handoff import INVALID, REPORT
from apps.report_transfer import deletion, storage, transfers
from apps.report_transfer.contract import TransferError, decode
from apps.report_transfer.exports import load_available_payload, load_portal_submission
from apps.report_transfer.retention import RETENTION_HOURS, effective_expiry

logger = logging.getLogger(__name__)
UNAVAILABLE_REPORT = ("report_unavailable", "submission_expired")
ACCESS_ENDED = "report_access_revocation_succeeded"
ACCESS_STATUS = {
    "link": (
        "Zugang nicht verfügbar",
        "Dieser Zugangslink ist ungültig, abgelaufen oder wurde gesperrt.",
    ),
    "session": ("Zugang nicht verfügbar", "Dieser Zugang ist nicht mehr verfügbar."),
    "ended": ("Zugang beendet", "Ihr bisheriger Zugang wurde gesperrt."),
    "report": ("Bericht nicht verfügbar", "Dieser Bericht steht nicht mehr zur Verfügung."),
}


def access_status(request, state, *, status=200):
    heading, message = ACCESS_STATUS[state]
    return render(
        request,
        "report_transfer/access_status.html",
        {"heading": heading, "message": message, "portal_authenticated": state == "report"},
        status=status,
    )


def boundary(kind):
    def decorate(view):
        @wraps(view)
        @sensitive_variables()
        def wrapped(request, *args, **kwargs):
            try:
                return view(request, *args, **kwargs)
            except (TransferError, OSError) as error:
                status = error.status if isinstance(error, TransferError) else 503
                if kind != "resource" and status == 403:
                    return access_status(request, kind, status=status)
                if kind == "resource":
                    message = (
                        "Dieser Zugang oder Bericht ist nicht verfügbar. "
                        "Fordern Sie bei Bedarf einen neuen Link in der Tablet-App an."
                    )
                else:
                    message = "Die Anfrage konnte nicht verarbeitet werden."
                return render(
                    request, "report_transfer/message.html", {"message": message}, status=status
                )

        return wrapped

    return decorate


@require_GET
def access(request, token):
    try:
        row = transfers.token_transfer(token, authorize_recipient=False)
    except TransferError:
        return REPORT.invalid()
    return REPORT.start(
        request, row.pk, row.token_expires_at, row.installation.tablet.department_id
    )


def expired(request, *, status=403):
    return render(
        request,
        "report_transfer/message.html",
        {
            "message": (
                "Diese Bestätigung ist abgelaufen. Bitte öffnen Sie den ursprünglichen Link erneut."
            )
        },
        status=status,
    )


@require_POST
@boundary("link")
def legacy(request, token):
    if request.path.endswith("/redeem/"):
        transfers.record_login_failure(token, "access_unavailable")
    return expired(request)


@require_GET
def confirm(request, flow):
    if flow == INVALID:
        return access_status(request, "link")
    context = REPORT.read(request, flow)
    if context is None:
        return expired(request, status=200)
    try:
        row = transfers.token_transfer(context)
    except TransferError:
        return access_status(request, "link")
    return token_page(request, flow, "used" if row.consumed_at else "fresh")


def token_page(request, flow, state, *, status=200):
    return render(
        request,
        "report_transfer/access.html",
        {
            "token_state": state,
            "redeem_url": reverse("report-portal-redeem", args=[flow]),
            "revoke_url": reverse("report-portal-token-revoke", args=[flow]),
        },
        status=status,
    )


@require_POST
@boundary("link")
def redeem(request, flow):
    token = REPORT.read(request, flow)
    if token is None:
        transfers.record_login_failure(None, "access_unavailable")
        return access_status(request, "link", status=403) if flow == INVALID else expired(request)
    try:
        available = transfers.redeem(request, token)
    except TransferError as error:
        if error.code == "access_used":
            return token_page(request, flow, "used", status=error.status)
        raise
    # Session CSRF secret must also change at the authentication boundary.
    from django.middleware.csrf import rotate_token

    rotate_token(request)
    response = redirect("report-portal-list") if available else empty_page(request)
    return REPORT.finish(response, flow)


@require_POST
@boundary("link")
def revoke_token(request, flow):
    token = REPORT.read(request, flow)
    if token is None:
        return expired(request)
    row = transfers.token_transfer(token)
    if row.consumed_at is None:
        raise TransferError("access_unavailable", 403)
    if request.POST.get("confirm") != "yes":
        return render(
            request,
            "report_transfer/confirm_revoke.html",
            {
                "action_url": reverse("report-portal-token-revoke", args=[flow]),
                "cancel_url": reverse("report-portal-confirm", args=[flow]),
            },
        )
    transfers.revoke_token(token)
    request.session[ACCESS_ENDED] = True
    return REPORT.finish(redirect("report-portal-ended"), flow)


@require_GET
def ended(request):
    return access_status(
        request, "ended" if request.session.pop(ACCESS_ENDED, False) else "session"
    )


def empty_page(request, *, completed=False):
    return render(
        request,
        "report_transfer/empty.html",
        {"retention_hours": RETENTION_HOURS, "completed": completed},
    )


def report_navigation(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except TransferError as error:
            if error.code not in UNAVAILABLE_REPORT:
                raise
            _, available = transfers.portal_context(request, end_if_empty=True)
            if available:
                return access_status(request, "report", status=error.status)
            return empty_page(request)

    return wrapped


@require_GET
@boundary("session")
@sensitive_variables()
def report_list(request):
    completed = request.session.pop("report_completion_succeeded", False)
    if completed and not request.session.get("report_portal"):
        # The last-report POST ended the grant before purging. Only its
        # one-time success message was carried across the redirect.
        request.session.flush()
        return empty_page(request, completed=True)
    _, rows = transfers.portal_context(request, end_if_empty=True)
    if not rows:
        return empty_page(request, completed=completed)
    reports = []
    for row in rows:
        try:
            current, document, _ = load_available_payload(row)
        except TransferError as error:
            if error.code not in UNAVAILABLE_REPORT:
                raise
            continue
        reports.append(
            {
                "title": document["title"],
                "finalized_at": datetime.fromisoformat(
                    document["finalization"]["finalized_at"].replace("Z", "+00:00")
                ),
                "photo_count": len(document["attachments"]),
                "report_id": str(row.report_id),
                "expires_at": effective_expiry(current),
                "detail_url": reverse("report-portal-detail", args=[row.report_id]),
                "completion_url": reverse("report-portal-complete", args=[row.report_id]),
                "photos": [
                    {
                        "title": photo["title"],
                        "download_url": reverse(
                            "report-portal-jpeg", args=[row.report_id, photo["id"]]
                        ),
                    }
                    for photo in document["attachments"]
                ],
            }
        )
    now = timezone.now()
    reports = [report for report in reports if report["expires_at"] > now]
    if not reports:
        transfers.logout(request)
        return empty_page(request, completed=completed)
    reports.sort(key=lambda item: (item["finalized_at"], item["report_id"]))
    return render(
        request,
        "report_transfer/list.html",
        {
            "reports": reports,
            "portal_authenticated": True,
            "retention_hours": RETENTION_HOURS,
            "completed": completed,
        },
    )


def display_value(typed):
    if typed["type"] == "boolean":
        return "Ja" if typed["value"] else "Nein"
    return str(typed["value"])


def display_fields(fields):
    return [
        {"label": field["label"], "display_value": display_value(field["value"])}
        for field in fields
    ]


@require_GET
@boundary("session")
@report_navigation
def detail(request, report_id):
    _, row, document, _ = load_portal_submission(request, report_id)
    sections = deepcopy(document["sections"])
    photos = []
    for photo in document["attachments"]:
        photos.append(
            {
                **photo,
                "preview_url": reverse("report-portal-preview", args=[report_id, photo["id"]]),
                "download_url": reverse("report-portal-jpeg", args=[report_id, photo["id"]]),
            }
        )
    # Attachment downloads are presented once, in the gallery. Filter only the
    # copied display sections; the submitted document remains unchanged.
    for section in sections:
        section["blocks"] = [
            block for block in section["blocks"] if block["kind"] != "attachment_refs"
        ]
    sections = [section for section in sections if section["blocks"]]
    for section in sections:
        for block in section["blocks"]:
            if block["kind"] == "fields":
                block["display_fields"] = display_fields(block["fields"])
            elif block["kind"] == "table":
                block["display_rows"] = [
                    [display_value(cell) for cell in cells] for cells in block["rows"]
                ]
    return render(
        request,
        "report_transfer/detail.html",
        {
            "portal_authenticated": True,
            "document": document,
            "header_fields": display_fields(document["header"]),
            "sections": sections,
            "photos": photos,
            "completion_url": reverse("report-portal-complete", args=[report_id]),
            "expires_at": effective_expiry(row),
            "received_at": row.created_at,
            "document_digest": row.document_digest,
        },
    )


@require_http_methods(["GET", "POST"])
@boundary("session")
@report_navigation
@sensitive_variables()
def complete(request, report_id):
    if request.method == "POST" and request.POST.get("confirm") == "yes":
        try:
            # Authorization holds the installation and session locks through
            # the effective cutoff. Purge runs only after that commit.
            with transaction.atomic(durable=True):
                _, rows = transfers.portal_context(request, lock=True)
                row = next((row for row in rows if row.report_id == report_id), None)
                if row is None:
                    raise TransferError("report_unavailable", 404)
                pk = row.pk
                deletion.mark_for_deletion(
                    pk, reason=deletion.RECIPIENT_COMPLETED, now=timezone.now()
                )
                remaining = any(
                    other.pk != pk and effective_expiry(other) > timezone.now() for other in rows
                )
                if not remaining:
                    transfers.logout(request)
        except DatabaseError:
            logger.warning("Report completion cutoff could not be confirmed.")
            return render(
                request,
                "report_transfer/message.html",
                {"message": "Die Löschung konnte nicht bestätigt werden."},
                status=503,
            )
        try:
            deletion.purge(pk, now=timezone.now())
        except (DatabaseError, OSError, TransferError):
            logger.warning("Report completion purge will be retried.")
            return render(
                request,
                "report_transfer/message.html",
                {
                    "message": "Der Bericht ist nicht mehr verfügbar. "
                    "Die vollständige Löschung konnte noch nicht bestätigt werden.",
                    "show_overview": remaining,
                },
                status=503,
            )
        request.session["report_completion_succeeded"] = True
        return redirect("report-portal-list")

    _, _, document, _ = load_portal_submission(request, report_id)
    return render(
        request,
        "report_transfer/confirm_completion.html",
        {
            "portal_authenticated": True,
            "report_title": document["title"],
            "completion_url": reverse("report-portal-complete", args=[report_id]),
        },
    )


def complete_download(row, *, transfer_id):
    completed_at = timezone.now()
    audit = {
        "download_id": str(uuid4()),
        "transfer_id": str(transfer_id),
        "file_type": "jpeg",
    }
    try:
        receipt = storage.journal_download(
            row.payload_key, row.pk, completed_at, download_audit=audit
        )
        if receipt is None:
            logger.info("Report payload was removed before download completion could be journaled.")
            return
        deletion.reconcile_receipt(receipt)
    except (DatabaseError, OSError, TransferError):
        logger.warning("Report download completion could not be recorded.")


def download_filename(document, *, attachment_id):
    """Stable ASCII basenames; user text never becomes a path or header syntax.

    The prefix avoids Windows device names, and fixed UUID suffixes survive
    truncation/transliteration collisions. JPEG order comes from the document.
    """
    title = slugify(document["title"])[:48].strip("-_") or "bericht"
    for number, attachment in enumerate(document["attachments"], start=1):
        if attachment["id"] == str(attachment_id):
            photo = slugify(attachment["title"])[:40].strip("-_") or "bild"
            return (
                f"report-{title}-foto-{number:02d}-{photo}-"
                f"{document['report_id']}-{attachment['id']}.jpg"
            )
    raise TransferError("attachment_not_found", 404)


def download_response(request, row, payload, *, filename, transfer_id):
    """Count only normal stream exhaustion, after each yielded chunk was sent.

    WSGI/ASGI can establish server handoff, never browser receipt/save. Closing
    a partially consumed generator cannot execute the completion hook.
    """
    if (
        "prefetch"
        in (request.headers.get("Sec-Purpose", "") + request.headers.get("Purpose", "")).lower()
    ):
        raise TransferError("download_requires_explicit_request", 400)
    deadline = effective_expiry(row)

    def chunks():
        for offset in range(0, len(payload), 256 * 1024):
            if timezone.now() >= deadline:
                return
            yield payload[offset : offset + 256 * 1024]
        complete_download(row, transfer_id=transfer_id)

    async def async_chunks():
        for offset in range(0, len(payload), 256 * 1024):
            if timezone.now() >= deadline:
                return
            yield payload[offset : offset + 256 * 1024]
        await sync_to_async(complete_download)(row, transfer_id=transfer_id)

    response = StreamingHttpResponse(
        async_chunks() if hasattr(request, "scope") else chunks(), content_type="image/jpeg"
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Content-Length"] = str(len(payload))
    response["X-Accel-Buffering"] = "no"
    return response


@require_GET
@boundary("resource")
@sensitive_variables()
def jpeg(request, report_id, attachment_id, *, preview=False):
    transfer, row, document, attachments = load_portal_submission(request, report_id)
    attachment = next((a for a in attachments if a["id"] == str(attachment_id)), None)
    if attachment is None:
        raise TransferError("attachment_not_found", 404)
    payload = decode(attachment["data"])
    if preview:
        with Image.open(io.BytesIO(payload)) as image:
            # EXIF orientation/metadata never leaves the server in thumbnails.
            thumbnail = ImageOps.exif_transpose(image)
            thumbnail.thumbnail((640, 480))
            output = io.BytesIO()
            thumbnail.convert("RGB").save(output, format="JPEG", quality=75)
        return HttpResponse(output.getvalue(), content_type="image/jpeg")
    return download_response(
        request,
        row,
        payload,
        filename=download_filename(document, attachment_id=attachment_id),
        transfer_id=transfer.pk,
    )


@require_POST
@boundary("session")
def logout(request):
    try:
        transfers.revoke_portal(request)
        transfers.logout(request)
    except DatabaseError:
        logger.warning("Report portal logout could not be confirmed.")
        return render(
            request,
            "report_transfer/message.html",
            {"message": "Die Sperrung des Zugangs konnte nicht bestätigt werden."},
            status=503,
        )
    request.session[ACCESS_ENDED] = True
    return redirect("report-portal-ended")
