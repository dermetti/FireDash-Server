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
from apps.outbound_mail.models import DepartmentRecipientDomain, DepartmentRecipientPolicy
from apps.outbound_mail.recipients import RegexpReplace, report_recipient_inventory
from apps.outbound_mail.services import _effective_recipient_policy, get_department_recipient_policy
from apps.personnel.models import Person
from apps.privacy.decisions import (
    current_individual_decisions,
    current_scope_block,
    scope_state_expression,
)
from apps.privacy.identities import _open_duplicate_reviews
from apps.privacy.models import (
    DeliveryState,
    EffectiveScopeConsent,
    IdentityReconciliation,
    InvitationState,
    OperationalCleanup,
    PrivacyDeclaration,
    PrivacyInvitation,
    PrivacyPolicy,
    PrivacySubject,
)
from apps.privacy.operational_need import suppressed_need
from apps.privacy.portal_versions import _latest_scope_metadata
from apps.privacy.reconciliation import _open_identity_cases
from apps.privacy.services import _read_policy
from apps.privacy.templatetags.privacy_display import privacy_label
from apps.privacy.types import ConsentEventKind, ConsentState, DataScope, DeclarationKind
from apps.reference_data.models import PhonebookEntry

OVERVIEW = "privacy-overview"
PAGE_SIZE = 100  # Personnel management convention.
OPERATIONAL = {
    DataScope.PERSONNEL: "personnel",
    DataScope.PHONEBOOK: "phonebook",
    DataScope.REPORT_RECIPIENT: "reports",
}
ATTENTION = {
    "individual": "Antwort offen · Individuelle Zwecke",
    "identity": "Offene Identitätszuordnungen",
    "duplicates": "Offene Prüfungen doppelter Datenschutzidentitäten",
    **{
        scope.value: f"Erwartete Einwilligung fehlt · {privacy_label(scope)}" for scope in DataScope
    },
}


INVITATION_LABELS = {
    "NOT_ADMITTED": "Nicht aufgenommen",
    "UNSENT": "Noch nicht eingeladen",
    "PENDING": "Vorgemerkt",
    "SENDING": "Im Versand",
    "SENT": "Versendet",
    "FAILED": "Fehlgeschlagen",
    "UNKNOWN": "Versand unklar",
    "UNBOUND": "Zugang nicht bestätigt",
    "REVOKED": "Zugang entzogen",
    "NO_EMAIL": "Keine E-Mail-Adresse hinterlegt",
}


METRICS = {
    "all": "Personen",
    "complete": "geantwortet",
    "open": "Antworten offen",
    "problem": "Versandprobleme",
}

ADMIN_STATUS = {
    "missing": "E-Mail fehlt",
    "never": "Nicht eingeladen",
    "pending": "Versand ausstehend",
    "waiting": "Antwort offen",
    "renew": "Erneute Antwort erforderlich",
    "answered": "Geantwortet",
    "problem": "Versandproblem",
    "neutral": "Nicht erforderlich",
}

SUMMARIES = {
    "full": ("Vollständig", "success"),
    "partial": ("Teilweise", "warning"),
    "declined": ("Abgelehnt", "danger"),
    "withdrawn": ("Widerrufen", "danger"),
    "none": ("Ohne Entscheidung", ""),
}


def decision_badge(kind, required):
    if kind == ConsentEventKind.CONSENT_GRANTED:
        return "Eingewilligt", "success"
    if kind == ConsentEventKind.CONSENT_DECLINED:
        return "Abgelehnt", "danger"
    if kind == ConsentEventKind.CONSENT_WITHDRAWN:
        return "Widerrufen", "danger"
    return ("Offen", "warning") if required else ("Nicht erforderlich", "secondary")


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
    label: str
    restriction: bool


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
    prerequisite: str
    status: str
    summary: str
    summary_color: str
    hint: str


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


def station_codes(own, homes, contacts) -> tuple[str, ...]:
    return tuple(dict.fromkeys(filter(None, (own, *(homes or ()), *(contacts or ())))))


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


