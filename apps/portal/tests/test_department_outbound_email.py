# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import base64
import json
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.application_secrets.crypto import ApplicationSecretError
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, SystemRole
from apps.authorization.services import grant_system_managed_mail_eligibility
from apps.organizations.models import Department
from apps.outbound_mail.models import DepartmentMailConfiguration, DepartmentRecipientPolicy
from apps.outbound_mail.runtime import ProviderUnavailableError
from apps.outbound_mail.services import (
    configure_brevo,
    get_department_mail_configuration,
    get_department_recipient_policy,
    is_department_recipient_allowed,
    replace_brevo_api_key,
    set_delivery_mode,
    verify_system_mail_configuration,
)


@pytest.fixture
def scope(db):
    system = User.objects.create_user("system@example.test", "System", "safe-password")
    SystemRole.objects.create(user=system)
    department = Department.objects.create(name="Own", short_code="OWN", created_by=system)
    other = Department.objects.create(name="Other", short_code="OTH", created_by=system)
    admin = User.objects.create_user("department@example.test", "Department", "safe-password")
    DepartmentMembership.objects.create(user=admin, department=department, created_by=system)
    return system, admin, department, other


@pytest.fixture
def secret_settings(tmp_path):
    keyring = tmp_path / "keyring"
    keyring.write_text(json.dumps({"keys": {"1": base64.b64encode(b"a" * 32).decode()}}))
    with override_settings(
        APPLICATION_SECRET_KEK_CREDENTIAL_PATH=keyring, APPLICATION_SECRET_KEK_VERSION="1"
    ):
        yield


def _reauth(client):
    session = client.session
    session["recent_reauthentication_at"] = timezone.now().timestamp()
    session.save()


def _url(department):
    return reverse("portal-department-outbound-email", args=(department.id,))


def _smtp_payload(**changes):
    payload = {
        "action": "email-settings",
        "delivery_mode": "CUSTOM_SMTP",
        "host": "smtp.example.test",
        "port": 587,
        "tls_mode": "STARTTLS",
        "sender_name": "Own",
        "sender_email": "sender@example.test",
        "username": "user",
        "password": "write-only-secret",
        "approved_domains": "example.test",
    }
    payload.update(changes)
    return payload


@pytest.mark.django_db
def test_dedicated_email_workflow_requires_department_scope_and_reauth(client, scope):
    system, admin, department, other = scope
    client.force_login(admin)
    url = _url(department)
    page = client.get(url)
    assert page.status_code == 200
    assert "reset_damaged_restriction" not in page.content.decode()
    assert "Zulässige E-Mail-Domains" in page.content.decode()
    assert "Subdomains müssen separat" in page.content.decode()
    assert client.get(_url(other)).status_code == 404
    assert client.post(_url(other), _smtp_payload()).status_code == 404
    settings_url = reverse("portal-department-settings", args=(department.id,))
    assert client.post(settings_url, _smtp_payload()).status_code == 403
    assert client.post(url, _smtp_payload()).status_code == 302
    assert client.session["pending_reauth"]["return_url"] == url
    assert not DepartmentMailConfiguration.objects.exists()
    client.force_login(system)
    assert client.get(url).status_code == 403
    assert client.post(url, _smtp_payload()).status_code == 403


@pytest.mark.django_db
def test_one_apply_preserves_blank_password_sets_domains_and_verifies(
    client, scope, secret_settings
):
    _system, admin, department, _other = scope
    client.force_login(admin)
    _reauth(client)
    url = _url(department)
    with patch(
        "apps.outbound_mail.smtp.SmtpProvider.verify", side_effect=ProviderUnavailableError()
    ) as verify:
        response = client.post(
            url, _smtp_payload(approved_domains="Example.test\nsub.example.test")
        )
    verify.assert_called_once()
    assert get_department_recipient_policy(department=department).approved_domains == (
        "example.test",
        "sub.example.test",
    )
    assert response.url == url
    config = DepartmentMailConfiguration.objects.get(department=department)
    encrypted = config.smtp_password_encrypted
    assert config.delivery_mode == "CUSTOM_SMTP"
    assert config.last_smtp_verification_outcome == "FAILED"
    assert get_department_recipient_policy(department=department).restriction_enabled
    assert is_department_recipient_allowed(
        department=department, recipient_email="test@example.test"
    )
    assert not is_department_recipient_allowed(
        department=department, recipient_email="test@elsewhere.test"
    )

    with patch("apps.outbound_mail.smtp.SmtpProvider.verify") as verify:
        response = client.post(url, _smtp_payload(password="", approved_domains=""))
    verify.assert_called_once()
    assert response.url == url
    config.refresh_from_db()
    assert config.smtp_password_encrypted == encrypted
    assert config.last_smtp_verification_outcome == "SUCCESS"
    assert not get_department_recipient_policy(department=department).restriction_enabled
    with patch("apps.outbound_mail.smtp.SmtpProvider.verify") as verify:
        response = client.get(url)
        overview = client.get(reverse("portal-department-settings", args=(department.id,)))
    verify.assert_not_called()
    assert overview.context["smtp_complete"]
    assert overview.context["mail"].last_smtp_verification_outcome == "SUCCESS"
    assert response.context["email_form"]["username"].value() is None
    assert (
        "write-only-secret" not in response.content.decode()
        and encrypted not in response.content.decode()
    )
    assert "no-store" in response["Cache-Control"]

    with patch("apps.outbound_mail.smtp.SmtpProvider.verify"):
        assert (
            client.post(
                url, _smtp_payload(username="replacement-user", password="replacement-secret")
            ).url
            == url
        )
    config.refresh_from_db()
    assert config.smtp_password_encrypted != encrypted
    assert config.smtp_username == "replacement-user"
    assert client.post(url, {"action": "smtp-clear"}).url == url
    config.refresh_from_db()
    assert not config.smtp_username and not config.smtp_password_encrypted
    assert not config.last_smtp_verification_outcome

    with patch("apps.outbound_mail.smtp.SmtpProvider.verify") as verify:
        assert client.post(url, {"action": "smtp-verify"}).url == url
    verify.assert_called_once()


