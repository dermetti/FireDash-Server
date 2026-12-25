# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Barrier, Event
from time import perf_counter

import pytest
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection, transaction
from django.test import Client
from django.test.html import parse_html
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department, Station
from apps.outbound_mail.runtime import MailAddress
from apps.personnel.models import Person
from apps.privacy import delivery, invitation_confirmation, invitation_drafts, invitation_views
from apps.privacy.admission import parse_csv
from apps.privacy.invitation_planning import (
    CHANGED,
    candidate,
    identity_stamp,
    selection_rows,
    selection_token,
    subject_token,
)
from apps.privacy.models import (
    IdentityReconciliation,
    InvitationState,
    OperationalCleanup,
    PrivacyInvitation,
    PrivacyPolicy,
    PrivacySubject,
)
from apps.privacy.reconciliation import reconcile_identities
from apps.privacy.tests.portal_setup import apply_state
from apps.privacy.tests.test_consent_engine import _merge
from apps.privacy.tests.test_invitations_access import (
    _admit,
    _change,
    _confirmation,
    _publish_invitation,
    _reauth,
    _review,
    _revision,
    _url,
    scope,  # noqa: F401
)
from apps.privacy.tests.test_invitations_access import (
    enabled as enabled_scope,  # noqa: F401
)
from apps.privacy.tests.test_invitations_access import (
    provider as mail_provider,  # noqa: F401
)
from apps.privacy.tests.test_reconciliation import _resolve
from apps.reference_data.models import PhonebookEntry


@pytest.fixture
def enabled(request):
    return request.getfixturevalue("enabled_scope")


@pytest.fixture
def provider(request):
    return request.getfixturevalue("mail_provider")


pytestmark = pytest.mark.django_db


def manual(client, department, email="first@example.test"):
    return client.post(
        _url(department, "admit-manual"),
        {"email": email, "revision": _revision(client, department)},
    )


@contextmanager
def measured(label, size):
    counts = []

    def count(execute, sql, params, many, context):
        counts.append(sql.split()[0])
        return execute(sql, params, many, context)

    start = perf_counter()
    with connection.execute_wrapper(count):
        yield counts
    if label == "confirm":
        from collections import Counter

        print(Counter(counts))
    print(label, size, len(counts), round((perf_counter() - start) * 1000, 1))


@pytest.mark.parametrize("size", [1, 146])
def test_bulk_fixed_group_and_cost(client, enabled, provider, size):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    select = _url(department, "admit-select", "person")
    Person.objects.bulk_create(
        [
            Person(
                department=department,
                first_name=f"Test{i:03}",
                last_name="Person",
                email=f"p{i}@example.test",
            )
            for i in range(size)
        ]
    )
    with measured("selection", size) as queries:
        page = client.get(select)
    assert len(queries) < 45
    assert len(page.context["records"]) == min(size, 100)
    revision = page.context["revision"]
    with measured("planning", size) as queries:
        assert (
            client.post(select, {"revision": revision, "action": "all", "q": "Test"}).status_code
            == 302
        )
    assert len(queries) < 60
    assert not PrivacySubject.objects.exists() and not PrivacyInvitation.objects.exists()
    assert not Person.objects.exclude(privacy_subject=None).exists()
    with measured("draft", size) as queries:
        page = client.post(home, {"q": "Person"}, HTTP_HX_REQUEST="true")
    assert len(queries) < 55
    assert page.context["total"] == size
    assert b'hx-history="false"' in page.content
    assert b'id="draft-q"' not in page.content
    assert client.post(home, {"q": "absent"}).context["page"].paginator.count == 0
    for group_size, remaining in [(100, 46), (46, 0)] if size > 100 else [(1, 0)]:
        revision = _revision(client, department)
        with measured("preview", group_size) as queries:
            preview = client.post(home, {"action": "preview", "revision": revision})
        assert len(queries) < 65
        assert len(preview.context["group"]) == group_size
        assert preview.context["remaining"] == remaining
        assert (b"Separat zu" in preview.content) == bool(remaining)
        assert preview.content.count(b'name="confirm"') == 1
        assert b"sender@example.test" in preview.content and b"Exact invitation" in preview.content
        payload = _confirmation(preview)
        send = _url(department, "send-invitations")
        with measured("confirm", group_size):
            assert client.post(send, payload).status_code == 302
        assert PrivacyInvitation.objects.count() == size - remaining
        assert Person.objects.filter(privacy_subject=None).count() == remaining
        assert client.get(home).context["total"] == remaining
        client.post(send, payload)
        assert PrivacyInvitation.objects.count() == size - remaining
    assert not provider.messages


def test_capacity_and_selection_across_filters(client, enabled):
    actor, department = enabled
    client.force_login(actor)
    select = _url(department, "admit-select", "person")
    home = _url(department, "invitations")
    Person.objects.bulk_create(
        [
            Person(department=department, first_name=f"Person{i:03}", email=f"p{i}@example.test")
            for i in range(501)
        ]
    )
    first = client.get(select)
    revision = first.context["revision"]
    assert b"501" in first.content
    overflow = client.post(select, {"action": "all", "revision": revision}, follow=True)
    assert overflow.context["total"] == 0 and b"500 Pl" in overflow.content
    assert overflow.context["revision"] == revision
    selection = first.context["records"][0]["token"]
    second = client.post(select, {"page": 2, "selection": selection, "revision": revision})
    assert second.context["carried"] == [selection]
    marked = client.post(
        select,
        {
            "action": "page",
            "revision": revision,
            "current_page": 2,
            "selection": selection,
            "visible": [r["token"] for r in second.context["records"]],
        },
    )
    assert marked.context["page"].number == 2 and all(
        r["checked"] for r in marked.context["records"]
    )
    assert marked.context["carried"] == [selection]
    values = [selection, second.context["records"][1]["token"]]
    result = client.post(
        select,
        {
            "q": "p255@example.test",
            "selection": values,
            "revision": revision,
            "address": "yes",
            "declared": "no",
        },
        HTTP_HX_REQUEST="true",
    )
    assert result.context["carried"] == values and len(result.context["records"]) == 1
    assert b"id_q" not in result.content and b"q=p255" not in result.content
    assert "no-store" in result["Cache-Control"]
    client.post(select, {"action": "add", "revision": revision, "selection": values})
    assert client.get(home).context["total"] == 2
    assert not PrivacySubject.objects.exists()


def test_template_parser_and_legacy_requests(client, enabled):
    actor, department = enabled
    client.force_login(actor)
    response = client.get(_url(department, "csv-template"))
    assert response.content.startswith(b"\xef\xbb\xbfemail;station")
    assert parse_csv(response.content) == [(2, "alex@example.org", "")]
    assert parse_csv(b"email;station\na@example.test;\x00\n") == [(2, "", "")]
    for invalid in (
        b"\xff",
        b"email\n" + b"a" * 65536,
        b"email\n" + b"x\n" * 101,
        b'email\n"unfinished',
        b"wrong\nx\n",
    ):
        with pytest.raises(ValidationError):
            parse_csv(invalid)
    for endpoint, args in (
        ("admit-manual", ()),
        ("admit-select", ("person",)),
        ("admit-csv", ()),
        ("send-invitations", ()),
    ):
        client.post(
            _url(department, endpoint, *args),
            {"confirm": "yes", "email": "a@example.test", "batch": "old", "action": "confirm"},
        )
    assert not PrivacySubject.objects.exists() and not PrivacyInvitation.objects.exists()
    apply_state(enabled, False)
    assert client.get(_url(department, "csv-template")).status_code == 403
    assert client.post(_url(department, "invitations"), {"action": "clear"}).status_code == 403


