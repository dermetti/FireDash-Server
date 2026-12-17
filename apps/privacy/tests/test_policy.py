# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from time import time
from unittest.mock import patch

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connections, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.authorization.services import require_department_admin
from apps.organizations.models import Department, Station
from apps.outbound_mail.models import DepartmentRecipientPolicy, TabletReportDeliveryRequest
from apps.personnel.models import Person
from apps.privacy.models import PrivacyPolicy
from apps.privacy.services import get_privacy_policy, update_privacy_policy
from apps.privacy.types import ConsentState, DataScope
from apps.publications.models import DatasetPublication, PublicationJob
from apps.reference_data.models import PhonebookEntry

pytestmark = pytest.mark.django_db

AUDIT_ACTION = "privacy.department_policy_changed"
PORTAL_VALUES = {
    "action": "portal-settings",
    "portal_url": "https://portal.example.test/members",
    "portal_email_domains": "members.example.test",
}


@pytest.fixture
def scope(db):
    actor = User.objects.create_user("privacy-admin@example.test", "Privacy Administrator")
    department = Department.objects.create(
        name="Privacy Department", short_code="PRV", created_by=actor
    )
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    return actor, department


def _url(department):
    return reverse("portal-department-privacy", args=(department.id,))


def _reauth(client):
    session = client.session
    session["recent_reauthentication_at"] = time()
    session.save()


def test_defaults_for_existing_and_new_departments_are_read_only(client, scope):
    actor, department = scope
    client.force_login(actor)
    assert DataScope.values == ["PERSONNEL", "PHONEBOOK", "REPORT_RECIPIENT"]
    assert ConsentState.values == ["UNDECIDED", "GRANTED", "DECLINED"]
    response = client.get(_url(department))
    assert response.status_code == 200
    html = response.content.decode()
    assert "Das Datenschutzportal ist derzeit deaktiviert." in html
    assert reverse("portal-department-outbound-email", args=(department.id,)) in html
    assert "portal_email_domains" not in html and "portal_url" not in html
    assert "confirm_shorter_retention" not in html
    assert not any(response.context["consent_form"].initial.values())
    policy = get_privacy_policy(actor=actor, department=department)
    assert policy.pk is None
    assert not policy.portal_enabled
    assert policy.expected_consent_scopes == ()
    assert policy.portal_email_domains == []
    assert policy.portal_url == ""

    second_admin = User.objects.create_user("second-privacy@example.test", "Second Administrator")
    new_department = Department.objects.create(
        name="New Privacy", short_code="NEW", created_by=actor
    )
    DepartmentMembership.objects.create(
        user=second_admin, department=new_department, created_by=actor
    )
    second = get_privacy_policy(actor=second_admin, department=new_department)
    assert second.pk is None
    assert not second.portal_enabled
    assert second.expected_consent_scopes == ()
    assert not PrivacyPolicy.objects.exists()
    assert not AuditEvent.objects.filter(action=AUDIT_ACTION).exists()


def test_policy_uniqueness_and_disabled_default(scope):
    actor, department = scope
    policy = PrivacyPolicy.objects.create(department=department, updated_by=actor)
    with pytest.raises(IntegrityError), transaction.atomic():
        PrivacyPolicy.objects.create(department=department, updated_by=actor)
    assert not policy.portal_enabled


