# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Explicit admission and correction of the current personally assigned address."""

import csv
import io
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.reauth import require_recent_reauthentication
from apps.audit.services import record_event
from apps.authorization.services import require_department_admin
from apps.organizations.models import Department, Station
from apps.outbound_mail.services import (
    DepartmentRecipientPolicyState,
    get_department_recipient_policy,
)
from apps.personnel.models import Person
from apps.personnel.services import PersonnelError, update_person_official_email
from apps.privacy.access import address_digest
from apps.privacy.models import IdentityReconciliation, PrivacySubject
from apps.privacy.overview import home_assignments, operational_people, personal_contacts
from apps.privacy.portal_versions import _digest
from apps.privacy.reconciliation import (
    IdentityTarget,
    _Inventory,
    _lock_inventory_department,
    _resolve,
    _subject_identity,
    _unchanged_rejection,
    reconcile_identities,
    select_identity_record,
)
from apps.privacy.services import _insert_subject_locked
from apps.privacy.validators import normalize_identity_name, normalize_subject_email
from apps.reference_data.models import PhonebookEntry
from apps.reference_data.services import update_phonebook_official_email

CSV_MAX_BYTES = 64 * 1024
CSV_MAX_ROWS = 100
CONFIRM_ADDRESS = (
    "Hiermit bestätige ich, dass diese E-Mail-Adresse aktuell und ausschließlich "
    "dieser Person zugeordnet ist."
)
INVALID_ADDRESS = "Geben Sie eine gültige dienstliche E-Mail-Adresse ein."
RESERVED = "Die Adresse ist nach einer Zusammenführung weiterhin reserviert."
IDENTITY_CONFLICT = (
    "Die Angaben widersprechen einer vorhandenen Identität. "
    "Prüfen Sie die Zuordnung in der Datenschutzverwaltung."
)


@dataclass(frozen=True)
class Admission:
    email: str = ""
    first_name: str = ""
    last_name: str = ""
    station_id: UUID | None = None
    target: IdentityTarget | None = None
    expected: str = ""


@dataclass(frozen=True)
class Candidate:
    target: IdentityTarget
    email: str
    first_name: str
    last_name: str
    station_ids: tuple[UUID, ...]
    subject_id: UUID | None
    operational_email: str

    @property
    def fingerprint(self) -> str:
        return _digest(
            [
                self.target.field,
                str(self.target.id),
                self.email,
                self.first_name,
                self.last_name,
                [str(station) for station in self.station_ids],
                str(self.subject_id),
                self.operational_email,
            ]
        )


def official_email(raw: str, policy: DepartmentRecipientPolicyState) -> str:
    try:
        email = normalize_subject_email(raw)
        if len(email) > 254:
            raise ValidationError(INVALID_ADDRESS)
    except ValidationError:
        raise ValidationError(INVALID_ADDRESS) from None
    if not policy.allows(email):
        raise ValidationError(
            "Die E-Mail-Domain ist für dieses Datenschutzportal nicht zugelassen."
        )
    return email


def candidate_for(
    department: Department, target: IdentityTarget, *, lock: bool = False
) -> Candidate:
    record: Person | PhonebookEntry
    if target.model is Person:
        queryset = operational_people(department)
        if lock:
            queryset = queryset.select_for_update()
        person = queryset.filter(pk=target.id).first()
        if person is not None:
            stations = tuple(
                home_assignments(department, timezone.now())
                .filter(person=person)
                .order_by("station_id")
                .values_list("station_id", flat=True)
                .distinct()
            )
            record = person
            address = person.email or ""
        else:
            raise ValidationError("Der Personaldatensatz steht nicht mehr zur Auswahl.")
    elif target.model is PhonebookEntry:
        contacts = personal_contacts(department)
        if lock:
            contacts = contacts.select_for_update(of=("self",))
        entry = contacts.filter(pk=target.id).first()
        if entry is None:
            raise ValidationError("Der Telefonbucheintrag steht nicht mehr zur Auswahl.")
        stations = (entry.station_id,) if entry.station_id else ()
        record = entry
        address = entry.personal_email or ""
    else:
        raise ValidationError("Ungültige Auswahl.")
    linked_email = ""
    if record.privacy_subject_id:
        linked_email = (
            PrivacySubject.objects.filter(
                department=department,
                pk=record.privacy_subject_id,
                merged_into__isnull=True,
                closed_at__isnull=True,
            )
            .values_list("email", flat=True)
            .first()
            or ""
        )
    return Candidate(
        target,
        linked_email or address,
        record.first_name or "",
        record.last_name or "",
        stations,
        record.privacy_subject_id,
        address,
    )


