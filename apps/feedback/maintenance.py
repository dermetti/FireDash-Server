# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import transaction
from django.db.models import Sum

from apps.application_secrets.crypto import (
    application_secret_key_version,
    configured_application_secret_cipher,
)

from . import services as s


def verify():
    s.keys()
    for policy in s.FeedbackPolicy.objects.iterator():
        total = s.FeedbackTicket.objects.filter(department_id=policy.pk).aggregate(
            total=Sum("size")
        )["total"]
        s.c.require(policy.used == (total or 0))
    verify_replay_key()
    for ticket in s.FeedbackTicket.objects.iterator():
        replay = ticket.feedbackreplay
        s.c.require(
            replay.scope
            == s.scope_digest(ticket.department_id, ticket.station_id, replay.digest, replay.upload)
        )
        package = s.c.parse_json(s.read(ticket, "payload"))
        doc = s.c.parse_json(s.c.decode(package["report"]["data"]))
        s.c.require(doc["title"] == s.read(ticket, "subject").decode())
        if ticket.note:
            s.read(ticket, "note")
        s.c.require(len(package["attachments"]) == ticket.count)
        for item in [package["report"], *package["attachments"]]:
            s.c._content(item, s.LIMIT, set(item))
        s.c.require(
            len(ticket.subject) + len(ticket.note) + len(ticket.feedbackpayload.ciphertext)
            == ticket.size
        )


def verify_replay_key():
    for row in s.FeedbackReplay.objects.iterator():
        s.c.require(
            row.scope[32:] == s.fingerprint("binding", row.scope[:32], row.digest, row.upload)[:32]
        )
        s.c.require(bool(row.ticket_id) != bool(row.expires))


def fields(ticket):
    yield ticket, "subject", "subject"
    if ticket.note:
        yield ticket, "note", "note"
    yield ticket.feedbackpayload, "ciphertext", "payload"


def versions():
    verify_replay_key()
    for ticket in s.FeedbackTicket.objects.iterator():
        for obj, name, _ in fields(ticket):
            yield application_secret_key_version(getattr(obj, name))


def rotate():
    verify_replay_key()
    cipher = configured_application_secret_cipher()
    changed = 0
    for pk, dep in s.FeedbackTicket.objects.values_list("pk", "department_id").iterator():
        with transaction.atomic():
            policy = s.FeedbackPolicy.objects.select_for_update().get(pk=dep)
            ticket = s.FeedbackTicket.objects.select_for_update().filter(pk=pk).first()
            if not ticket:
                continue
            delta = 0
            for obj, name, purpose in fields(ticket):
                old = getattr(obj, name)
                if application_secret_key_version(old) == cipher.active_version:
                    continue
                context = s.context(ticket, purpose)
                new = cipher.encrypt(
                    cipher.decrypt(old, context=context), context=context
                ).serialized
                setattr(obj, name, new)
                obj.save(update_fields=[name])
                delta += len(new) - len(old)
                changed += 1
            if delta:
                s.book(policy, delta)
                ticket.size += delta
                ticket.save(update_fields=["size"])
    return changed