def test_isolated_session_expiry_clear_logout(client, enabled, settings):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    auth = Session.objects.get(pk=client.session.session_key)
    old = client.session
    manual(client, department)
    old.save()
    assert client.get(home).context["total"] == 1
    drafts = Session.objects.filter(session_key__startswith="iv:")
    record = drafts.get()
    assert record.expire_date <= timezone.now() + timedelta(hours=2)
    assert SessionStore(session_key=record.pk).load() == {}
    outsider = Client()
    outsider.cookies[settings.SESSION_COOKIE_NAME] = record.pk
    assert outsider.get(home).status_code == 302
    assert record.pk.encode() not in client.get(home).content
    stale = _revision(client, department)
    client.post(home, {"action": "clear", "revision": stale})
    assert client.get(home).context["total"] == 1
    client.post(home, {"action": "clear", "revision": stale, "clear": "yes"})
    client.post(_url(department, "admit-manual"), {"revision": stale, "email": "a@example.test"})
    assert client.get(home).context["total"] == 0
    manual(client, department)
    revision = _revision(client, department)
    drafts.update(expire_date=timezone.now() - timedelta(seconds=1))
    assert _revision(client, department) != revision
    assert not client.get(home).context["total"]
    manual(client, department)
    old = client.session
    old.cycle_key()
    client.cookies[settings.SESSION_COOKIE_NAME] = old.session_key
    assert client.get(home).context["total"] == 0
    manual(client, department)
    assert drafts.count() == 2
    client.post(reverse("accounts-logout"))
    assert drafts.count() == 1
    assert not Session.objects.filter(pk=auth.pk).exists()


@pytest.mark.parametrize(
    "change",
    ["publication", "identity", "sender", "expiry", "source", "quota", "audit", "noop", "late"],
)
def test_group_is_atomic(client, enabled, provider, change, settings, monkeypatch):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    manual(client, department)
    person = Person.objects.create(
        department=department, first_name="Sam", email="sam@example.test"
    )
    client.post(
        _url(department, "admit-select", "person"),
        {"action": "all", "revision": _revision(client, department)},
    )
    payload = _confirmation(_review(client, department))
    if change == "publication":
        _publish_invitation(enabled)
    elif change == "identity":
        _admit(enabled, "sam@example.test")
    elif change == "sender":
        provider.sender_identity = MailAddress("New", "other@example.test")
    elif change == "expiry":
        now = timezone.now()
        monkeypatch.setattr(timezone, "now", lambda: now + timedelta(minutes=16))
    elif change == "source":
        person.email = "new@example.test"
        person.save()
    elif change == "quota":
        settings.PRIVACY_INVITATION_DEPARTMENT_HOUR = 1
    elif change == "audit":

        def fail(**kwargs):
            raise RuntimeError("Audit unavailable")

        monkeypatch.setattr(delivery, "record_event", fail)
    elif change == "noop":
        monkeypatch.setattr(delivery, "queue_invitations", lambda **kwargs: 0)
    elif change == "late":
        admit = invitation_confirmation._admit_locked

        def fail_second(**kwargs):
            if kwargs["row"].target:
                raise ValidationError("Changed")
            return admit(**kwargs)

        monkeypatch.setattr(invitation_confirmation, "_admit_locked", fail_second)
    send = _url(department, "send-invitations")
    client.post(send, payload)
    client.post(send, payload)
    assert not PrivacyInvitation.objects.exists()
    assert PrivacySubject.objects.count() == int(change == "identity")
    person.refresh_from_db()
    assert person.privacy_subject_id is None
    assert client.get(home).context["total"] == 2


def test_confirmed_duplicates_conflicts_and_mixed_resend(client, enabled, provider):
    actor, department = enabled
    client.force_login(actor)
    subject = _admit(enabled)
    PrivacySubject.objects.filter(pk=subject.pk).update(invitation_state=InvitationState.UNKNOWN)
    Person.objects.create(department=department, privacy_subject=subject, email=subject.email)
    PhonebookEntry.objects.create(
        department=department, privacy_subject=subject, personal_email=subject.email
    )
    home = _url(department, "invitations")
    for kind in ("person", "phonebook"):
        url = _url(department, "admit-select", kind)
        assert not client.get(url).context["records"]
        client.post(
            url, {"action": "all", "answers": "all", "revision": _revision(client, department)}
        )
    manual(client, department)
    page = client.get(home)
    assert page.context["total"] == 2 and page.context["counts"]["ready"] == 1
    [repeat, fresh] = page.context["page"]
    assert repeat.intent and "unklar" in repeat.reason
    assert fresh.ready
    client.post(
        home,
        {
            "action": "resend",
            "entry": repeat.entry["id"],
            "intent": repeat.intent,
            "revision": page.context["revision"],
        },
    )
    review = _review(client, department)
    assert [r.repeat for r in review.context["group"]] == [True, False]
    assert "doppelte Nachricht möglich" in review.content.decode()
    send = _url(department, "send-invitations")
    client.post(send, _confirmation(review))
    assert PrivacyInvitation.objects.count() == 2
    delivery.run_delivery_batch()
    client.post(send, _confirmation(review))
    assert len(provider.messages) == 2 and PrivacyInvitation.objects.count() == 2
    for first in ("Alex", "Other"):
        client.post(
            _url(department, "admit-manual"),
            {
                "email": "shared@example.test",
                "first_name": first,
                "revision": _revision(client, department),
            },
        )
    page = client.get(home)
    assert page.context["counts"]["check"] == 2 and page.context["total"] == 2


@pytest.mark.django_db(transaction=True)
def test_concurrent_first_open_mutation_and_confirmation(client, enabled, provider, settings):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    key = client.session.session_key

    def race(url, payloads):
        barrier = Barrier(2)

        def run(data):
            try:
                browser = Client()
                browser.cookies[settings.SESSION_COOKIE_NAME] = key
                barrier.wait(timeout=10)
                response = browser.get(url) if data is None else browser.post(url, data)
                return response.status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, payloads))

    assert race(home, [None, None]) == [200, 200]
    assert Session.objects.filter(session_key__startswith="iv:").count() == 1
    revision = _revision(client, department)
    assert race(
        _url(department, "admit-manual"),
        [{"email": f"test{i}@example.test", "revision": revision} for i in range(2)],
    ) == [302, 302]
    assert client.get(home).context["total"] == 1
    payload = _confirmation(_review(client, department))
    assert race(_url(department, "send-invitations"), [payload, payload]) == [302, 302]
    assert PrivacyInvitation.objects.count() == PrivacySubject.objects.count() == 1
    assert client.get(home).context["total"] == 0


