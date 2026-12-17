# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.outbound_mail.addresses import recipient_to_mail_address
from apps.outbound_mail.resolution import resolve_department_mail_provider
from apps.outbound_mail.runtime import (
    MailSendResult,
    MessageRejectedError,
    OutboundMessage,
    TransientRejectionError,
)

from . import services as s


def cleanup(limit=50):
    now = timezone.now()
    deleted = 0
    for policy in s.FeedbackPolicy.objects.iterator():
        rows = s.FeedbackTicket.objects.filter(
            department_id=policy.pk, closed__lte=now - timedelta(days=policy.days)
        )
        for pk in rows.order_by("closed").values_list("pk", flat=True)[: limit - deleted]:
            with transaction.atomic():
                p = s.FeedbackPolicy.objects.select_for_update().get(pk=policy.pk)
                ticket = (
                    s.FeedbackTicket.objects.select_for_update()
                    .filter(pk=pk, status="CLOSED", closed__lte=now - timedelta(days=p.days))
                    .first()
                )
                if ticket:
                    s.remove(p, ticket, "expired")
                    deleted += 1
        if deleted >= limit:
            break
    expired = list(
        s.FeedbackReplay.objects.filter(expires__lte=now).values_list("pk", flat=True)[:limit]
    )
    s.FeedbackReplay.objects.filter(pk__in=expired, ticket=None).delete()
    return deleted + len(expired)


def takeover():
    s.FeedbackNotification.objects.filter(state__in=["pending", "running", "uncertain"]).update(
        state="retired", error="recovery"
    )
    while cleanup():
        pass


def deliver():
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
            if not user:
                job.state, job.error = "suppressed", "ineligible"
            elif resolution.is_usable and provider:
                message = OutboundMessage(
                    sender=provider.sender_identity,
                    recipient=recipient_to_mail_address(user.email),
                    subject="Neues Feedback in FireDash",
                    body="In Ihrer Abteilung wurde eine Rückmeldung eingereicht. "
                    "Sie finden diese in der FireDash-Verwaltung unter Administration → Feedback.",
                )
                job.state, job.error = "uncertain", "unknown"
                if isinstance(provider.send(message), MailSendResult):
                    job.state, job.error = "sent", ""
        except TransientRejectionError:
            job.state, job.error = "failed", "transient"
        except MessageRejectedError:
            job.state, job.error = "failed", "rejected"
        except Exception:
            pass
        if job.error == "transient" and job.attempts < 3:
            job.state = "pending"
            job.due = timezone.now() + timedelta(minutes=5)
        job.save()
    return True