def checked_admission(
    row: Admission, policy: DepartmentRecipientPolicyState, candidate: Candidate | None
) -> Admission:
    if candidate is not None:
        if candidate.fingerprint != row.expected:
            raise ValidationError(
                "Die ausgewählten Angaben wurden geändert. Prüfen Sie die Auswahl erneut."
            )
        if len(candidate.station_ids) > 1:
            raise ValidationError(IDENTITY_CONFLICT)
        email = official_email(row.email or candidate.email, policy)
        for previous in (candidate.email, candidate.operational_email):
            if previous and official_email(previous, policy) != email:
                raise ValidationError(IDENTITY_CONFLICT)
        row = Admission(
            email,
            candidate.first_name,
            candidate.last_name,
            candidate.station_ids[0] if candidate.station_ids else None,
            row.target,
            row.expected,
        )
    email = official_email(row.email, policy)
    return Admission(email, row.first_name, row.last_name, row.station_id, row.target, row.expected)


def _assert_matches(subject: PrivacySubject, row: Admission) -> None:
    if any(
        left and right and left != right
        for left, right in (
            (normalize_identity_name(subject.first_name), normalize_identity_name(row.first_name)),
            (normalize_identity_name(subject.last_name), normalize_identity_name(row.last_name)),
            (subject.station_id, row.station_id),
        )
    ):
        raise ValidationError(IDENTITY_CONFLICT)


def _resolve_existing(
    department: Department,
    row: Admission,
    email: str,
    candidate: Candidate | None,
    *,
    existing: PrivacySubject | None,
    inventory: _Inventory | None = None,
    linked_addresses: dict[str, set[UUID]] | None = None,
) -> PrivacySubject | None:
    if candidate is not None and candidate.subject_id is not None:
        if existing is None or existing.pk != candidate.subject_id:
            raise ValidationError(IDENTITY_CONFLICT)
    if existing is not None:
        if existing.merged_into_id is not None:
            raise ValidationError(RESERVED)
        _assert_matches(existing, row)
    # An exact complete name with a different address is a review, not a
    # reason to overwrite an existing address or silently create a duplicate.
    if row.first_name and row.last_name and (candidate is None or candidate.subject_id is None):
        names = (normalize_identity_name(row.first_name), normalize_identity_name(row.last_name))
        if inventory is not None:
            conflicting = bool(
                inventory.names.get(names, set()) - ({existing.pk} if existing else set())
            )
        else:
            matches = PrivacySubject.objects.filter(
                department=department, merged_into__isnull=True, closed_at__isnull=True
            )
            if existing is not None:
                matches = matches.exclude(pk=existing.pk)
            conflicting = any(
                (normalize_identity_name(first), normalize_identity_name(last)) == names
                for first, last in matches.values_list("first_name", "last_name").iterator()
            )
        if conflicting:
            raise ValidationError(IDENTITY_CONFLICT)
    if linked_addresses is not None:
        if linked_addresses.get(email, set()) - ({existing.pk} if existing else set()):
            raise ValidationError(IDENTITY_CONFLICT)
        return existing
    for records, address_field in (
        (operational_people(department), "email"),
        (personal_contacts(department), "personal_email"),
    ):
        linked = records.filter(
            privacy_subject__isnull=False, **{f"{address_field}__iexact": email}
        )
        if existing is not None:
            linked = linked.exclude(privacy_subject=existing)
        if linked.exists():
            raise ValidationError(IDENTITY_CONFLICT)
    return existing


