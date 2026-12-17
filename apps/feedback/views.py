# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from django.views.decorators.vary import vary_on_headers

from apps.authorization.services import require_department_admin
from apps.organizations.models import Department, Station
from apps.portal.views import _nav_context

from . import services as s
from .forms import CloseForm, RetentionForm


def storage_label(used):
    for unit, scale in (("GiB", 2**30), ("MiB", 2**20), ("KiB", 1024)):
        if used >= scale:
            return f"{used / scale:.1f} {unit}".replace(".", ",")
    return f"{used} Byte"


def change(request, p, t):
    data = request.POST
    action = data.get("action")
    if data.get("version") != str(t.version):
        raise s.c.TransferError("conflict", 409)
    if action == "delete":
        if data.get("confirm") != str(t.pk):
            raise s.c.TransferError("confirm")
        s.remove(p, t, "deleted", request.user)
        messages.success(request, "Ticket gelöscht.")
        return redirect("feedback", p.pk)
    if action == "reopen" and t.status == "CLOSED":
        s.book(p, -len(t.note))
        t.size -= len(t.note)
        t.status, t.closed, t.note = "OPEN", None, ""
    elif t.status == "CLOSED":
        raise s.c.TransferError("conflict", 409)
    elif action == "close":
        form = CloseForm(data)
        if not form.is_valid():
            raise s.c.TransferError("note")
        note = form.cleaned_data["note"]
        t.note = s.seal(t, "note", note) if note else ""
        s.book(p, len(t.note))
        t.size += len(t.note)
        t.status, t.closed, t.assignee = "CLOSED", timezone.now(), None
    elif action == "release" and t.status == "IN_PROGRESS":
        t.status, t.assignee = "OPEN", None
    elif action in ("assign", "claim"):
        if action == "claim" and t.assignee_id:
            raise s.c.TransferError("conflict", 409)
        user_id = request.user.pk if action == "claim" else s.c.identifier(data.get("user"))
        if t.assignee_id:
            action = "reassign"
        t.assignee = get_object_or_404(s.admins(p.pk), pk=user_id)
        t.status = "IN_PROGRESS"
    else:
        raise s.c.TransferError("action")
    t.version += 1
    t.save()
    s.audit(t, action, request.user)
    messages.success(request, "Ticket aktualisiert.")
    return redirect(request.path)


