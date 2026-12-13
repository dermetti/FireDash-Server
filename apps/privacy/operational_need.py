# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Subquery

from apps.audit.services import record_event
from apps.file_library.locking import lock_department_sources
from apps.personnel.models import Person
from apps.privacy.decisions import _scope_state
from apps.privacy.models import (
    EffectiveScopeConsent,
    NoOperationalNeed,
    OperationalCleanup,
    PrivacySubject,
)
from apps.privacy.services import _lock_department_admin
from apps.privacy.types import ConsentState, DataScope


def suppressed_need(scope: DataScope):
    event = EffectiveScopeConsent.objects.filter(
        subject_id=OuterRef("subject_id"), scope=scope
    ).values("event_id")[:1]
    return Exists(
        NoOperationalNeed.objects.filter(
            subject_id=OuterRef("pk"),
            scope=scope,
            consent_event_marker=Subquery(event),
        )
    )


@transaction.atomic
def set_no_operational_need(
    *, actor, department, subject_id: UUID, scope: DataScope, dismiss: bool
):
    if scope not in (DataScope.PERSONNEL, DataScope.PHONEBOOK):
        raise ValidationError("Dieser Datenbereich kann hier nicht zurückgestellt werden.")
    lock_department_sources(department.pk)
    department = _lock_department_admin(actor, department)
    subject = (
        PrivacySubject.objects.select_for_update()
        .filter(
            department=department,
            pk=subject_id,
            merged_into__isnull=True,
            closed_at__isnull=True,
        )
        .first()
    )
    if subject is None:
        raise ValidationError("Die Datenschutzidentität ist nicht mehr verfügbar.")
    key = NoOperationalNeed.objects.filter(subject=subject, scope=scope)
    if dismiss:
        present = (
            subject.person_records.filter(
                active=True, lifecycle_status=Person.LifecycleStatus.ACTIVE
            )
            if scope == DataScope.PERSONNEL
            else subject.phonebook_records.all()
        )
        if (
            present.exists()
            or _scope_state(subject, scope) != ConsentState.GRANTED
            or OperationalCleanup.objects.filter(subject=subject, scope=scope).exists()
        ):
            raise ValidationError("Für diesen Datenbereich kann kein Bedarf zurückgestellt werden.")
        marker = EffectiveScopeConsent.objects.values_list("event_id", flat=True).get(
            subject=subject, scope=scope
        )
        if key.filter(consent_event_marker=marker).exists():
            return
        NoOperationalNeed.objects.update_or_create(
            subject=subject,
            scope=scope,
            defaults={"consent_event_marker": marker},
        )
    elif not key.delete()[0]:
        return
    record_event(
        action="privacy.operational_need_dismissed"
        if dismiss
        else "privacy.operational_need_restored",
        actor_user=actor,
        department=department,
        target_type="privacy_subject",
        target_uuid=subject.pk,
        metadata={"scope": scope},
    )
