# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from uuid import UUID

from django.db import DatabaseError, connection, transaction
from django.db.models import DateTimeField, Exists, Func, OuterRef, Q, QuerySet, Value
from django.db.models.functions import Coalesce, Now

from apps.file_library.locking import lock_department_sources
from apps.privacy.models import (
    DEFAULT_CLOSED_EVIDENCE_RETENTION_YEARS,
    OperationalCleanup,
    PrivacySubject,
)


def _expires_at(years):
    return Func(
        "closed_at",
        years,
        function="public.privacy_evidence_expires_at",
        output_field=DateTimeField(),
    )


def _closed_roots() -> QuerySet[PrivacySubject]:
    return PrivacySubject.objects.filter(closed_at__isnull=False, merged_into__isnull=True)


def newly_due_families(department_id: UUID, old: int, new: int) -> int:
    return (
        _closed_roots()
        .filter(department_id=department_id)
        .alias(previous_expiry=_expires_at(Value(old)), proposed_expiry=_expires_at(Value(new)))
        .filter(previous_expiry__gt=Now(), proposed_expiry__lte=Now())
        .count()
    )


def expired_closed_roots():
    years = Coalesce(
        "department__privacy_policy__closed_evidence_retention_years",
        Value(DEFAULT_CLOSED_EVIDENCE_RETENTION_YEARS),
    )
    return (
        _closed_roots()
        .alias(evidence_expires_at=_expires_at(years))
        .filter(evidence_expires_at__lte=Now())
    )


@transaction.atomic
def _delete_closed_family(department_id: UUID, root_id: UUID) -> bool:
    lock_department_sources(department_id)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT public.privacy_delete_expired_family(%s, %s)", [department_id, root_id]
        )
        return bool(cursor.fetchone()[0])


def cleanup_closed_families(limit: int) -> tuple[int, int]:
    unresolved = OperationalCleanup.objects.filter(
        Q(subject_id=OuterRef("pk")) | Q(subject__merged_into_id=OuterRef("pk"))
    )
    candidates = expired_closed_roots().order_by("closed_at", "pk")
    failures = candidates.filter(Exists(unresolved))[:limit].count()
    removed = 0
    for department_id, root_id in list(
        candidates.filter(~Exists(unresolved)).values_list("department_id", "pk")[:limit]
    ):
        try:
            removed += _delete_closed_family(department_id, root_id)
        except DatabaseError:
            failures += 1
    return removed, failures


def retain_audit_events() -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT public.retain_audit_events()")
        return int(cursor.fetchone()[0])
