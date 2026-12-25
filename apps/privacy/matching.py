# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Case presentation over the reconciliation inventory. Only explicit decisions change links."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from itertools import combinations
from uuid import UUID

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction

from apps.audit.services import record_event
from apps.personnel.models import Person
from apps.privacy.identities import _duplicate_reviews, _DuplicateEvidence, _reject_duplicate_locked
from apps.privacy.models import (
    IdentityReconciliation,
    OperationalSeparation,
    PrivacySubject,
    SubjectDuplicateReview,
)
from apps.privacy.portal_versions import _digest
from apps.privacy.reconciliation import (
    Conflict,
    IdentityTarget,
    Status,
    _Inventory,
    _lock_inventory_department,
    _resolve,
    _review_assessment,
    _target,
)
from apps.privacy.services import _insert_subject_locked
from apps.privacy.validators import normalize_identity_name, normalize_subject_email
from apps.reference_data.models import PhonebookEntry

STALE = "Die Angaben haben sich geändert. Bitte erneut vergleichen."
PROTECTED = "Bestehende Zuordnung zuerst korrigieren oder Personen geschützt zusammenführen."
ADDRESS = "Abweichende oder belegte E-Mail-Adresse zuerst an der Quelle prüfen und korrigieren."
INVALID = "Bitte alle Datensätze eindeutig zuordnen."
ORIGINS = {"person": "Personal", "phonebook": "Telefonbuch", "subject": "Portal"}


def key(node):
    if isinstance(node, UUID):
        return f"subject:{node}"
    return node.ref


@dataclass
class Card:
    node: UUID | IdentityTarget
    source: PrivacySubject | Person | PhonebookEntry
    name: str
    email: str
    stations: list[str]
    owner: UUID | None
    role: str = ""
    number: int | None = None
    hidden: bool = False
    follows: int | None = None

    @property
    def ref(self):
        return key(self.node)

    @property
    def candidate_ref(self):
        return key(self.owner) if self.owner else self.ref

    @property
    def kind(self):
        return self.ref.split(":")[0]

    @property
    def origin(self):
        if isinstance(self.source, PrivacySubject) and not self.source.admitted_at:
            return "Person"
        return ORIGINS[self.kind]


@dataclass
class ManualCandidate:
    subject_id: UUID | None
    source: PrivacySubject | Person | PhonebookEntry
    ref: str
    name: str
    email: str
    stations: list[str]
    origin: str
    role: str

    @property
    def detail_kind(self) -> str:
        if self.subject_id:
            return "subject"
        return "person" if isinstance(self.source, Person) else "phonebook"

    @classmethod
    def from_cards(cls, primary, cards):
        kinds = {c.kind for c in cards}
        origins = [ORIGINS[k] for k in ("person", "phonebook") if k in kinds]
        return cls(
            primary.owner,
            primary.source,
            primary.ref,
            " / ".join(sorted({c.name for c in cards if c.name != "Ohne Namen"})) or "Ohne Namen",
            ", ".join(sorted({c.email for c in cards if c.email})),
            sorted({s for c in cards for s in c.stations}),
            " und ".join(origins) or "Portal",
            ", ".join(sorted({c.role for c in cards if c.role})),
        )


@dataclass
class Review:
    cards: list[Card]
    reasons: set[str]
    decided: bool

    @property
    def visible(self):
        return [c for c in self.cards if not c.hidden]

    @property
    def reason(self):
        if not self.reasons:
            return "Entschieden"
        if len({normalize_identity_name(c.name) for c in self.visible}) > 1:
            return "Abweichender Name"
        return next(
            r
            for r in ("Konflikt", "Duplikat prüfen", "Gleicher Name", "Zuordnung prüfen")
            if r in self.reasons
        )

    @property
    def stations(self):
        return sorted({s for c in self.cards for s in c.stations})

    @property
    def origins(self):
        return list(dict.fromkeys(c.origin for c in self.visible))

    @property
    def name(self):
        return self.visible[0].name

    @property
    def ref(self):
        return self.visible[0].ref

    @property
    def identity(self):
        return bool(self.reasons - {"Duplikat prüfen"})

    @property
    def duplicate(self):
        return "Duplikat prüfen" in self.reasons