@login_required
@never_cache
@vary_on_headers("HX-Request", "HX-History-Restore-Request")
@sensitive_post_parameters()
@require_http_methods(["GET", "POST"])
def portal(request, department_id, ticket_id=None, image_id=None):
    dep = get_object_or_404(Department, pk=department_id)
    require_department_admin(request.user, dep)
    get_object_or_404(s.admins(dep), pk=request.user.pk)
    rows = s.FeedbackTicket.objects.filter(department=dep)
    ctx = {**_nav_context(request), "department": dep}
    response_status = 200
    review_before = timezone.now() - timedelta(days=90)
    if request.method == "POST":
        if image_id or not ticket_id:
            return HttpResponse(status=405)
        try:
            with transaction.atomic():
                p, _ = s.FeedbackPolicy.objects.select_for_update().get_or_create(department=dep)
                get_object_or_404(s.admins(dep), pk=request.user.pk)
                return change(request, p, get_object_or_404(rows.select_for_update(), pk=ticket_id))
        except s.c.TransferError as error:
            response_status = error.status
            ctx["error"] = error.code
        except ValueError:
            response_status = 400
            ctx["error"] = "action"
    if ticket_id:
        t = get_object_or_404(rows.select_related("feedbackpayload", "assignee"), pk=ticket_id)
        t.review = not t.closed and t.received < review_before
        package = s.c.parse_json(s.read(t, "payload"))
        doc = s.c.parse_json(s.c.decode(package["report"]["data"]))
        if image_id:
            for item in package["attachments"]:
                if item["id"] == str(image_id):
                    mode = "attachment" if "download" in request.GET else "inline"
                    return HttpResponse(
                        s.c.decode(item["data"]),
                        content_type="image/jpeg",
                        headers={
                            "Content-Disposition": f'{mode}; filename="feedback.jpg"',
                            "X-Content-Type-Options": "nosniff",
                            "Content-Security-Policy": "default-src 'none'",
                        },
                    )
            raise Http404
        for photo in doc["attachments"]:
            url = reverse("feedback-image", args=[dep.pk, t.pk, photo["id"]])
            photo.update(preview_url=url, download_url=url + "?download=1")
        ctx.update(
            ticket=t,
            origin=Station.objects.filter(pk=t.station_id, department=dep)
            .values_list("name", flat=True)
            .first()
            or "—",
            document=doc,
            sections=doc["sections"],
            photos=doc["attachments"],
            admins=s.admins(dep),
            note=s.read(t, "note").decode() if t.note else "",
        )
    else:
        all_rows = rows
        status = request.GET.get("status")
        if status not in ("OPEN", "IN_PROGRESS", "CLOSED"):
            status = ""
        if status:
            rows = rows.filter(status=status)
        page = Paginator(
            rows.defer("note").select_related("assignee").order_by("-received", "pk"), 25
        ).get_page(request.GET.get("page"))
        stations = Station.objects.filter(department=dep).in_bulk([t.station_id for t in page])
        for t in page:
            t.title = s.read(t, "subject").decode()
            t.origin = getattr(stations.get(t.station_id), "name", "—")
            t.review = not t.closed and t.received < review_before
        ctx.update(page=page, status=status, page_query=f"status={status}" if status else "")
        if (
            request.method == "GET"
            and request.headers.get("HX-Request") == "true"
            and request.headers.get("HX-History-Restore-Request") != "true"
        ):
            return render(request, "feedback/_results.html", ctx)
        policy = s.FeedbackPolicy.objects.filter(pk=dep.pk).first()
        warning = (
            all_rows.filter(feedbacknotification__isnull=True).exists()
            or s.FeedbackNotification.objects.filter(ticket__department=dep)
            .exclude(state__in=["pending", "sent"])
            .exists()
        )
        ctx.update(warning=warning, **storage_context(policy))
    return render(request, "feedback.html", ctx, status=response_status)


def storage_context(policy):
    policy = policy or s.FeedbackPolicy()
    used = policy.used
    return dict(
        policy=policy,
        storage=storage_label(used),
        full=used >= s.QUOTA,
        percent=used * 100 // s.QUOTA,
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def feedback_settings(request, department_id):
    dep = get_object_or_404(Department, pk=department_id)
    require_department_admin(request.user, dep)
    get_object_or_404(s.admins(dep), pk=request.user.pk)
    ctx = {
        **_nav_context(request),
        "department": dep,
        "settings_url": reverse("portal-department-settings", args=[dep.pk]),
    }
    response_status = 200
    if request.method == "POST":
        rows = s.FeedbackTicket.objects.filter(department=dep)
        try:
            with transaction.atomic():
                p, _ = s.FeedbackPolicy.objects.select_for_update().get_or_create(department=dep)
                get_object_or_404(s.admins(dep), pk=request.user.pk)
                form = RetentionForm(request.POST)
                if not form.is_valid():
                    raise s.c.TransferError("days")
                days = form.cleaned_data["days"]
                due = rows.filter(closed__lte=timezone.now() - timedelta(days=days)).count()
                token = signing.Signer(salt="feedback-retention").sign(
                    f"{dep.pk}-{request.user.pk}-{p.days}-{days}-{due}"
                )
                if days < p.days and request.POST.get("confirm") != token:
                    ctx.update(due=due, token=token, days=days)
                else:
                    p.days = days
                    p.save()
                    s.record_event(
                        action="feedback.retention",
                        actor_user=request.user,
                        department=dep,
                        target_type="feedback_policy",
                        metadata={"days": days},
                    )
                    messages.success(request, "Löschfrist gespeichert.")
                    return redirect(request.path)
        except s.c.TransferError as error:
            response_status = error.status
            ctx["error"] = error.code
    ctx.update(storage_context(s.FeedbackPolicy.objects.filter(pk=dep.pk).first()))
    return render(request, "feedback/settings.html", ctx, status=response_status)
