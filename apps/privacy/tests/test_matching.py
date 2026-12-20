# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import perf_counter

import pytest
from django.db import close_old_connections, connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership
from apps.personnel.models import Person
from apps.privacy.models import (
    IdentityReconciliation,
    PrivacyInvitation,
    PrivacySubject,
    SubjectDuplicateReview,
)
from apps.privacy.tests.portal_setup import activate, apply_state
from apps.privacy.tests.test_consent_engine import _merge, _publish, _submit, _version
from apps.privacy.tests.test_consent_engine import tenant as consent_tenant  # noqa: F401
from apps.privacy.tests.test_overview import (
    _compare,
    _confirmation,
    _merge_confirmation,
    _reauth,
    _url,
)
from apps.privacy.types import ConsentState, DataScope
from apps.reference_data.models import PhonebookEntry

pytestmark = pytest.mark.django_db


@pytest.fixture
def tenant(request):
    return request.getfixturevalue("consent_tenant")


def pair_url(department, first, second):
    return (
        _url(department, "identity-action", "consolidate", "subject", first.pk)
        + f"?candidate={second.pk}"
    )


def test_worklist_and_links(client, tenant):
    actor, department, subject = tenant
    client.force_login(actor)
    person = Person.objects.create(department=department, first_name="Person")
    contacts = [
        PhonebookEntry.objects.create(department=department, first_name=f"Contact {n}")
        for n in range(2)
    ]
    home = _url(department, "matching")
    assert client.get(home).context["page"].paginator.count == 0
    unlinked = client.get(home, {"attention": "unlinked"})
    assert unlinked.context["unlinked_count"] == 4
    assert {r.id for r in unlinked.context["rows"]} == {
        subject.pk,
        person.pk,
        contacts[0].pk,
        contacts[1].pk,
    }
    assert [
        r.id
        for r in client.post(home, {"status": "all", "station": subject.station_id}).context["rows"]
    ] == [subject.pk]
    assert not IdentityReconciliation.objects.exists()
    detail = _url(department, "matching-detail", "subject", subject.pk)
    page = client.get(detail)
    assert page.context["nav_privacy"][1]["active"] and b"Personal suchen" in page.content
    records: list[Person | PhonebookEntry] = [person, *contacts]
    for record in records:
        kind = "person" if record == person else "phonebook"
        url = (
            _url(department, "identity-action", "link", kind, record.pk)
            + f"?candidate={subject.pk}"
        )
        assert client.post(url, _confirmation(client, url)).status_code == 302
        record.refresh_from_db()
        assert record.privacy_subject_id == subject.pk
    page = client.post(home, {"status": "linked"})
    [row] = page.context["rows"]
    assert row.id == subject.pk and row.phones == 2 and row.in_personnel
    assert (
        page.context["unlinked_count"] == 0 and b"Personal suchen" not in client.get(detail).content
    )
    _reauth(client)
    url = _url(department, "identity-action", "correct", "phonebook", contacts[0].pk) + "?detach=1"
    assert client.post(url, _confirmation(client, url)).status_code == 302
    assert PhonebookEntry.objects.get(privacy_subject=subject) == contacts[1]
    assert AuditEvent.objects.filter(action="privacy.identity_match_confirmed").count() == 3
    assert IdentityReconciliation.objects.filter(
        status="REJECTED", phonebook_entry=contacts[0]
    ).exists()
    assert client.post(home, {"status": "unlinked"}).context["rows"][0].id == contacts[0].pk


def test_proposals_and_conflicts(client, tenant):
    actor, department, subject = tenant
    client.force_login(actor)
    subject.station = None
    subject.save()
    record = Person.objects.create(
        department=department, first_name=subject.first_name, last_name=subject.last_name
    )
    home = _url(department, "matching")
    client.post(_url(department, "reconcile"))
    proposal = client.post(home, {"status": "proposal"})
    assert {r.id for r in proposal.context["rows"]} == {subject.pk, record.pk}
    second = PrivacySubject.objects.create(
        department=department,
        first_name=subject.first_name,
        last_name=subject.last_name,
        email="another@example.test",
    )
    client.post(_url(department, "reconcile"))
    conflicts = client.post(home, {"status": "conflict"})
    assert conflicts.context["duplicate_count"] == 1 and conflicts.context["identity_count"] == 2
    assert conflicts.context["rows"] and all(r.conflict for r in conflicts.context["rows"])
    assert len(client.get(home).context["rows"]) == 3
    review = SubjectDuplicateReview.objects.get()
    url = _url(department, "identity-action", "duplicate", "subject", review.pk)
    assert (
        client.post(url, {**_compare(client, url, second), "action": "reject"}).status_code == 302
    )
    client.post(_url(department, "reconcile"))
    assert not client.get(home, {"attention": "duplicates"}).context["rows"]


