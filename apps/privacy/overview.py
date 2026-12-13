# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Department-local, paginated privacy inventory and work predicates."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from unicodedata import normalize
from urllib.parse import urlencode
from uuid import UUID

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import (
    Case,
    CharField,
    Count,
    Exists,
    F,
    Func,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Concat, Lower, NullIf, Trim
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property

from apps.accounts.models import User
from apps.assignments.models import PersonnelStationAssignment, effective_personnel_assignment_at
from apps.authorization.services import require_department_admin
from apps.organizations.models import Department
from apps.outbound_mail.recipients import RegexpReplace, authorized_report_recipient_records
from apps.personnel.models import Person
from apps.privacy.decisions import (
    current_scope_block,
    report_consent_blocked_subjects,
    scope_state_expression,
)
from apps.privacy.identities import _open_duplicate_reviews
from apps.privacy.models import (
    IdentityReconciliation,
    InvitationState,
    OperationalCleanup,
    PrivacyPolicy,
    PrivacySubject,
)
from apps.privacy.operational_need import suppressed_need
from apps.privacy.portal_versions import _latest_portal_versions
from apps.privacy.reconciliation import _open_identity_cases
from apps.privacy.services import _read_policy
from apps.privacy.templatetags.privacy_display import privacy_label
from apps.privacy.types import ConsentState, DataScope
from apps.reference_data.models import PhonebookEntry

OVERVIEW = "privacy-overview"
PAGE_SIZE = 100  # Personnel management convention.
OPERATIONAL = {
    DataScope.PERSONNEL: "personnel",
    DataScope.PHONEBOOK: "phonebook",
    DataScope.REPORT_RECIPIENT: "reports",
}
ATTENTION = {
    "identity": "Offene operative Identitätszuordnungen",
    "duplicates": "Offene Prüfungen doppelter Datenschutzidentitäten",
    **{
        scope.value: f"Erwartete Einwilligung fehlt · {privacy_label(scope)}" for scope in DataScope
    },
}


INVITATION_LABELS = {
    "NOT_ADMITTED": "Nicht aufgenommen",
    **dict(InvitationState.choices),
    "REVOKED": "Zugang entzogen",
    "NO_EMAIL": "Keine E-Mail-Adresse hinterlegt",
}


class RowKind(StrEnum):
    SUBJECT = "subject"
    PERSON = "person"
    PHONEBOOK = "phonebook"


@dataclass(frozen=True)
class ScopeStatus:
    scope: DataScope
    state: ConsentState
    color: str
    context: str

    @property
    def label(self) -> str:
        return privacy_label(self.state)


@dataclass(frozen=True)
class OverviewRow:
    kind: RowKind
    id: UUID
    detail_url: str
    name: str
    email: str
    stations: tuple[str, ...]
    scopes: tuple[ScopeStatus, ...]
    work: tuple[str, ...]
    invitation_status: str
    can_invite: bool


def record_name():
    return Trim(Concat(F("first_name"), Value(" "), F("last_name")))


def normalized_text(expression):
    unicode_text = Func(
        expression,
        function="NORMALIZE",
        template="%(function)s(%(expressions)s, NFKC)",
        output_field=CharField(),
    )
    return Trim(RegexpReplace(unicode_text, Value(r"[[:space:]]+"), Value(" "), Value("g")))


def normalized_search(value: str) -> str:
    return " ".join(normalize("NFKC", value).split())


def personal_contacts(department: Department) -> QuerySet[PhonebookEntry]:
    return (
        PhonebookEntry.objects.filter(department=department)
        .filter(Q(station__isnull=True) | Q(station__department=department))
        .alias(
            normalized_name=normalized_text(record_name()),
            normalized_unit=normalized_text("organization_unit"),
        )
        .filter(~Q(normalized_name="") | (Q(personal_email__isnull=False) & Q(normalized_unit="")))
    )


def operational_people(department: Department) -> QuerySet[Person]:
    return Person.objects.filter(
        department=department, active=True, lifecycle_status=Person.LifecycleStatus.ACTIVE
    )


def home_assignments(department: Department, at):
    return PersonnelStationAssignment.objects.filter(
        effective_personnel_assignment_at(at),
        assignment_type=PersonnelStationAssignment.AssignmentType.HOME,
        person__department=department,
        station__department=department,
    )


def search_identity(queryset, query: str, email_field: str):
    return queryset.alias(search_name=normalized_text(record_name())).filter(
        Q(search_name__icontains=query)
        | Q(**{f"{email_field}__icontains": query})
        | (Q(display_name__icontains=query) if queryset.model is Person else Q())
    )


class PrivacyOverview:
    def __init__(self, *, actor: User, department: Department) -> None:
        require_department_admin(actor, department)
        self.department = department
        self.at = timezone.now()

    @cached_property
    def publication(self):
        return (
            _latest_portal_versions(self.department.id)
            .annotate(overview_blocks=F("content_snapshot__blocks"))
            .only("id", "version_number")
            .first()
        )

    @property
    def blocks(self):
        return self.publication.overview_blocks if self.publication else ()

    @cached_property
    def policy(self) -> PrivacyPolicy:
        return _read_policy(self.department)

    @cached_property
    def expected(self) -> tuple[DataScope, ...]:
        return self.policy.expected_consent_scopes

    @cached_property
    def missing_mappings(self) -> tuple[DataScope, ...]:
        return tuple(
            scope for scope in self.expected if not current_scope_block(scope, self.blocks)
        )

    @property
    def identity_cases(self) -> QuerySet[IdentityReconciliation]:
        return _open_identity_cases(
            IdentityReconciliation.objects.filter(department=self.department)
        )

    @property
    def duplicate_reviews(self):
        return _open_duplicate_reviews(self.department)

    @cached_property
    def report_blocks(self):
        return report_consent_blocked_subjects(self.department, self.blocks)

    @cached_property
    def recipients(self):
        return authorized_report_recipient_records(self.department).exclude(
            privacy_subject_id__in=self.report_blocks.values("pk")
        )

    def branch(self, kind: RowKind):
        department = self.department
        people = operational_people(department).filter(privacy_subject_id=OuterRef("pk"))
        contacts = personal_contacts(department).filter(privacy_subject_id=OuterRef("pk"))
        home = home_assignments(department, self.at)
        cases = self.identity_cases
        reviews = self.duplicate_reviews
        annotations: dict[str, Any] = {
            "row_kind": Value(kind.value),
            "in_personnel": Value(False),
            "in_phonebook": Value(False),
            "in_reports": Value(False),
            "report_candidate": Value(False),
            "report_blocked": Value(False),
            "has_duplicate": Value(False),
            **{f"state_{scope.value}": Value(ConsentState.UNDECIDED.value) for scope in DataScope},
        }
        base: QuerySet[Any]
        annotations.update(no_need_personnel=Value(False), no_need_phonebook=Value(False))
        if kind == RowKind.SUBJECT:
            base = PrivacySubject.objects.filter(
                department=department, merged_into__isnull=True, closed_at__isnull=True
            )
            name, email = record_name(), F("email")
            annotations.update(
                no_need_personnel=suppressed_need(DataScope.PERSONNEL),
                no_need_phonebook=suppressed_need(DataScope.PHONEBOOK),
                in_personnel=Exists(people),
                in_phonebook=Exists(contacts),
                in_reports=Exists(self.recipients.filter(privacy_subject_id=OuterRef("pk"))),
                report_candidate=Exists(
                    people.filter(incident_commander_eligible=True).exclude(
                        privacy_subject_id__in=self.report_blocks.values("pk")
                    )
                ),
                report_blocked=Exists(self.report_blocks.filter(pk=OuterRef("pk"))),
                own_station=F("station__short_code"),
                home_stations=ArraySubquery(
                    home.filter(person__privacy_subject_id=OuterRef("pk"), person__active=True)
                    .order_by("station__short_code")
                    .values("station__short_code")
                    .distinct()
                ),
                phone_stations=ArraySubquery(
                    contacts.filter(station__isnull=False)
                    .order_by("station__short_code")
                    .values("station__short_code")
                    .distinct()
                ),
                has_case=Exists(
                    cases.filter(
                        Q(subject_id=OuterRef("pk"))
                        | Q(person__privacy_subject_id=OuterRef("pk"))
                        | Q(phonebook_entry__privacy_subject_id=OuterRef("pk"))
                    )
                ),
                has_duplicate=Exists(
                    reviews.filter(Q(first_id=OuterRef("pk")) | Q(second_id=OuterRef("pk")))
                ),
                **{
                    f"state_{scope.value}": scope_state_expression(scope, self.blocks)
                    for scope in DataScope
                },
            )
        elif kind == RowKind.PERSON:
            base = operational_people(department).filter(privacy_subject__isnull=True)
            name = Coalesce(NullIf(record_name(), Value("")), "display_name")
            email = F("email")
            annotations.update(
                in_personnel=Value(True),
                in_reports=Exists(self.recipients.filter(pk=OuterRef("pk"))),
                report_candidate=F("incident_commander_eligible"),
                own_station=Subquery(
                    home.filter(person_id=OuterRef("pk"))
                    .order_by("-valid_from", "id")
                    .values("station__short_code")[:1]
                ),
                has_case=Exists(cases.filter(person_id=OuterRef("pk"))),
            )
        else:
            base = personal_contacts(department).filter(privacy_subject__isnull=True)
            name, email = record_name(), F("personal_email")
            annotations.update(
                in_phonebook=Value(True),
                own_station=F("station__short_code"),
                has_case=Exists(cases.filter(phonebook_entry_id=OuterRef("pk"))),
            )
        if kind != RowKind.SUBJECT:
            # Give UNION the same array types as the canonical branch.
            annotations.update(
                home_stations=ArraySubquery(home.none().values("station__short_code")),
                phone_stations=ArraySubquery(contacts.none().values("station__short_code")),
            )
        invitation = [
            When(Q(row_email__isnull=True) | Q(row_email=""), then=Value("NO_EMAIL")),
        ]
        if kind == RowKind.SUBJECT:
            invitation.extend(
                (
                    When(access_revoked_at__isnull=False, then=Value("REVOKED")),
                    When(admitted_at__isnull=False, then=F("invitation_state")),
                )
            )
        return base.annotate(
            **annotations,
            row_name=normalized_text(name),
            row_email=email,
            sort_name=Lower(normalized_text(Coalesce(NullIf(name, Value("")), email, Value("")))),
        ).annotate(
            invitation=Case(*invitation, default=Value("NOT_ADMITTED"), output_field=CharField())
        )

    def _station(self, kind: RowKind, station_id: UUID) -> Q:
        homes = home_assignments(self.department, self.at).filter(station_id=station_id)
        if kind == RowKind.SUBJECT:
            return (
                Q(station_id=station_id)
                | Q(
                    Exists(
                        homes.filter(person__active=True, person__privacy_subject_id=OuterRef("pk"))
                    )
                )
                | Q(
                    Exists(
                        personal_contacts(self.department).filter(
                            privacy_subject_id=OuterRef("pk"), station_id=station_id
                        )
                    )
                )
            )
        if kind == RowKind.PERSON:
            return Q(Exists(homes.filter(person_id=OuterRef("pk"))))
        return Q(station_id=station_id)

    def _search(self, kind: RowKind, query: str) -> Q:
        match = Q(row_name__icontains=query) | Q(row_email__icontains=query)
        if kind == RowKind.PERSON:
            return match | Q(display_name__icontains=query)
        if kind == RowKind.SUBJECT:
            return (
                match
                | Q(
                    Exists(
                        search_identity(
                            Person.objects.filter(
                                department=self.department, privacy_subject_id=OuterRef("pk")
                            ).exclude(lifecycle_status=Person.LifecycleStatus.REMOVED),
                            query,
                            "email",
                        )
                    )
                )
                | Q(
                    Exists(
                        search_identity(
                            personal_contacts(self.department).filter(
                                privacy_subject_id=OuterRef("pk")
                            ),
                            query,
                            "personal_email",
                        )
                    )
                )
            )
        return match

    def missing(self, scope: DataScope) -> Q:
        if scope not in self.expected:
            return Q(pk__in=())
        return Q(
            **{f"in_{OPERATIONAL[scope]}": True, f"state_{scope.value}": ConsentState.UNDECIDED}
        )

    def prospective(self, scope: DataScope) -> Q:
        if scope == DataScope.REPORT_RECIPIENT:
            return Q(pk__in=())
        return Q(
            ~Exists(
                OperationalCleanup.objects.filter(
                    subject__department=self.department,
                    subject_id=OuterRef("pk"),
                    scope=scope,
                )
            ),
            **{f"in_{OPERATIONAL[scope]}": False, f"state_{scope.value}": ConsentState.GRANTED},
        )

    def _filter(self, kind: RowKind, base, filters: dict[str, Any]):
        if query := normalized_search(filters.get("q", "")):
            base = base.filter(self._search(kind, query))
        if station := filters.get("station"):
            base = base.filter(self._station(kind, station.id))
        if invitation := filters.get("invitation"):
            base = base.filter(invitation=invitation)
        if identity := filters.get("identity"):
            base = base.filter(
                Q(has_case=True) | Q(has_duplicate=True)
                if identity == "review"
                else Q(row_kind=RowKind.SUBJECT.value)
                if identity == "linked"
                else ~Q(row_kind=RowKind.SUBJECT.value)
            )
        if attention := filters.get("attention"):
            conditions = {"identity": Q(has_case=True), "duplicates": Q(has_duplicate=True)}
            for transfer_scope in (DataScope.PERSONNEL, DataScope.PHONEBOOK):
                conditions[f"transfer_{transfer_scope}"] = (
                    self.prospective(transfer_scope)
                    & Q(**{f"no_need_{transfer_scope.lower()}": False})
                    & Q(has_case=False, has_duplicate=False)
                )
            base = base.filter(
                conditions[attention]
                if attention in conditions
                else self.missing(DataScope(attention))
            )
        scope = filters.get("scope")
        state = filters.get("state")
        presence = filters.get("presence")
        if scope or state or presence:
            match = Q(pk__in=())
            for current in (DataScope(scope),) if scope else DataScope:
                same_scope = Q()
                if state:
                    same_scope &= Q(**{f"state_{current.value}": state})
                if presence == "present":
                    same_scope &= Q(**{f"in_{OPERATIONAL[current]}": True})
                elif presence == "transfer":
                    same_scope &= self.prospective(current)
                elif scope and not state:
                    same_scope &= (
                        Q(**{f"in_{OPERATIONAL[current]}": True})
                        | ~Q(**{f"state_{current.value}": ConsentState.UNDECIDED})
                        | (
                            Q(report_candidate=True)
                            if current == DataScope.REPORT_RECIPIENT
                            else Q()
                        )
                    )
                match |= same_scope
            base = base.filter(match)
        return base

    def queryset(self, filters: dict[str, Any]):
        fields = (
            "id",
            "row_kind",
            "row_name",
            "row_email",
            "invitation",
            "sort_name",
            "own_station",
            "home_stations",
            "phone_stations",
            "in_personnel",
            "in_phonebook",
            "in_reports",
            "report_candidate",
            "report_blocked",
            "has_case",
            "has_duplicate",
            "no_need_personnel",
            "no_need_phonebook",
            *(f"state_{scope.value}" for scope in DataScope),
        )
        branches = [
            self._filter(kind, self.branch(kind), filters).order_by().values(*fields)
            for kind in RowKind
        ]
        # All branch identities are disjoint by (kind, UUID).
        return branches[0].union(*branches[1:], all=True).order_by("sort_name", "row_kind", "id")

    @cached_property
    def attention(self):
        from apps.portal.overview import AttentionItem

        url = reverse(OVERVIEW, args=(self.department.id,))
        counts = dict.fromkeys(ATTENTION, 0)
        if self.expected:
            for kind in RowKind:
                totals = self.branch(kind).aggregate(
                    **{
                        scope.value: Count("pk", filter=self.missing(scope))
                        for scope in self.expected
                    }
                )
                for scope in self.expected:
                    counts[scope.value] += totals[scope.value]
        counts.update(
            identity=self.identity_cases.count(), duplicates=self.duplicate_reviews.count()
        )
        items = [
            AttentionItem(
                "warning",
                count,
                label,
                f"{url}?{urlencode({'attention': key})}",
                "Prüffälle"
                if key in {"identity", "duplicates"}
                else "Verknüpfte Identitäten und nicht verknüpfte Datensätze",
            )
            for key, label in ATTENTION.items()
            if (count := counts[key])
        ]
        pending = OperationalCleanup.objects.filter(subject__department=self.department)
        if count := pending.values("subject_id").distinct().count():
            items.append(
                AttentionItem(
                    "warning",
                    count,
                    "Datenbereinigung nicht abgeschlossen",
                    reverse("privacy-compliance", args=(self.department.id,)) + "?view=cleanup",
                    "Bereinigung",
                )
            )
        if self.policy.portal_enabled:
            subject_rows = self.branch(RowKind.SUBJECT)
            for scope in (DataScope.PERSONNEL, DataScope.PHONEBOOK):
                count = self._filter(
                    RowKind.SUBJECT,
                    subject_rows,
                    {"attention": f"transfer_{scope}"},
                ).count()
                if count:
                    items.append(
                        AttentionItem(
                            "info",
                            count,
                            f"Übernahme möglich · {privacy_label(scope)}",
                            f"{url}?{urlencode({'attention': f'transfer_{scope}'})}",
                        )
                    )
        if self.missing_mappings:
            items.append(
                AttentionItem(
                    "warning",
                    len(self.missing_mappings),
                    "Erwartete Einwilligungen ohne veröffentlichten Block",
                    reverse("privacy-portal-builder", args=(self.department.id,)),
                    ", ".join(privacy_label(scope) for scope in self.missing_mappings),
                )
            )
        return items

    def row(self, data: dict[str, Any]) -> OverviewRow:
        scopes = []
        work = []
        for scope in DataScope:
            state = ConsentState(data[f"state_{scope.value}"])
            present = data[f"in_{OPERATIONAL[scope]}"]
            report_candidate = scope == DataScope.REPORT_RECIPIENT and data["report_candidate"]
            missing = (
                self.policy.portal_enabled
                and present
                and scope in self.expected
                and state == ConsentState.UNDECIDED
            )
            if present:
                context = (
                    "Berechtigter Berichtsempfänger"
                    if scope == DataScope.REPORT_RECIPIENT
                    else "Operativer Datensatz vorhanden"
                )
            elif scope == DataScope.REPORT_RECIPIENT:
                if data["report_blocked"]:
                    context = "Berichtsfunktion gesperrt"
                elif report_candidate:
                    context = "E-Mail für Berichtsempfang fehlt oder ist nicht zugelassen"
                else:
                    context = "Derzeit nicht relevant"
            else:
                context = "Kein operativer Datensatz"
            if missing:
                work.append(f"{privacy_label(scope)} · Erwartete Einwilligung fehlt")
            if (
                state == ConsentState.GRANTED
                and not present
                and scope != DataScope.REPORT_RECIPIENT
            ):
                context += " · Übernahme möglich"
            color = {
                ConsentState.GRANTED: "success",
                ConsentState.DECLINED: "danger",
                ConsentState.UNDECIDED: "warning" if missing else "secondary",
            }[state]
            scopes.append(ScopeStatus(scope, state, color, context))
        if data["has_case"]:
            work.append("Identitätsprüfung erforderlich")
        if data["has_duplicate"]:
            work.append("Dublettenprüfung")
        kind = RowKind(data["row_kind"])
        return OverviewRow(
            kind,
            data["id"],
            reverse("privacy-detail", args=(self.department.id, kind, data["id"])),
            data["row_name"] or data["row_email"] or "Datensatz ohne Namen",
            data["row_email"] or "",
            tuple(
                dict.fromkeys(
                    filter(
                        None,
                        (
                            data["own_station"],
                            *(data["home_stations"] or ()),
                            *(data["phone_stations"] or ()),
                        ),
                    )
                )
            ),
            tuple(scopes),
            tuple(work),
            INVITATION_LABELS[data["invitation"]],
            data["invitation"]
            in {
                InvitationState.UNSENT,
                InvitationState.SENT,
                InvitationState.FAILED,
                InvitationState.UNKNOWN,
            },
        )


def overview_for_request(request, department: Department) -> PrivacyOverview:
    cache: dict[UUID, PrivacyOverview] = getattr(request, "_firedash_privacy_overview", {})
    if department.id not in cache:
        cache[department.id] = PrivacyOverview(actor=request.user, department=department)
        request._firedash_privacy_overview = cache
    return cache[department.id]