def subject_station_fields(department, at):
    home = home_assignments(department, at)
    contacts = personal_contacts(department).filter(privacy_subject_id=OuterRef("pk"))
    return dict(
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
    )


class PrivacyOverview:
    def __init__(self, *, actor: User, department: Department) -> None:
        require_department_admin(actor, department)
        self.department = department
        self.at = timezone.now()

    @cached_property
    def publication(self):
        return _latest_scope_metadata(self.department.id, include_titles=True)

    @property
    def blocks(self):
        return self.publication.overview_blocks if self.publication else ()

    @cached_property
    def individual_blocks(self):
        return [block for block in self.blocks if not block["scopes"]]

    def individual_rows(self, subject, required):
        if not self.individual_blocks:
            return []
        answers = {}
        if subject:
            answers = dict(
                current_individual_decisions(self.individual_blocks)
                .filter(subject=subject)
                .values_list("definition_id", "event__kind")
            )
        return [
            (block["title"], *decision_badge(answers.get(UUID(block["definition_id"])), required))
            for block in self.individual_blocks
        ]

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
    def report_recipients(self):
        return report_recipient_inventory(self.department)

    def _row_cases(self, kind: RowKind):
        if kind == RowKind.SUBJECT:
            return self.identity_cases.filter(
                Q(subject_id=OuterRef("pk"))
                | Q(person__privacy_subject_id=OuterRef("pk"))
                | Q(phonebook_entry__privacy_subject_id=OuterRef("pk"))
            )
        field = "person_id" if kind == RowKind.PERSON else "phonebook_entry_id"
        return self.identity_cases.filter(**{field: OuterRef("pk")})

    def subject_stations(self):
        return subject_station_fields(self.department, self.at)

    def branch(self, kind: RowKind):
        department = self.department
        people = operational_people(department).filter(privacy_subject_id=OuterRef("pk"))
        contacts = personal_contacts(department).filter(privacy_subject_id=OuterRef("pk"))
        home = home_assignments(department, self.at)
        reviews = self.duplicate_reviews
        annotations: dict[str, Any] = {
            "row_kind": Value(kind.value),
            "in_personnel": Value(False),
            "in_phonebook": Value(False),
            "in_reports": Value(False),
            "report_candidate": Value(False),
            "report_blocked": Value(False),
            "has_case": Exists(self._row_cases(kind)),
            "has_duplicate": Value(False),
            "has_submission": Value(False),
            "individual_required": Value(False),
            "delivery_status": Value("UNSENT"),
            **{f"withdrawn_{scope.value}": Value(False) for scope in DataScope},
            **{f"state_{scope.value}": Value(ConsentState.UNDECIDED.value) for scope in DataScope},
        }
        individual_open: Any = Value(False)
        base: QuerySet[Any]
        annotations.update(no_need_personnel=Value(False), no_need_phonebook=Value(False))
        if kind == RowKind.SUBJECT:
            base = PrivacySubject.objects.filter(
                department=department, merged_into__isnull=True, closed_at__isnull=True
            )
            if self.policy.portal_enabled and self.individual_blocks:
                complete = (
                    current_individual_decisions(self.individual_blocks)
                    .filter(subject_id=OuterRef("pk"))
                    .values("subject_id")
                    .annotate(answered=Count("pk"))
                    .filter(answered=len(self.individual_blocks))
                )
                active = Q(
                    admitted_at__isnull=False,
                    access_revoked_at=None,
                    access_email_digest__isnull=False,
                )
                annotations["individual_required"] = active
                individual_open = active & ~Exists(complete)
            name, email = record_name(), F("email")
            annotations.update(
                has_submission=Exists(self._submissions()),
                delivery_status=Coalesce(
                    Subquery(
                        PrivacyInvitation.objects.filter(
                            department=department,
                            subject_id=OuterRef("pk"),
                            finished_at__isnull=True,
                            delivery__in=(DeliveryState.PENDING, DeliveryState.SENDING),
                        ).values("delivery")[:1]
                    ),
                    F("invitation_state"),
                ),
                **{
                    f"withdrawn_{scope.value}": Exists(
                        EffectiveScopeConsent.objects.filter(
                            subject_id=OuterRef("pk"),
                            scope=scope,
                            event__kind=ConsentEventKind.CONSENT_WITHDRAWN,
                        )
                    )
                    for scope in DataScope
                },
                no_need_personnel=suppressed_need(DataScope.PERSONNEL),
                no_need_phonebook=suppressed_need(DataScope.PHONEBOOK),
                in_personnel=Exists(people),
                in_phonebook=Exists(contacts),
                in_reports=Exists(
                    self.report_recipients[0].filter(privacy_subject_id=OuterRef("pk"))
                ),
                report_candidate=Exists(people.filter(incident_commander_eligible=True)),
                report_blocked=Exists(
                    self.report_recipients[1].filter(privacy_subject_id=OuterRef("pk"))
                ),
                **self.subject_stations(),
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
                in_reports=Exists(self.report_recipients[0].filter(pk=OuterRef("pk"))),
                report_blocked=Exists(self.report_recipients[1].filter(pk=OuterRef("pk"))),
                report_candidate=F("incident_commander_eligible"),
                own_station=Subquery(
                    home.filter(person_id=OuterRef("pk"))
                    .order_by("-valid_from", "id")
                    .values("station__short_code")[:1]
                ),
            )
        else:
            base = personal_contacts(department).filter(privacy_subject__isnull=True)
            name, email = record_name(), F("personal_email")
            annotations.update(
                in_phonebook=Value(True),
                own_station=F("station__short_code"),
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
                    When(
                        admitted_at__isnull=False,
                        access_email_digest__isnull=True,
                        then=Value("UNBOUND"),
                    ),
                    When(admitted_at__isnull=False, then=Value("")),
                )
            )
        return (
            base.alias(individual_open=individual_open)
            .annotate(
                **annotations,
                row_name=normalized_text(name),
                row_email=email,
                sort_name=Lower(
                    normalized_text(Coalesce(NullIf(name, Value("")), email, Value("")))
                ),
            )
            .annotate(
                invitation=Case(
                    *invitation, default=Value("NOT_ADMITTED"), output_field=CharField()
                )
            )
        )

    def _submissions(self):
        return PrivacyDeclaration.objects.filter(
            department=self.department,
            subject__department=self.department,
            kind=DeclarationKind.SUBMISSION,
        ).filter(Q(subject_id=OuterRef("pk")) | Q(subject__merged_into_id=OuterRef("pk")))

    def decision_flags(self, kind: RowKind):
        """Existence, not the number of scopes covered by a grant, determines the mix."""
        if kind != RowKind.SUBJECT:
            return dict(positive=Value(False), refusal=Value(False), withdrawal=Value(False))
        positive = Q()
        for scope in DataScope:
            positive |= Q(**{f"state_{scope.value}": ConsentState.GRANTED})
        # Negative scope projections survive replacement, just as in scope_state_expression.
        scopes = EffectiveScopeConsent.objects.filter(subject_id=OuterRef("pk"))
        refusal = Q(Exists(scopes.filter(event__kind=ConsentEventKind.CONSENT_DECLINED)))
        withdrawal = Q(Exists(scopes.filter(event__kind=ConsentEventKind.CONSENT_WITHDRAWN)))
        if self.individual_blocks:
            current = current_individual_decisions(self.individual_blocks).filter(
                subject_id=OuterRef("pk")
            )
            positive |= Q(Exists(current.filter(event__kind=ConsentEventKind.CONSENT_GRANTED)))
            refusal |= Q(Exists(current.filter(event__kind=ConsentEventKind.CONSENT_DECLINED)))
            withdrawal |= Q(Exists(current.filter(event__kind=ConsentEventKind.CONSENT_WITHDRAWN)))
        return dict(positive=positive, refusal=refusal, withdrawal=withdrawal)

    def delivery_problem(self, kind: RowKind):
        if kind != RowKind.SUBJECT:
            return Value(False)
        later = self._submissions().filter(recorded_at__gte=OuterRef("invitation_attempted_at"))
        return self.statuses["problem"] & (
            (Q(invitation_attempted_at__isnull=True) & ~self.statuses["complete"])
            | (Q(invitation_attempted_at__isnull=False) & ~Exists(later))
        )

    def _inventory(self, kind, filters):
        base = self._population(kind, filters).alias(
            **self.decision_flags(kind), relevant_failure=self.delivery_problem(kind)
        )
        unanswered = self.statuses["open"]
        return base.annotate(
            dispatch=Case(
                When(
                    delivery_status__in=(DeliveryState.PENDING, DeliveryState.SENDING),
                    then=Value("pending"),
                ),
                When(relevant_failure=True, then=Value("problem")),
            ),
            response_status=Case(
                When(
                    unanswered,
                    then=Case(
                        When(has_submission=True, then=Value("renew")),
                        When(invitation="NO_EMAIL", then=Value("missing")),
                        When(delivery_status=InvitationState.SENT, then=Value("waiting")),
                        default=Value("never"),
                    ),
                ),
                When(has_submission=True, then=Value("answered")),
                default=Value("neutral"),
            ),
            consent_summary=Case(
                When(
                    positive=True,
                    then=Case(
                        When(
                            Q(refusal=True) | Q(withdrawal=True) | unanswered, then=Value("partial")
                        ),
                        default=Value("full"),
                    ),
                ),
                When(refusal=True, then=Value("declined")),
                When(withdrawal=True, then=Value("withdrawn")),
                default=Value("none"),
            ),
        ).alias(admin_status=Coalesce("dispatch", "response_status"))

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

    def _population(self, kind: RowKind, filters: dict[str, Any]):
        base = self.branch(kind)
        if query := normalized_search(filters.get("q", "")):
            base = base.filter(self._search(kind, query))
        if station := filters.get("station"):
            base = base.filter(self._station(kind, station.id))
        return base

    def invitation_sources(self):
        """Stable representatives shared by address filtering and draft preparation."""
        people = (
            operational_people(self.department)
            .filter(privacy_subject_id=OuterRef("pk"))
            .order_by("pk")
        )
        contacts = (
            personal_contacts(self.department)
            .filter(privacy_subject_id=OuterRef("pk"))
            .order_by("pk")
        )
        return people, contacts

    def invitation_branch(self, kind, filters):
        """One confirmed identity or one independent operational record."""
        rows = self._population(kind, filters)
        if kind == RowKind.SUBJECT:
            rows = rows.filter(
                Q(invitation="")
                | (
                    Q(admitted_at=None, access_revoked_at=None)
                    & (Q(in_personnel=True) | Q(in_phonebook=True))
                )
            ).exclude(delivery_status__in=(DeliveryState.PENDING, DeliveryState.SENDING))
            if filters.get("answers") != "all":
                rows = rows.filter(self.statuses["open"])
        if origin := filters.get("origin"):
            rows = rows.filter(
                {
                    "person": Q(in_personnel=True),
                    "phonebook": Q(in_phonebook=True),
                    "subject": Q(in_personnel=False, in_phonebook=False),
                }[origin]
            )
        if value := filters.get("declared"):
            rows = rows.filter(has_submission=value == "yes")
        if value := filters.get("address"):
            if kind == RowKind.SUBJECT:
                people, contacts = self.invitation_sources()
                rows = rows.alias(
                    picker_email=Coalesce(
                        NullIf("row_email", Value("")),
                        Case(
                            When(in_personnel=True, then=Subquery(people.values("email")[:1])),
                            default=Subquery(contacts.values("personal_email")[:1]),
                            output_field=CharField(),
                        ),
                        Value(""),
                        output_field=CharField(),
                    )
                )
                absent = Q(picker_email="")
            else:
                absent = Q(row_email__isnull=True) | Q(row_email="")
            rows = rows.filter(absent if value == "no" else ~absent)
        return rows

    @cached_property
    def statuses(self) -> dict[str, Q]:
        unanswered = Q(pk__in=())
        if self.policy.portal_enabled:
            unanswered |= Q(individual_open=True)
            for scope in self.expected:
                unanswered |= self.missing(scope)
        return {
            "all": Q(),
            "declared": Q(has_submission=True),
            "open": unanswered,
            "complete": Q(has_submission=True) & ~unanswered,
            "problem": Q(delivery_status__in=(InvitationState.FAILED, InvitationState.UNKNOWN)),
            "unsent": Q(delivery_status=InvitationState.UNSENT),
            "action": unanswered | Q(has_case=True) | Q(has_duplicate=True),
        }

    def _decision(self, scope: DataScope, state: str) -> Q:
        missing = self.missing(scope) if self.policy.portal_enabled else Q(pk__in=())
        if state == "OPEN":
            return missing
        field = f"state_{scope.value}"
        if state in ("WITHDRAWN", "DECLINED"):
            return Q(
                **{field: ConsentState.DECLINED, f"withdrawn_{scope.value}": state == "WITHDRAWN"}
            )
        if state == ConsentState.UNDECIDED:
            relevant = Q(**{f"in_{OPERATIONAL[scope]}": True})
            if scope == DataScope.REPORT_RECIPIENT:
                relevant |= Q(report_candidate=True)
            return Q(**{field: state}) & relevant & ~missing
        return Q(**{field: state})

    def _criteria(self, filters: dict[str, Any]) -> Q:
        status = filters.get("status") or "all"
        if status == "problem":
            criteria = Q(relevant_failure=True)
        elif status in ADMIN_STATUS:
            criteria = Q(admin_status=status)
        else:
            criteria = self.statuses[status]
        if summary := filters.get("consent"):
            criteria &= Q(consent_summary=summary)
        if invitation := filters.get("invitation"):
            if invitation in {"NO_EMAIL", "REVOKED", "NOT_ADMITTED", "UNBOUND"}:
                criteria &= Q(invitation=invitation)
            else:
                criteria &= Q(delivery_status=invitation)
        if identity := filters.get("identity"):
            criteria &= {
                "review": Q(has_case=True) | Q(has_duplicate=True),
                "admitted": Q(invitation=""),
                "linked": Q(row_kind=RowKind.SUBJECT.value),
                "unlinked": ~Q(row_kind=RowKind.SUBJECT.value),
            }[identity]
        if attention := filters.get("attention"):
            conditions = {
                "individual": Q(individual_open=True),
                "identity": Q(has_case=True),
                "duplicates": Q(has_duplicate=True),
            }
            for transfer_scope in (DataScope.PERSONNEL, DataScope.PHONEBOOK):
                conditions[f"transfer_{transfer_scope}"] = (
                    self.prospective(transfer_scope)
                    & Q(**{f"no_need_{transfer_scope.lower()}": False})
                    & Q(has_case=False, has_duplicate=False)
                )
            criteria &= (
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
                same_scope = self._decision(current, state) if state else Q()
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
            criteria &= match
        return criteria

    @cached_property
    def recipients(self):
        return get_department_recipient_policy(department=self.department)

    def totals(self, filters: dict[str, Any]) -> dict[str, int]:
        # One aggregate row per disjoint branch, including the paginator count.
        metrics = {key: self._criteria({"status": key}) for key in METRICS}
        counts = {key: Count("pk", filter=condition) for key, condition in metrics.items()}
        criteria = self._criteria(filters)
        matching_metric = next((key for key in METRICS if metrics[key] == criteria), None)
        if not matching_metric:
            counts["hits"] = Count("pk", filter=criteria)
        # Fetch the domain policy once per branch aggregate for page-local hints.
        policy = DepartmentRecipientPolicy.objects.filter(department=self.department)
        domains = DepartmentRecipientDomain.objects.filter(policy__department=self.department)
        branches = [
            self._inventory(kind, filters)
            .order_by()
            .values("row_kind")
            .annotate(
                **counts,
                restricted=Exists(policy.filter(restriction_enabled=True)),
                domains=ArraySubquery(domains.values("domain")),
            )
            for kind in RowKind
        ]
        rows = list(branches[0].union(*branches[1:], all=True))
        if rows:
            self.recipients = _effective_recipient_policy(rows[0]["restricted"], rows[0]["domains"])
        totals = {key: sum(row[key] for row in rows) for key in counts}
        if matching_metric:
            totals["hits"] = totals[matching_metric]
        return totals

    def matching(self, filters):
        """One row per inventory identity, including both ends of open cases."""
        linked = Q(row_kind="subject") & (Q(in_personnel=True) | Q(in_phonebook=True))
        criteria = {
            "open": Q(has_case=True) | Q(has_duplicate=True),
            "identity": Q(has_case=True),
            "duplicates": Q(has_duplicate=True),
            "proposal": Q(proposal=True),
            "conflict": Q(conflict=True),
            "linked": linked,
            "unlinked": ~linked,
            "all": Q(),
        }
        branches = []
        for kind in RowKind:
            cases = self._row_cases(kind)
            if kind == RowKind.SUBJECT:
                contacts = personal_contacts(self.department).filter(
                    privacy_subject_id=OuterRef("pk")
                )
                phones: Any = Coalesce(
                    Subquery(
                        contacts.order_by()
                        .values("privacy_subject_id")
                        .annotate(n=Count("pk"))
                        .values("n")
                    ),
                    Value(0),
                )
            else:
                phones = Value(int(kind == RowKind.PHONEBOOK))
            branches.append(
                self._population(kind, filters)
                .annotate(
                    proposal=Exists(cases.filter(status="PROPOSED")),
                    conflict=Exists(cases.filter(status="CONFLICT")),
                    phones=phones,
                )
                .filter(criteria[filters.get("status") or "open"])
                .order_by()
                .values(
                    "id",
                    "row_kind",
                    "sort_name",
                    "row_name",
                    "own_station",
                    "home_stations",
                    "phone_stations",
                    "in_personnel",
                    "phones",
                    "proposal",
                    "conflict",
                    "has_duplicate",
                )
            )
        return branches[0].union(*branches[1:], all=True).order_by("sort_name", "row_kind", "id")

    def queryset(self, filters: dict[str, Any]):
        fields = (
            "id",
            "row_kind",
            "row_name",
            "row_email",
            "dispatch",
            "response_status",
            "consent_summary",
            "invitation",
            "delivery_status",
            *(f"withdrawn_{scope.value}" for scope in DataScope),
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
            *(f"state_{scope.value}" for scope in DataScope),
        )
        branches = [
            self._inventory(kind, filters)
            .filter(self._criteria(filters))
            .order_by()
            .values(*fields)
            for kind in RowKind
        ]
        # All branch identities are disjoint by (kind, UUID).
        return branches[0].union(*branches[1:], all=True).order_by("sort_name", "row_kind", "id")

    @cached_property
    def attention(self):
        from apps.portal.overview import AttentionItem

        url = reverse(OVERVIEW, args=(self.department.id,))
        matching = reverse("privacy-matching", args=(self.department.id,))
        counts = dict.fromkeys(ATTENTION, 0)
        if self.expected or (self.policy.portal_enabled and self.individual_blocks):
            for kind in RowKind:
                if not self.expected and kind != RowKind.SUBJECT:
                    continue
                totals = self.branch(kind).aggregate(
                    individual=Count("pk", filter=Q(individual_open=True)),
                    **{
                        scope.value: Count("pk", filter=self.missing(scope))
                        for scope in self.expected
                    },
                )
                counts["individual"] += totals["individual"]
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
                f"{matching if key in ('identity', 'duplicates') else url}?"
                f"{urlencode({'attention': key})}",
                "Prüffälle"
                if key in {"identity", "duplicates"}
                else "Aktive Portalmitglieder"
                if key == "individual"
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
                count = subject_rows.filter(
                    self._criteria({"attention": f"transfer_{scope}"})
                ).count()
                if count:
                    items.append(
                        AttentionItem(
                            "info",
                            count,
                            f"Übernahmebedarf prüfen · {privacy_label(scope)}",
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

    @staticmethod
    def row_heading(data):
        kind = RowKind(data["row_kind"])
        name = data["row_name"]
        if not name or "@" in name:
            prefix = {
                RowKind.SUBJECT: "Person",
                RowKind.PERSON: "Personal",
                RowKind.PHONEBOOK: "Telefonbuch",
            }[kind]
            name = f"{prefix} · {data['id'].hex[:8]}"
        return name, station_codes(
            data["own_station"], data["home_stations"], data["phone_stations"]
        )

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
                    else "Datensatz vorhanden"
                )
            elif scope == DataScope.REPORT_RECIPIENT:
                if data["report_blocked"]:
                    context = "Berichtsfunktion gesperrt"
                elif report_candidate:
                    context = "E-Mail für Berichtsempfang fehlt oder ist nicht zugelassen"
                else:
                    context = ""
            else:
                context = "Kein Datensatz"
            if missing:
                work.append(f"{privacy_label(scope)} · Erwartete Einwilligung fehlt")
            kind_event = None
            if state == ConsentState.GRANTED:
                kind_event = ConsentEventKind.CONSENT_GRANTED
            elif state == ConsentState.DECLINED:
                kind_event = (
                    ConsentEventKind.CONSENT_WITHDRAWN
                    if data[f"withdrawn_{scope.value}"]
                    else ConsentEventKind.CONSENT_DECLINED
                )
            label, color = decision_badge(kind_event, missing)
            restriction = (
                scope == DataScope.REPORT_RECIPIENT
                and not present
                and (report_candidate or data["report_blocked"])
            )
            if (
                state == ConsentState.UNDECIDED
                and not missing
                and (restriction or (present and scope in self.expected))
            ):
                label = "Keine Entscheidung"
            scopes.append(ScopeStatus(scope, state, color, context, label, restriction))
        if data["has_case"]:
            work.append("Identitätsprüfung erforderlich")
        if data["has_duplicate"]:
            work.append("Dublettenprüfung")
        kind = RowKind(data["row_kind"])
        name, stations = self.row_heading(data)
        response = data.get("response_status", "")
        status = data.get("dispatch") or response
        summary, color = SUMMARIES[data.get("consent_summary", "none")]
        hint = ""
        if data["invitation"] in ("REVOKED", "UNBOUND"):
            hint = INVITATION_LABELS[data["invitation"]]
        elif data["invitation"] == "NO_EMAIL" and status not in ("missing", "neutral"):
            hint = ADMIN_STATUS["missing"]
        elif (
            status
            and self.policy.portal_enabled
            and data["row_email"]
            and not self.recipients.allows(data["row_email"])
        ):
            hint = "E-Mail-Adresse nicht zugelassen"
        if data.get("dispatch") and response in ("renew", "answered"):
            hint = " · ".join(filter(None, (ADMIN_STATUS[response], hint)))
        if status == "problem" and data["delivery_status"] == InvitationState.UNKNOWN:
            hint = " · ".join(filter(None, ("Versand unklar", hint)))
        return OverviewRow(
            kind,
            data["id"],
            reverse("privacy-detail", args=(self.department.id, kind, data["id"])),
            name,
            data["row_email"] or "",
            stations,
            tuple(scopes),
            tuple(work),
            INVITATION_LABELS[data["delivery_status"]],
            INVITATION_LABELS.get(data["invitation"], ""),
            ADMIN_STATUS.get(status, ""),
            summary if color else "—",
            color,
            hint,
        )


def overview_for_request(request, department: Department) -> PrivacyOverview:
    cache: dict[UUID, PrivacyOverview] = getattr(request, "_firedash_privacy_overview", {})
    if department.id not in cache:
        from apps.portal.operational_safety import request_safety_scope

        inventory = PrivacyOverview(actor=request.user, department=department)
        # The shell already joined the policy. Only reuse it for the same tenant,
        # after the inventory has independently checked persisted authorization.
        scope = request_safety_scope(request)
        if scope and scope.department == department and scope.station is None:
            inventory.policy = getattr(scope.department, "privacy_policy", None) or PrivacyPolicy(
                department=department
            )
        cache[department.id] = inventory
        request._firedash_privacy_overview = cache
    return cache[department.id]