@pytest.mark.parametrize("kind", ["person", "phonebook"])
def test_draft_reference(client, tenant, kind):
    actor, department, subject = tenant
    client.force_login(actor)
    record = (Person if kind == "person" else PhonebookEntry).objects.create(
        department=department, first_name="Missing"
    )
    detail = _url(department, "matching-detail", kind, record.pk)
    select = _url(department, "admit-select", kind)
    assert b"Zur Einladung" not in client.get(detail).content
    _publish(tenant)
    activate(tenant)
    for _ in range(2):
        view = client.get(detail)
        assert b"Zur Einladung vormerken" in view.content
        post = {
            "action": "add",
            "selection": view.context["selection"],
            "revision": view.context["revision"],
        }
        client.post(select, post)
    [row] = client.get(_url(department, "invitations")).context["page"]
    assert row.reason == "E-Mail fehlt" and row.entry["pk"] == str(record.pk)
    view = client.get(detail)
    post.update(selection=view.context["selection"], revision=view.context["revision"])
    record.first_name = "Changed"
    record.save()
    client.post(select, post)
    assert client.get(_url(department, "invitations")).context["revision"] == post["revision"]
    apply_state(tenant, False)
    assert client.post(select, post).status_code == 403
    record.refresh_from_db()
    assert not record.privacy_subject_id and PrivacySubject.objects.get() == subject
    assert not PrivacyInvitation.objects.exists() and not subject.admitted_at


def test_search_privacy_and_bounds(client, tenant):
    actor, department, subject = tenant
    client.force_login(actor)
    home = _url(department, "matching")
    detail = _url(department, "matching-detail", "subject", subject.pk)
    select = _url(department, "identity-action", "select", "subject", subject.pk)
    other = PrivacySubject.objects.create(department=department, email="other@example.test")
    compare = pair_url(department, subject, other)
    _reauth(client)
    csrf = Client(enforce_csrf_checks=True)
    csrf.force_login(actor)
    for path in (home, select, compare):
        assert csrf.post(path, {"q": "secret"}, HTTP_HX_REQUEST="true").status_code == 403
        assert b"secret@example.test" not in client.get(path, {"q": "secret@example.test"}).content
    before = AuditEvent.objects.count()
    previous = 0
    counts: dict[str, int] = {}
    for size in (1, 225, 1000):
        people = Person.objects.bulk_create(
            [
                Person(
                    department=department,
                    first_name="Synthetic",
                    last_name=f"{i:04}",
                    email=f"synthetic{i}@example.test",
                )
                for i in range(previous, size)
            ]
        )
        IdentityReconciliation.objects.bulk_create(
            [
                IdentityReconciliation(
                    department=department,
                    person=p,
                    subject=subject,
                    status="CONFLICT",
                    basis="SELECTED",
                    conflict="IDENTITY_CHANGED",
                    identity_fingerprint="0" * 64,
                )
                for p in people
            ]
        )
        previous = size
        for label, url, data in (
            ("default", home, None),
            ("filtered", home, {"q": "Synthetic", "status": "all"}),
            ("candidates", select, {"q": "Synthetic"}),
            ("detail", detail, None),
            ("compare", compare, None),
            ("consequences", compare, _compare(client, compare, subject)),
        ):
            start = perf_counter()
            with CaptureQueriesContext(connection) as queries:
                response = client.get(url) if data is None else client.post(url, data)
            print(label, size, len(queries), round((perf_counter() - start) * 1000, 1))
            assert response.status_code == 200 and "no-store" in response["Cache-Control"]
            assert b'hx-history="false"' in response.content
            assert not any("pg_advisory_xact_lock(" in query["sql"] for query in queries)
            assert counts.setdefault(label, len(queries)) == len(queries)
            if label == "default":
                assert response.context["page"].paginator.count == size + 1
                assert len(response.context["rows"]) == min(size + 1, 100)
                assert response.context["identity_count"] == size
            if label == "consequences":
                assert response.context["kept"]["subject"] == subject
            if label in ("filtered", "candidates"):
                assert data is not None
                assert response.context["page"].paginator.count == size
                assert b"?q=" not in response.content
                if size > 100:
                    page = client.post(url, {**data, "page": 2}, HTTP_HX_REQUEST="true")
                    assert page.context["page"].number == 2 and b"<html" not in page.content
                    assert b'name="q"' not in page.content
                    assert "HX-Request" in page["Vary"]
                    restored = client.post(
                        url, data, HTTP_HX_REQUEST="true", HTTP_HX_HISTORY_RESTORE_REQUEST="true"
                    )
                    assert b"<html" in restored.content
    assert (
        IdentityReconciliation.objects.filter(
            status="CONFLICT", identity_fingerprint="0" * 64
        ).count()
        == 1000
        and not SubjectDuplicateReview.objects.exists()
    )
    assert not Person.objects.exclude(privacy_subject=None).exists()
    assert AuditEvent.objects.count() == before


