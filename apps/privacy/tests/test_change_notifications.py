# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from django.core.paginator import Paginator
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.outbound_mail.runtime import MessageRejectedError
from apps.privacy import access, delivery, notifications
from apps.privacy.management.commands.prepare_firedash_recovery import (
    invalidate_restored_credentials,
)
from apps.privacy.models import PrivacyChangeNotification as Notice
from apps.privacy.models import (
    PrivacyInvitation,
    PrivacyPolicy,
    PrivacyPortalVersion,
    PrivacySubject,
)
from apps.privacy.portal_versions import _digest, publish_privacy_portal_version
from apps.privacy.tests import test_invitations_access as fixtures
from apps.privacy.tests import test_portal_builder as builder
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
from apps.privacy.tests.test_invitations_access import _admit, _reauth

scope = fixtures.scope
enabled = fixtures.enabled
provider = fixtures.provider
pytestmark = pytest.mark.django_db
UPDATED = replace(CONTENT, privacy_information_content="Neue Angaben")


def invited(enabled, email="test@example.test"):
    person = _admit(enabled, email)
    PrivacySubject.objects.filter(pk=person.pk).update(
        invitation_sent_at=timezone.now(), invitation_state="SENT"
    )
    person.refresh_from_db()
    return person


@pytest.fixture
def tenant(enabled):
    return (*enabled, invited(enabled))


def test_dispatch_selection_and_rollback(tenant, provider):
    actor, dept, person = tenant
    original = PrivacyPortalVersion.objects.get()
    assert original.notification_plan == "NONE"
    for state in ("PENDING", "SENDING", "FAILED", "UNKNOWN", "SENT"):
        member = _admit((actor, dept), state.lower() + "@example.test")
        PrivacyInvitation.objects.create(
            subject=member,
            department=dept,
            actor=actor,
            batch_id=uuid4(),
            requested_version=original,
            queued_at=timezone.now(),
            delivery=state,
            finished_at=None if state in ("PENDING", "SENDING") else timezone.now(),
        )
    _admit((actor, dept), "never@example.test")
    PrivacySubject.objects.filter(pk=person.pk).update(invitation_state="FAILED")
    _publish(
        tenant,
        content=replace(
            CONTENT,
            title="Titel",
            invitation_email=replace(CONTENT.invitation_email, subject="Neu"),
        ),
    )
    assert not Notice.objects.exists()
    with transaction.atomic():
        _publish(tenant, content=UPDATED)
        assert Notice.objects.count() == 2
        transaction.set_rollback(True)
    assert not Notice.objects.exists()
    publication = _publish(tenant, content=UPDATED)
    assert set(Notice.objects.values_list("subject_id", flat=True)) == {person.pk, member.pk}
    assert not provider.messages
    with pytest.raises(IntegrityError), transaction.atomic():
        item = Notice.objects.earliest("pk")
        item.pk = None
        item.save()
    assert publication.notification_plan == "QUEUED"


@pytest.mark.parametrize("consent", [GRANTED, DECLINED, "withdrawn"])
@pytest.mark.parametrize("scopes", [(), (PERSONNEL,)])
def test_renewal(tenant, provider, consent, scopes):
    definition = _version(tenant, *scopes)
    publication = _publish(tenant, definition)
    assert not Notice.objects.exists()
    _submit(
        tenant,
        publication,
        {definition.definition_id: DECLINED if consent == DECLINED else GRANTED},
    )
    if consent == "withdrawn":
        _withdraw(tenant)
    edit = _version(tenant, *scopes, previous=definition, editorial=True, title="Korrektur")
    _publish(tenant, edit)
    assert not Notice.objects.exists()
    revised = _version(tenant, *scopes, previous=edit, title="Neuer Zweck")
    _publish(tenant, revised)
    assert Notice.objects.get().reason == "DECISION_REQUIRED"
    delivery.run_delivery_batch()
    assert (
        provider.messages[0].subject
        == "FireDash – Datenschutzportal – Erneute Entscheidung erforderlich"
    )
    assert "freiwillig" in provider.messages[0].body
    _publish(tenant)
    assert Notice.objects.count() == 1


