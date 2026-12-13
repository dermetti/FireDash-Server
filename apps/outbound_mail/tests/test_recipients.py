# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import pytest

from apps.accounts.models import User
from apps.authorization.models import DepartmentMembership
from apps.organizations.models import Department
from apps.outbound_mail.recipients import ReportRecipientError, resolve_report_recipient
from apps.outbound_mail.services import set_department_recipient_policy
from apps.personnel.models import Person


@pytest.fixture
def report_scope(db):
    admin = User.objects.create_user(email="admin@example.test", display_name="Admin")
    department = Department.objects.create(name="Department", short_code="dep", created_by=admin)
    other_department = Department.objects.create(name="Other", short_code="other", created_by=admin)
    DepartmentMembership.objects.create(user=admin, department=department, created_by=admin)
    person = Person.objects.create(
        department=department,
        display_name="Commander",
        incident_commander_eligible=True,
        email="commander@example.test",
    )
    return admin, department, other_department, person


def test_recipient_policy_resolves_only_current_eligible_scoped_personnel(report_scope):
    _admin, department, other_department, person = report_scope
    admitted = resolve_report_recipient(department=department, recipient_personnel_id=person.id)
    assert admitted.personnel_id == person.id
    assert admitted.email == "commander@example.test"
    foreign = Person.objects.create(
        department=other_department,
        display_name="Other commander",
        incident_commander_eligible=True,
        email="other@example.test",
    )
    for personnel_id in (foreign.id, person.id):
        if personnel_id == person.id:
            person.incident_commander_eligible = False
            person.save(update_fields=("incident_commander_eligible",))
        with pytest.raises(ReportRecipientError) as error:
            resolve_report_recipient(
                department=department,
                recipient_personnel_id=personnel_id,
            )
        assert error.value.code == "recipient_not_authorized"


def test_recipient_policy_uses_persisted_email_and_exact_domain_policy(report_scope):
    admin, department, _other_department, person = report_scope
    set_department_recipient_policy(
        actor=admin,
        department=department,
        restriction_enabled=True,
        approved_domains=["example.test"],
    )
    assert (
        resolve_report_recipient(department=department, recipient_personnel_id=person.id).email
        == "commander@example.test"
    )
    person.email = "commander@sub.example.test"
    person.save(update_fields=("email",))
    with pytest.raises(ReportRecipientError) as error:
        resolve_report_recipient(department=department, recipient_personnel_id=person.id)
    assert error.value.code == "recipient_domain_not_allowed"


@pytest.mark.parametrize(
    "mutation,code",
    [
        ({"lifecycle_status": Person.LifecycleStatus.REMOVED}, "recipient_not_authorized"),
        ({"incident_commander_eligible": False}, "recipient_not_authorized"),
        ({"email": ""}, "recipient_email_unavailable"),
        ({"email": "private invalid email"}, "recipient_email_unavailable"),
    ],
)
def test_recipient_policy_fails_closed_on_fresh_persisted_state(report_scope, mutation, code):
    _, department, _, person = report_scope
    admitted = resolve_report_recipient(department=department, recipient_personnel_id=person.pk)
    assert person.email not in f"{admitted!r} {admitted!s}"
    if mutation.get("lifecycle_status") == Person.LifecycleStatus.REMOVED:
        mutation = {
            **mutation,
            "active": False,
            "first_name": None,
            "last_name": None,
            "personnel_number": None,
            "email": None,
            "display_name": "",
            "incident_commander_eligible": False,
        }
    Person.objects.filter(pk=person.pk).update(**mutation)
    with pytest.raises(ReportRecipientError) as error:
        resolve_report_recipient(department=department, recipient_personnel_id=person.pk)
    assert error.value.code == code
    assert "private" not in str(error.value)


def test_recipient_policy_is_observational(report_scope):
    from apps.audit.models import AuditEvent

    _, department, _, person = report_scope
    before = AuditEvent.objects.count()
    resolve_report_recipient(department=department, recipient_personnel_id=person.pk)
    assert AuditEvent.objects.count() == before


