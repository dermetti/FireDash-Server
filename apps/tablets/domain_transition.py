# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Published origin transitions and acknowledgement using the tablet audit trail."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from django.conf import settings
from django.db.models import Count, Exists, OuterRef
from django.http import HttpRequest

from apps.audit.models import AuditEvent
from apps.audit.services import record_event
from apps.tablets.models import AppInstallation

ANNOUNCEMENT = Path("/etc/fire-backend/domain-transition.json")
ACKNOWLEDGED = "tablet.domain_transition_acknowledged"


@dataclass(frozen=True)
class DomainTransition:
    migration_id: UUID
    previous_origin: str
    new_origin: str

    def announcement(self, now: datetime) -> dict[str, object]:
        return {
            "migration_id": str(self.migration_id),
            "previous_origin": self.previous_origin,
            "new_origin": self.new_origin,
            "valid_until": now + timedelta(minutes=10),
        }


def published_transition(request: HttpRequest) -> DomainTransition | None:
    if not request.is_secure() or len(settings.ALLOWED_HOSTS) != 2:
        return None
    try:
        record = json.loads(ANNOUNCEMENT.read_bytes())
        if not all(isinstance(record[key], str) for key in ("previous_origin", "new_origin")):
            return None
        transition = DomainTransition(
            UUID(record["migration_id"]), record["previous_origin"], record["new_origin"]
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None
    configured = {f"https://{host}" for host in settings.ALLOWED_HOSTS}
    if (
        transition.new_origin != settings.FIREDASH_PUBLIC_ORIGIN
        or configured != {transition.previous_origin, transition.new_origin}
        or f"https://{request.get_host()}" not in configured
    ):
        return None
    return transition


def acknowledgement_events(migration_id: UUID):
    return AuditEvent.objects.filter(
        action=ACKNOWLEDGED,
        target_type="app_installation",
        metadata__migration_id=str(migration_id),
    )


def acknowledge(installation: AppInstallation, migration_id: UUID) -> None:
    """Called under the check-in transaction's installation row lock."""
    if (
        installation.status == AppInstallation.Status.ACTIVE
        and not acknowledgement_events(migration_id)
        .filter(target_uuid=installation.pk, department_id=installation.tablet.department_id)
        .exists()
    ):
        record_event(
            action=ACKNOWLEDGED,
            actor_installation_uuid=installation.installation_uuid,
            department=installation.tablet.department,
            target_type="app_installation",
            target_uuid=installation.pk,
            metadata={"migration_id": str(migration_id)},
        )


def acknowledgement_counts(migration_id: UUID) -> tuple[int, int]:
    installations = AppInstallation.objects.filter(status=AppInstallation.Status.ACTIVE).annotate(
        acknowledged=Exists(
            acknowledgement_events(migration_id).filter(
                target_uuid=OuterRef("pk"), department_id=OuterRef("tablet__department_id")
            )
        )
    )
    counts = dict(installations.order_by().values_list("acknowledged").annotate(total=Count("pk")))
    return counts.get(False, 0), counts.get(True, 0)
