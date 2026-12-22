# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from dataclasses import dataclass
from uuid import UUID

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Q
from django.http import Http404
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.accounts.reauth import require_recent_reauthentication
from apps.assignments.models import PersonnelStationAssignment
from apps.audit.services import record_event
from apps.authorization.services import require_department_admin
from apps.file_library.locking import lock_department_sources
from apps.personnel.models import Person
from apps.privacy.cleanup import confirmed_owner, remove_operational_record
from apps.privacy.identities import _DuplicateEvidence
from apps.privacy.models import (
    EffectiveConsent,
    EffectiveScopeConsent,
    IdentityReconciliation,
    NoOperationalNeed,
    OperationalCleanup,
    PrivacyDeclaration,
    PrivacySubject,
    SubjectDuplicateReview,
)
from apps.privacy.operations import OperationalConsent, Record, invalidate_publication_targets
from apps.privacy.portal_versions import _digest
from apps.privacy.reconciliation import IdentityTarget, _Inventory
from apps.privacy.services import _lock_department_admin
from apps.privacy.types import DataScope
from apps.reference_data.models import PhonebookEntry

SALT = "privacy.offboard"
CHANGED = (
    "Die Zuordnung oder die betroffenen Daten haben sich geändert. Prüfen Sie die Auswahl erneut."
)
UNRESOLVED = "Klären Sie die Identitätszuordnung vor dem endgültigen Ausscheiden."
MODELS: dict[str, type[Person] | type[PhonebookEntry] | type[PrivacySubject]] = {
    "person": Person,
    "phonebook": PhonebookEntry,
    "subject": PrivacySubject,
}


@dataclass
class OffboardPlan:
    family: list[PrivacySubject]
    people: list[Person]
    contacts: list[PhonebookEntry]
    assignments: list[PersonnelStationAssignment]
    declaration_count: int
    assignment_count: int
    digest: str


def personal_entry(entry: PhonebookEntry) -> bool:
    return bool(
        entry.privacy_subject_id
        or entry.first_name.strip()
        or entry.last_name.strip()
        or (entry.personal_email and not entry.organization_unit.strip())
    )


def _duplicate_conflict(department, inventory, subject_id: UUID) -> bool:
    evidence = _DuplicateEvidence(inventory)
    reviews = {
        (review.first_id, review.second_id): review
        for review in SubjectDuplicateReview.objects.filter(department=department).filter(
            Q(first_id=subject_id) | Q(second_id=subject_id)
        )
    }
    current = evidence.candidates()
    return any(
        pair in reviews
        and reviews[pair].status == SubjectDuplicateReview.Status.PROPOSED
        or (
            pair in current
            and (
                pair not in reviews
                or reviews[pair].status != SubjectDuplicateReview.Status.REJECTED
                or reviews[pair].identity_fingerprint != evidence.fingerprint(pair)
            )
        )
        for pair in current | reviews.keys()
        if subject_id in pair
    )