@pytest.mark.parametrize(
    "change",
    [
        "direction",
        "pair",
        "login",
        "no_review",
        "tamper",
        "access",
        "decision",
        "permission",
        "expired",
    ],
)
def test_direction_and_consequences_are_bound(client, tenant, change):
    actor, department, subject = tenant
    client.force_login(actor)
    _reauth(client)
    second = PrivacySubject.objects.create(department=department, email="second@example.test")
    third = PrivacySubject.objects.create(department=department, email="third@example.test")
    url = pair_url(department, subject, second)
    if change == "decision":
        version = _version(tenant, DataScope.PERSONNEL)
        portal = _publish(tenant, version)
    assert (
        b"checked" not in client.get(url).content.split(b"<fieldset")[-1].split(b"</fieldset>")[0]
    )
    data = _merge_confirmation(client, url, second)
    if change == "direction":
        data["survivor"] = str(subject.pk)
    elif change == "pair":
        url = pair_url(department, subject, third)
        data["survivor"] = str(third.pk)
    elif change == "login":
        client = Client()
        client.force_login(actor)
        _reauth(client)
    elif change == "no_review":
        data["review_token"] = _compare(client, url, second)["review_token"]
    elif change == "tamper":
        data["review_token"] += "x"
    elif change == "access":
        PrivacySubject.objects.filter(pk=subject.pk).update(access_changed_at=timezone.now())
    elif change == "decision":
        _submit(tenant, portal, {version.definition_id: ConsentState.DECLINED})
    elif change == "permission":
        DepartmentMembership.objects.filter(user=actor).delete()
    else:
        session = client.session
        session["recent_reauthentication_at"] = 1
        session.save()
    result = client.post(url, data)
    if change == "expired":
        assert result["Location"].startswith(reverse("accounts-reauthenticate"))
    elif change == "permission":
        assert result.status_code in (403, 404)
    else:
        assert result.status_code == 302 and result["Location"] == url
    assert not PrivacySubject.objects.exclude(merged_into=None).exists()


@pytest.mark.parametrize("reverse_direction", [True, False])
def test_reviewed_family_merge(client, tenant, reverse_direction):
    actor, department, subject = tenant
    client.force_login(actor)
    _reauth(client)
    other = PrivacySubject.objects.create(department=department, email="second@example.test")
    retired = PrivacySubject.objects.create(department=department, email="old@example.test")
    _merge(tenant, retired)
    version = _version(tenant, DataScope.PERSONNEL)
    declaration = _submit(
        tenant, _publish(tenant, version), {version.definition_id: ConsentState.DECLINED}
    )
    PrivacySubject.objects.filter(pk=other.pk).update(access_revoked_at=timezone.now())
    url = pair_url(department, subject, other)
    survivor = other if reverse_direction else subject
    data = _compare(client, url, survivor)
    stage = client.post(url, data)
    assert b"old@example.test" in stage.content and b"Entzogen" in stage.content
    assert b"Einwilligung abgelehnt" in stage.content
    assert PrivacySubject.objects.filter(merged_into=None).count() == 2
    post = {
        **data,
        "action": "consolidate",
        "confirm": "on",
        "review_token": stage.context["review_token"],
    }
    assert client.post(url, post).status_code == 302
    assert client.post(url, post).status_code == 404
    assert PrivacySubject.objects.filter(merged_into=survivor).count() == 2
    declaration.refresh_from_db()
    assert declaration.subject_id == subject.pk
    other.refresh_from_db()
    assert other.access_revoked_at


@pytest.mark.django_db(transaction=True)
def test_racing_final_reviews(client, tenant):
    actor, department, subject = tenant
    other = PrivacySubject.objects.create(department=department, email="other@example.test")
    url = pair_url(department, subject, other)
    barrier = Barrier(2)

    def prepare(survivor):
        browser = Client()
        browser.force_login(actor)
        _reauth(browser)
        return browser, _merge_confirmation(browser, url, survivor)

    attempts = [prepare(subject), prepare(other)]

    def submit(attempt):
        browser, data = attempt
        try:
            barrier.wait(timeout=15)
            return browser.post(url, data).status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, attempts))
    assert sorted(results)[0] == 302 and max(results) in (403, 404)
    assert PrivacySubject.objects.filter(merged_into=None).count() == 1
    assert AuditEvent.objects.filter(action="privacy.subjects_consolidated").count() == 1
