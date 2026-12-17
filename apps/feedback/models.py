# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import uuid

from django.db import models
from django.db.models import Q


class FeedbackPolicy(models.Model):
    department = models.OneToOneField(
        "organizations.Department", primary_key=True, on_delete=models.CASCADE
    )
    days = models.PositiveSmallIntegerField(default=30)
    used = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(days__range=(1, 365), used__lte=2**30), name="feedback_limits"
            )
        ]


class FeedbackTicket(models.Model):
    title: str
    origin: str
    review: bool
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    department = models.ForeignKey("organizations.Department", on_delete=models.CASCADE)
    station_id = models.UUIDField()
    installation_id = models.UUIDField()
    status = models.CharField(max_length=16, default="OPEN")
    assignee = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)
    subject = models.TextField()
    note = models.TextField(default="")
    count = models.PositiveSmallIntegerField()
    size = models.PositiveBigIntegerField()
    received = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)
    closed = models.DateTimeField(null=True)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        indexes = [
            models.Index(fields=["department", "-received"]),
            models.Index(fields=["department", "closed"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(count__lte=3)
                & (
                    Q(status="OPEN", assignee=None, closed=None, note="")
                    | Q(status="IN_PROGRESS", assignee__isnull=False, closed=None, note="")
                    | Q(status="CLOSED", closed__isnull=False, assignee=None)
                ),
                name="feedback_state",
            )
        ]


class FeedbackPayload(models.Model):
    ticket = models.OneToOneField(FeedbackTicket, primary_key=True, on_delete=models.CASCADE)
    ciphertext = models.TextField()


class FeedbackReplay(models.Model):
    digest = models.CharField(primary_key=True, max_length=64)
    upload = models.CharField(max_length=64)
    scope = models.CharField(max_length=64)
    ticket = models.OneToOneField(FeedbackTicket, null=True, on_delete=models.CASCADE)
    expires = models.DateTimeField(null=True, db_index=True)


class FeedbackNotification(models.Model):
    ticket = models.ForeignKey(FeedbackTicket, on_delete=models.CASCADE)
    recipient = models.ForeignKey("accounts.User", on_delete=models.CASCADE)
    state = models.CharField(max_length=16, default="pending")
    attempts = models.PositiveSmallIntegerField(default=0)
    due = models.DateTimeField()
    error = models.CharField(max_length=32, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["ticket", "recipient"], name="feedback_once")
        ]
        indexes = [models.Index(fields=["state", "due"])]