def test_mixed_preparation_removal_stale_import_and_ambiguous_station(client, enabled, provider):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    person = Person.objects.create(
        department=department, first_name="Person", email="p@example.test"
    )
    contact = PhonebookEntry.objects.create(
        department=department, first_name="Contact", personal_email="c@example.test"
    )
    for kind in ("person", "phonebook"):
        client.post(
            _url(department, "admit-select", kind),
            {"action": "all", "revision": _revision(client, department)},
        )
    manual(client, department)
    Station.objects.create(department=department, name="Nord", short_code="N")
    Station.objects.create(department=department, name="South", short_code="Nord")
    csv = _url(department, "admit-csv")

    def stage():
        response = client.post(
            csv,
            {
                "action": "preview",
                "csv": SimpleUploadedFile(
                    "file.csv",
                    b"email;station\nvalid@example.test;N\nambiguous@example.test;Nord\n",
                ),
                "revision": _revision(client, department),
            },
        )
        assert b"nicht eindeutig" in response.content
        return {
            "action": "import",
            "revision": response.context["revision"],
            "preview": response.context["nonce"],
        }

    stale = stage()
    valid = stage()
    client.post(csv, stale)
    assert client.get(home).context["total"] == 3
    client.post(csv, valid)
    page = client.get(home)
    assert {row.origin for row in page.context["page"]} == {
        "Personal",
        "Telefonbuch",
        "CSV",
        "Manuell",
    }
    assert page.context["counts"]["ready"] == 4
    review = _review(client, department)
    assert len(review.context["group"]) == 4
    entry = review.context["group"][0].entry
    client.post(
        home, {"action": "remove", "revision": review.context["revision"], "entry": entry["id"]}
    )
    client.post(_url(department, "send-invitations"), _confirmation(review))
    assert client.get(home).context["total"] == 3
    person.refresh_from_db()
    contact.refresh_from_db()
    assert person.privacy_subject_id is contact.privacy_subject_id is None
    assert not PrivacySubject.objects.exists() and not PrivacyInvitation.objects.exists()


def test_selection_rechecks_revocation_and_confirmation_authority(client, enabled, provider):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    manual(client, department)
    subject = _admit(enabled, "revoked@example.test")
    PrivacySubject.objects.filter(pk=subject.pk).update(
        access_revoked_at=timezone.now(), access_email_digest=None
    )
    manual(client, department, subject.email)
    review = _review(client, department)
    [excluded] = review.context["excluded"]
    assert excluded.reason == "Zugang entzogen"
    blocked = client.get(home)
    assert _url(department, "matching-detail", "subject", subject.pk).encode() in blocked.content
    assert len(review.context["group"]) == 1
    send = _url(department, "send-invitations")
    payload = _confirmation(review)
    other = Client()
    other.force_login(actor)
    other.post(send, payload)
    assert not PrivacyInvitation.objects.exists()
    csrf = Client(enforce_csrf_checks=True)
    csrf.cookies = client.cookies.copy()
    assert csrf.post(send, payload).status_code == 403
    assert csrf.post(home, {"action": "preview"}).status_code == 403
    DepartmentMembership.objects.filter(department=department, user=actor).update(
        status="SUSPENDED"
    )
    assert client.post(send, payload).status_code in (403, 404)
    for path in (
        home,
        _url(department, "csv-template"),
        _url(department, "admit-select", "person"),
    ):
        assert client.get(path, HTTP_HX_REQUEST="true").status_code in (403, 404)
    assert not PrivacyInvitation.objects.exists() and PrivacySubject.objects.count() == 1