def test_recipient_inventory_and_overview_share_conflict_and_pending_rules(report_scope):
    from django.utils import timezone

    from apps.outbound_mail.recipients import authorized_report_recipient_records
    from apps.privacy.models import IdentityReconciliation, OperationalCleanup, PrivacySubject
    from apps.privacy.overview import PrivacyOverview, RowKind
    from apps.privacy.tests.test_consent_engine import (
        DECLINED,
        PERSONNEL,
        _publish,
        _submit,
        _version,
    )
    from apps.privacy.types import DataScope

    actor, department, other_department, allowed = report_scope
    subject = PrivacySubject.objects.create(
        department=department,
        email="privacy@example.test",
        first_name="Confirmed",
        last_name="Name",
    )
    pending_subject = PrivacySubject.objects.create(
        department=department, email="pending@example.test"
    )
    tenant = actor, department, subject
    purpose = _version(tenant, PERSONNEL)
    version = _publish(tenant, purpose)

    def commander(email, **fields):
        return Person.objects.create(
            department=department, email=email, incident_commander_eligible=True, **fields
        )

    conflict = commander("corrected@example.test")
    IdentityReconciliation.objects.create(
        department=department,
        person=conflict,
        subject=subject,
        status=IdentityReconciliation.Status.CONFLICT,
        basis=IdentityReconciliation.Basis.EMAIL,
        conflict=IdentityReconciliation.Conflict.IDENTITY_CHANGED,
        identity_fingerprint="e" * 64,
    )
    linked = commander("privacy@example.test", privacy_subject=subject)
    plausible = commander("possible@example.test", first_name="Confirmed", last_name="Name")
    pending_target = commander("cleanup-target@example.test")
    pending_family = commander("pending@example.test", privacy_subject=pending_subject)
    OperationalCleanup.objects.create(
        subject=pending_subject,
        scope=DataScope.REPORT_RECIPIENT,
        target_id=pending_target.pk,
        target_created_at=pending_target.created_at,
        retry_at=timezone.now(),
    )
    unrelated = commander("unrelated@example.test")
    OperationalCleanup.objects.create(
        subject=pending_subject,
        scope=DataScope.PHONEBOOK,
        target_id=unrelated.pk,
        target_created_at=unrelated.created_at,
        retry_at=timezone.now(),
    )
    foreign = Person.objects.create(
        department=other_department, email=conflict.email, incident_commander_eligible=True
    )
    _submit(tenant, version, {purpose.definition_id: DECLINED})
    for person in (conflict, linked, plausible, pending_target, pending_family, foreign):
        with pytest.raises(ReportRecipientError, match="recipient_not_authorized"):
            resolve_report_recipient(department=department, recipient_personnel_id=person.pk)
    assert set(authorized_report_recipient_records(department).values_list("pk", flat=True)) == {
        allowed.pk,
        unrelated.pk,
    }
    assert (
        resolve_report_recipient(
            department=other_department, recipient_personnel_id=foreign.pk
        ).personnel_id
        == foreign.pk
    )

    overview = PrivacyOverview(actor=actor, department=department)
    assert {
        row["id"]
        for row in overview.queryset({"presence": "present", "scope": DataScope.REPORT_RECIPIENT})
    } == {allowed.pk, unrelated.pk}
    assert overview.branch(RowKind.PERSON).values("report_blocked").get(pk=conflict.pk) == {
        "report_blocked": True,
    }


def test_targeted_recipient_gate_avoids_loading_unrelated_operational_inventory(report_scope):
    from statistics import median
    from time import perf_counter

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.privacy.models import PrivacySubject
    from apps.privacy.operations import OperationalConsent
    from apps.reference_data.models import PhonebookEntry

    _, department, _, person = report_scope
    PrivacySubject.objects.create(department=department, email=person.email)
    PrivacySubject.objects.bulk_create(
        [PrivacySubject(department=department, email=f"member{i}@example.test") for i in range(249)]
    )
    Person.objects.bulk_create(
        [
            Person(department=department, email=f"staff{i}@example.test", first_name=f"Staff {i}")
            for i in range(750)
        ]
    )
    PhonebookEntry.objects.bulk_create(
        [
            PhonebookEntry(
                department=department,
                first_name=f"Contact {i}",
                last_name="Name",
                phone_number=f"+492211{i:04}",
            )
            for i in range(750)
        ]
    )

    def brief_measurement(people):
        durations = []
        for _ in range(7):
            started = perf_counter()
            with CaptureQueriesContext(connection) as queries:
                gate = OperationalConsent(department, report_people=people)
                assert gate.commander_allowed(person)
            durations.append(perf_counter() - started)
        assert gate.inventory is not None
        return len(queries), len(gate.inventory.records), median(durations) * 1000

    full = brief_measurement(None)
    targeted = brief_measurement([person])
    assert full[1] == 1501 and targeted[1] == 1
    assert targeted[0] < full[0]
    print(
        f"Recipient consent gate, full vs targeted: {full[0]} vs {targeted[0]} queries, "
        f"{full[1]} vs {targeted[1]} records, {full[2]:.1f} vs {targeted[2]:.1f} ms median"
    )
