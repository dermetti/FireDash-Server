# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Read-only invitation planning. The draft holds references, not authority."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID, uuid4

from django.contrib.postgres.expressions import ArraySubquery
from django.core import signing
from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from apps.outbound_mail.services import get_department_recipient_policy
from apps.personnel.models import Person
from apps.privacy.access import eligible, fingerprint
from apps.privacy.admission import (
    IDENTITY_CONFLICT,
    RESERVED,
    Admission,
    Candidate,
    _resolve_existing,
    checked_admission,
)
from apps.privacy.identities import _open_duplicate_reviews
from apps.privacy.models import (
    DeliveryState,
    IdentityReconciliation,
    InvitationState,
    PrivacyDeclaration,
    PrivacyInvitation,
    PrivacySubject,
)
from apps.privacy.overview import (
    home_assignments,
    operational_people,
    personal_contacts,
    station_codes,
    subject_station_fields,
)
from apps.privacy.portal_versions import _digest
from apps.privacy.reconciliation import (
    Basis,
    IdentityTarget,
    _can_auto_link,
    _email,
    _Inventory,
    _review_assessment,
    _target,
    _unchanged_rejection,
)
from apps.privacy.types import DeclarationKind
from apps.privacy.validators import normalize_identity_name

LIMIT = 500
ORIGINS = {
    "person": "Personal",
    "phonebook": "Telefonbuch",
    "manual": "Manuell",
    "csv": "CSV",
    "subject": "Weitere Person",
}
CHANGED = "Zuordnung geändert. Entfernen Sie den Eintrag und wählen Sie die Person erneut aus."
MISSING = "E-Mail fehlt"
NO_ADDRESS = "Zugangsadresse fehlt."
REVOKED = "Zugang entzogen"
CHECK_ADDRESS = "Zugangsadresse prüfen"
CONFLICT = "Identitätskonflikt. Prüfen Sie die Zuordnung im Datenabgleich."
STALE_SOURCE = "Die Auswahl hat sich geändert. Bitte laden Sie die Seite neu."


def operational_origin(personnel, phonebook):
    if personnel and phonebook:
        return "Personal und Telefonbuch"
    return ORIGINS["person" if personnel else "phonebook" if phonebook else "subject"]


def submitted(department, field):
    return Exists(
        PrivacyDeclaration.objects.filter(
            department=department,
            subject__department=department,
            kind=DeclarationKind.SUBMISSION,
        ).filter(Q(subject_id=OuterRef(field)) | Q(subject__merged_into_id=OuterRef(field)))
    )


def selection_rows(department, kind):
    rows: QuerySet[Any]
    if kind == "person":
        homes = home_assignments(department, timezone.now())
        rows = operational_people(department).annotate(
            homes=ArraySubquery(
                homes.filter(person_id=OuterRef("pk"))
                .order_by("station_id")
                .values("station_id")
                .distinct()
            )
        )
    else:
        rows = personal_contacts(department)
    rows = rows.filter(
        Q(privacy_subject__isnull=True)
        | Q(
            privacy_subject__department=department,
            privacy_subject__merged_into__isnull=True,
            privacy_subject__closed_at__isnull=True,
        )
    ).select_related("privacy_subject")
    return rows


def candidate(record):
    if isinstance(record, Person):
        stations = tuple(vars(record)["homes"])
        address = record.email
    else:
        stations = (record.station_id,) if record.station_id else ()
        address = record.personal_email
    linked = record.privacy_subject
    return Candidate(
        IdentityTarget(record.pk, type(record)),
        (linked and linked.email) or address or "",
        record.first_name or "",
        record.last_name or "",
        stations,
        record.privacy_subject_id,
        address or "",
    )


def selection_token(kind, revision, pk, stamp):
    return signing.dumps([str(pk), stamp], salt="privacy.selection." + kind + revision)


def reference(kind, source):
    return {"kind": kind, "pk": str(source.target.id), "expected": source.fingerprint}