def test_changed_resend_intent_is_not_reused(client, enabled, provider):
    actor, department = enabled
    client.force_login(actor)
    subject = _admit(enabled)
    PrivacySubject.objects.filter(pk=subject.pk).update(invitation_state=InvitationState.FAILED)
    manual(client, department, subject.email)
    home = _url(department, "invitations")
    page = client.get(home)
    [row] = page.context["page"]
    assert row.intent and not row.ready
    PrivacySubject.objects.filter(pk=subject.pk).update(invitation_state=InvitationState.UNKNOWN)
    client.post(
        home,
        {
            "revision": page.context["revision"],
            "action": "resend",
            "entry": row.entry["id"],
            "intent": row.intent,
        },
    )
    [changed] = client.get(home).context["page"]
    assert changed.intent != row.intent and not changed.ready
    client.post(
        _url(department, "send-invitations"),
        {"subjects": [subject.pk], "confirm": "yes", "resend": "yes"},
    )
    assert not PrivacyInvitation.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_logout_prevents_inflight_stale_write(client, enabled, settings, monkeypatch):
    actor, department = enabled
    client.force_login(actor)
    revision = _revision(client, department)
    key = client.session.session_key
    entered, go = Event(), Event()
    lock = invitation_drafts._lock_inventory_department

    def pause(actor, department):
        entered.set()
        assert go.wait(15)
        return lock(actor, department)

    def write():
        try:
            browser = Client()
            browser.cookies[settings.SESSION_COOKIE_NAME] = key
            return browser.post(
                _url(department, "admit-manual"), {"email": "a@example.test", "revision": revision}
            ).status_code
        finally:
            close_old_connections()

    monkeypatch.setattr(invitation_drafts, "_lock_inventory_department", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(write)
        try:
            assert entered.wait(10)
            assert client.post(reverse("accounts-logout")).status_code == 302
        finally:
            go.set()
        assert future.result(timeout=15) == 403
    assert not Session.objects.filter(session_key__startswith="iv:").exists()
    assert not PrivacySubject.objects.exists()


@pytest.mark.parametrize("size", [1, 1000])
def test_large_selection_and_filter(client, enabled, provider, size):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    PhonebookEntry.objects.bulk_create(
        [
            PhonebookEntry(
                department=department,
                first_name=f"Contact{i}",
                last_name="Test",
                personal_email=f"contact{i}@example.test",
            )
            for i in range(size)
        ]
    )
    Person.objects.bulk_create(
        [
            Person(
                department=department,
                first_name=f"Name{i}",
                last_name="Selected" if i < 500 else "Other",
                email=f"name{i}@example.test",
            )
            for i in range(size)
        ]
    )
    for kind in ("phonebook", "person"):
        url = _url(department, "admit-select", kind)
        with measured(kind, size):
            page = client.get(url)
        assert page.context["page"].paginator.count == size
    count = min(size, 500)
    with measured("bulk", count):
        client.post(url, {"revision": page.context["revision"], "action": "all", "q": "Selected"})
    with measured("filter", count):
        result = client.post(home, {"q": "Selected"}, HTTP_HX_REQUEST="true")
    assert result.context["counts"]["ready"] == count
    with measured("large preview", count):
        preview = client.post(home, {"revision": result.context["revision"], "action": "preview"})
    assert len(preview.context["group"]) == min(count, 100)
    if size == 1000:
        with measured("large confirm", 100):
            client.post(_url(department, "send-invitations"), _confirmation(preview))
        assert PrivacyInvitation.objects.count() == 100
        assert client.get(home).context["total"] == 400


def test_existing_group_cost(client, enabled, provider):
    actor, department = enabled
    client.force_login(actor)
    subjects = [_admit(enabled, f"member{i}@example.test") for i in range(100)]
    home = _url(department, "invitations")
    revision = _revision(client, department)
    with measured("existing plan", 100):
        client.post(
            home, {"revision": revision, "action": "subjects", "subjects": [s.pk for s in subjects]}
        )
    revision = _revision(client, department)
    with measured("existing preview", 100):
        preview = client.post(home, {"revision": revision, "action": "preview"})
    with measured("existing confirm", 100):
        client.post(_url(department, "send-invitations"), _confirmation(preview))
    assert PrivacyInvitation.objects.count() == 100


def select_source(client, department, kind="person", query="", *, answers=""):
    return client.post(
        _url(department, "admit-select", kind),
        {
            "revision": _revision(client, department),
            "action": "all",
            "q": query,
            "answers": answers,
        },
    )


@pytest.mark.parametrize("kind", ["person", "both", "manual", "phonebook", "phonebook_both"])
def test_prospective_assessment_and_ready_subset(client, enabled, provider, kind):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    for i, first in enumerate(("Max", "MAX")):
        values = dict(department=department, first_name=first, last_name="Mueller")
        if kind.startswith("phonebook"):
            PhonebookEntry.objects.create(**values, personal_email=f"max{i}@example.test")
        else:
            Person.objects.create(**values, email=f"max{i}@example.test")
    before = AuditEvent.objects.count()
    if kind == "manual":
        client.post(
            _url(department, "admit-manual"),
            {
                "revision": _revision(client, department),
                "email": "max0@example.test",
                "first_name": "Max",
                "last_name": "Mueller",
            },
        )
    else:
        select_source(
            client,
            department,
            "phonebook" if kind.startswith("phonebook") else "person",
            "" if kind.endswith("both") else "max0@",
        )
    manual(client, department, "safe@example.test")
    for _ in range(2):
        preview = _review(client, department)
        assert [r.admission.email for r in preview.context["group"]] == (
            ["max0@example.test", "safe@example.test"]
            if kind == "phonebook"
            else ["safe@example.test"]
        )
        assert len(preview.context["excluded"]) == {
            "phonebook": 0,
            "both": 2,
            "phonebook_both": 2,
        }.get(kind, 1)
        if kind != "phonebook":
            assert _url(department, "matching").encode() in preview.content
        assert not PrivacySubject.objects.exists() and not PrivacyInvitation.objects.exists()
        assert (
            not IdentityReconciliation.objects.exists() and not OperationalCleanup.objects.exists()
        )
        assert AuditEvent.objects.count() == before
    client.post(_url(department, "send-invitations"), _confirmation(preview))
    assert PrivacyInvitation.objects.count() == len(preview.context["group"])
    assert client.get(home).context["total"] == len(preview.context["excluded"])


def test_manual_auto_link_and_concurrent_conflict(client, enabled, provider):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    person = Person.objects.create(
        department=department, first_name="Ada", last_name="Test", email="ada@example.test"
    )
    manual(client, department)
    client.post(
        _url(department, "admit-manual"),
        {
            "revision": _revision(client, department),
            "first_name": "Ada",
            "last_name": "Test",
            "email": person.email,
        },
    )
    preview = _review(client, department)
    assert len(preview.context["group"]) == 2 and not PrivacySubject.objects.exists()
    other = Person.objects.create(
        department=department, first_name="Ada", last_name="Test", email="other@example.test"
    )
    send = _url(department, "send-invitations")
    client.post(send, _confirmation(preview))
    assert not PrivacyInvitation.objects.exists() and not PrivacySubject.objects.exists()
    assert client.get(home).context["total"] == 2
    other.last_name = "Another"
    other.save()
    client.post(send, _confirmation(preview))
    assert not PrivacySubject.objects.exists()
    client.post(send, _confirmation(_review(client, department)))
    person.refresh_from_db()
    assert person.privacy_subject_id and PrivacyInvitation.objects.count() == 2


def test_pending_and_reviewed_assignment(client, enabled, provider):
    actor, department = enabled
    client.force_login(actor)
    subject = _admit(enabled, first_name="Alex", last_name="Test")
    person = Person.objects.create(department=department, first_name="Alex", last_name="Test")
    [case] = reconcile_identities(actor=actor, department=department)
    select_source(client, department)
    home = _url(department, "invitations")
    page = client.get(home)
    [row] = page.context["page"]
    client.post(
        home,
        {
            "action": "complete",
            "revision": page.context["revision"],
            "entry": row.entry["id"],
            "email": subject.email,
        },
    )
    assert client.get(home).context["counts"]["check"] == 1
    _resolve(actor, department, case)
    person.refresh_from_db()
    assert person.privacy_subject_id == subject.pk
    PrivacySubject.objects.create(
        department=department, first_name="Alex", last_name="Test", email="different@example.test"
    )
    client.post(
        home, {"action": "clear", "clear": "yes", "revision": _revision(client, department)}
    )
    select_source(client, department, answers="all")
    preview = _review(client, department)
    assert preview.context["group"][0].subject.pk == subject.pk
    client.post(_url(department, "send-invitations"), _confirmation(preview))
    assert PrivacyInvitation.objects.get().subject_id == subject.pk


def expect_answer(subject):
    PrivacyPolicy.objects.filter(department=subject.department).update(
        expect_phonebook_consent=True
    )
    PhonebookEntry.objects.create(
        department=subject.department, privacy_subject=subject, first_name="Contact"
    )


def detail_plan(client, department, subject):
    drafts = Session.objects.filter(session_key__startswith="iv:")
    before = list(drafts.values_list("pk", "session_data", "expire_date"))
    detail = client.get(_url(department, "detail", "subject", subject.pk))
    assert b"Einladung planen" in detail.content and b"?subject=" not in detail.content
    assert detail.context["subject_token"].encode() in detail.content
    assert list(drafts.values_list("pk", "session_data", "expire_date")) == before
    page = client.post(
        _url(department, "invitations"),
        {"action": "prepare_subject", "reference": detail.context["subject_token"]},
    )
    assert page.context["subject_token"].encode() in page.content
    assert b'name="email"' not in page.content
    return {
        "action": "add_subject",
        "revision": page.context["revision"],
        "reference": page.context["subject_token"],
    }


@pytest.mark.parametrize("state", ["new", "admitted", "resend"])
def test_detail_reference(client, enabled, provider, state):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    subject = (
        PrivacySubject.objects.create(department=department, email="new@example.test")
        if state == "new"
        else _admit(enabled)
    )
    expect_answer(subject)
    if state == "resend":
        PrivacySubject.objects.filter(pk=subject.pk).update(invitation_state=InvitationState.SENT)
    payload = detail_plan(client, department, subject)
    client.post(home, payload)
    page = client.get(home)
    [row] = page.context["page"]
    assert row.entry["kind"] == "subject" and row.entry["pk"] == str(subject.pk)
    if state == "resend":
        assert row.intent and not row.ready
        client.post(
            home,
            {
                "action": "resend",
                "revision": page.context["revision"],
                "intent": row.intent,
                "entry": row.entry["id"],
            },
        )
    preview = _review(client, department)
    subject.refresh_from_db()
    assert bool(subject.admitted_at) == (state != "new")
    assert not PrivacyInvitation.objects.exists()
    client.post(_url(department, "send-invitations"), _confirmation(preview))
    assert PrivacyInvitation.objects.get().subject_id == subject.pk
    assert PrivacySubject.objects.count() == 1


@pytest.mark.parametrize(
    "change",
    [
        "correct",
        "reassignment",
        "revoke",
        "close",
        "merge",
        "stale",
        "tamper",
        "disabled",
        "foreign",
        "login",
    ],
)
@pytest.mark.parametrize("existing", [False, True])
def test_detail_rejects_changed_reference(client, enabled, change, existing):
    actor, department = enabled
    client.force_login(actor)
    _reauth(client)
    home = _url(department, "invitations")
    subject = _admit(enabled)
    expect_answer(subject)
    if existing:
        client.post(home, detail_plan(client, department, subject))
    payload = detail_plan(client, department, subject)

    def stored():
        return Session.objects.get(session_key__startswith="iv:").session_data

    original = stored()
    if change in ("correct", "reassignment", "revoke"):
        _change(
            client,
            department,
            subject,
            "correct" if change == "reassignment" else change,
            email="other@example.test",
        )
        subject.refresh_from_db()
        if change == "reassignment":
            assert subject.email == "other@example.test"
            assert _admit(enabled).pk != subject.pk
        elif change == "correct":
            assert subject.email == "other@example.test"
        else:
            assert subject.access_revoked_at
    elif change == "close":
        contact = PhonebookEntry.objects.get(privacy_subject=subject)
        url = reverse("reference-data-phonebook-offboard", args=(department.id, contact.pk))
        page = client.get(url)
        client.post(url, {"confirmed": "on", "confirmation": page.context["token"]})
        subject.refresh_from_db()
        assert subject.closed_at
    elif change == "merge":
        _merge((actor, department, _admit(enabled, "other@example.test")), subject)
    elif change == "stale":
        edit = (
            {"action": "subjects", "subjects": [subject.pk]}
            if existing
            else {"action": "clear", "clear": "yes"}
        )
        client.post(home, {**edit, "revision": payload["revision"]})
        assert stored() != original
        original = stored()
    elif change == "login":
        subject.refresh_from_db()
        other_client = Client()
        other_client.force_login(actor)
        payload["reference"] = subject_token(
            other_client.get(_url(department, "detail", "subject", subject.pk)).wsgi_request,
            subject,
            payload["revision"],
        )
    elif change == "tamper":
        payload["reference"] += "x"
    elif change == "foreign":
        foreign = Department.objects.create(name="Foreign", short_code="FOR", created_by=actor)
        other = PrivacySubject.objects.create(department=foreign, email=subject.email)
        payload["reference"] = subject_token(
            client.get(home).wsgi_request, other, payload["revision"]
        )
    else:
        apply_state(enabled, False)
        assert client.post(home, payload).status_code == 403
        assert stored() == original
        assert (
            b"Einladung planen"
            not in client.get(_url(department, "detail", "subject", subject.pk)).content
        )
        return
    before = PrivacySubject.objects.count()
    client.post(home, payload)
    assert stored() == original
    assert client.get(home).context["total"] == int(existing)
    assert PrivacySubject.objects.count() == before and not PrivacyInvitation.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["clear", "expire", "logout", "confirm"])
