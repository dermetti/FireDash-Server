# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import logging
from datetime import timedelta

from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.models import DurationField, ExpressionWrapper, F, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from apps.accounts.managers import is_retired_address
from apps.outbound_mail.addresses import recipient_to_mail_address
from apps.outbound_mail.presentation import html_body
from apps.outbound_mail.resolution import resolve_department_mail_provider
from apps.outbound_mail.runtime import (
    MailSendResult,
    MessageRejectedError,
    OutboundMessage,
    TransientRejectionError,
)

from . import services as s

logger = logging.getLogger(__name__)
DELIVERY_LOCK = 7361031003


def _due(now):
    return (
        s.FeedbackTicket.objects.filter(status="CLOSED")
        .annotate(
            deadline=F("closed")
            + ExpressionWrapper(
                F("department__feedbackpolicy__days") * timedelta(days=1),
                output_field=DurationField(),
            )
        )
        .filter(deadline__lte=now)
    )


@transaction.atomic
def _expire(dep, pk, now):
    policy = s.FeedbackPolicy.objects.select_for_update().get(pk=dep)
    ticket = (
        s.FeedbackTicket.objects.select_for_update()
        .filter(
            pk=pk, department_id=dep, status="CLOSED", closed__lte=now - timedelta(days=policy.days)
        )
        .first()
    )
    if ticket:
        s.remove(policy, ticket, "expired")
        return True
    return False


def cleanup(limit=50, *, recovery=False):
    now = timezone.now()
    # Take each department's oldest deadline before its second, and so on.
    rows = (
        _due(now)
        .annotate(
            position=Window(RowNumber(), partition_by="department_id", order_by=["closed", "pk"])
        )
        .order_by("position", "deadline", "pk")
        .values_list("department_id", "pk")
    )
    batch = list(rows[:limit])
    failed = deleted = 0
    for index, (dep, pk) in enumerate(batch):
        # If earlier candidates all failed, rotate the final slot through
        # the backlog so a full batch of failures cannot hide later rows.
        if failed and not recovery and index == limit - 1 and failed == index:
            tail = max(1, rows.count() - index)
            offset = index + int(now.timestamp() // 300) % tail
            dep, pk = next(iter(rows[offset : offset + 1]), (dep, pk))
        try:
            deleted += _expire(dep, pk, now)
        except Exception:
            failed += 1
    expired = list(
        s.FeedbackReplay.objects.filter(expires__lte=now, ticket=None).values_list("pk", flat=True)[
            :limit
        ]
    )
    removed, _ = s.FeedbackReplay.objects.filter(pk__in=expired, ticket=None).delete()
    if failed:
        logger.error("Feedback retention failed for %d ticket(s).", failed)
        raise CommandError("Feedback retention incomplete.")
    return deleted + removed


def takeover():
    if s.FeedbackTicket.objects.filter(department__feedbackpolicy__isnull=True).exists():
        raise CommandError("Feedback recovery policy missing.")
    s.FeedbackNotification.objects.filter(state__in=["pending", "running", "uncertain"]).update(
        state="retired", error="recovery"
    )
    remaining = s.FeedbackTicket.objects.count() + s.FeedbackReplay.objects.count()
    while remaining >= 0:
        removed = cleanup(recovery=True)
        if not removed:
            now = timezone.now()
            if (
                not _due(now).exists()
                and not s.FeedbackReplay.objects.filter(expires__lte=now).exists()
            ):
                return
            break
        remaining -= removed
    raise CommandError("Feedback recovery cleanup incomplete.")


def deliver():
    # A session lock spans both transactions, including the claim commit.
    # PostgreSQL releases it when an interrupted worker disconnects.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [DELIVERY_LOCK])
        if not cursor.fetchone()[0]:
            return False
        try:
            abandoned = s.FeedbackNotification.objects.filter(state="running").update(
                state="uncertain", error="interrupted"
            )
            if abandoned:
                logger.warning("Interrupted feedback deliveries: %d.", abandoned)
            return _deliver()
        finally:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [DELIVERY_LOCK])


def _deliver():
    jobs = s.FeedbackNotification.objects
    with transaction.atomic():
        job = (
            jobs.select_for_update(skip_locked=True)
            .filter(state="pending", due__lte=timezone.now())
            .order_by("due")
            .first()
        )
        if not job:
            return False
        job.state = "running"
        job.attempts += 1
        job.save()
    # A crash after claim leaves an uncertain delivery that is never retried.
    with transaction.atomic():
        ticket = s.FeedbackTicket.objects.select_for_update().filter(pk=job.ticket_id).first()
        job = jobs.select_for_update().filter(pk=job.pk, state="running").first()
        if not ticket or not job:
            return True
        job.state, job.error = "failed", "unavailable"
        try:
            resolution = resolve_department_mail_provider(department=ticket.department)
            provider = resolution.provider
            user = s.admins(ticket.department).filter(pk=job.recipient_id).first()
            if not user or is_retired_address(user.email):
                job.state, job.error = "suppressed", "ineligible"
            elif resolution.is_usable and provider:
                text = (
                    "In Ihrer Abteilung wurde eine Rückmeldung eingereicht. "
                    "Sie finden diese in der FireDash-Verwaltung unter Administration → Feedback."
                )
                message = OutboundMessage(
                    sender=provider.sender_identity,
                    recipient=recipient_to_mail_address(user.email),
                    subject="FireDash – Feedback – Neue Rückmeldung",
                    body=text,
                    html_body=html_body(text),
                )
                job.state, job.error = "uncertain", "unknown"
                if isinstance(provider.send(message), MailSendResult):
                    job.state, job.error = "sent", ""
        except TransientRejectionError:
            job.state, job.error = "failed", "transient"
        except MessageRejectedError:
            job.state, job.error = "failed", "rejected"
        except Exception:
            job.state, job.error = "uncertain", "unexpected"
            logger.error("Unexpected feedback mail failure. Delivery will not be retried.")
        if job.error == "transient" and job.attempts < 3:
            job.state = "pending"
            job.due = timezone.now() + timedelta(minutes=5)
        job.save()
    return True
