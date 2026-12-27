# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from time import time
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, connections
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, SystemRole
from apps.organizations.models import SystemImpressum
from apps.outbound_mail.models import DepartmentMailConfiguration, DepartmentRecipientPolicy
from apps.privacy import access, delivery
from apps.privacy.management.commands.prepare_firedash_recovery import (
    invalidate_restored_credentials,
)
from apps.privacy.management.commands.verify_firedash_recovery import verify_schema
from apps.privacy.models import (
    PrivacyAccessGrant,
    PrivacyDeclaration,
    PrivacyInvitation,
    PrivacyPolicy,
    PrivacyPortalSession,
    PrivacyPortalVersion,
)
from apps.privacy.portal_versions import _digest, _portal_identity
from apps.privacy.tests import test_policy
from apps.privacy.tests.portal_setup import apply_state, configure_portal, transition
from apps.privacy.tests.test_consent_engine import (
    CONTENT,
    DECLINED,
    GRANTED,
    PERSONNEL,
    PHONEBOOK,
    _publish,
    _state,
    _submit,
    _version,
    _withdraw,
)
from apps.privacy.tests.test_invitations_access import _admit, _request

scope = test_policy.scope
pytestmark = pytest.mark.django_db


@pytest.fixture
def ready(scope):
    actor, department = scope
    configure_portal(department)
    return actor, department, _admit(scope)


def test_legacy_activation_confirmation_and_recovery(ready, settings):
    actor, department, subject = ready
    current = _publish(ready)
    legacy = PrivacyPortalVersion(
        department=department, published_by=actor, published_at=timezone.now(), version_number=2
    )
    legacy.content_snapshot = {
        **current.content_snapshot,
        **_portal_identity(legacy),
        "content": {
            **current.content_snapshot["content"],
            "controller": "Ältere Stelle",
            "privacy_contact": "alt",
        },
    }
    for key in ("invitation_email", "confirmation_email"):
        legacy.content_snapshot["content"][key] = {
            **current.content_snapshot["content"][key],
            "subject": "FireDash\t– Datenschutzportal",
        }
    legacy.content_snapshot.pop("information_revision")
    legacy.content_digest = _digest(legacy.content_snapshot)
    legacy.save()
    client = Client(enforce_csrf_checks=True)
    client.force_login(actor)
    url = test_policy._url(department)
    assert client.get(url).context["portal_status"].problems == []
    data = {"action": "portal-activate"}
    assert client.post(url, data).status_code == 403
    data["csrfmiddlewaretoken"] = client.cookies["csrftoken"].value
    assert client.post(url, data)["Location"].startswith(reverse("accounts-reauthenticate"))
    test_policy._reauth(client)
    data["portal_confirmation"] = client.post(url, data).context["portal_confirmation"]
    assert not PrivacyPolicy.objects.exists()
    assert client.post(url, data).status_code == 302
    assert PrivacyPolicy.objects.get().portal_enabled
    digest = legacy.content_digest
    assert delivery.invitation_message(legacy)[0] == "FireDash – Datenschutzportal – Einladung"
    assert _digest(legacy.content_snapshot) == digest
    legacy.refresh_from_db()
    assert legacy.content_digest == _digest(legacy.content_snapshot) == digest
    for key in ("invitation_email", "confirmation_email"):
        assert legacy.content_snapshot["content"][key]["subject"] == "FireDash\t– Datenschutzportal"
    assert not PrivacyInvitation.objects.exists()
    assert not PrivacyDeclaration.objects.exists()
    assert b"Portal deaktivieren" in client.get(url).content
    assert AuditEvent.objects.get(action="privacy.portal_activated").metadata == {
        "version_number": 2
    }
    history = reverse("privacy-portal-version", args=(department.id, legacy.id))
    assert "Ältere Stelle" in client.get(history + "?download=txt").content.decode()
    assert _digest(client.get(history + "?download=json").json()) == legacy.content_digest
    _publish(ready)
    assert PrivacyPolicy.objects.get().portal_enabled
    DepartmentMailConfiguration.objects.all().delete()
    settings.FIREDASH_PUBLIC_ORIGIN = "http://invalid.test"
    with CaptureQueriesContext(connection) as queries:
        verify_schema()
    assert not any(q["sql"].startswith(("UPDATE", "DELETE", "INSERT")) for q in queries)
    assert PrivacyPolicy.objects.get().portal_enabled
    disable = {"action": "portal-deactivate", "csrfmiddlewaretoken": data["csrfmiddlewaretoken"]}
    disable["portal_confirmation"] = client.post(url, disable).context["portal_confirmation"]
    assert client.post(url, disable).status_code == 302
    assert not PrivacyPolicy.objects.get().portal_enabled
    assert AuditEvent.objects.get(action="privacy.portal_deactivated").actor_user_id == actor.pk