def item(kind, **values):
    return {"id": uuid4().hex, "kind": kind, **values}


def identity_stamp(subject):
    if not subject:
        return ""
    return _digest(
        [
            str(subject.pk),
            subject.email,
            subject.first_name,
            subject.last_name,
            str(subject.station_id),
            str(subject.merged_into_id),
            str(subject.closed_at),
            str(subject.admitted_at),
            str(subject.access_changed_at),
            str(subject.access_revoked_at),
            subject.access_email_digest,
            subject.invitation_state,
            str(subject.invitation_attempted_at),
            str(subject.invitation_sent_at),
        ]
    )


def subject_salt(request, department_id, revision):
    return fingerprint(
        "invitation-subject",
        request.session.session_key,
        str(request.user.pk),
        str(department_id),
        revision,
    )


def subject_token(request, subject, revision=""):
    return signing.dumps(
        [str(subject.pk), identity_stamp(subject)],
        salt=subject_salt(request, subject.department_id, revision),
    )


@dataclass
class Recipient:
    entry: dict[str, Any]
    admission: Admission
    subject: PrivacySubject | None
    station: str
    reason: str = ""
    evidence: str = ""
    repeat: bool = False
    intent: str = ""
    linked_origin: str = ""

    @property
    def needs_matching(self):
        return self.reason in {
            CONFLICT,
            IDENTITY_CONFLICT,
            RESERVED,
            NO_ADDRESS,
            REVOKED,
            CHECK_ADDRESS,
        }

    @property
    def display_reason(self):
        if (
            self.reason == CHANGED
            and "identity" in self.entry
            and self.subject
            and self.subject.email
            and not self.subject.access_revoked_at
            and not self.subject.closed_at
            and not self.subject.merged_into_id
        ):
            return (
                "Zuordnung geändert. Prüfen Sie die Person auf der Detailseite "
                "und wählen Sie erneut „Einladung planen“."
            )
        return self.reason

    @property
    def origin(self):
        return self.linked_origin or ORIGINS[self.entry["kind"]]

    @property
    def name(self):
        return (
            " ".join((self.admission.first_name, self.admission.last_name)).strip()
            or (
                f"{self.subject.first_name} {self.subject.last_name}".strip()
                if self.subject
                else ""
            )
            or "Ohne Namen"
        )

    @property
    def ready(self):
        return not self.reason

    @property
    def stamp(self):
        return _digest(
            [
                self.entry,
                self.admission.email,
                self.name,
                self.station,
                identity_stamp(self.subject),
                self.evidence,
                self.reason,
                self.repeat,
                bool(self.subject and vars(self.subject)["declared"]),
            ]
        )


def capacity(count):
    return ValidationError(f"Noch {LIMIT - count} Plätze frei. Bitte grenzen Sie die Auswahl ein.")


