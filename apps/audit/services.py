# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import uuid

from django.http import HttpRequest

from apps.audit.models import AuditEvent
from apps.organizations.models import Department, Station


def record_event(
    *,
    action: str,
    request: HttpRequest | None = None,
    actor_user=None,
    actor_installation_uuid: uuid.UUID | None = None,
    department: Department | None = None,
    station: Station | None = None,
    target_type: str,
    target_uuid: uuid.UUID | None = None,
    metadata: dict[str, str | int | bool | None] | None = None,
) -> AuditEvent:
    request_id = getattr(request, "request_id", uuid.uuid4())
    return AuditEvent.objects.create(
        action=action,
        actor_user=actor_user,
        actor_installation_uuid=actor_installation_uuid,
        department=department,
        station=station,
        target_type=target_type,
        target_uuid=target_uuid,
        request_id=request_id,
        source_ip=getattr(request, "client_ip", None),
        user_agent=(request.META.get("HTTP_USER_AGENT", "")[:512] if request else ""),
        metadata=metadata or {},
    )