class Worklist:
    def __init__(self, department):
        self.department = department
        display: dict[UUID | IdentityTarget, PrivacySubject | Person | PhonebookEntry] = {}
        inv = self.inventory = _Inventory(department, display=display)
        stations = {
            str(pk): code for pk, code in department.stations.values_list("pk", "short_code")
        }
        self.cards = {}
        self.links: dict[str, set[str]] = defaultdict(set)
        self.reasons: dict[str, set[str]] = defaultdict(set)
        self.decided = set()
        self.cases = {}
        self.duplicates = {}
        self.separations = {}
        for node, source in display.items():
            portal = isinstance(node, UUID)
            info = inv.subjects[node] if isinstance(node, UUID) else inv.records[node]
            owner = (
                node
                if isinstance(node, UUID)
                else UUID(info.linked_subject)
                if info.linked_subject
                else None
            )
            if owner and owner not in inv.subjects:
                continue
            name = f"{source.first_name or ''} {source.last_name or ''}".strip()
            card = Card(
                node,
                source,
                name or getattr(source, "display_name", "") or "Ohne Namen",
                (source.personal_email if isinstance(source, PhonebookEntry) else source.email)
                or "",
                sorted({stations[s] for s in info.station_ids if s in stations}),
                owner,
                getattr(source, "function", ""),
            )
            self.cards[card.ref] = card
            if not portal and owner:
                self.connect(key(owner), card.ref)
        for case in IdentityReconciliation.objects.filter(department=department):
            target = _target(case)
            if key(target) not in self.cards or case.subject_id not in inv.subjects:
                continue
            self.cases[case.subject_id, target] = case
            reason = {Status.CONFLICT: "Konflikt", Status.PROPOSED: "Zuordnung prüfen"}.get(
                Status(case.status)
            )
            self.connect(key(case.subject_id), key(target), reason)
        for review in _duplicate_reviews(department):
            if (
                review.first_id in inv.subjects
                and review.second_id in inv.subjects
                and review.status in ("PROPOSED", "REJECTED")
            ):
                self.duplicates[review.first_id, review.second_id] = review
                self.connect(
                    key(review.first_id),
                    key(review.second_id),
                    "Duplikat prüfen" if review.status == "PROPOSED" else None,
                )
        for pair, row in inv.separations.items():
            if all(k in self.cards for k in pair):
                self.separations[pair] = row
                self.connect(*pair)
        # A fresh operational comparison must also show any eligible subject
        # candidates, even before a refresh has persisted the proposal.
        for target, candidates in inv.by_record.items():
            if target.ref not in self.cards or inv.records[target].linked_subject:
                continue
            for sid in candidates:
                if (sid, target) not in self.cases:
                    self.connect(key(sid), target.ref, "Zuordnung prüfen")
        for targets in inv.by_name.values():
            # Only complete names of independent operational records suggest a link.
            for a, b in combinations(
                sorted(key(t) for t in targets if inv.records[t].eligible and key(t) in self.cards),
                2,
            ):
                left, right = self.cards[a], self.cards[b]
                if left.owner and right.owner or (a, b) in self.separations:
                    continue
                if (left.owner, right.node) in self.cases or (right.owner, left.node) in self.cases:
                    continue
                self.connect(a, b, "Gleicher Name")
        self.rows = []
        remaining = set(self.links)
        while remaining:
            component = self.expand([next(iter(remaining))])
            remaining.difference_update(c.ref for c in component.cards)
            self.rows.append(component)
        self.rows.sort(key=lambda r: (normalize_identity_name(r.name), r.ref))

    def connect(self, a, b, reason=None):
        self.links[a].add(b)
        self.links[b].add(a)
        if reason:
            self.reasons[a].add(reason)
        else:
            self.decided.add(a)

    def expand(self, refs):
        queue = set(refs)
        if not queue or not queue <= self.cards.keys():
            raise ValidationError(STALE)
        seen = set()
        while queue:
            ref = queue.pop()
            seen.add(ref)
            queue.update(self.links[ref] - seen)
        cards = sorted((self.cards[k] for k in seen), key=lambda c: (c.kind, c.stations, c.ref))
        for card in cards:
            if card.kind == "subject":
                card.hidden = any(
                    other.owner == card.node
                    and other.kind != "subject"
                    and (not card.email or card.email == other.email)
                    and normalize_identity_name(card.name) == normalize_identity_name(other.name)
                    and set(card.stations) <= set(other.stations)
                    for other in cards
                )
        reasons = set().union(*(self.reasons[k] for k in seen))
        return Review(cards, reasons, not reasons and bool(seen & self.decided))

    def filtered(self, filters, attention="", manual=False):
        q = normalize_identity_name(filters.get("q", ""))
        station = filters.get("station")

        def matches(cards):
            return (not station or any(station.short_code in c.stations for c in cards)) and (
                not q
                or any(
                    q in normalize_identity_name(c.name) or q in c.email.casefold() for c in cards
                )
            )

        if manual:
            families = defaultdict(list)
            for card in self.cards.values():
                families[card.candidate_ref].append(card)
            return sorted(
                (
                    ManualCandidate.from_cards(self.cards[ref], cards)
                    for ref, cards in families.items()
                    if matches(cards)
                ),
                key=lambda c: (normalize_identity_name(c.name), c.ref),
            )
        status = filters.get("status") or "open"
        return [
            r
            for r in self.rows
            if (status == "all" or (r.decided if status == "decided" else r.reasons))
            and (attention != "identity" or r.identity)
            and (attention != "duplicates" or r.duplicate)
            and matches(r.cards)
        ]