class Plan:
    def __init__(self, department, policy, entries, *, collisions_enabled=True):
        self.department = department
        self.policy = policy
        self.recipients = get_department_recipient_policy(department=department)
        self.rows: list[Recipient] = []
        if not entries:
            return
        self.stations = dict(
            department.stations.filter(active=True).values_list("pk", "short_code")
        )
        self.sources = {}
        for kind in ("person", "phonebook"):
            ids = [e["pk"] for e in entries if e["kind"] == kind]
            for record in selection_rows(department, kind).filter(pk__in=ids):
                self.sources[kind, str(record.pk)] = candidate(record)
        addresses = {_email(source.email) for source in self.sources.values()}
        addresses.update(e["email"] for e in entries if e.get("email"))
        ids = [e["pk"] for e in entries if e["kind"] == "subject"]
        subjects = (
            PrivacySubject.objects.filter(department=department)
            .filter(Q(pk__in=ids) | Q(email__in=addresses))
            .annotate(
                **subject_station_fields(department, timezone.now()),
                declared=submitted(department, "pk"),
                busy=Exists(
                    PrivacyInvitation.objects.filter(
                        department=department,
                        subject_id=OuterRef("pk"),
                        delivery__in=(DeliveryState.PENDING, DeliveryState.SENDING),
                    )
                ),
            )
        )
        self.subjects = {str(s.pk): s for s in subjects}
        self.addresses = {s.email: s for s in self.subjects.values() if s.email}
        self.inventory = _Inventory(department)
        # Bind related records even when no privacy subject exists yet. A newly
        # linked or competing operational record must invalidate the review.
        self.by_address = self.inventory.by_address
        self.by_name = self.inventory.by_name
        self.links: dict[str, set[UUID]] = defaultdict(set)
        origins: dict[UUID, set[str]] = defaultdict(set)
        for records, field, kind in (
            (operational_people(department), "email", "person"),
            (personal_contacts(department), "personal_email", "phonebook"),
        ):
            for email, pk in records.filter(privacy_subject__isnull=False).values_list(
                field, "privacy_subject_id"
            ):
                if str(pk) in self.subjects:
                    origins[pk].add(kind)
                if email:
                    self.links[email.lower()].add(pk)
        self.blocked = {
            pk
            for pair in _open_duplicate_reviews(department).values_list("first_id", "second_id")
            for pk in pair
        }
        self.cases = {}
        self.contested = set()
        self.conflicts = set()
        for case in IdentityReconciliation.objects.filter(department=department).filter(
            Q(subject_id__in=self.subjects) | Q(status__in=("PROPOSED", "CONFLICT"))
        ):
            target = _target(case)
            self.cases[case.subject_id, target] = case
            if case.status == "CONFLICT":
                self.conflicts.add(target)
            if case.status in ("PROPOSED", "CONFLICT"):
                self.blocked.add(case.subject_id)
                self.contested.add(target)
        collisions: dict[tuple[str, ...], list[Recipient]] = defaultdict(list)
        for entry in entries:
            row = self.resolve(entry)
            if row.subject and (
                not row.admission.target
                or self.sources[entry["kind"], entry["pk"]].subject_id == row.subject.pk
            ):
                owner = row.subject
                if entry.get("pk"):
                    links = origins[owner.pk]
                    row.linked_origin = operational_origin("person" in links, "phonebook" in links)
                row.station = (
                    ", ".join(
                        station_codes(owner.own_station, owner.home_stations, owner.phone_stations)
                    )
                    or row.station
                )
            elif source := self.sources.get((entry["kind"], entry.get("pk"))):
                row.station = ", ".join(
                    sorted({self.stations[k] for k in source.station_ids if k in self.stations})
                )
            self.rows.append(row)
            if row.admission.email:
                collisions[("email", row.admission.email.casefold())].append(row)
            if not (row.ready and row.admission.first_name and row.admission.last_name):
                continue
            name = (
                "name",
                normalize_identity_name(row.admission.first_name),
                normalize_identity_name(row.admission.last_name),
            )
            # A new owner introduces evidence for later admissions. An existing
            # owner with incomplete names can still need an unlinked source
            # resolved, but confirmed links never compete on name alone.
            if not row.subject:
                collisions[name].append(row)
            elif name in collisions:
                source = self.sources.get((entry["kind"], entry.get("pk")))
                if (source and not source.subject_id) or (
                    not source and not row.subject.admitted_at
                ):
                    collisions[name].append(row)
        if not collisions_enabled:
            return
        for group in collisions.values():
            if len(group) > 1:
                for row in group:
                    if row.reason == MISSING:
                        continue
                    row.reason = "Mehrdeutige Zuordnung. Bitte prüfen Sie die Einträge."
                    row.intent = ""

    def check_identity(self, row, source):
        admission = row.admission
        subject = row.subject
        inventory = self.inventory
        if not source and not (admission.first_name and admission.last_name):
            return
        if not subject:
            subject = PrivacySubject(
                department=self.department,
                email=admission.email,
                first_name=admission.first_name,
                last_name=admission.last_name,
                station_id=admission.station_id,
            )
            inventory = inventory.prospective(subject)
        if source:
            assessment = inventory.assess(subject.pk, source.target)
            if row.subject:
                row.evidence = _digest([row.evidence, assessment.fingerprint])
            if assessment.conflict or _unchanged_rejection(
                self.cases.get((subject.pk, source.target)), assessment
            ):
                raise ValidationError(CONFLICT)
        elif not subject.admitted_at:
            # Named manual admissions refresh all subject cases. Any remaining
            # proposal or conflict prevents the entire queue operation.
            for target in inventory.by_subject[subject.pk]:
                case = self.cases.get((subject.pk, target))
                assessment = _review_assessment(inventory.assess(subject.pk, target), case)
                if _unchanged_rejection(case, assessment):
                    continue
                if assessment.basis == Basis.LINKED and not assessment.conflict:
                    continue
                if not _can_auto_link(
                    inventory, subject.pk, target, assessment, target in self.conflicts
                ):
                    raise ValidationError(CONFLICT)

    def resolve(self, entry):
        kind = entry["kind"]
        pk = entry.get("pk")
        source = self.sources.get((kind, pk))
        subject = self.subjects.get(pk) if kind == "subject" else None
        station = UUID(entry["station"]) if entry.get("station") else None
        if source:
            station = source.station_ids[0] if source.station_ids else None
            admission = Admission(
                entry.get("email") or source.email,
                source.first_name,
                source.last_name,
                station,
                source.target,
                entry["expected"],
            )
        elif subject:
            station = subject.station_id
            admission = Admission(
                subject.email or "", subject.first_name, subject.last_name, station
            )
        else:
            admission = Admission(
                entry.get("email", ""), entry.get("first", ""), entry.get("last", ""), station
            )
        row = Recipient(entry, admission, subject, self.stations.get(station, ""))
        try:
            if pk and not (source or subject):
                raise ValidationError(CHANGED)
            if subject and "identity" in entry and entry["identity"] != identity_stamp(subject):
                raise ValidationError(CHANGED)
            if source and source.fingerprint != entry["expected"]:
                raise ValidationError(CHANGED)
            if station and station not in self.stations:
                raise ValidationError("Wache nicht mehr verfügbar.")
            if not admission.email:
                raise ValidationError(MISSING if source and not source.subject_id else NO_ADDRESS)
            row.admission = checked_admission(admission, self.recipients, source)
            email = row.admission.email
            existing = self.addresses.get(email)
            row.subject = existing
            if (subject and subject != existing) or (existing and existing.closed_at):
                raise ValidationError(CHANGED)
            if "owner" in entry and entry["owner"] != str(existing.pk if existing else ""):
                raise ValidationError(CHANGED)
            _resolve_existing(
                self.department,
                row.admission,
                email,
                source,
                existing=existing,
                inventory=self.inventory,
                linked_addresses=self.links,
            )
            name = (
                normalize_identity_name(admission.first_name),
                normalize_identity_name(admission.last_name),
            )
            related = self.by_address[email] | self.by_name[name]
            if existing:
                related.update(self.inventory.by_subject[existing.pk])
            if len(self.by_address[email]) > 1 and any(
                not self.inventory.records[target].linked_subject
                for target in self.by_address[email]
            ):
                raise ValidationError(CONFLICT)
            evidence = []
            for target in sorted(related, key=lambda t: (t.field, t.id)):
                identity = self.inventory.records[target]
                evidence.append([target.field, str(target.id), asdict(identity)])
                if identity.email == email and target != admission.target:
                    if (
                        identity.linked_subject
                        and existing
                        and identity.linked_subject == str(existing.pk)
                    ):
                        continue
                    if source or any(
                        left and right and left != right
                        for left, right in zip(
                            name, (identity.first_name, identity.last_name), strict=True
                        )
                    ):
                        raise ValidationError(CONFLICT)
            row.evidence = _digest(evidence)
            if source and source.target in self.contested:
                raise ValidationError(CONFLICT)
            if existing and existing.pk not in self.inventory.subjects:
                raise ValidationError(CHANGED)
            if existing and existing.pk in self.blocked:
                raise ValidationError(CONFLICT)
            self.check_identity(row, source)
            if existing:
                if existing.access_revoked_at:
                    raise ValidationError(REVOKED)
                if existing.admitted_at and not eligible(
                    existing, self.department, self.policy, recipients=self.recipients
                ):
                    raise ValidationError(CHECK_ADDRESS)
                if vars(existing)["busy"] or existing.invitation_state == InvitationState.SENDING:
                    raise ValidationError("Versand läuft bereits")
                if existing.invitation_state != InvitationState.UNSENT:
                    stamp = identity_stamp(existing)
                    if entry.get("resend") != stamp:
                        row.intent = stamp
                        raise ValidationError(
                            {
                                InvitationState.UNKNOWN: (
                                    "Versand unklar. Doppelter Versand möglich."
                                ),
                                InvitationState.FAILED: "Versand fehlgeschlagen",
                            }.get(InvitationState(existing.invitation_state), "Bereits eingeladen")
                        )
                    row.repeat = True
        except ValidationError as error:
            row.reason = " ".join(error.messages)
        return row