@transaction.atomic
def admit_one(
    *, actor: User, department: Department, row: Admission, confirm: bool
) -> PrivacySubject:
    if confirm is not True:
        raise ValidationError(CONFIRM_ADDRESS)
    department = _lock_inventory_department(actor, department)
    return _admit_locked(
        actor=actor,
        department=department,
        row=row,
        policy=get_department_recipient_policy(department=department),
    )


def _admit_locked(
    *,
    actor: User,
    department: Department,
    row: Admission,
    policy: DepartmentRecipientPolicyState,
    batch_inventory: _Inventory | None = None,
) -> PrivacySubject:
    # Both callers already hold the source and lifecycle locks inside atomic().
    candidate = candidate_for(department, row.target, lock=True) if row.target else None
    row = checked_admission(row, policy, candidate)
    email = row.email
    station = None
    if row.station_id:
        station = Station.objects.filter(
            pk=row.station_id, department=department, active=True
        ).first()
        if station is None:
            raise ValidationError("Wählen Sie eine aktive Wache dieses Departments.")
    existing = (
        PrivacySubject.objects.select_for_update()
        .filter(department=department, email=email)
        .first()
    )
    subject = _resolve_existing(
        department, row, email, candidate, existing=existing, inventory=batch_inventory
    )
    if subject is None:
        subject = _insert_subject_locked(
            actor=actor,
            department=department,
            email=email,
            first_name=row.first_name,
            last_name=row.last_name,
            station=station,
        )
        if batch_inventory is not None:
            batch_inventory.include_created_subject(subject)
    if candidate is not None:
        inventory = batch_inventory or _Inventory(department)
        assessment = inventory.assess(subject.id, candidate.target)
        fields = {candidate.target.field: candidate.target.id}
        case = (
            IdentityReconciliation.objects.select_for_update()
            .filter(department=department, subject=subject, **fields)
            .first()
        )
        if assessment.conflict or _unchanged_rejection(case, assessment):
            raise ValidationError(IDENTITY_CONFLICT)
        if not candidate.subject_id and batch_inventory is not None:
            # The group already holds the department, actor, subject and target locks.
            # Use the same resolver and its audit/cleanup path, updating the shared index.
            _resolve(
                actor=actor,
                department=department,
                inventory=inventory,
                case=case
                or IdentityReconciliation(department=department, subject=subject, **fields),
                assessment=assessment,
            )
        elif not candidate.subject_id:
            select_identity_record(
                actor=actor,
                department=department,
                subject_id=subject.id,
                target=candidate.target,
                expected_fingerprint=assessment.fingerprint,
            )
    if subject.admitted_at is None and subject.access_revoked_at is None:
        now = timezone.now()
        subject.admitted_at = subject.access_changed_at = now
        subject.access_email_digest = address_digest(department.id, email)
        subject.save(update_fields=("admitted_at", "access_changed_at", "access_email_digest"))
        record_event(
            action="privacy.identity_admitted",
            actor_user=actor,
            department=department,
            target_type="privacy_subject",
            target_uuid=subject.id,
        )
    if candidate is None and row.first_name and row.last_name and subject.access_revoked_at is None:
        reconcile_identities(actor=actor, department=department, subject_id=subject.id)
    return subject


def can_readmit(department: Department, subject: PrivacySubject) -> bool:
    if (
        not subject.access_revoked_at
        or not subject.email
        or subject.merged_into_id
        or subject.closed_at
    ):
        return False
    try:
        official_email(subject.email, get_department_recipient_policy(department=department))
    except ValidationError:
        return False
    return True