@pytest.mark.parametrize("complete", [True, False])
def test_combined_and_current_applicability(tenant, provider, complete):
    actor, dept, person = tenant
    dept.name = "<Beispiel>"
    dept.save(update_fields=["name"])
    first = _version(tenant, PERSONNEL)
    prior = _submit(tenant, _publish(tenant, first), {first.definition_id: GRANTED})
    second = _version(tenant, PHONEBOOK, previous=first, title="Neu")
    published = _publish(tenant, second, content=UPDATED)
    assert Notice.objects.get().reason == "COMBINED"
    if complete:
        _submit(tenant, published, {second.definition_id: DECLINED}, previous=prior)
    delivery.run_delivery_batch()
    delivery.run_delivery_batch()
    assert len(provider.messages) == 1
    message = provider.messages[0]
    expected = (
        "Aktualisierte Datenschutzinformationen"
        if complete
        else "Aktualisierung und erneute Entscheidung"
    )
    assert message.subject == "FireDash – Datenschutzportal – " + expected
    assert "Neue Version: 2.0" in message.body
    assert ("freiwillig" in message.body) != complete
    url = access.canonical_portal_url(dept.id)
    assert message.body.endswith(url) and message.html_body.count("href=") == 1
    assert f'href="{url}"' in message.html_body and "&lt;Beispiel&gt;" in message.html_body
    assert not message.attachments and message.sender == provider.sender_identity
    assert str(person.id) not in message.body and Notice.objects.get().delivery == "SENT"


def test_new_and_unrelated_pending(tenant, provider):
    first = _version(tenant, PERSONNEL)
    prior = _submit(tenant, _publish(tenant, first), {first.definition_id: GRANTED})
    extra = _version(tenant)
    _publish(tenant, first, extra)
    assert _state(tenant, PERSONNEL) == GRANTED
    revised = _version(tenant, PERSONNEL, previous=first, title="Geändert")
    portal = _publish(tenant, revised, extra)
    assert Notice.objects.count() == 2
    _submit(
        tenant,
        portal,
        {revised.definition_id: DECLINED, extra.definition_id: GRANTED},
        previous=prior,
    )
    delivery.run_delivery_batch()
    assert not provider.messages and Notice.objects.filter(delivery="OBSOLETE").count() == 2


def test_semantic_supersession_and_editorial(tenant, provider):
    actor, dept, _ = tenant
    _publish(tenant, content=UPDATED)
    _publish(tenant, content=CONTENT)
    publish_privacy_portal_version(
        actor=actor,
        department=dept,
        definition_version_ids=(),
        content=UPDATED,
        information_change="EDITORIAL",
    )
    delivery.run_delivery_batch()
    assert len(provider.messages) == 1 and "Neue Version: 3.0" in provider.messages[0].body
    assert Notice.objects.count() == 2 and Notice.objects.filter(delivery="OBSOLETE").exists()


@pytest.mark.parametrize("change", ["disable", "revoke", "address", "inactive"])
def test_obsolete_epoch(tenant, provider, change):
    _, dept, person = tenant
    _publish(tenant, content=UPDATED)
    if change == "disable":
        PrivacyPolicy.objects.filter(department=dept).update(portal_enabled=False)
        PrivacyPolicy.objects.filter(department=dept).update(portal_enabled=True)
    elif change == "revoke":
        PrivacySubject.objects.filter(pk=person.pk).update(access_revoked_at=timezone.now())
    elif change == "inactive":
        dept.status = dept.Status.SUSPENDED
        dept.save(update_fields=["status"])
    else:
        PrivacySubject.objects.filter(pk=person.pk).update(email="new@example.test")
    delivery.run_delivery_batch()
    assert not provider.messages and Notice.objects.get().delivery == "OBSOLETE"


@pytest.mark.parametrize("unknown", [True, False])
def test_admin_retry(tenant, client, provider, unknown):
    actor, dept, _ = tenant
    portal = _publish(tenant, content=UPDATED)
    url = reverse("privacy-change-mail", args=(dept.id, portal.id))
    provider.failure = RuntimeError("private") if unknown else MessageRejectedError()
    delivery.run_delivery_batch()
    delivery.run_delivery_batch()
    item = Notice.objects.get()
    assert item.delivery == ("UNKNOWN" if unknown else "FAILED") and len(provider.messages) == 1
    assert client.get(url).status_code == 302
    client.force_login(actor)
    _reauth(client)
    page = client.get(url)
    assert page.status_code == 200 and (b"confirm" in page.content) != unknown
    token = page.context["rows"][0][1]
    assert bool(token) != unknown
    assert client.post(url, {"confirm": "yes", "retry": "forged"}).status_code == 400
    data = {"confirm": "yes", "retry": token or "invalid"}
    for _ in range(2):
        assert client.post(url, data).status_code == (400 if unknown else 302)
    provider.failure = None
    delivery.run_delivery_batch()
    assert client.post(url, data).status_code == (400 if unknown else 302)
    item.refresh_from_db()
    assert item.attempt == len(provider.messages) == (1 if unknown else 2)
    assert item.delivery == ("UNKNOWN" if unknown else "SENT")
    assert AuditEvent.objects.filter(action="privacy.change_retry").count() == int(not unknown)


