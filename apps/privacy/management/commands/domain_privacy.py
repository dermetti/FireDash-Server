# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import json
from urllib.parse import unquote
from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count
from django.utils import timezone

from apps.privacy.access import IDLE, canonical_portal_url
from apps.privacy.models import (
    PortalMigration,
    PrivacyAccessGrant,
    PrivacyChangeNotification,
    PrivacyConfirmation,
    PrivacyInvitation,
    PrivacyPolicy,
    PrivacyPortalDraft,
    PrivacyPortalSession,
    PrivacyPortalVersion,
)
from apps.privacy.notifications import domain_recipients
from apps.privacy.validators import email_template_errors
from apps.report_transfer.models import ReportTransfer
from apps.tablets.domain_transition import ANNOUNCEMENT, DomainTransition
from apps.tablets.models import AppInstallation


def impact():
    now = timezone.now()
    result = {
        "enabled": PrivacyPolicy.objects.filter(portal_enabled=True).count(),
        "eligible": domain_recipients(),
        "active_tablets": AppInstallation.objects.filter(status="ACTIVE").count(),
        "stale_tablets": AppInstallation.objects.filter(status="STALE").count(),
        "potential_reports": ReportTransfer.objects.filter(
            token_expires_at__gt=now, revoked_at=None, consumed_at=None
        ).count(),
        "potential_links": PrivacyAccessGrant.objects.filter(
            expires_at__gt=now, revoked_at=None, consumed_at=None
        ).count(),
        "potential_sessions": PrivacyPortalSession.objects.filter(
            revoked_at=None, last_seen_at__gt=now - IDLE
        ).count(),
        "explicit_templates": 0,
        "review_templates": 0,
        "review_public_texts": 0,
    }
    for key, model in (
        ("invitations", PrivacyInvitation),
        ("confirmations", PrivacyConfirmation),
        ("changes", PrivacyChangeNotification),
    ):
        result[key] = model.objects.filter(delivery__in=["PENDING", "SENDING"]).count()
    origins = set(PortalMigration.objects.values_list("previous_origin", flat=True))
    origins.add(settings.FIREDASH_PUBLIC_ORIGIN)
    versions = PrivacyPortalVersion.objects.order_by("department_id", "-version_number").distinct(
        "department_id"
    )
    for rows in (
        versions.values_list("department_id", "content_snapshot"),
        PrivacyPortalDraft.objects.values_list("department_id", "document"),
    ):
        for tenant, document in rows.iterator(chunk_size=50):
            url = canonical_portal_url(tenant)
            content = dict(document.get("content", {}))
            for key in ("invitation_email", "confirmation_email"):
                mail = content.pop(key, {})
                if any(
                    origin + url[len(settings.FIREDASH_PUBLIC_ORIGIN) :] in unquote(str(mail))
                    for origin in origins
                ):
                    result["explicit_templates"] += 1
                if email_template_errors(
                    mail.get("subject", ""), mail.get("markdown_body", ""), url, origins=origins
                ):
                    result["review_templates"] += 1
            if any(origin in unquote(str((content, document.get("blocks")))) for origin in origins):
                result["review_public_texts"] += 1
    return result


class Command(BaseCommand):
    help = "Inspect aggregate impact or seal the published transition under the runtime role."
    requires_system_checks: list[str] = []

    def add_arguments(self, parser):
        parser.add_argument("operation", choices=["impact", "status", "schedule"])
        parser.add_argument("identity", nargs="?", type=UUID)

    def handle(self, *args, **options):
        op = options["operation"]
        if op == "impact":
            self.stdout.write(json.dumps(impact()))
            return
        identity = options["identity"]
        if op == "schedule":
            data = json.loads(ANNOUNCEMENT.read_bytes())
            old, new = data["previous_origin"], data["new_origin"]
            if (
                str(identity) != data["migration_id"]
                or not identity
                or new != settings.FIREDASH_PUBLIC_ORIGIN
                or old == new
                or {old, new} != {"https://" + h for h in settings.ALLOWED_HOSTS}
            ):
                raise CommandError("Transition mismatch")
            domain_recipients(DomainTransition(identity, old, new))
        events = PortalMigration.objects.order_by("-scheduled_at")
        event = events.filter(pk=identity).first() if identity else events.first()
        result = {
            "scheduled": int(event is not None),
            "recipients": event.recipients if event else 0,
        }
        if event:
            result.update(
                dict(
                    PrivacyChangeNotification.objects.filter(migration=event)
                    .values_list("delivery")
                    .annotate(n=Count("pk"))
                )
            )
        self.stdout.write(json.dumps(result))