def add(draft, department, policy, entries):
    """Deduplicate references and compatible confirmed identities before counting."""
    current = draft["items"]
    unique: dict[tuple[str, ...], dict[str, Any]] = {}
    key: tuple[str, ...]
    for entry in [*current, *entries]:
        if entry.get("pk"):
            key = (entry["kind"], entry["pk"])
        else:
            key = (
                entry["email"],
                entry.get("first", ""),
                entry.get("last", ""),
                entry.get("station", ""),
            )
        prior_entry = unique.get(key)
        if prior_entry is None:
            unique[key] = entry
        elif entry["kind"] == "subject" and "identity" in entry:
            # Only the verified detail action supplies an identity stamp. Replace
            # in place and let Plan resolve ownership again for this UUID.
            if prior_entry.get("resend") == entry["identity"]:
                entry["resend"] = prior_entry["resend"]
            unique[key] = entry
    # Resolve individually before evaluating collisions across different sources.
    additions = {entry["id"] for entry in entries}
    plan = Plan(department, policy, list(unique.values()), collisions_enabled=False)
    accepted: list[dict[str, Any]] = []
    linked: dict[UUID, Admission] = {}
    for row in plan.rows:
        entry = row.entry
        if entry["id"] in additions and entry.get("pk") and row.reason == CHANGED:
            raise ValidationError(STALE_SOURCE)
        if (
            row.subject
            and (row.ready or row.intent)
            and not (
                row.admission.target and not plan.sources[entry["kind"], entry["pk"]].subject_id
            )
        ):
            # Only a successfully resolved owner is evidence for manual/CSV equivalence.
            if not entry.get("pk"):
                entry["confirmed_owner"] = str(row.subject.pk)
            previous = linked.get(row.subject.pk)
            if previous:
                pairs = (
                    (
                        normalize_identity_name(previous.first_name),
                        normalize_identity_name(row.admission.first_name),
                    ),
                    (
                        normalize_identity_name(previous.last_name),
                        normalize_identity_name(row.admission.last_name),
                    ),
                    (previous.station_id, row.admission.station_id),
                )
                if not any(a and b and a != b for a, b in pairs):
                    continue
            linked[row.subject.pk] = row.admission
        if row.admission.email and row.reason != CHANGED:
            entry.setdefault("owner", str(row.subject.pk if row.subject else ""))
        accepted.append(entry)
    if len(accepted) > LIMIT:
        raise capacity(len(current))
    draft["items"] = accepted