class Comparison:
    def __init__(self, work, refs):
        self.work = work
        self.review = work.expand(refs)
        self.cards = self.review.cards
        self.visible = self.review.visible
        self.subjects = [c for c in self.cards if c.kind == "subject"]
        # Treat confirmed families as indivisible. A family without personnel
        # can still be assigned to an unlinked personnel anchor.
        personnel = [c for c in self.visible if c.kind == "person"]
        fixed = {c.owner or c.node: i for i, c in enumerate(personnel, 1)}
        leaders: dict[UUID | IdentityTarget, int] = {}
        for i, c in enumerate(self.visible):
            anchor = c.owner or c.node
            if anchor not in fixed and c.owner and not any(not p.owner for p in personnel):
                fixed[anchor] = len(fixed) + 1
            if anchor in leaders:
                c.follows = leaders[anchor] + 1
            leaders.setdefault(anchor, i)
            c.number = fixed.get(anchor)
        self.options = range(1, len(leaders) + 1)
        self.binary = len(self.visible) == 2 and len(leaders) == 2
        self.protected = len(fixed) > 1 and self.binary
        self.pairs = list(combinations(self.subjects, 2))
        self.duplicate_evidence = _DuplicateEvidence(work.inventory) if self.pairs else None
        self.multiple = len(leaders) > 1
        self.can_decide = self.multiple or bool(self.review.reasons)
        self.explanations = self._explanations()

    def _explanations(self):
        reasons = []
        if len({normalize_identity_name(c.name) for c in self.cards}) > 1:
            reasons.append("Abweichender Name")
        if len({c.email.strip().casefold() for c in self.cards if c.email}) > 1:
            reasons.append("Abweichende E-Mail-Adresse")
        if len({s for c in self.cards for s in c.stations}) > 1:
            reasons.append("Abweichende Wache")
        if "Konflikt" in self.review.reasons:
            owners = {c.node for c in self.subjects}
            conflicts = {
                _review_assessment(self.work.inventory.assess(sid, target), case).conflict
                for (sid, target), case in self.work.cases.items()
                if sid in owners and case.status == Status.CONFLICT
            }
            for conflict, label in (
                (Conflict.OTHER_SUBJECT, "Bereits anderweitig verknüpfter Datensatz"),
                (Conflict.ACTIVE_PERSON, "Bereits mit einem aktiven Personaldatensatz verknüpft"),
                (Conflict.AMBIGUOUS, "Mehrere mögliche Zuordnungen"),
            ):
                if conflict in conflicts:
                    reasons.append(label)
            if not reasons:
                if conflicts == {Conflict.IDENTITY_CHANGED} and not self.multiple:
                    reasons.append(
                        "Die aktuellen Angaben stimmen überein. "
                        "Eine frühere Abweichung muss noch bestätigt werden."
                    )
                else:
                    reasons.append("Bestehende Zuordnung muss überprüft werden.")
        else:
            reasons.extend(sorted(self.review.reasons))
        return reasons

    def stamp(self):
        inv = self.work.inventory
        refs = {c.ref for c in self.cards}
        return _digest(
            {
                "cards": [
                    [
                        c.ref,
                        c.name,
                        c.email,
                        c.stations,
                        c.role,
                        c.number,
                        asdict(inv.records[c.node])
                        if c.kind != "subject"
                        else [asdict(inv.subjects[c.node]), str(c.source.updated_at)],
                    ]
                    for c in self.cards
                ],
                "families": [
                    self.duplicate_evidence.fingerprint(tuple(sorted((a.node, b.node))))
                    for a, b in self.pairs
                    if self.duplicate_evidence
                ],
                "cases": sorted(
                    (str(r.pk), r.status, r.identity_fingerprint, r.conflict, str(r.updated_at))
                    for (sid, t), r in self.work.cases.items()
                    if key(t) in refs or key(sid) in refs
                ),
                "pairs": sorted(
                    (str(r.pk), r.status, r.identity_fingerprint, str(r.updated_at))
                    for (a, b), r in self.work.duplicates.items()
                    if key(a) in refs or key(b) in refs
                ),
                "separate": sorted(pair for pair in self.work.separations if pair[0] in refs),
            }
        )

    def token(self, actor):
        return signing.dumps(
            [
                str(actor.pk),
                str(self.work.department.pk),
                [c.ref for c in self.cards],
                self.stamp(),
            ],
            salt="privacy.comparison",
            compress=True,
        )

    def groups(self, data):
        action = data.get("decision")
        fields = {f"group_{i}" for i in range(len(self.visible))}
        if any(k.startswith("group_") and k not in fields for k in data):
            raise ValidationError(INVALID)
        if len(data.getlist("decision")) != 1:
            raise ValidationError(INVALID)
        if self.binary:
            if action not in ("same", "different") or self.protected and action == "same":
                raise ValidationError(PROTECTED)
            free = [c for c in self.visible if not c.number]
            for i, c in enumerate(free):
                c.number = 1 if action == "same" else len(self.visible) - len(free) + i + 1
        elif action != "assign":
            raise ValidationError(INVALID)
        groups = defaultdict(list)
        for i, c in enumerate(self.visible):
            field = f"group_{i}"
            if c.follows:
                c.number = self.visible[c.follows - 1].number
            if not c.number:
                if len(data.getlist(field)) != 1 or data[field] not in {
                    str(n) for n in self.options
                }:
                    raise ValidationError(INVALID)
                c.number = int(data[field])
            elif field in data:
                raise ValidationError(PROTECTED)
        for c in self.cards:
            if c.hidden:
                c.number = next(v.number for v in self.visible if v.owner == c.owner)
            groups[c.number].append(c)
        return list(groups.values())