def test_damaged_publication_blocks_activation_and_isolated_validation(ready):
    actor, department, _ = ready
    invalid = PrivacyPortalVersion.objects.create(
        department=department,
        published_by=actor,
        version_number=1,
        published_at=timezone.now(),
        content_snapshot={},
        content_digest="0" * 64,
    )
    with pytest.raises(ValidationError, match="beschädigt"):
        transition(ready, True)
    PrivacyPolicy.objects.create(department=department, updated_by=actor, portal_enabled=True)
    with pytest.raises(ValidationError):
        verify_schema()
    apply_state(ready, False)
    assert PrivacyPortalVersion.objects.filter(pk=invalid.pk).exists()


def test_prerequisites_and_stale_review(ready, settings):
    actor, department, _ = ready
    with pytest.raises(ValidationError, match="Veröffentlichen"):
        transition(ready, True)
    _publish(ready)
    policy = DepartmentRecipientPolicy.objects.create(
        department=department, restriction_enabled=False
    )
    token = transition(ready, True)
    other = User.objects.create_user("other@example.test", "Other")
    DepartmentMembership.objects.create(user=other, department=department, created_by=actor)
    with pytest.raises(ValidationError, match="ungültig"):
        transition((other, department), True, token)
    with (
        patch("django.core.signing.time.time", return_value=time() + 602),
        pytest.raises(ValidationError, match="abgelaufen"),
    ):
        transition(ready, True, token)
    _publish(ready)
    with pytest.raises(ValidationError, match="ungültig"):
        transition(ready, True, token)
    policy.restriction_enabled = True
    policy.save()
    with pytest.raises(ValidationError, match="Domainbeschränkung"):
        transition(ready, True)
    policy.delete()

    role = SystemRole.objects.create(user=actor)
    with pytest.raises(PermissionDenied):
        transition(ready, True)
    role.active = False
    role.save()
    actor.is_superuser = True
    actor.save()
    with pytest.raises(PermissionDenied):
        transition(ready, True)
    actor.is_superuser = False
    actor.save()
    SystemImpressum.objects.all().delete()
    DepartmentMailConfiguration.objects.all().delete()
    settings.FIREDASH_PUBLIC_ORIGIN = "http://invalid.test"
    with pytest.raises(ValidationError) as error:
        transition(ready, True)
    assert all(term in str(error.value) for term in ("HTTPS", "Impressum", "Anbieter"))
    assert not PrivacyPolicy.objects.exists()


@pytest.mark.parametrize("takeover", [False, True])
def test_access_and_evidence_survive_only_as_intended(ready, takeover):
    actor, department, subject = ready
    first = _version(ready, PERSONNEL)
    second = _version(ready, PHONEBOOK)
    version = _publish(ready, first, second)
    apply_state(ready, True)
    _submit(ready, version, {first.definition_id: GRANTED, second.definition_id: DECLINED})
    _withdraw(ready)
    evidence = list(PrivacyDeclaration.objects.order_by("sequence").values())
    assert len(evidence) == 2
    job = _request(department)
    grant = delivery._claim_magic(job.id, department.id)
    assert grant
    delivery._finish_magic(grant[0], department.pk, delivery.DeliveryState.SENT)
    assert access.redeem(department.pk, grant[2])
    job = _request(department)
    pending = delivery._claim_magic(job.id, department.id)
    assert pending
    delivery._finish_magic(pending[0], department.pk, delivery.DeliveryState.SENT)
    subject.refresh_from_db()
    delivery.queue_invitations(
        actor=actor,
        department=department,
        subjects=[subject.pk],
        batch_id=uuid4(),
        confirm=True,
        resend=False,
        expected={subject.pk: delivery.invitation_confirmation(subject)},
    )
    protected = (PrivacyPortalSession, PrivacyAccessGrant, PrivacyInvitation, PrivacyDeclaration)
    before = [list(model.objects.order_by("pk").values()) for model in protected]
    with pytest.raises(ValidationError):
        _publish(
            ready,
            first,
            second,
            content=replace(
                CONTENT, invitation_email=replace(CONTENT.invitation_email, subject="A\nB")
            ),
        )
    assert before == [list(model.objects.order_by("pk").values()) for model in protected]
    assert PrivacyPortalVersion.objects.get().pk == version.pk
    if takeover:
        assert invalidate_restored_credentials() == 1
        assert invalidate_restored_credentials() == 0
        assert (
            AuditEvent.objects.get(action="privacy.portal_disabled_by_recovery").actor_user_id
            is None
        )
    else:
        apply_state(ready, False)
    assert not PrivacyPolicy.objects.get().portal_enabled
    assert PrivacyPortalSession.objects.get().revoked_at
    apply_state(ready, True)
    assert not access.redeem(department.pk, pending[2])
    assert PrivacyInvitation.objects.get().delivery == "FAILED"
    assert list(PrivacyDeclaration.objects.order_by("sequence").values()) == evidence
    assert _state(ready, PERSONNEL) == _state(ready, PHONEBOOK) == DECLINED