def _load_plan(department, kind: str, record_id: UUID) -> OffboardPlan:
    model = MODELS.get(kind)
    if model is None:
        raise Http404
    target = model.objects.filter(pk=record_id, department=department).first()
    if (
        target is None
        or isinstance(target, Person)
        and not target.active
        or isinstance(target, PhonebookEntry)
        and not personal_entry(target)
        or isinstance(target, PrivacySubject)
        and (target.closed_at or target.merged_into_id)
    ):
        raise Http404

    subject_id = target.pk if isinstance(target, PrivacySubject) else target.privacy_subject_id
    gate = OperationalConsent(department, prepare_reviews=True)
    family = []
    person_filter = Q(pk=target.pk) if isinstance(target, Person) else Q(pk__in=[])
    contact_filter = Q(pk=target.pk) if isinstance(target, PhonebookEntry) else Q(pk__in=[])
    if subject_id:
        family = list(
            PrivacySubject.objects.select_for_update()
            .filter(department=department)
            .filter(Q(pk=subject_id) | Q(merged_into_id=subject_id))
            .order_by("pk")
        )
        family_ids = [member.pk for member in family]
        person_filter |= Q(privacy_subject_id__in=family_ids)
        contact_filter |= Q(privacy_subject_id__in=family_ids)

    people = list(
        Person.objects.select_for_update()
        .filter(person_filter, department=department)
        .order_by("pk")
    )
    contacts = list(
        PhonebookEntry.objects.select_for_update()
        .filter(contact_filter, department=department)
        .order_by("pk")
    )
    records: list[Record] = [*people, *contacts]
    if kind == "subject" and records:
        raise ValidationError("Starten Sie das Ausscheiden im Personal oder Telefonbuch.")
    if subject_id:
        inventory = gate.inventory
        if (
            inventory is None
            or subject_id not in inventory.subjects
            or _duplicate_conflict(department, inventory, subject_id)
            or any(not confirmed_owner(gate, record, subject_id) for record in records)
        ):
            raise ValidationError(UNRESOLVED)
        confirmed = {IdentityTarget(record.pk, type(record)) for record in records}
        for possible in gate.related_targets(subject_id) - confirmed:
            record = possible.model.objects.filter(pk=possible.id, department=department).first()
            if record and subject_id in gate.candidates(record, proposed=False):
                raise ValidationError(UNRESOLVED)
        live_target = {
            "department": department,
            "pk": OuterRef("target_id"),
            "created_at": OuterRef("target_created_at"),
        }
        unconfirmed = OperationalCleanup.objects.filter(subject_id__in=family_ids).exclude(
            Q(scope=DataScope.PHONEBOOK, target_id__in=[contact.pk for contact in contacts])
            | Q(
                scope__in=(DataScope.PERSONNEL, DataScope.REPORT_RECIPIENT),
                target_id__in=[person.pk for person in people],
            )
        )
        if unconfirmed.filter(
            Q(Exists(PhonebookEntry.objects.filter(**live_target)), scope=DataScope.PHONEBOOK)
            | Q(
                Exists(Person.objects.filter(**live_target, active=True)),
                scope__in=(DataScope.PERSONNEL, DataScope.REPORT_RECIPIENT),
            )
        ).exists():
            raise ValidationError(UNRESOLVED)
    elif isinstance(target, Person | PhonebookEntry):
        if (
            gate.candidates(target, proposed=False)
            or OperationalCleanup.objects.filter(
                subject__department=department, target_id=target.pk
            ).exists()
        ):
            raise ValidationError(UNRESOLVED)
        inventory = gate.inventory or _Inventory(department)
        selected = IdentityTarget(target.pk, type(target))
        identity = inventory.records.get(selected)
        if identity is None or any(
            other != selected
            and record.eligible
            and (
                (identity.email and identity.email == record.email)
                or (identity.name and identity.name == record.name)
            )
            for other, record in inventory.records.items()
        ):
            raise ValidationError(UNRESOLVED)

    assignments = list(
        PersonnelStationAssignment.objects.select_for_update(of=("self",))
        .filter(person__in=people)
        .select_related("station")
        .order_by("pk")
    )
    declarations = list(
        PrivacyDeclaration.objects.filter(department=department, subject__in=family)
        .order_by("pk")
        .values_list("pk", "evidence_digest")
    )
    document = {
        "declarations": [[str(key), digest] for key, digest in declarations],
        "department": str(department.pk),
        "target": [kind, str(record_id)],
        "family": [
            [
                str(s.pk),
                str(s.merged_into_id),
                str(s.updated_at),
                str(s.access_changed_at),
                s.first_name,
                s.last_name,
                s.email,
                str(s.station_id),
            ]
            for s in family
        ],
        "people": [
            [
                str(p.pk),
                str(p.updated_at),
                str(p.privacy_subject_id),
                p.first_name,
                p.last_name,
                p.display_name,
                p.email,
                p.personnel_number,
                p.incident_commander_eligible,
            ]
            for p in people
        ],
        "contacts": [
            [
                str(c.pk),
                str(c.updated_at),
                str(c.privacy_subject_id),
                str(c.station_id),
                c.first_name,
                c.last_name,
                c.personal_email,
                c.organization_unit,
                c.function,
                c.phone_number,
            ]
            for c in contacts
        ],
        "assignments": [
            [
                str(a.pk),
                str(a.person_id),
                str(a.station_id),
                a.station.name,
                a.assignment_type,
                str(a.valid_from),
                str(a.valid_until),
                str(a.ended_at),
            ]
            for a in assignments
        ],
    }
    now = timezone.now()
    current_and_scheduled = [
        assignment
        for assignment in assignments
        if assignment.ended_at is None
        and (assignment.valid_until is None or assignment.valid_until > now)
    ]
    return OffboardPlan(
        family,
        people,
        contacts,
        current_and_scheduled,
        len(declarations),
        len(assignments),
        _digest(document),
    )