def access_subjects(department: Department, operation: str):
    identities = PrivacySubject.objects.filter(department=department, closed_at__isnull=True)
    if operation == "release":
        return (
            identities.select_related("merged_into")
            .filter(
                merged_into__department=department,
                merged_into__closed_at__isnull=True,
                merged_into__merged_into__isnull=True,
                email__isnull=False,
            )
            .exclude(email="")
        )
    return identities.filter(merged_into__isnull=True)


ACCESS_SALT = "privacy.access-review"


@dataclass(frozen=True)
class AccessReview:
    people: tuple[Person, ...]
    contacts: tuple[PhonebookEntry, ...]
    homes: dict[UUID, list[str]]
    fingerprint: str


def access_review(
    department: Department, subject: PrivacySubject, *, lock: bool = False
) -> AccessReview:
    people = operational_people(department).filter(privacy_subject=subject)
    contacts = (
        personal_contacts(department).filter(privacy_subject=subject).select_related("station")
    )
    if lock:
        people = people.select_for_update()
        contacts = contacts.select_for_update(of=("self",))
    personnel = tuple(people.order_by("pk"))
    entries = tuple(contacts.order_by("pk"))
    homes: dict[UUID, list[str]] = {}
    if personnel:
        for pk, code in (
            home_assignments(department, timezone.now())
            .filter(person__in=personnel)
            .order_by("station__short_code")
            .values_list("person_id", "station__short_code")
        ):
            homes.setdefault(pk, []).append(code)
    # Bind even empty contacts to the review, but never populate them by propagation.
    fingerprint = _digest(
        [
            str(department.pk),
            str(subject.pk),
            subject.first_name,
            subject.last_name,
            subject.email,
            str(subject.merged_into_id),
            *(
                [
                    subject.merged_into.first_name,
                    subject.merged_into.last_name,
                    subject.merged_into.email,
                ]
                if subject.merged_into
                else []
            ),
            str(subject.admitted_at),
            str(subject.access_changed_at),
            str(subject.access_revoked_at),
            subject.access_email_digest,
            [
                (str(p.pk), p.display_name, p.email, str(p.updated_at), homes.get(p.pk))
                for p in personnel
            ],
            [
                (
                    str(e.pk),
                    e.first_name,
                    e.last_name,
                    e.personal_email,
                    e.phone_number,
                    str(e.station_id),
                    e.station.short_code if e.station else "",
                    str(e.updated_at),
                )
                for e in entries
            ],
        ]
    )
    return AccessReview(personnel, entries, homes, fingerprint)


class AddressConflict(ValidationError):
    def __init__(
        self,
        message: str,
        *,
        holder: PrivacySubject | None = None,
        person_id: UUID | None = None,
        contact_id: UUID | None = None,
    ):
        super().__init__(message)
        self.holder = holder
        self.person_id = person_id
        self.contact_id = contact_id


def validate_address_change(
    department: Department, subject: PrivacySubject, review: AccessReview, email: str | None
) -> str | None:
    """Check the proposal again under the mutation locks. None means release."""
    address = None
    if email is not None:
        address = official_email(email, get_department_recipient_policy(department=department))
        if address == subject.email:
            raise ValidationError("Die dienstliche E-Mail-Adresse ist unverändert.")
        holder = (
            PrivacySubject.objects.filter(department=department, email=address)
            .exclude(pk=subject.pk)
            .only("pk", "merged_into_id", "closed_at")
            .first()
        )
        if holder:
            raise AddressConflict("Diese Adresse ist bereits vergeben.", holder=holder)
        person_id = (
            operational_people(department)
            .exclude(privacy_subject=subject)
            .filter(email__iexact=address)
            .values_list("pk", flat=True)
            .first()
        )
        if person_id:
            raise AddressConflict(
                "Die Adresse wird bereits im Personal verwendet.", person_id=person_id
            )
        contacts = (
            personal_contacts(department)
            .filter(personal_email__iexact=address)
            .exclude(privacy_subject=subject)
        )
        known_name = _subject_identity(subject).name
        for contact_id, owner, first, last in contacts.values_list(
            "pk", "privacy_subject_id", "first_name", "last_name"
        ).iterator():
            if (
                owner
                or not known_name
                or known_name != (normalize_identity_name(first), normalize_identity_name(last))
            ):
                raise AddressConflict(
                    "Die Adresse wird bereits im Telefonbuch verwendet.", contact_id=contact_id
                )

    for source, values in (
        ("Personal", [p.email for p in review.people]),
        ("Telefonbuch", [e.personal_email for e in review.contacts]),
    ):
        for existing in values:
            if not existing:
                continue
            try:
                value = normalize_subject_email(existing)
            except ValidationError:
                raise AddressConflict(
                    f"{source} · Ungültige Adresse im verknüpften Datensatz."
                    " Prüfen Sie die Verknüpfung im Datenabgleich."
                ) from None
            if value not in (subject.email, address):
                raise AddressConflict(
                    f"{source} · Abweichende Adresse im verknüpften Datensatz."
                    " Prüfen Sie die Verknüpfung im Datenabgleich."
                )
    return address


