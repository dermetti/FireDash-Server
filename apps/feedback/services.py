# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import hashlib
import hmac
from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.accounts.models import User
from apps.application_secrets.crypto import configured_application_secret_cipher
from apps.audit.services import record_event
from apps.file_library.locking import lock_department_sources
from apps.report_transfer import contract as c
from apps.report_transfer.documents import timestamp
from apps.report_transfer.services import _check_scope, authorize
from apps.tablets.models import AppInstallation

from .models import (
    FeedbackNotification,
    FeedbackPayload,
    FeedbackPolicy,
    FeedbackReplay,
    FeedbackTicket,
)

LIMIT = 12 * 1024**2
QUOTA = 2**30


def admins(department):
    return (
        User.objects.filter(
            is_active=True,
            is_superuser=False,
            department_memberships__department=department,
            department_memberships__department__status="ACTIVE",
            department_memberships__status="ACTIVE",
            department_memberships__role="DEPARTMENT_ADMIN",
        )
        .exclude(system_roles__active=True)
        .distinct()
    )


def audit(ticket, event, user=None):
    record_event(
        action="feedback." + event,
        actor_user=user,
        department=ticket.department,
        target_type="feedback",
        target_uuid=ticket.pk,
    )


def keys():
    ring = c.load_keys(settings.FEEDBACK_KEYRING_PATH, settings.FEEDBACK_ACTIVE_KEY)
    public = c.load_public(settings.FEEDBACK_PUBLIC_KEY_PATH, settings.FEEDBACK_ACTIVE_KEY)
    if (
        public != c.public_key_pem(ring[settings.FEEDBACK_ACTIVE_KEY].public_key())
        or public == c.active_public_key_pem()
    ):
        raise c.TransferError("feedback_keys_unavailable", 503)
    return ring


def configuration(department):
    try:
        pem = c.load_public(settings.FEEDBACK_PUBLIC_KEY_PATH, settings.FEEDBACK_ACTIVE_KEY)
    except c.TransferError:
        return {}
    return {
        "feedback": {
            "kid": settings.FEEDBACK_ACTIVE_KEY,
            "public_key_pem": pem,
            "max_request_bytes": LIMIT,
            "max_jpeg_bytes": 2097152,
            "max_attachments": 3,
            "max_image_pixels": settings.REPORT_TRANSFER_MAX_IMAGE_PIXELS,
            "max_subject": 150,
            "max_description": 5000,
            "retention_days": FeedbackPolicy.objects.filter(pk=department.pk)
            .values_list("days", flat=True)
            .first()
            or 30,
        }
    }


def context(ticket, field):
    return f"feedback:v1:{ticket.department_id}:{ticket.pk}:{field}"


@sensitive_variables()
def seal(ticket, field, value):
    return (
        configured_application_secret_cipher()
        .encrypt(value, context=context(ticket, field))
        .serialized
    )


@sensitive_variables()
def read(ticket, field):
    value = ticket.feedbackpayload.ciphertext if field == "payload" else getattr(ticket, field)
    return configured_application_secret_cipher().decrypt(value, context=context(ticket, field))


def fingerprint(purpose, *values):
    return hmac.digest(
        settings.SECRET_KEY.encode(),
        c.canonical(["feedback-v1", purpose, *map(str, values)]),
        "sha256",
    ).hex()


def lookup(installation, vehicle, submission):
    row = FeedbackReplay.objects.filter(
        pk=fingerprint("submission", installation.pk, submission)
    ).first()
    if row and row.scope != scope_digest(
        installation.tablet.department_id, vehicle.station_id, row.digest, row.upload
    ):
        raise c.TransferError("not_found", 404)
    return row


def acknowledgement(row):
    if not row:
        raise c.TransferError("not_found", 404)
    return {"status": "accepted", **({"ticket_id": str(row.ticket_id)} if row.ticket_id else {})}


@sensitive_variables()
def validate(raw, header):
    doc, images, _ = c.validate_package(raw, header, feedback=True)
    final = doc["finalization"]
    c.require(
        doc["report_type"] == "feedback"
        and not doc["header"]
        and 1 <= len(doc["title"].strip()) <= 150
        and doc["title"] == doc["title"].strip()
        and len(doc["sections"]) == 1
    )
    c.require(
        final["author"] == {"id": "firedash-tablet", "display_name": "FireDash iPad"}
        and "signature_attachment_id" not in final
    )
    section = doc["sections"][0]
    blocks = section["blocks"]
    c.require(section["key"] == "feedback" and len(blocks) == 1 + bool(images))
    block = blocks[0]
    c.require(
        block["key"] == "description"
        and block["kind"] == "text"
        and 1 <= len(block["text"]) <= 5000
        and block["text"] == block["text"].strip()
    )
    if images:
        for index, image in enumerate(doc["attachments"], start=1):
            c.require(image["title"] == f"Bild {index}" and not image["caption"])
        gallery = blocks[1]
        c.require(
            gallery["key"] == "images"
            and gallery["kind"] == "attachment_refs"
            and len(gallery["attachment_ids"]) == len(images)
        )
    return doc, images