@pytest.mark.django_db
def test_invalid_or_failed_apply_preserves_form_state_and_rolls_back_related_mutations(
    client, scope, secret_settings
):
    _system, admin, department, _other = scope
    client.force_login(admin)
    _reauth(client)
    url = _url(department)
    invalid = client.post(url, _smtp_payload(port="0", username="submitted-user"))
    assert invalid.context["email_form"].has_error("port")
    assert invalid.context["email_form"]["host"].value() == "smtp.example.test"
    assert b"write-only-secret" not in invalid.content and b"submitted-user" not in invalid.content

    with patch(
        "apps.outbound_mail.services.encrypt_application_secret",
        side_effect=ApplicationSecretError("secret details"),
    ):
        failed = client.post(url, _smtp_payload())
    assert failed.context["email_form"].non_field_errors()
    assert b"secret details" not in failed.content
    with patch("apps.outbound_mail.smtp.SmtpProvider.verify") as verify:
        invalid_domains = client.post(url, _smtp_payload(approved_domains="invalid domain"))
        verify.assert_not_called()
    assert invalid_domains.context["email_form"].non_field_errors()
    assert invalid_domains.context["email_form"]["approved_domains"].value() == "invalid domain"
    assert not DepartmentMailConfiguration.objects.exists()
    assert not get_department_recipient_policy(department=department).restriction_enabled
    assert not AuditEvent.objects.filter(action__startswith="outbound_mail.department_").exists()


@pytest.mark.django_db
def test_managed_availability_uses_effective_provider_and_does_not_expose_system_settings(
    client, scope, secret_settings
):
    system, admin, department, _other = scope
    client.force_login(admin)
    _reauth(client)
    url = _url(department)
    overview_url = reverse("portal-department-settings", args=(department.id,))
    managed = {
        "action": "email-settings",
        "delivery_mode": "SYSTEM",
        "approved_domains": "example.test",
    }

    rejected = client.post(url, managed)
    assert rejected.context["email_form"].non_field_errors()
    assert not get_department_recipient_policy(department=department).restriction_enabled

    grant_system_managed_mail_eligibility(actor=system, department=department)
    assert client.post(url, managed).url == url
    status = client.get(overview_url).context
    assert status["system_managed_allowed"] and not status["system_managed_available"]
    assert status["mail"].delivery_mode == "SYSTEM"

    configure_brevo(
        actor=system, sender_name="Internal Sender", sender_email="internal@example.test"
    )
    replace_brevo_api_key(actor=system, api_key="private-provider-value")
    set_delivery_mode(actor=system, delivery_mode="API", api_provider="BREVO")
    assert not client.get(overview_url).context["system_managed_available"]
    with patch("apps.outbound_mail.brevo.BrevoProvider.verify") as verify:
        verify_system_mail_configuration(actor=system)
        verify.reset_mock()
        dedicated = client.get(url)
        overview = client.get(overview_url)
        verify.assert_not_called()
    for response in (dedicated, overview):
        assert response.context["system_managed_available"]
        assert b"private-provider-value" not in response.content
        assert b"internal@example.test" not in response.content

    set_delivery_mode(actor=system, delivery_mode="DISABLED")
    unavailable = client.get(overview_url).context
    assert not unavailable["system_managed_available"]
    assert unavailable["mail"].delivery_mode == "SYSTEM"

    assert client.post(url, {"action": "email-settings", "delivery_mode": "DISABLED"}).url == url
    assert get_department_mail_configuration(department=department).delivery_mode == "DISABLED"


@pytest.mark.parametrize("domains", [(), ("example.test", "*.test")])
@pytest.mark.parametrize("reset", [False, True])
def test_damaged_restriction_requires_replacement_or_explicit_reset(
    client, scope, secret_settings, domains, reset, django_assert_num_queries
):
    _, admin, department, _ = scope
    client.force_login(admin)
    _reauth(client)
    url = _url(department)
    policy = DepartmentRecipientPolicy.objects.create(
        department=department, restriction_enabled=True
    )
    for domain in domains:
        policy.approved_domains.create(domain=domain)
    assert 'name="reset_damaged_restriction"' in client.get(url).content.decode()
    with patch("apps.outbound_mail.smtp.SmtpProvider.verify") as verify:
        response = client.post(url, _smtp_payload(approved_domains=""))
        assert response.status_code == 200
        assert "ausdrücklich auf" in response.content.decode()
        verify.assert_not_called()
        assert not DepartmentMailConfiguration.objects.filter(department=department).exists()
        with django_assert_num_queries(1):
            state = get_department_recipient_policy(department=department)
        assert state.restriction_enabled and not state.approved_domains
        assert not state.allows("member@example.test")
        assert set(policy.approved_domains.values_list("domain", flat=True)) == set(domains)

        payload = _smtp_payload()
        if reset:
            payload.update(approved_domains="", reset_damaged_restriction="1")
        assert client.post(url, payload).status_code == 302
        verify.assert_called_once()
    state = get_department_recipient_policy(department=department)
    assert state.allows("member@example.test")
    assert state.allows("member@other.test") is reset
    assert 'name="reset_damaged_restriction"' not in client.get(url).content.decode()