def test_delayed_filter_cannot_restore_draft(
    client, enabled, provider, settings, monkeypatch, change
):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    key = client.session.session_key
    manual(client, department)
    payload = _confirmation(_review(client, department))
    entered, go = Event(), Event()
    original = invitation_views.Plan

    def pause(*args, **kwargs):
        assert not connection.in_atomic_block
        entered.set()
        assert go.wait(15)
        return original(*args, **kwargs)

    def read():
        try:
            browser = Client()
            browser.cookies[settings.SESSION_COOKIE_NAME] = key
            return browser.post(home, {"q": "first"}, HTTP_HX_REQUEST="true").status_code
        finally:
            close_old_connections()

    drafts = Session.objects.filter(session_key__startswith="iv:")
    monkeypatch.setattr(invitation_views, "Plan", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(read)
        try:
            assert entered.wait(10)
            with measured("concurrent source", 1), transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '2s'")
                lock_department_sources(department.pk)
                Person.objects.create(department=department, first_name="Other")
            if change == "clear":
                client.post(
                    home, {"revision": payload["revision"], "action": "clear", "clear": "yes"}
                )
            elif change == "expire":
                drafts.update(expire_date=timezone.now() - timedelta(seconds=1))
            elif change == "logout":
                client.post(reverse("accounts-logout"))
            else:
                client.post(_url(department, "send-invitations"), payload)
                assert PrivacyInvitation.objects.count() == 1
            state = list(drafts.values_list("session_data", "expire_date"))
        finally:
            go.set()
        assert future.result(timeout=15) == 200
    assert list(drafts.values_list("session_data", "expire_date")) == state
    if change == "logout":
        assert not state
    else:
        assert client.get(home).context["total"] == 0


@pytest.mark.django_db(transaction=True)
def test_preview_racing_clear(client, enabled, provider, settings):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    manual(client, department)
    key = client.session.session_key
    revision = _revision(client, department)
    barrier = Barrier(2)

    def run(action):
        try:
            browser = Client()
            browser.cookies[settings.SESSION_COOKIE_NAME] = key
            barrier.wait(timeout=10)
            return browser.post(home, {"revision": revision, "action": action, "clear": "yes"})
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        preview, clear = pool.map(run, ["preview", "clear"])
    page = client.get(home)
    assert clear.status_code == 302 and page.context["revision"] != revision
    assert page.context["total"] == int(preview.status_code == 200)
    if preview.status_code == 200:
        assert preview.context["revision"] == page.context["revision"]
    assert not PrivacySubject.objects.exists() and not PrivacyInvitation.objects.exists()


def test_download_and_reads_do_not_lock_sources(client, enabled):
    actor, department = enabled
    client.force_login(actor)

    def check(execute, sql, params, many, context):
        assert "pg_advisory_xact_lock" not in sql
        return execute(sql, params, many, context)

    with connection.execute_wrapper(check):
        assert client.get(_url(department, "csv-template")).status_code == 200
        assert not Session.objects.filter(session_key__startswith="iv:").exists()
        url = _url(department, "admit-select", "person")
        revision = client.get(url).context["revision"]
        assert client.post(url, {"revision": revision, "q": "Test", "page": 2}).status_code == 200
        assert client.get(_url(department, "invitations")).status_code == 200


def test_detail_first_post_rejects_reassigned_address(client, enabled):
    actor, department = enabled
    client.force_login(actor)
    _reauth(client)
    subject = _admit(enabled)
    expect_answer(subject)
    detail = client.get(_url(department, "detail", "subject", subject.pk))
    payload = {"action": "prepare_subject", "reference": detail.context["subject_token"]}
    home = _url(department, "invitations")
    csrf = Client(enforce_csrf_checks=True)
    csrf.cookies = client.cookies.copy()
    assert csrf.post(home, payload).status_code == 403
    _change(client, department, subject, "correct", email="new@example.test")
    assert _admit(enabled).pk != subject.pk
    assert client.post(home, payload).status_code == 302
    assert not Session.objects.filter(session_key__startswith="iv:").exists()
    assert not PrivacyInvitation.objects.exists()


def test_refresh_corrected_detail_and_review(client, enabled, provider):
    actor, department = enabled
    client.force_login(actor)
    _reauth(client)
    subject = _admit(enabled)
    expect_answer(subject)
    home = _url(department, "invitations")
    send = _url(department, "send-invitations")
    client.post(home, detail_plan(client, department, subject))
    _change(client, department, subject, "correct", email="current@example.test")
    subject.refresh_from_db()
    listing = client.get(home)
    [stale] = listing.context["page"]
    assert stale.reason == CHANGED and b"Einladung planen" in listing.content
    client.post(home, detail_plan(client, department, subject))
    [fresh] = client.get(home).context["page"]
    assert fresh.ready and fresh.entry["identity"] == identity_stamp(subject)
    assert fresh.entry["owner"] == fresh.entry["pk"] == str(subject.pk)
    assert fresh.admission.email == "current@example.test"
    old = _confirmation(_review(client, department))
    client.post(home, detail_plan(client, department, subject))
    assert _revision(client, department) != old["revision"]
    client.post(send, old)
    assert not PrivacyInvitation.objects.exists()
    client.post(send, _confirmation(_review(client, department)))
    queued = PrivacyInvitation.objects.get().subject
    assert queued.pk == subject.pk and queued.email == "current@example.test"


def test_bulk_cannot_downgrade_detail(client, enabled):
    actor, department = enabled
    client.force_login(actor)
    _reauth(client)
    subject = _admit(enabled)
    home = _url(department, "invitations")

    def bulk():
        picker = _url(department, "admit-select", "people")
        revision = _revision(client, department)
        page = client.post(picker, {"revision": revision, "answers": "all"})
        [choice] = page.context["records"]
        token = choice["token"]
        if choice["added"]:
            assert not token
            # Recreate a valid current signature despite the missing checkbox.
            contact = candidate(
                selection_rows(department, "phonebook").get(privacy_subject=subject)
            )
            subject.refresh_from_db()
            token = selection_token(
                "people",
                revision,
                f"subject:{subject.pk}",
                contact.fingerprint + identity_stamp(subject),
            )
        client.post(picker, {"action": "add", "selection": token, "revision": revision})
        [row] = client.get(home).context["page"]
        return row

    first = bulk()
    assert "identity" not in first.entry and first.origin == "Weitere Person"
    expect_answer(subject)
    client.post(home, detail_plan(client, department, subject))
    [bound] = client.get(home).context["page"]
    subject.refresh_from_db()
    assert bound.entry["identity"] == identity_stamp(subject)
    assert bound.origin == "Telefonbuch"
    assert bulk().entry == bound.entry
    _change(client, department, subject, "correct", email="current@example.test")
    stale = bulk()
    assert stale.reason == CHANGED and stale.entry == bound.entry


def test_detail_resend_requires_current_identity(client, enabled):
    actor, department = enabled
    client.force_login(actor)
    subject = _admit(enabled)
    expect_answer(subject)
    PrivacySubject.objects.filter(pk=subject.pk).update(invitation_state=InvitationState.SENT)
    home = _url(department, "invitations")
    client.post(home, detail_plan(client, department, subject))
    [row] = client.get(home).context["page"]
    client.post(
        home,
        {
            "action": "resend",
            "revision": _revision(client, department),
            "entry": row.entry["id"],
            "intent": row.intent,
        },
    )
    client.post(home, detail_plan(client, department, subject))
    [duplicate] = client.get(home).context["page"]
    assert duplicate.repeat and duplicate.ready
    PrivacySubject.objects.filter(pk=subject.pk).update(first_name="Updated")
    client.post(home, detail_plan(client, department, subject))
    [changed] = client.get(home).context["page"]
    assert changed.intent and changed.intent != row.intent and not changed.ready
    assert "resend" not in changed.entry and not PrivacyInvitation.objects.exists()


def test_detail_refresh_at_capacity(client, enabled):
    actor, department = enabled
    client.force_login(actor)
    subject = _admit(enabled)
    expect_answer(subject)
    home = _url(department, "invitations")
    manual(client, department)
    client.post(home, detail_plan(client, department, subject))
    Person.objects.bulk_create(
        [Person(department=department, email=f"p{i}@example.test") for i in range(498)]
    )
    select_source(client, department)

    def entries():
        return [
            r.entry for n in range(1, 6) for r in client.post(home, {"page": n}).context["page"]
        ]

    before = entries()
    assert len(before) == 500 and before[1]["pk"] == str(subject.pk)
    PrivacySubject.objects.filter(pk=subject.pk).update(first_name="Updated")
    subject.refresh_from_db()
    for _ in range(2):
        payload = detail_plan(client, department, subject)
        client.post(home, payload)
        assert _revision(client, department) != payload["revision"]
    after = entries()
    assert after[1]["identity"] == identity_stamp(subject)
    assert after[:1] + after[2:] == before[:1] + before[2:]
    revision = _revision(client, department)
    manual(client, department, "overflow@example.test")
    assert _revision(client, department) == revision and client.get(home).context["total"] == 500


def _elements(node):
    yield node
    for child in node.children:
        if not isinstance(child, str):
            yield from _elements(child)


def _assert_picker(response, url, *, fragment=False, destination="2"):
    root = parse_html(response.content.decode())
    if fragment:
        assert dict(root.attributes)["id"] == "selection-results"
    else:
        [root] = [e for e in _elements(root) if dict(e.attributes).get("id") == "selection"]
        form = dict(root.attributes)
        assert root.name == "form" and form["method"] == "post"
        assert "hx-trigger" not in form and form["hx-sync"] == "this:replace"
        assert form["hx-target"] == "#selection-results" and form["hx-swap"] == "outerHTML"
        assert set(form["hx-disabled-elt"].split(", ")) == {
            "#selection-fields",
            "#selection-filter",
            "#selection-reset",
        }
        inputs = {
            dict(e.attributes).get("name"): dict(e.attributes).get("value")
            for e in _elements(root)
            if e.name == "input"
        }
        assert inputs["csrfmiddlewaretoken"] and inputs["revision"] == response.context["revision"]

    requests = []
    buttons = []
    for element in _elements(root):
        attrs = dict(element.attributes)
        assert not any(key.startswith("x-on:") for key in attrs)
        if attrs.keys() & {"hx-post", "hx-get", "hx-put", "hx-delete", "hx-patch", "hx-boost"}:
            requests.append((element.name, attrs.get("hx-post"), attrs.get("hx-trigger")))
        if element.name == "button":
            assert attrs.get("type", "submit") == "submit"
            assert attrs.get("form", "selection") == "selection"
            buttons.append((attrs.get("name"), attrs.get("value"), attrs.get("id")))
    if fragment:
        assert not requests
    else:
        assert requests == [("div", url, "input target:#id_q delay:300ms, change target:select")]
        assert "hidden" in dict(next(e for e in _elements(root) if e.name == "button").attributes)
        assert any(e.name == "noscript" for e in _elements(root))
        # Enter uses the first submitter, which filters without an action.
        assert buttons[:3] == [
            (None, None, "selection-filter"),
            (None, None, None),
            ("action", "reset", "selection-reset"),
        ]
        buttons = buttons[3:]
    assert buttons == [
        ("action", "page", None),
        ("action", "clear", None),
        ("action", "all", None),
        ("page", destination, None),
        ("action", "add", None),
    ]


@pytest.mark.parametrize(
    ("kind", "model", "address"),
    [("person", Person, "email"), ("phonebook", PhonebookEntry, "personal_email")],
)
def test_selection_filter_reset(client, enabled, kind, model, address):
    actor, department = enabled
    client.force_login(actor)
    manual(client, department)
    home = _url(department, "invitations")
    url = _url(department, "admit-select", "people")
    model.objects.bulk_create(
        [
            model(
                department=department,
                first_name=f"Demo{i:03}",
                last_name="Test",
                **{address: f"demo{i}@example.test"},
            )
            for i in range(102)
        ]
    )
    first = client.get(url)
    assert "Zurücksetzen" in first.content.decode()
    _assert_picker(first, url)
    revision = first.context["revision"]
    a, b = first.context["records"][:2]
    second = client.post(
        url, {"revision": revision, "selection": [a["token"], b["token"]], "page": 2}
    )
    _assert_picker(second, url, destination="1")
    c, d = second.context["records"]
    back = client.post(
        url, {"revision": revision, "selection": second.context["carried"], "page": 1}
    )
    assert [r["checked"] for r in back.context["records"]] == [True, True] + [False] * 98
    narrowed = client.post(
        url,
        {
            "revision": revision,
            "q": b["candidate"].email,
            "selection": [*second.context["carried"], c["token"]],
        },
    )
    [visible] = narrowed.context["records"]
    assert visible["checked"]
    assert b"1 Treffer" in narrowed.content and b'id="id_q"' in narrowed.content
    live = client.post(
        url, {"revision": revision, "q": b["candidate"].email}, HTTP_HX_REQUEST="true"
    )
    assert b"1 Treffer" in live.content and b'id="id_q"' not in live.content
    # F04: a live fragment still offers native actions. Select exactly the displayed
    # page even when the next search has already been typed but has not fired.
    refreshed = client.post(
        url, {"revision": revision, "q": "Demo", "selection": c["token"]}, HTTP_HX_REQUEST="true"
    )
    _assert_picker(refreshed, url, fragment=True)
    assert refreshed.context["carried"] == [c["token"]]
    shown = [r["token"] for r in refreshed.context["records"]]
    marked = client.post(
        url,
        {
            "action": "page",
            "revision": revision,
            "visible": shown,
            "selection": refreshed.context["carried"],
            "q": d["candidate"].email,
        },
    )
    assert b'id="id_q"' in marked.content
    assert marked.context["carried"] == [c["token"], *shown]
    [unseen] = marked.context["records"]
    assert not unseen["checked"]

    # Uncheck b, then check d on the last page. Only a and c are carried.
    last = client.post(
        url, {"revision": revision, "page": 2, "selection": narrowed.context["carried"]}
    )
    assert [r["checked"] for r in last.context["records"]] == [True, False]
    payload = {
        "action": "reset",
        "revision": revision,
        "page": 2,
        "current_page": 2,
        "station": "obsolete",
        "declared": "yes",
        "address": "no",
        "q": "obsolete",
        "selection": [*last.context["carried"], *(r["token"] for r in last.context["records"])],
    }
    for fragment in (False, True):
        with measured("reset", kind):
            reset = client.post(url, payload, HTTP_HX_REQUEST="true" if fragment else "false")
        assert reset.status_code == 200 and reset.context["revision"] == revision
        assert reset.context["page"].number == 1 and b"102 Treffer" in reset.content
        assert not any(reset.context["filter_form"].cleaned_data.values())
        assert (b'id="id_q"' in reset.content) is not fragment
        checked = [r["token"] for r in reset.context["records"] if r["checked"]]
        assert checked == [reset.context["records"][0]["token"]]
        assert reset.context["carried"] == payload["selection"][1:]
    for invalid in ({"revision": "stale"}, {"selection": "tampered"}):
        assert client.post(url, {**payload, **invalid}).status_code == 302
    selected = checked + reset.context["carried"]
    clear = client.post(
        url, {"action": "clear", "revision": revision, "selection": selected, "q": "Demo000"}
    )
    assert not clear.context["carried"] and len(clear.context["records"]) == 1
    assert not clear.context["records"][0]["checked"]
    draft = client.get(home)
    assert draft.context["total"] == 1 and draft.context["revision"] == revision
    assert not PrivacySubject.objects.exists() and not PrivacyInvitation.objects.exists()
    assert model.objects.filter(privacy_subject=None).count() == 102
    assert (
        client.post(url, {"action": "add", "selection": selected, "revision": revision}).status_code
        == 302
    )
    assert {row.admission.email for row in client.get(home).context["page"]} == {
        "first@example.test",
        a["candidate"].email,
        c["candidate"].email,
        d["candidate"].email,
    }

    # Reproduce F03 from a server-rendered filtered page, then submit the reset controls.
    revision = _revision(client, department)
    criteria = {"answers": "all", "q": b["candidate"].email, "declared": "no", "address": "yes"}
    filtered = client.post(url, {"revision": revision, **criteria})
    assert filtered.context["page"].paginator.count == 1
    restored = client.post(url, {"action": "reset", "revision": revision, **criteria})
    assert b"102 Treffer" in restored.content
    controls = restored.context["filter_form"]
    assert not controls["q"].value() and b["candidate"].email not in str(controls["q"])
    for name in ("station", "origin", "answers", "declared", "address"):
        assert '<option value="" selected>' in str(controls[name])
    defaults = {field.name: field.value() or "" for field in controls}
    assert defaults == dict.fromkeys(
        ("q", "station", "origin", "answers", "declared", "address"), ""
    )
    client.post(url, {"action": "all", "revision": revision, **defaults})
    assert client.get(home).context["total"] == 103


def test_draft_filter_and_clear(client, enabled, provider):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    empty = client.get(home).content.decode()
    assert "Noch keine Einladungen geplant" in empty
    assert _url(department, "csv-template") in empty
    assert not any(key in empty for key in ("draft-filter", "Liste leeren", "Versand prüfen"))
    manual(client, department)
    manual(client, department, "second@example.test")
    preview = _review(client, department)
    assert "Zurückgestellt" not in preview.content.decode()
    assert b"2 Einladungen versenden" in preview.content
    revision = preview.context["revision"]
    result = client.post(home, {"q": "absent"})
    html = result.content.decode()
    assert "Keine Treffer" in html and "Noch keine Einladungen" not in html
    assert "Gefiltert: 0 von 2" in html and "Zurücksetzen" in html
    assert html.count("Liste leeren") == 1
    forms = [e for e in _elements(parse_html(html)) if e.name == "form"]
    [filters] = [e for e in forms if dict(e.attributes).get("id") == "draft-filter"]
    elements = list(_elements(filters))
    assert "hidden" in dict(next(e for e in elements if e.name == "button").attributes)
    assert any(e.name == "noscript" for e in elements)
    assert all(dict(e.attributes).get("name") != "action" for e in elements)
    assert [
        dict(e.attributes)["hx-trigger"] for e in elements if "hx-post" in dict(e.attributes)
    ] == ["input target:#draft-q delay:300ms, change target:select"]
    [clear] = [
        e for e in forms if any(dict(i.attributes).get("name") == "clear" for i in _elements(e))
    ]
    assert dict(clear.attributes)["method"] == "post"
    controls = [dict(e.attributes) for e in _elements(clear) if e.name in ("button", "input")]
    assert not any(c.get("type") == "checkbox" for c in controls)
    payload = {c["name"]: c["value"] for c in controls if c["name"] != "csrfmiddlewaretoken"}
    assert payload == {"revision": revision, "action": "clear", "clear": "yes"}
    csrf = Client(enforce_csrf_checks=True)
    csrf.cookies = client.cookies.copy()
    assert csrf.post(home, payload).status_code == 403
    other = Client()
    other.force_login(actor)
    other.post(home, payload)
    client.post(home, {**payload, "revision": "old"})
    filtered = client.post(home, {"q": "first"}, HTTP_HX_REQUEST="true")
    assert filtered.context["total"] == 2 and filtered.context["revision"] == revision
    assert filtered.context["page"].paginator.count == 1 and b"draft-q" not in filtered.content
    assert client.post(home, payload).status_code == 302
    assert not client.get(home).context["total"] and _revision(client, department) != revision
    client.post(_url(department, "send-invitations"), _confirmation(preview))
    assert not PrivacySubject.objects.exists() and not PrivacyInvitation.objects.exists()


def test_unified_origins_and_membership(client, enabled, provider):
    actor, department = enabled
    client.force_login(actor)
    home = _url(department, "invitations")
    url = _url(department, "admit-select", "people")
    station = Station.objects.create(
        department=department, name="Long northern station", short_code="F25"
    )
    member = _admit(enabled, "known@example.test", first_name="Ada", last_name="Nord")
    residual = _admit(enabled, "extra@example.test")
    Person.objects.create(
        department=department,
        privacy_subject=member,
        first_name="Ada",
        last_name="Nord",
        email=member.email,
    )
    for name in ("Alias", "Second"):
        PhonebookEntry.objects.create(
            department=department,
            station=station,
            privacy_subject=member,
            first_name=name,
            personal_email=member.email,
        )
    for model in (Person, PhonebookEntry):
        model.objects.create(department=department, first_name="Ada", last_name="Nord")
    manual(client, department, residual.email)
    revision = _revision(client, department)

    def filter_rows(**data):
        return client.post(url, {"revision": revision, "answers": "all", **data})

    with measured("mixed draft", 4) as queries:
        page = filter_rows()
    assert len(queries) < 45
    assert len(page.context["records"]) == 4 and page.context["available"] == 3
    assert page.content.count(b'name="visible"') == 3
    assert b"Long northern station" not in page.content
    assert b"Personal und Telefonbuch" in page.content
    assert len(filter_rows(address="no").context["records"]) == 2
    [extra] = filter_rows(origin="subject").context["records"]
    assert extra["added"] and not extra["token"]
    assert len(filter_rows(origin="person").context["records"]) == 2
    assert len(filter_rows(origin="phonebook").context["records"]) == 2
    criteria = dict(origin="person", station=station.pk, q="  Alias ", declared="no", address="yes")
    with measured("combined", 4) as queries:
        filtered = filter_rows(**criteria)
    assert len(queries) < 45
    [known] = filtered.context["records"]
    assert known["stations"] == ["F25"] and known["candidate"].pk == member.pk
    token = known["token"]
    switched = filter_rows(origin="phonebook", selection=token)
    assert (
        not switched.context["carried"]
        and sum(row["checked"] for row in switched.context["records"]) == 1
    )
    assert not any(row["checked"] for row in filter_rows(origin="person").context["records"])
    filter_rows(action="add", selection=[token, token])
    draft = client.get(home)
    assert draft.context["total"] == 2
    [entry] = [r for r in draft.context["page"] if r.subject == member]
    assert entry.station == "F25" and entry.origin == "Personal und Telefonbuch"
    assert entry.entry["kind"] == "person"
    preview = _review(client, department)
    assert b"F25" in preview.content and b"Long northern station" not in preview.content
    assert not PrivacyInvitation.objects.exists()
    revision = _revision(client, department)
    for origin in ("person", "phonebook", ""):
        result = filter_rows(origin=origin, q="Second")
        assert "Bereits hinzugefügt".encode() in result.content
        assert not result.context["available"] and b'name="visible"' not in result.content
        assert b'value="all">Alle Treffer' not in result.content

    member.refresh_from_db()
    source = candidate(selection_rows(department, "person").get(privacy_subject=member))
    duplicate = selection_token(
        "people", revision, f"subject:{member.pk}", source.fingerprint + identity_stamp(member)
    )
    filter_rows(action="add", selection=duplicate)
    assert _revision(client, department) == revision
    client.post(home, {"action": "remove", "entry": entry.entry["id"], "revision": revision})
    revision = _revision(client, department)
    assert filter_rows(**criteria).context["available"] == 1
    client.post(home, {"action": "clear", "clear": "yes", "revision": revision})
    revision = _revision(client, department)
    assert filter_rows().context["available"] == 4


def test_unified_capacity_and_cost(client, enabled):
    actor, department = enabled
    client.force_login(actor)
    url = _url(department, "admit-select", "people")
    counts = []
    before = 0
    for size in (1, 150, 500):
        Person.objects.bulk_create(
            [
                Person(
                    department=department,
                    first_name="Batch",
                    last_name="Group" if i >= 480 else "Other",
                    email=f"batch{i}@example.test",
                )
                for i in range(before, size)
            ]
        )
        with measured("unified render", size) as queries:
            page = client.get(url)
        assert page.context["available"] == size
        counts.append(len(queries))
        before = size
    assert counts == [counts[0]] * 3 and counts[0] < 45
    revision = page.context["revision"]
    tokens: list[str] = []
    for number in range(1, 6):
        result = client.post(url, {"revision": revision, "page": number})
        tokens.extend(row["token"] for row in result.context["records"])
    # Group sorts before Other. Leave ten of the twenty matches out.
    with measured("explicit", 490) as queries:
        client.post(url, {"revision": revision, "action": "add", "selection": tokens[10:]})
    assert len(queries) < 60
    revision = _revision(client, department)
    data = {
        "q": "Group",
        "origin": "person",
        "address": "yes",
        "declared": "no",
        "revision": revision,
    }
    with measured("filtered draft", 500) as queries:
        filtered = client.post(url, data, HTTP_HX_REQUEST="true")
    assert len(queries) < 45
    assert filtered.context["available"] == 10 and filtered.context["page"].paginator.count == 20
    assert filtered.content.count("Bereits hinzugefügt".encode()) == 10
    assert "Alle Treffer zur Liste hinzufügen (10)".encode() in filtered.content
    with measured("filtered addition", 10) as queries:
        client.post(url, {**data, "action": "all"})
    assert len(queries) < 60
    assert client.get(_url(department, "invitations")).context["total"] == 500
    last = client.post(url, {"revision": _revision(client, department), "page": 5})
    assert (
        not last.context["available"] and last.content.count("Bereits hinzugefügt".encode()) == 100
    )
    assert not PrivacySubject.objects.exists() and not PrivacyInvitation.objects.exists()


def test_unified_legacy_and_foreign_targets(client, enabled):
    actor, department = enabled
    client.force_login(actor)
    other = Department.objects.create(name="Foreign", short_code="OTH", created_by=actor)
    foreign = Person.objects.create(department=other, first_name="Foreign")
    local = PrivacySubject.objects.create(department=department, email="linked@example.test")
    person = Person.objects.create(
        department=department, privacy_subject=local, first_name="Linked", email=local.email
    )
    picker = _url(department, "admit-select", "people")
    home = _url(department, "invitations")
    revision = client.get(picker).context["revision"]
    wrong = candidate(selection_rows(other, "person").get(pk=foreign.pk))
    bad = selection_token("people", revision, f"person:{foreign.pk}", wrong.fingerprint)
    data = {"action": "add", "revision": revision}
    client.post(picker, {**data, "selection": bad})
    assert _revision(client, department) == revision
    [choice] = client.post(picker, {"revision": revision, "answers": "all"}).context["records"]
    source = candidate(selection_rows(department, "person").get(pk=person.pk))
    old = selection_token("person", revision, person.pk, source.fingerprint)
    client.post(_url(department, "admit-select", "person"), {**data, "selection": old})
    draft = client.get(home)
    [row] = draft.context["page"]
    assert row.entry["pk"] == str(person.pk) and not row.subject.admitted_at
    assert not PrivacyInvitation.objects.exists()
    client.post(home, {"action": "clear", "clear": "yes", "revision": draft.context["revision"]})
    revision = _revision(client, department)
    [choice] = client.post(picker, {"revision": revision, "answers": "all"}).context["records"]
    person.privacy_subject = None
    person.save()
    client.post(picker, {"action": "add", "revision": revision, "selection": choice["token"]})
    assert _revision(client, department) == revision and not client.get(home).context["total"]


def test_unified_csv_owner_and_independent_matches(client, enabled):
    actor, department = enabled
    client.force_login(actor)
    member = _admit(enabled)
    url = _url(department, "admit-csv")
    csv = SimpleUploadedFile("members.csv", b"email\nmember@example.test\n")
    preview = client.post(
        url, {"revision": _revision(client, department), "action": "preview", "csv": csv}
    )
    client.post(
        url,
        {
            "revision": preview.context["revision"],
            "action": "import",
            "preview": preview.context["nonce"],
        },
    )
    Person.objects.create(department=department, first_name="Same", email=member.email)
    PhonebookEntry.objects.create(
        department=department, first_name="Same", personal_email=member.email
    )
    picker = _url(department, "admit-select", "people")
    response = client.post(
        picker, {"revision": _revision(client, department), "answers": "all", "q": member.email}
    )
    rows = response.context["records"]
    assert len(rows) == 3 and response.context["available"] == 2
    assert [r["origin"] for r in rows if r["added"]] == ["Weitere Person"]
    assert not Person.objects.exclude(privacy_subject=None).exists()
    assert not PhonebookEntry.objects.exclude(privacy_subject=None).exists()