@sensitive_variables()
def submit(installation, raw):
    envelope = c.parse_json(raw)
    header = c.inspect_envelope(envelope, feedback=True)
    installation, vehicle = authorize(installation)
    _check_scope(installation, vehicle, header)
    submission = header["submission_id"]
    upload = hashlib.sha256(raw).hexdigest()
    if not lookup(installation, vehicle, submission):
        timestamp(header["submitted_at"])
        submitted = datetime.fromisoformat(header["submitted_at"].replace("Z", "+00:00"))
        if not -timedelta(minutes=5) <= timezone.now() - submitted <= timedelta(days=1):
            raise c.TransferError("invalid_submission_time")
        key = keys().get(header["kid"])
        c.require(key is not None)
        plaintext = c.open_jwe(envelope, key)
        doc, images = validate(plaintext, header)
    else:
        plaintext = None
    with transaction.atomic():
        dep = installation.tablet.department
        lock_department_sources(dep.pk, shared=True)
        AppInstallation.objects.select_for_update().get(pk=installation.pk)
        installation, vehicle = authorize(installation)
        _check_scope(installation, vehicle, header)
        row = lookup(installation, vehicle, submission)
        if row:
            if row.upload != upload:
                raise c.TransferError("submission_conflict", 409)
            return acknowledgement(row), 200
        c.require(plaintext is not None and dep.status == "ACTIVE")
        policy, _ = FeedbackPolicy.objects.select_for_update().get_or_create(department=dep)
        ticket = FeedbackTicket(
            department=dep,
            station_id=vehicle.station_id,
            installation_id=installation.pk,
            count=len(images),
        )
        ticket.subject = seal(ticket, "subject", doc["title"])
        payload = seal(ticket, "payload", plaintext)
        ticket.size = len(ticket.subject) + len(payload)
        book(policy, ticket.size)
        ticket.save()
        FeedbackPayload.objects.create(ticket=ticket, ciphertext=payload)
        row = FeedbackReplay.objects.create(
            digest=fingerprint("submission", installation.pk, submission),
            scope=scope_digest(
                dep.pk,
                vehicle.station_id,
                fingerprint("submission", installation.pk, submission),
                upload,
            ),
            upload=upload,
            ticket=ticket,
        )
        FeedbackNotification.objects.bulk_create(
            [
                FeedbackNotification(ticket=ticket, recipient=user, due=timezone.now())
                for user in admins(dep)
            ]
        )
        audit(ticket, "accepted")
        return acknowledgement(row), 201


def book(policy, delta):
    policy.used += delta
    if policy.used > QUOTA:
        raise c.TransferError("quota_exceeded", 409)
    policy.save(update_fields=["used"])


def remove(policy, ticket, event, user=None):
    FeedbackReplay.objects.filter(ticket=ticket).update(
        ticket=None, expires=timezone.now() + timedelta(days=30)
    )
    book(policy, -ticket.size)
    audit(ticket, event, user)
    ticket.delete()


@transaction.atomic
def release_ineligible(sender, instance, signal, **kwargs):
    from django.db.models.signals import pre_delete

    if (
        kwargs.get("raw")
        or sender == User
        and (kwargs.get("created") or kwargs.get("update_fields") == {"last_login"})
    ):
        return
    uid = instance.pk if sender == User else instance.user_id
    for t in FeedbackTicket.objects.select_for_update().filter(assignee_id=uid).order_by("pk"):
        if signal == pre_delete or not admins(t.department_id).filter(pk=uid).exists():
            t.status, t.assignee = "OPEN", None
            t.version += 1
            t.save()
            audit(t, "eligibility_lost")
    for job in FeedbackNotification.objects.filter(
        recipient_id=uid, state__in=["pending", "running"]
    ).select_related("ticket"):
        if not admins(job.ticket.department_id).filter(pk=uid).exists():
            changed = FeedbackNotification.objects.filter(
                pk=job.pk, state__in=["pending", "running"]
            ).update(state="suppressed", error="ineligible")
            if changed:
                audit(job.ticket, "notification_suppressed")


def scope_digest(department, station, digest, upload):
    scope = fingerprint("scope", department, station)[:32]
    return scope + fingerprint("binding", scope, digest, upload)[:32]


@transaction.atomic
def department_changed(sender, instance, **kwargs):
    if kwargs.get("raw") or kwargs.get("created") or instance.status == "ACTIVE":
        return
    for ticket in (
        FeedbackTicket.objects.select_for_update()
        .filter(department=instance, status="IN_PROGRESS")
        .order_by("pk")
    ):
        ticket.status, ticket.assignee = "OPEN", None
        ticket.version += 1
        ticket.save()
        audit(ticket, "eligibility_lost")
    FeedbackNotification.objects.filter(
        ticket__department=instance, state__in=["pending", "running"]
    ).update(state="suppressed", error="ineligible")
