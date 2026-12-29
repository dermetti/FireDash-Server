# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import json
from urllib.parse import unquote
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, OuterRef, Q, Subquery
from django.utils import timezone

from apps.organizations.models import Department
from apps.privacy.access import IDLE, canonical_origin, portal_origin, portal_url_at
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
from apps.privacy.portal_versions import verified_portal_snapshot
from apps.privacy.validators import prepare_email_template
from apps.report_transfer.models import ReportTransfer
from apps.tablets.domain_transition import ANNOUNCEMENT, DomainTransition
from apps.tablets.models import AppInstallation

PENDING = ("PENDING", "SENDING")
MAIL_KEYS = ("invitation_email", "confirmation_email")


def _documents():
    # Use the department/version index to find the newest publication per tenant.
    latest = Department.objects.values(
        latest_id=Subquery(
            PrivacyPortalVersion.objects.filter(department_id=OuterRef("pk"))
            .order_by("-version_number")
            .values("pk")[:1]
        )
    ).order_by()
    invitations = (
        PrivacyInvitation.objects.filter(delivery__in=PENDING)
        .values("requested_version_id")
        .distinct()
    )
    confirmations = (
        PrivacyConfirmation.objects.filter(delivery__in=PENDING)
        .values("template_version_id")
        .distinct()
    )
    # Select each immutable snapshot once, even when both queues pin the same version.
    versions = PrivacyPortalVersion.objects.annotate(
        current=Q(pk__in=latest), invited=Q(pk__in=invitations), confirmed=Q(pk__in=confirmations)
    ).filter(pk__in=latest.union(invitations, confirmations))
    for version in versions.iterator(chunk_size=50):
        yield (
            version.department_id,
            verified_portal_snapshot(version),
            version.current,
            version.invited,
            version.confirmed,
        )
    for tenant, document in PrivacyPortalDraft.objects.values_list(
        "department_id", "document"
    ).iterator(chunk_size=50):
        yield tenant, document, True, False, False


def impact(target_origin=None):
    current = canonical_origin()
    try:
        target = current if target_origin is None else portal_origin(target_origin)
    except (RuntimeError, ValueError, ValidationError):
        raise CommandError("Invalid target HTTPS origin") from None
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
        result[key] = model.objects.filter(delivery__in=PENDING).count()
    origins = set(PortalMigration.objects.values_list("previous_origin", flat=True))
    origins.add(current)
    for tenant, document, active, invited, confirmed in _documents():
        url = portal_url_at(target, tenant)
        content = dict(document.get("content", {}))
        for key, pinned in zip(MAIL_KEYS, (invited, confirmed), strict=True):
            mail = content.pop(key, None)
            if not active and not pinned:
                continue
            decoded = unquote(str(mail))
            if any(portal_url_at(origin, tenant) in decoded for origin in origins):
                result["explicit_templates"] += 1
            try:
                prepare_email_template(
                    mail, url, confirmation=key == "confirmation_email", origins=origins
                )
            except (ValueError, ValidationError):
                result["review_templates"] += 1
        if active:
            public = unquote(str((content, document.get("blocks"))))
            if any(origin in public for origin in origins):
                result["review_public_texts"] += 1
    return result


class Command(BaseCommand):
    help = "Inspect aggregate impact or seal the published transition under the runtime role."
    requires_system_checks: list[str] = []

    def add_arguments(self, parser):
        parser.add_argument("operation", choices=["impact", "status", "schedule"])
        parser.add_argument("identity", nargs="?", type=UUID)
        parser.add_argument("--target-origin")

    def handle(self, *args, **options):
        op = options["operation"]
        identity = options["identity"]
        target = options["target_origin"]
        if op == "impact":
            if identity is not None:
                raise CommandError("Impact does not accept a migration ID")
            self.stdout.write(json.dumps(impact(target)))
            return
        if target is not None or (op == "schedule" and not identity):
            raise CommandError("Invalid migration arguments")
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