def access_change_fingerprint(request, review: AccessReview, operation: str, email: str) -> str:
    return _digest(
        [str(request.user.pk), request.session.session_key, review.fingerprint, operation, email]
    )


@transaction.atomic
def change_access(
    *,
    request: HttpRequest,
    department: Department,
    subject_id: UUID,
    operation: str,
    expected: str,
    confirm: bool,
    return_url: str,
    email: str = "",
) -> None:
    actor = cast(User, request.user)
    require_department_admin(actor, department)
    require_recent_reauthentication(request, return_url=return_url)
    department = _lock_inventory_department(actor, department)
    identities = access_subjects(department, operation)
    subject = identities.select_for_update().filter(pk=subject_id).first()
    if confirm is not True or subject is None or (operation == "correct" and not email):
        raise ValidationError("Bestätigen Sie die Änderung für eine zugelassene Person.")
    review = access_review(department, subject, lock=True)
    try:
        submitted = signing.loads(expected, salt=ACCESS_SALT, max_age=900)
    except signing.BadSignature:
        submitted = None
    if submitted != access_change_fingerprint(request, review, operation, email):
        raise ValidationError("Die Angaben wurden geändert. Prüfen Sie die Änderung erneut.")
    now = timezone.now()
    if operation in {"correct", "release"}:
        new_address = validate_address_change(
            department, subject, review, email if operation == "correct" else None
        )
        if new_address == subject.email:
            return
        people = review.people
        entries = tuple(e for e in review.contacts if e.personal_email)
        subject.email = new_address
    elif operation == "revoke":
        if subject.access_revoked_at is not None:
            return
        subject.access_revoked_at = now
    elif operation == "readmit":
        if subject.access_revoked_at is None or not subject.email:
            raise ValidationError(
                "Für die Wiederaufnahme ist eine aktuell zugeordnete E-Mail-Adresse erforderlich."
            )
        official_email(subject.email, get_department_recipient_policy(department=department))
        subject.admitted_at = subject.admitted_at or now
        subject.access_revoked_at = None
    else:
        raise ValidationError("Ungültige Zugangsänderung.")
    subject.access_changed_at = now
    subject.access_email_digest = (
        address_digest(department.id, subject.email)
        if subject.email and subject.admitted_at and not subject.access_revoked_at
        else None
    )
    previous_targets = set()
    if operation in {"correct", "release"}:
        from apps.privacy.operations import OperationalConsent, invalidate_publication_targets

        previous_targets = OperationalConsent(department, prepare_reviews=True).related_targets(
            subject.merged_into_id or subject.id
        )
    subject.save(
        update_fields=(
            "email",
            "access_changed_at",
            "access_email_digest",
            "access_revoked_at",
            "admitted_at",
        )
    )
    if operation in {"correct", "release"}:
        try:
            for person in people:
                if person.email != new_address:
                    update_person_official_email(actor=actor, person=person, email=new_address)
            for entry in entries:
                if entry.personal_email != new_address:
                    update_phonebook_official_email(actor=actor, entry=entry, email=new_address)
        except (PersonnelError, PermissionDenied, ValidationError):
            raise ValidationError(
                "Die dienstliche E-Mail-Adresse kann in einem verknüpften Datensatz "
                "nicht geändert werden. Prüfen Sie den Datensatz in der Verwaltung."
            ) from None
    if operation in {"correct", "release"}:
        from apps.privacy.models import NoOperationalNeed
        from apps.privacy.operations import remove_invalid_commander_eligibility
        from apps.privacy.reconciliation import review_confirmed_identity

        NoOperationalNeed.objects.filter(subject=subject).delete()
        if subject.merged_into_id is None:
            review_confirmed_identity(subject)
            remove_invalid_commander_eligibility(department, subject_id=subject.id)
        current_targets = OperationalConsent(department, prepare_reviews=True).related_targets(
            subject.merged_into_id or subject.id
        )
        invalidate_publication_targets(
            department, previous_targets | current_targets, actor=actor, existing_only=True
        )
    record_event(
        action="privacy.identity_access_changed",
        actor_user=actor,
        department=department,
        target_type="privacy_subject",
        target_uuid=subject.id,
        metadata={"operation": operation},
    )


