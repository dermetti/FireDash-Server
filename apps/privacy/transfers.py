# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Exists, OuterRef, Q

from apps.authorization.services import require_department_admin
from apps.personnel.models import Person
from apps.privacy.decisions import scope_state_expression
from apps.privacy.models import (
    EffectiveScopeConsent,
    IdentityReconciliation,
    OperationalCleanup,
    PrivacySubject,
)
from apps.privacy.portal_versions import _latest_portal_versions, _verified_blocks
from apps.privacy.services import _lock_department_admin, _read_policy
from apps.privacy.types import ConsentState, DataScope


def transfer_candidates(*, actor, department, scope: DataScope):
    require_department_admin(actor, department)
    if (
        scope not in (DataScope.PERSONNEL, DataScope.PHONEBOOK)
        or not _read_policy(department).portal_enabled
    ):
        raise PermissionDenied("Die Übernahme aus dem Datenschutzportal ist nicht verfügbar.")
    portal = _latest_portal_versions(department.pk).first()
    blocks = _verified_blocks(portal) if portal else ()
    candidates = (
        PrivacySubject.objects.filter(
            department=department, merged_into__isnull=True, closed_at__isnull=True
        )
        .alias(consent_state=scope_state_expression(scope, blocks))
        .filter(consent_state=ConsentState.GRANTED)
    )
    cases = IdentityReconciliation.objects.filter(
        subject_id=OuterRef("pk"),
        department=department,
        status__in=(IdentityReconciliation.Status.PROPOSED, IdentityReconciliation.Status.CONFLICT),
    )
    from apps.privacy.identities import _open_duplicate_reviews

    duplicates = _open_duplicate_reviews(department).filter(
        Q(first_id=OuterRef("pk")) | Q(second_id=OuterRef("pk"))
    )
    candidates = candidates.filter(
        ~Exists(duplicates),
        ~Exists(OperationalCleanup.objects.filter(subject_id=OuterRef("pk"), scope=scope)),
    )
    if scope == DataScope.PERSONNEL:
        candidates = candidates.filter(
            ~Exists(
                Person.objects.filter(
                    department=department,
                    privacy_subject_id=OuterRef("pk"),
                    active=True,
                )
            ),
            ~Exists(cases.filter(person__active=True)),
        )
    else:
        candidates = candidates.filter(~Exists(cases.filter(phonebook_entry__isnull=False)))
    return candidates.select_related("station").order_by("last_name", "first_name", "pk")


def lock_transfer_subject(
    *, actor, department, subject_id: UUID, scope: DataScope
) -> PrivacySubject:
    """The operational service holds the department source lock."""
    department = _lock_department_admin(actor, department)
    if not _read_policy(department, lock=True).portal_enabled:
        raise PermissionDenied("Die Übernahme aus dem Datenschutzportal ist nicht verfügbar.")
    allowed = transfer_candidates(actor=actor, department=department, scope=scope)
    subject = (
        PrivacySubject.objects.select_for_update()
        .filter(department=department, pk=subject_id, pk__in=allowed.values("pk"))
        .first()
    )
    if subject is None:
        raise ValidationError(
            "Die Datenschutzidentität ist nicht mehr für die Übernahme verfügbar."
        )
    return subject


def transfer_identity(subject: PrivacySubject, scope: DataScope) -> dict[str, object]:
    from apps.privacy.portal_versions import _digest

    event = (
        EffectiveScopeConsent.objects.filter(subject=subject, scope=scope)
        .values_list("event_id", flat=True)
        .first()
    )
    return {
        "subject": str(subject.pk),
        "identity": _digest(
            [subject.email, subject.first_name, subject.last_name, str(subject.station_id or "")]
        ),
        "event": event,
    }