def test_recovery_and_timeout(tenant, provider):
    actor, dept, _ = tenant
    invited((actor, dept), "other@example.test")
    _publish(tenant, content=UPDATED)
    item = Notice.objects.earliest("pk")
    assert notifications.prepare(item.pk, dept.id)
    assert not notifications.prepare(item.pk, dept.id)
    invalidate_restored_credentials()
    assert set(Notice.objects.values_list("delivery", flat=True)) == {"UNKNOWN", "OBSOLETE"}
    delivery.run_delivery_batch()
    assert not provider.messages


def test_deadline(tenant, provider):
    _publish(tenant, content=UPDATED)
    now = timezone.now()
    Notice.objects.update(
        queued_at=now - timedelta(hours=1),
        claimed_at=now - timedelta(minutes=6),
        delivery="SENDING",
    )
    delivery.run_delivery_batch()
    assert Notice.objects.get().delivery == "UNKNOWN" and not provider.messages


def test_estimate_and_scaling(tenant, client, provider):
    actor, dept, person = tenant
    client.force_login(actor)
    _reauth(client)
    fields = {
        "privacy_information_content": "Neu",
        "information_text_digest": _digest("Neu"),
        "information_change": "SEMANTIC",
    }
    url = builder._prepare(client, (actor, dept), fields)
    response = client.get(url)
    assert response.context["mail"]["total"] == 1 and person.email not in response.content.decode()
    assert b"1 Person automatisch per E-Mail" in response.content
    assert not Notice.objects.exists()
    assert builder._confirm(client, (actor, dept), url).status_code == 302
    history = client.get(builder._url(dept))
    assert (
        b"1 ausstehend" in history.content
        and b"Keine Benachrichtigung erforderlich" in history.content
    )
    policy = PrivacyPolicy.objects.get(department=dept)
    queries = []
    for i in range(2):
        with CaptureQueriesContext(connection) as captured:
            assert len(list(notifications._recipients(dept, policy, True, [None]))) == 1 + i * 5
            page = notifications.history(
                Paginator(PrivacyPortalVersion.objects.order_by("-version_number"), 10).page(1)
            )
            assert "ausstehend" in page[0].summary
        queries.append(len(captured))
        if not i:
            for n in range(5):
                invited((actor, dept), f"person{n}@example.test")
                _publish(tenant, content=replace(CONTENT, privacy_information_content=str(n)))
    assert queries[0] == queries[1]
    with CaptureQueriesContext(connection) as worker:
        delivery.run_delivery_batch(limit=2)
    pending = [
        row["sql"]
        for row in worker
        if "privacy_privacychangenotification" in row["sql"]
        and "PENDING" in row["sql"]
        and "ORDER BY" in row["sql"]
    ]
    assert pending and "LIMIT 2" in pending[0]
    assert Notice.objects.exclude(delivery="PENDING").count() == 2
    assert len(provider.messages) <= 2 and Notice.objects.filter(delivery="PENDING").exists()


@pytest.mark.parametrize("both", [False, True])
def test_family_uses_canonical_address_and_decisions(tenant, provider, both):
    from apps.privacy.identities import (
        consolidate_privacy_subjects,
        get_subject_consolidation_fingerprint,
    )

    actor, dept, source = tenant
    survivor = (invited if both else _admit)((actor, dept), "current@example.test")
    first = _version(tenant)
    _submit(tenant, _publish(tenant, first), {first.definition_id: DECLINED})
    _publish(tenant, first, content=UPDATED)
    pair = dict(actor=actor, department=dept, survivor_id=survivor.pk, source_id=source.pk)
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS privacy_canonical_change_valid DEFERRED")
        consolidate_privacy_subjects(
            **pair, expected_fingerprint=get_subject_consolidation_fingerprint(**pair), confirm=True
        )
        cursor.execute("SET CONSTRAINTS privacy_canonical_change_valid IMMEDIATE")
    assert Notice.objects.filter(delivery="OBSOLETE").count() == 1 + int(both)
    latest = _publish(tenant, _version(tenant, previous=first, title="Neu"), content=UPDATED)
    assert Notice.objects.get(publication=latest).subject == survivor
    delivery.run_delivery_batch()
    assert len(provider.messages) == 1 and provider.messages[0].recipient.email == survivor.email