@transaction.atomic
def preview_offboard(*, actor, department, kind: str, record_id: UUID) -> tuple[OffboardPlan, str]:
    lock_department_sources(department.pk)
    department = _lock_department_admin(actor, department)
    plan = _load_plan(department, kind, record_id)
    return plan, signing.dumps([str(actor.pk), plan.digest], salt=SALT)


@transaction.atomic
@sensitive_variables()
def offboard(
    *, request, department, kind: str, record_id: UUID, confirmation: str, confirmed: bool
):
    actor = request.user
    require_department_admin(actor, department)
    lock_department_sources(department.pk)
    department = _lock_department_admin(actor, department)
    require_recent_reauthentication(request, return_url=request.path)
    if confirmed is not True:
        raise ValidationError("Bestätigen Sie ausdrücklich das endgültige Ausscheiden.")
    try:
        submitted = signing.loads(confirmation, salt=SALT, max_age=600)
    except signing.BadSignature:
        raise ValidationError(CHANGED) from None
    plan = _load_plan(department, kind, record_id)
    if submitted != [str(actor.pk), plan.digest]:
        raise ValidationError(CHANGED)
    family_ids = [member.pk for member in plan.family]
    target_jobs = OperationalCleanup.objects.filter(subject__department=department).filter(
        Q(scope=DataScope.PHONEBOOK, target_id__in=[entry.pk for entry in plan.contacts])
        | Q(
            scope__in=(DataScope.PERSONNEL, DataScope.REPORT_RECIPIENT),
            target_id__in=[person.pk for person in plan.people],
        )
    )
    other_restrictions = list(
        target_jobs.exclude(subject_id__in=family_ids).values_list("subject_id", "scope").distinct()
    )
    target_jobs.delete()
    records: list[Record] = [*plan.people, *plan.contacts]
    for record in records:
        remove_operational_record(record, actor=actor)
    if plan.family:
        now = timezone.now()
        PrivacySubject.objects.filter(department=department, pk__in=family_ids).update(
            closed_at=now,
            email=None,
            access_email_digest=None,
            first_name="",
            last_name="",
            station=None,
            admitted_at=None,
            access_revoked_at=now,
            access_changed_at=now,
            invitation_state="UNSENT",
            invitation_attempted_at=None,
            invitation_sent_at=None,
            updated_at=now,
        )
        IdentityReconciliation.objects.filter(
            department=department, subject_id__in=family_ids
        ).delete()
        SubjectDuplicateReview.objects.filter(department=department).filter(
            Q(first_id__in=family_ids) | Q(second_id__in=family_ids)
        ).delete()
        for model in (
            EffectiveConsent,
            EffectiveScopeConsent,
            NoOperationalNeed,
            OperationalCleanup,
        ):
            model.objects.filter(subject_id__in=family_ids).delete()
        root_id = next(subject.pk for subject in plan.family if subject.merged_into_id is None)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT public.privacy_reduce_closed_family(%s, %s)", [department.pk, root_id]
            )
    if other_restrictions:
        # Removing the last pending job can restore a distinct active family's
        # permitted data. Those records may belong to a different dataset scope.
        gate = OperationalConsent(department, prepare_reviews=True)
        for scope in DataScope:
            invalidate_publication_targets(
                department,
                (
                    target
                    for subject_id, restricted_scope in other_restrictions
                    if restricted_scope == scope
                    for target in gate.related_targets(subject_id)
                ),
                scopes=(scope,),
                existing_only=True,
                actor=actor,
            )
    record_event(
        action="privacy.offboarded",
        actor_user=actor,
        department=department,
        target_type="privacy_subject" if plan.family else kind,
        target_uuid=next(
            (subject.pk for subject in plan.family if subject.merged_into_id is None), record_id
        ),
        metadata={"personnel": len(plan.people), "phonebook": len(plan.contacts)},
    )