@pytest.mark.django_db(transaction=True)
def test_concurrent_reviews(ready):
    _publish(ready)
    for enabled in (True, False):
        token = transition(ready, enabled)
        barrier = Barrier(2, timeout=10)

        def confirm(_, barrier=barrier, enabled=enabled, token=token):
            try:
                barrier.wait()
                transition(ready, enabled, token)
                return True
            except ValidationError:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(confirm, range(2))) == [False, True]
        assert PrivacyPolicy.objects.get().portal_enabled == enabled


@pytest.mark.parametrize("confirmation", [True, False])
def test_mail_rules_across_publication_delivery_and_recovery(ready, settings, confirmation):
    _, department, _ = ready
    name = "confirmation_email" if confirmation else "invitation_email"
    url = access.canonical_portal_url(department.pk)
    template = replace(getattr(CONTENT, name), markdown_body=url)
    content = replace(
        CONTENT, privacy_information_content="Kontakt https://organization.test", **{name: template}
    )
    first = _publish(ready, content=content)
    apply_state(ready, True)
    assert delivery._template(first, confirmation=confirmation) == (
        "FireDash – Datenschutzportal – " + template.subject,
        url,
        url,
    )
    for invalid in (
        replace(template, subject="A\rB"),
        replace(template, markdown_body="https://other.test"),
    ):
        with pytest.raises(ValidationError):
            _publish(ready, content=replace(content, **{name: invalid}))
        assert PrivacyPortalVersion.objects.get().pk == first.pk
        assert PrivacyPolicy.objects.get().portal_enabled
    settings.FIREDASH_PUBLIC_ORIGIN = "https://restored.test"
    verify_schema()
    assert PrivacyPolicy.objects.get().portal_enabled
    with pytest.raises(ValidationError):
        delivery._template(first, confirmation=confirmation)
    assert invalidate_restored_credentials() == 1
    with pytest.raises(ValidationError, match="korrigierte Version"):
        transition(ready, True)
    assert _publish(ready).version_number == 2
    assert not PrivacyPolicy.objects.get().portal_enabled
    apply_state(ready, True)
    assert _publish(ready).version_number == 3
    assert PrivacyPolicy.objects.get().portal_enabled
    assert (
        _digest(PrivacyPortalVersion.objects.get(pk=first.pk).content_snapshot)
        == first.content_digest
    )


@pytest.mark.parametrize("name", ["invitation_email", "confirmation_email"])
def test_recovery_rejects_malformed_subject_even_with_consistent_digest(ready, name):
    actor, department, _ = ready
    current = _publish(ready)
    apply_state(ready, True)
    legacy = PrivacyPortalVersion(
        department=department, published_by=actor, published_at=timezone.now(), version_number=2
    )
    legacy.content_snapshot = {**current.content_snapshot, **_portal_identity(legacy)}
    legacy.content_snapshot["content"][name]["subject"] = "A\r\nB"
    legacy.content_snapshot.pop("information_revision")
    legacy.content_digest = _digest(legacy.content_snapshot)
    legacy.save()
    with pytest.raises(ValidationError, match="Formularversion"):
        verify_schema()


@pytest.mark.parametrize(
    "authored",
    [
        "Grüße aus FireDash",
        "FireDash – Grüße aus FireDash",
        "FireDash: Grüße aus FireDash",
        "FireDash – Datenschutzportal – Grüße aus FireDash",
    ],
)
def test_effective_mail_subject(authored):
    from apps.privacy.validators import privacy_mail_subject

    assert privacy_mail_subject(authored) == "FireDash – Datenschutzportal – Grüße aus FireDash"