def parse_csv(payload: bytes) -> list[tuple[int, str, str]]:
    if len(payload) > CSV_MAX_BYTES:
        raise ValidationError("Die CSV-Datei darf höchstens 64 KiB groß sein.")
    try:
        stream = io.StringIO(payload.decode("utf-8-sig"), newline="")
        sample = stream.readline()
        stream.seek(0)
        reader = csv.reader(stream, delimiter=";" if ";" in sample else ",", strict=True)
        header = [item.strip().lower() for item in next(reader, [])]
        if set(header) not in ({"email"}, {"email", "station"}) or len(set(header)) != len(header):
            raise ValidationError(
                "Die CSV-Datei benötigt die Spalte email und optional die Spalte station."
            )
        rows = []
        for number, columns in enumerate(reader, 2):
            if number > CSV_MAX_ROWS + 1:
                raise ValidationError("Eine CSV-Datei darf höchstens 100 Datenzeilen enthalten.")
            if len(columns) != len(header) or any("\x00" in value for value in columns):
                rows.append((number, "", ""))
            else:
                fields = dict(zip(header, columns, strict=True))
                rows.append(
                    (number, fields["email"].strip()[:255], fields.get("station", "").strip()[:256])
                )
        if not rows:
            raise ValidationError("Die CSV-Datei enthält keine Datenzeilen.")
        return rows
    except (UnicodeError, csv.Error):
        raise ValidationError(
            "Die CSV-Datei konnte nicht gelesen werden. Verwenden Sie UTF-8."
        ) from None


def csv_stations(department: Department, names: set[str]) -> dict[str, set[UUID]]:
    """One bounded query with the original PostgreSQL iexact semantics per label."""
    from django.db.models import Q, Value

    matches: dict[str, set[UUID]] = {}
    queries = [
        Station.objects.filter(department=department, active=True)
        .filter(Q(name__iexact=name) | Q(short_code__iexact=name))
        .annotate(csv_label=Value(name))
        .order_by()
        .values_list("csv_label", "pk")[:2]
        for name in sorted(names)
        if name
    ]
    if queries:
        for label, pk in queries[0].union(*queries[1:], all=True):
            matches.setdefault(label, set()).add(pk)
    return matches


def resolve_csv_station(matches: dict[str, set[UUID]], name: str) -> UUID | None:
    if not name:
        return None
    ids = matches.get(name, set())
    if len(ids) != 1:
        raise ValidationError("Die Wache fehlt oder ist nicht eindeutig.")
    return next(iter(ids))