def test_retired_portal_settings_cannot_change_consent_or_mail(client, scope):
    actor, department = scope
    client.force_login(actor)
    _reauth(client)
    url = _url(department)
    person = Person.objects.create(department=department, first_name="Alex", last_name="Example")
    phone = PhonebookEntry.objects.create(
        department=department, organization_unit="Office", phone_number="123"
    )
    unaffected = (
        Person,
        PhonebookEntry,
        DepartmentRecipientPolicy,
        TabletReportDeliveryRequest,
        DatasetPublication,
        PublicationJob,
    )
    counts = [model.objects.count() for model in unaffected]

    assert client.post(url, PORTAL_VALUES).status_code == 403
    assert not PrivacyPolicy.objects.exists()
    assert (
        client.post(
            url,
            {
                "action": "consent-expectations",
                "expect_personnel_consent": "on",
                "expect_report_recipient_consent": "on",
                "portal_url": "https://ignored.example.test",
            },
        ).url
        == url
    )

    summary = client.get(reverse("portal-department-settings", args=(department.id,)))
    policy = summary.context["privacy_policy"]
    assert policy.portal_url == ""
    assert policy.portal_email_domains == []
    assert policy.expected_consent_scopes == (DataScope.PERSONNEL, DataScope.REPORT_RECIPIENT)
    assert not policy.portal_enabled
    assert policy.updated_by_id == actor.id
    assert policy.created_at <= policy.updated_at
    assert (
        client.post(url, {"action": "consent-expectations", "expect_phonebook_consent": "on"}).url
        == url
    )
    assert get_privacy_policy(actor=actor, department=department).expected_consent_scopes == (
        DataScope.PHONEBOOK,
    )

    assert [model.objects.count() for model in unaffected] == counts
    assert Person.objects.get(pk=person.pk).updated_at == person.updated_at
    assert PhonebookEntry.objects.get(pk=phone.pk).updated_at == phone.updated_at
    events = AuditEvent.objects.filter(action=AUDIT_ACTION, department=department).order_by(
        "timestamp"
    )
    assert events.count() == 2
    assert events[0].actor_user_id == actor.id
    assert events[0].target_uuid == department.id
    assert events[0].metadata == {
        "expect_personnel_consent_changed": True,
        "expect_report_recipient_consent_changed": True,
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("portal_url", "http://portal.example.test"),
        ("portal_url", "//portal.example.test"),
        ("portal_url", "https://user@portal.example.test/path"),
        ("portal_url", "https://portal.example.test/path?query=value"),
        ("portal_url", "https://portal.example.test/path#fragment"),
        ("portal_url", "https://portal.example.test:65536/path"),
        ("portal_url", "https://portal.example.test/path%0a"),
        ("portal_email_domains", "*.example.test"),
        ("portal_email_domains", "@example.test"),
        ("portal_email_domains", "user@example.test"),
        ("portal_email_domains", "example.test."),
        ("portal_email_domains", "127.0.0.1"),
    ],
)
def test_removed_draft_action_is_rejected(client, scope, field, value):
    actor, department = scope
    client.force_login(actor)
    _reauth(client)
    response = client.post(_url(department), {**PORTAL_VALUES, field: value})
    assert response.status_code == 403
    assert not PrivacyPolicy.objects.exists()
    assert not AuditEvent.objects.filter(action=AUDIT_ACTION).exists()


def test_activation_attempt_rejected_in_any_form_and_the_service(client, scope):
    actor, department = scope
    client.force_login(actor)
    _reauth(client)
    with pytest.raises(ValidationError):
        update_privacy_policy(actor=actor, department=department, portal_enabled=True)
    for action in ("portal-settings", "consent-expectations", "personnel-retention"):
        response = client.post(
            _url(department),
            {**PORTAL_VALUES, "action": action, "portal_enabled": "on", "retention_days": "40"},
        )
        assert response.status_code == 400
    assert not PrivacyPolicy.objects.exists()
    assert not AuditEvent.objects.filter(action=AUDIT_ACTION).exists()