def test_subject_limit_is_applied_before_prefix():
    from apps.outbound_mail.runtime import validate_subject
    from apps.privacy.validators import email_template_errors, privacy_mail_subject

    authored = "Ä" * 255
    assert not email_template_errors(authored, "Text", "https://example.test/")
    assert "subject" in email_template_errors(authored + "ü", "Text", "https://example.test/")
    final = privacy_mail_subject(authored)
    assert final == "FireDash – Datenschutzportal – " + authored
    validate_subject(final)


@pytest.mark.parametrize("confirmation", [False, True])
@pytest.mark.parametrize(
    ("authored", "wording"),
    [
        ("Einladung", "Einladung"),
        ("FireDash – Einladung", "Einladung"),
        ("FireDash: Einladung", "Einladung"),
        ("FireDash - Datenschutzportal - Einladung", "Einladung"),
        ("FireDash – Datenschutzportal – Einladung", "Einladung"),
        ("FireDash – Datenschutzportal", None),
        ("FireDash – Datenschutzportal –", None),
        ("FireDash", None),
        ("FireDash –", None),
        ("Datenschutzportal", None),
        ("Datenschutzportal – Einladung", "Einladung"),
        ("FireDash – FireDash – Datenschutzportal – Einladung", "Einladung"),
        ("FireDash – Datenschutzportal – Datenschutzportal – Einladung", "Einladung"),
        (" firedash — DATENSCHUTZPORTAL: Grüße! ", "Grüße!"),
        ("Einladung\tFeuerwehr Bramfeld", "Einladung Feuerwehr Bramfeld"),
        ("Einladung\t\tFeuerwehr Bramfeld", "Einladung Feuerwehr Bramfeld"),
        ("Einladung \t Feuerwehr Bramfeld", "Einladung Feuerwehr Bramfeld"),
        ("\tEinladung\t", "Einladung"),
        ("FireDash\t–\tDatenschutzportal\t–\tEinladung", "Einladung"),
        ("Bestätigung\tdeiner Entscheidungen", "Bestätigung deiner Entscheidungen"),
        *(
            (word, word)
            for word in (
                "Feuerwehr Bramfeld – Deine Datenschutzeinstellungen in FireDash",
                "Feuerwehr Bramfeld – Bestätigung deiner Datenschutzentscheidungen",
                "Bestätigung deiner Entscheidungen",
                "Grüße aus FireDash",
                "Informationen zum Datenschutzportal",
                "Feuerwehr Bramfeld – FireDash Rückmeldung",
                "FireDashboard",
                "Datenschutzportalzugang",
                "Datenschutzeinstellungen in FireDash",
                "Grüße  aus  FireDash",
                "Ä" * 255,
            )
        ),
    ],
)
def test_privacy_subject_normalization(authored, wording, confirmation):
    from apps.outbound_mail.runtime import validate_subject
    from apps.privacy.validators import email_template_errors, privacy_mail_subject

    assert not email_template_errors(authored, "Text", "https://example.test/")
    final = privacy_mail_subject(authored, confirmation=confirmation)
    fallback = "Bestätigung deiner Entscheidungen" if confirmation else "Einladung"
    assert final == "FireDash – Datenschutzportal – " + (wording or fallback)
    assert privacy_mail_subject(final, confirmation=confirmation) == final
    validate_subject(final)


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "  ",
        "\t\t",
        *(
            pattern.format(control)
            for control in (
                "\r",
                "\n",
                "\r\n",
                "\0",
                "\v",
                "\f",
                "\u2028",
                "\u2029",
                "\x7f",
                "\ud800",
            )
            for pattern in (
                "{}FireDash",
                "Einladung{}",
                "FireDash\t{}\t– Datenschutzportal",
                "A{}B",
            )
        ),
    ],
)
def test_invalid_privacy_subject(invalid):
    from apps.privacy.validators import email_template_errors, privacy_mail_subject

    assert "subject" in email_template_errors(invalid, "Text", "https://example.test/")
    with pytest.raises(ValidationError):
        privacy_mail_subject(invalid)


@pytest.mark.parametrize(
    "subject", ["A" + "\t" * 255, "A\thttps://other.test/", "A\t/reports/access/example"]
)
def test_tab_compatibility_preserves_template_restrictions(subject):
    from apps.privacy.validators import email_template_errors

    assert "subject" in email_template_errors(subject, "Text", "https://example.test/")