@pytest.mark.parametrize("operation", ["correct", "revoke", "offboard", "restrict", "disable"])
def test_access_lifecycle(tenant, client, provider, operation):
    from apps.outbound_mail.services import set_department_recipient_policy
    from apps.personnel.tests.test_lifecycle import confirmed_offboard

    actor, dept, subject = tenant
    _publish(tenant, content=UPDATED)
    client.force_login(actor)
    _reauth(client)
    if operation == "offboard":
        url = reverse("privacy-subject-offboard", args=(dept.pk, subject.pk))
        assert confirmed_offboard(client, actor, url).status_code == 302
    elif operation == "restrict":
        set_department_recipient_policy(
            actor=actor, department=dept, restriction_enabled=True, approved_domains=["other.test"]
        )
    elif operation == "disable":
        PrivacyPolicy.objects.filter(department=dept).update(portal_enabled=False)
    elif operation == "correct":
        assert (
            fixtures._change(
                client, dept, subject, "correct", email="corrected@example.test"
            ).status_code
            == 302
        )
    else:
        assert fixtures._change(client, dept, subject, "revoke").status_code == 302
    if operation in ("correct", "offboard"):
        assert _admit((actor, dept), subject.email).pk != subject.pk
    publication = _publish(tenant)
    assert publication.notification_plan == ("DISABLED" if operation == "disable" else "EMPTY")
    if operation == "revoke":
        assert fixtures._change(client, dept, subject, "readmit").status_code == 302
    delivery.run_delivery_batch()
    assert Notice.objects.get().delivery == "OBSOLETE" and not provider.messages


def test_tenant_access_and_constraints(tenant, client, provider):
    from django.test import Client

    actor, dept, _ = tenant
    stranger, other = builder._tenant("TWO")
    publication = _publish(tenant, content=UPDATED)
    item = Notice.objects.get()
    with pytest.raises(IntegrityError), transaction.atomic():
        Notice.objects.update(department=other)
    with pytest.raises(IntegrityError), transaction.atomic():
        Notice.objects.update(delivery="SENT")
    assert not notifications.prepare(item.pk, other.pk)
    url = reverse("privacy-change-mail", args=(dept.id, publication.id))
    client.force_login(stranger)
    assert client.get(url).status_code == 404
    assert client.post(url, {"confirm": "yes", "retry": item.pk}).status_code == 404
    secure = Client(enforce_csrf_checks=True)
    secure.force_login(actor)
    assert secure.post(url, {"confirm": "yes", "retry": item.pk}).status_code == 403
    client.force_login(actor)
    assert client.get(reverse("privacy-change-mail", args=(dept.id, uuid4()))).status_code == 404
    assert Notice.objects.get().delivery == "PENDING"


@pytest.mark.django_db(transaction=True)
def test_concurrent_claims(tenant):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    _publish(tenant, content=UPDATED)
    item = Notice.objects.get()
    start = Barrier(2)

    def claim(_):
        close_old_connections()
        try:
            start.wait(timeout=10)
            return bool(notifications.prepare(item.pk, item.department_id))
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(claim, range(2))) == 1


def test_worker_priority_limit_and_retention(tenant, provider, settings):
    actor, dept, person = tenant
    invited((actor, dept), "other@example.test")
    portal = _publish(tenant, content=UPDATED)
    settings.PRIVACY_INVITATION_DEPARTMENT_HOUR = 1
    fixtures._request(dept, person.email)
    delivery.run_delivery_batch()
    assert len(provider.messages) == 2 and "Aktualisierte" in provider.messages[1].subject
    assert Notice.objects.filter(delivery="PENDING").count() == 1
    then = timezone.now() - timedelta(days=8)
    Notice.objects.filter(delivery="SENT").update(queued_at=then, claimed_at=then, finished_at=then)
    delivery.cleanup_transient()
    assert Notice.objects.get().publication == portal and Notice.objects.get().delivery == "PENDING"


def test_removed_trigger_leaves_only_previously_unanswered_purpose(tenant, provider):
    first = _version(tenant)
    _submit(tenant, _publish(tenant, first), {first.definition_id: DECLINED})
    extra = _version(tenant)
    _publish(tenant, first, extra)
    changed = _version(tenant, previous=extra, title="Neu")
    revised = _version(tenant, previous=first, title="Anderer Zweck")
    _publish(tenant, revised, changed)
    assert Notice.objects.count() == 2
    _publish(tenant, changed)
    delivery.run_delivery_batch()
    assert not provider.messages
    assert Notice.objects.filter(delivery="OBSOLETE").count() == 2


def test_late_timeout_cannot_complete_a_retry(tenant, provider):
    actor, dept, _ = tenant
    publication = _publish(tenant, content=UPDATED)
    item = Notice.objects.get()
    provider.failure = MessageRejectedError()
    delivery.run_delivery_batch()
    assert notifications.prepare(
        item.pk, dept.id, actor=actor, publication_id=publication.pk, expected_attempt=1
    )
    assert notifications.prepare(item.pk, dept.id)
    notifications.finish(item.pk, dept.id, 1, "UNKNOWN")
    assert Notice.objects.get().delivery == "SENDING"
    notifications.finish(item.pk, dept.id, 2, "FAILED")
    assert not notifications.prepare(
        item.pk, dept.id, actor=actor, publication_id=publication.pk, expected_attempt=1
    )
    assert Notice.objects.get().delivery == "FAILED"