@pytest.mark.parametrize(
    ("role", "status"),
    [
        ("anonymous", 302),
        ("inactive", 302),
        ("station", 403),
        ("system", 403),
        ("foreign", 404),
        ("suspended", 404),
        ("revoked", 404),
    ],
)
def test_persisted_department_scope_is_required_for_get_post_and_service(
    client, scope, role, status
):
    owner, department = scope
    actor: User | AnonymousUser
    if role == "anonymous":
        actor = AnonymousUser()
    else:
        actor = User.objects.create_user("privacy-reader@example.test", "Privacy Reader")
        if role == "station":
            station = Station.objects.create(department=department, name="Station", short_code="ST")
            StationAdminAssignment.objects.create(user=actor, station=station, created_by=owner)
        elif role == "system":
            SystemRole.objects.create(user=actor)
        else:
            assigned_department = department
            if role == "foreign":
                assigned_department = Department.objects.create(
                    name="Foreign Department", short_code="FOR", created_by=owner
                )
            membership = DepartmentMembership.objects.create(
                user=actor, department=assigned_department, created_by=owner
            )
            if role == "suspended":
                membership.status = membership.Status.SUSPENDED
                membership.save(update_fields=("status",))
            if role == "revoked":
                membership.status = membership.Status.REVOKED
                membership.revoked_at = timezone.now()
                membership.revoked_by = owner
                membership.save(update_fields=("status", "revoked_at", "revoked_by"))
        client.force_login(actor)
        _reauth(client)
        if role == "inactive":
            # Keep the caller’s in-memory user active, so the service must consult the DB.
            User.objects.filter(pk=actor.pk).update(is_active=False)
    update_privacy_policy(actor=owner, department=department, expect_personnel_consent=True)
    assert client.get(_url(department)).status_code == status
    assert client.post(_url(department), PORTAL_VALUES).status_code == status
    assert client.post(_url(department), {"action": "portal-activate"}).status_code == status
    from apps.privacy.activation import set_portal_activation

    if isinstance(actor, User):
        with pytest.raises(PermissionDenied):
            set_portal_activation(actor=actor, department=department, enabled=True)
    with pytest.raises(PermissionDenied):
        get_privacy_policy(actor=actor, department=department)
    with pytest.raises(PermissionDenied):
        update_privacy_policy(actor=actor, department=department, expect_phonebook_consent=True)
    assert AuditEvent.objects.filter(action=AUDIT_ACTION).count() == 1
    assert not PrivacyPolicy.objects.get(department=department).expect_phonebook_consent


@pytest.mark.parametrize(
    "values",
    [
        {"action": "consent-expectations", "expect_personnel_consent": "on"},
        {"action": "retention", "closed_evidence_retention_years": "4"},
    ],
)
def test_saves_require_csrf_and_recent_reauthentication(scope, values):
    actor, department = scope
    client = Client(enforce_csrf_checks=True)
    client.force_login(actor)
    url = _url(department)
    assert client.get(url).status_code == 200
    assert client.post(url, values).status_code == 403
    csrf = client.cookies["csrftoken"].value
    blocked = client.post(url, values, HTTP_X_CSRFTOKEN=csrf)
    assert blocked["Location"].startswith(reverse("accounts-reauthenticate"))
    assert client.session["pending_reauth"]["return_url"] == url
    assert not PrivacyPolicy.objects.exists()
    _reauth(client)
    assert client.post(url, values, HTTP_X_CSRFTOKEN=csrf)["Location"] == url


def test_audit_failure_rolls_back_first_write_and_existing_policy_updates(scope):
    actor, department = scope
    with (
        patch("apps.privacy.services.record_event", side_effect=RuntimeError("audit failure")),
        pytest.raises(RuntimeError, match="audit failure"),
    ):
        update_privacy_policy(actor=actor, department=department, expect_personnel_consent=True)
    assert not PrivacyPolicy.objects.exists()

    policy = update_privacy_policy(
        actor=actor, department=department, expect_phonebook_consent=True
    )
    with (
        patch("apps.privacy.services.record_event", side_effect=RuntimeError("audit failure")),
        pytest.raises(RuntimeError, match="audit failure"),
    ):
        update_privacy_policy(actor=actor, department=department, expect_phonebook_consent=False)
    assert get_privacy_policy(actor=actor, department=department).expected_consent_scopes == (
        DataScope.PHONEBOOK,
    )
    same = update_privacy_policy(actor=actor, department=department, expect_phonebook_consent=True)
    assert same.updated_at == policy.updated_at
    assert AuditEvent.objects.filter(action=AUDIT_ACTION).count() == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_first_writes_preserve_both_independent_updates(scope):
    actor, department = scope
    ready = Barrier(2, timeout=10)

    def update(**values):
        try:
            ready.wait()
            update_privacy_policy(actor=actor, department=department, **values)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        retention = pool.submit(update, closed_evidence_retention_years=5)
        consent = pool.submit(update, expect_report_recipient_consent=True)
        retention.result(timeout=15)
        consent.result(timeout=15)

    policy = PrivacyPolicy.objects.get(department=department)
    assert policy.closed_evidence_retention_years == 5
    assert policy.expected_consent_scopes == (DataScope.REPORT_RECIPIENT,)
    assert AuditEvent.objects.filter(action=AUDIT_ACTION).count() == 2