@transaction.atomic
def confirm_comparison(actor, department, data):
    department = _lock_inventory_department(actor, department)
    if len(data.getlist("review")) != 1:
        raise ValidationError(INVALID)
    try:
        user, tenant, refs, stamp = signing.loads(
            data.get("review", ""), salt="privacy.comparison", max_age=1800
        )
    except signing.BadSignature as error:
        raise ValidationError(STALE) from error
    if user != str(actor.pk) or tenant != str(department.pk):
        raise ValidationError(STALE)
    for model, kind in (
        (PrivacySubject, "subject"),
        (Person, "person"),
        (PhonebookEntry, "phonebook"),
    ):
        ids = [r.split(":")[1] for r in refs if r.startswith(kind + ":")]
        locked = (
            model.objects.select_for_update()
            .filter(department=department, pk__in=ids)
            .order_by("pk")
        )
        if len(list(locked.values_list("pk", flat=True))) != len(ids):
            raise ValidationError(STALE)
    subjects = [r.split(":")[1] for r in refs if r.startswith("subject:")]
    if subjects:
        list(
            IdentityReconciliation.objects.select_for_update()
            .filter(department=department, subject_id__in=subjects)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        list(
            _duplicate_reviews(department)
            .select_for_update()
            .filter(first_id__in=subjects, second_id__in=subjects)
            .values_list("pk", flat=True)
        )
    work = Worklist(department)
    comparison = Comparison(work, refs)
    if not comparison.can_decide or comparison.stamp() != stamp:
        raise ValidationError(STALE)
    groups = comparison.groups(data)
    _apply(work, actor, groups)


def _apply(work, actor, groups):
    inv = work.inventory
    department = work.department
    reserved = defaultdict(set)
    for address, sid in inv.emails.items():
        reserved[address].add(sid)
    for info in inv.records.values():
        if info.linked_subject and info.email:
            reserved[info.email].add(UUID(info.linked_subject))
    for group in groups:
        if len(group) < 2:
            continue
        owners = {c.owner for c in group if c.owner}
        if len(owners) > 1 or sum(c.kind == "person" for c in group) > 1:
            raise ValidationError(PROTECTED)
        if any(not inv.records[c.node].eligible for c in group if c.kind != "subject"):
            raise ValidationError(PROTECTED)
        addresses = {normalize_subject_email(c.email) for c in group if c.email}
        for address in addresses:
            if len(addresses) > 1 or address in inv.retired_emails or reserved[address] - owners:
                raise ValidationError(ADDRESS)
            reserved[address].add(next(iter(owners), None))
    anchors = []
    for group in groups:
        owner = next((c.owner for c in group if c.owner), None)
        if not owner and len(group) > 1:
            first = group[0].source
            subject = _insert_subject_locked(
                actor=actor,
                department=department,
                email=next((c.email for c in group if c.email), None),
                first_name=first.first_name or "",
                last_name=first.last_name or "",
                station=None,
            )
            inv.include_created_subject(subject)
            owner = subject.pk
        anchors.append(owner)
        if owner:
            for card in group:
                if card.kind != "subject":
                    _decide(work, actor, owner, card.node, False)
    submitted = {c.ref for group in groups for c in group}
    for pair, row in work.separations.items():
        if pair[0] in submitted and any(
            inv.records[work.cards[k].node].linked_subject for k in pair
        ):
            row.delete()
    evidence = _DuplicateEvidence(inv) if sum(bool(a) for a in anchors) > 1 else None
    for (a, left), (b, right) in combinations(zip(anchors, groups, strict=True), 2):
        for sid, others in ((a, right), (b, left)):
            if sid:
                for card in others:
                    if card.kind != "subject" and (
                        (sid, card.node) in work.cases
                        or sid in inv.by_record[card.node]
                        or len(others) == 1
                    ):
                        _decide(work, actor, sid, card.node, True)
        if a and b and evidence:
            pair = tuple(sorted((a, b)))
            review = work.duplicates.get(pair) or SubjectDuplicateReview(
                department=department, first_id=pair[0], second_id=pair[1]
            )
            _reject_duplicate_locked(actor, department, review, evidence.fingerprint(pair))
        elif not a and not b:
            refs = tuple(sorted((left[0].ref, right[0].ref)))
            if refs in work.separations:
                continue
            row, _ = OperationalSeparation.objects.update_or_create(
                department=department,
                first=refs[0],
                second=refs[1],
                defaults={"fingerprint": inv.separation_stamp([work.cards[k].node for k in refs])},
            )
            record_event(
                action="privacy.identity_match_rejected",
                actor_user=actor,
                department=department,
                target_type="operational_separation",
                target_uuid=row.pk,
            )
    from apps.privacy.operations import remove_invalid_commander_eligibility

    remove_invalid_commander_eligibility(department)


def _decide(work, actor, owner, target, reject):
    assessment = work.inventory.assess(owner, target)
    if not reject and assessment.hard_conflict:
        raise ValidationError(PROTECTED)
    case = work.cases.get((owner, target)) or IdentityReconciliation(
        department=work.department, subject_id=owner, **{target.field: target.id}
    )
    _resolve(
        actor=actor,
        department=work.department,
        inventory=work.inventory,
        case=case,
        assessment=assessment,
        reject=reject,
    )