@pytest.mark.django_db(transaction=True)
def test_write_rechecks_authorization_after_acquiring_the_department_lock(scope):
    actor, department = scope
    initially_authorized = Event()

    def check_authority(user, target):
        require_department_admin(user, target)
        initially_authorized.set()

    def update():
        try:
            update_privacy_policy(actor=actor, department=department, expect_phonebook_consent=True)
        finally:
            connections.close_all()

    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        patch("apps.privacy.services.require_department_admin", side_effect=check_authority),
    ):
        with transaction.atomic():
            Department.objects.select_for_update().get(pk=department.pk)
            write = pool.submit(update)
            assert initially_authorized.wait(timeout=10)
            DepartmentMembership.objects.filter(user=actor, department=department).update(
                status=DepartmentMembership.Status.SUSPENDED
            )

        with pytest.raises(PermissionDenied):
            write.result(timeout=15)

    assert not PrivacyPolicy.objects.exists()
    assert not AuditEvent.objects.filter(action=AUDIT_ACTION).exists()


def test_personnel_retention_settings_are_removed(client, scope):
    actor, department = scope
    client.force_login(actor)
    assert (
        client.post(
            _url(department), {"action": "personnel-retention", "retention_days": "42"}
        ).status_code
        == 403
    )
    assert b"retention_days" not in client.get(_url(department)).content


def test_closed_evidence_settings_validate_and_require_confirmation(client, scope):
    actor, department = scope
    client.force_login(actor)
    assert (
        client.get(_url(department))
        .context["retention_form"]
        .initial["closed_evidence_retention_years"]
        == 3
    )
    _reauth(client)
    data = {"action": "retention", "closed_evidence_retention_years": "0"}
    response = client.post(_url(department), data)
    assert "closed_evidence_retention_years" in response.context["retention_form"].errors
    data["closed_evidence_retention_years"] = "2"
    response = client.post(_url(department), data)
    preview = response.context["preview"]
    assert preview.count == 0
    assert "Abbrechen" in response.content.decode()
    assert client.get(_url(department)).status_code == 200
    assert not PrivacyPolicy.objects.exists()
    data["retention_token"] = preview.token + "x"
    assert client.post(_url(department), data).context["retention_form"].non_field_errors()
    assert not PrivacyPolicy.objects.exists()
    data["retention_token"] = preview.token
    assert client.post(_url(department), data).status_code == 302
    policy = PrivacyPolicy.objects.get(department=department)
    assert policy.closed_evidence_retention_years == 2 and not policy.portal_enabled
    assert AuditEvent.objects.get(action=AUDIT_ACTION).metadata == {
        "closed_evidence_retention_years_changed": True
    }
    outsider = User.objects.create_user("outsider-retention@example.test", "Outsider")
    client.force_login(outsider)
    assert client.post(_url(department), data).status_code in (403, 404)


def test_retention_confirmation_binding_and_noop(scope):
    from apps.privacy.services import RetentionConfirmationRequired

    actor, department = scope
    other = Department.objects.create(name="Other", short_code="OTH", created_by=actor)
    second = User.objects.create_user("second@example.test", "Second")
    DepartmentMembership.objects.create(user=second, department=department, created_by=actor)

    def save(years, token=None, user=actor, dep=department):
        return update_privacy_policy(
            actor=user, department=dep, closed_evidence_retention_years=years, retention_token=token
        )

    save(3)
    assert not PrivacyPolicy.objects.exists()
    with pytest.raises(RetentionConfirmationRequired) as preview:
        save(2)
    token = preview.value.token
    with pytest.raises(ValidationError):
        save(2, token, user=second)
    with transaction.atomic():
        DepartmentMembership.objects.filter(user=actor).update(
            status=DepartmentMembership.Status.SUSPENDED
        )
        DepartmentMembership.objects.create(user=actor, department=other, created_by=actor)
        with pytest.raises(ValidationError):
            save(2, token, dep=other)
        transaction.set_rollback(True)
    with pytest.raises(ValidationError):
        save(1, token)
    with (
        patch("django.core.signing.time.time", return_value=time() + 601),
        pytest.raises(ValidationError),
    ):
        save(2, token)
    assert not PrivacyPolicy.objects.exists()
    save(5)
    save(5)
    with pytest.raises(ValidationError):
        save(2, token)
    assert PrivacyPolicy.objects.get().closed_evidence_retention_years == 5
    assert AuditEvent.objects.filter(action=AUDIT_ACTION).count() == 1


def test_legacy_warning_and_authoritative_domains(client, scope, django_assert_num_queries):
    from apps.outbound_mail.models import DepartmentRecipientDomain
    from apps.outbound_mail.services import (
        get_department_recipient_policy,
        set_department_recipient_policy,
    )
    from apps.privacy.access import canonical_portal_url
    from apps.privacy.admission import official_email

    actor, department = scope
    client.force_login(actor)
    legacy = PrivacyPolicy.objects.create(
        department=department,
        updated_by=actor,
        portal_url="https://old.example.test",
        portal_email_domains=["legacy.test"],
    )
    page = client.get(_url(department))
    assert page.context["domain_conflict"]
    assert "früheren Domainbeschränkungen" in page.content.decode()
    assert canonical_portal_url(department.id) in page.content.decode()
    assert "https://old.example.test" not in page.content.decode()
    assert not DepartmentRecipientPolicy.objects.exists()
    other = Department.objects.create(name="Other", short_code="OTH", created_by=actor)
    assert canonical_portal_url(other.id) != canonical_portal_url(department.id)
    assert (
        official_email("a@other.test", get_department_recipient_policy(department=department))
        == "a@other.test"
    )
    set_department_recipient_policy(
        actor=actor, department=department, restriction_enabled=False, approved_domains=[]
    )
    assert (
        official_email("a@other.test", get_department_recipient_policy(department=department))
        == "a@other.test"
    )
    saved = set_department_recipient_policy(
        actor=actor,
        department=department,
        restriction_enabled=True,
        approved_domains=["EXAMPLE.org", "xn--bcher-kva.test"],
    )
    with django_assert_num_queries(1):
        state = get_department_recipient_policy(department=department)
        assert official_email("a@EXAMPLE.ORG", state) == "a@example.org"
        assert official_email("a@BÜCHER.test", state) == "a@xn--bcher-kva.test"
        for domain in [
            "sub.example.org",
            "other-example.org",
            "example.org.invalid",
            "legacy.test",
        ]:
            with pytest.raises(ValidationError):
                official_email(f"a@{domain}", state)
    assert get_department_recipient_policy(department=other).allows("a@legacy.test")
    legacy.refresh_from_db()
    assert legacy.portal_email_domains == ["legacy.test"] and not legacy.portal_enabled
    PrivacyPolicy.objects.filter(pk=legacy.pk).update(portal_url="invalid historical value")
    update_privacy_policy(actor=actor, department=department, expect_personnel_consent=True)
    legacy.refresh_from_db()
    assert legacy.portal_url == "invalid historical value"
    assert legacy.portal_email_domains == ["legacy.test"]
    DepartmentRecipientDomain.objects.create(policy=saved, domain="*.test")
    assert not get_department_recipient_policy(department=department).allows("a@example.org")
    saved.approved_domains.all().delete()
    assert not get_department_recipient_policy(department=department).allows("a@example.org")
