# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import perf_counter, time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection
from django.template.loader import render_to_string
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership
from apps.personnel.models import Person
from apps.privacy.models import (
    EffectiveConsent,
    EffectiveScopeConsent,
    IdentityReconciliation,
    OperationalCleanup,
    PrivacyDeclaration,
    PrivacyInvitation,
    PrivacySubject,
    SubjectDuplicateReview,
)
from apps.privacy.tests.portal_setup import activate, apply_state
from apps.privacy.tests.test_consent_engine import _merge, _publish, _submit, _version, _withdraw
from apps.privacy.tests.test_consent_engine import tenant as consent_tenant  # noqa: F401
from apps.privacy.tests.test_overview import (
    _compare,
    _confirmation,
    _expected,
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
    overview = client.get(home)
    assert overview.context["page"].paginator.count == 0
    actions = (
        overview.content.decode()
        .split(f'action="{_url(department, "reconcile")}"')[1]
        .split("</form>")[0]
    )
    assert 'name="csrfmiddlewaretoken"' in actions
    assert 'href="?manual=1">Manuell vergleichen</a>' in actions
    assert 'type="submit" class="btn btn-outline-primary">Automatisch abgleichen' in actions
    assert client.get(_url(department, "reconcile")).status_code == 405
    unlinked = client.get(home, {"manual": "1"})
    assert b'<h2 class="h4">Manuell vergleichen</h2>' in unlinked.content
    assert unlinked.context["page"].paginator.count == 4
    assert (
        f'href="{_url(department, "matching-detail", "subject", subject.pk)}?manual=1"'
        in unlinked.content.decode()
    )
    assert {r.source.pk for r in unlinked.context["rows"]} == {
        subject.pk,
        person.pk,
        contacts[0].pk,
        contacts[1].pk,
    }
    assert [
        r.source.pk
        for r in client.post(
            home + "?manual=1", {"status": "all", "station": subject.station_id}
        ).context["rows"]
    ] == [subject.pk]
    assert not IdentityReconciliation.objects.exists()
    detail = _url(department, "matching-detail", "subject", subject.pk)
    page = client.get(detail)
    assert page.context["nav_privacy"][2]["active"] and b"Personal zuordnen" in page.content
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
    page = client.post(home, {"status": "decided"})
    [row] = page.context["rows"]
    assert {c.source.pk for c in row.cards} == {
        subject.pk,
        person.pk,
        contacts[0].pk,
        contacts[1].pk,
    }
    assert all(c.owner == subject.pk for c in row.cards)
    assert b"Personal zuordnen" not in client.get(detail).content
    _reauth(client)
    url = _url(department, "identity-action", "correct", "phonebook", contacts[0].pk) + "?detach=1"
    assert client.post(url, _confirmation(client, url)).status_code == 302
    assert PhonebookEntry.objects.get(privacy_subject=subject) == contacts[1]
    assert AuditEvent.objects.filter(action="privacy.identity_match_confirmed").count() == 3
    assert IdentityReconciliation.objects.filter(
        status="REJECTED", phonebook_entry=contacts[0]
    ).exists()
    assert any(
        c.source.pk == contacts[0].pk and not c.owner
        for c in client.post(home, {"status": "decided"}).context["rows"][0].cards
    )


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
    proposal = client.post(home, {"status": "open"})
    assert len(proposal.context["rows"]) == 1
    assert {r.source.pk for r in proposal.context["rows"][0].cards} == {subject.pk, record.pk}
    second = PrivacySubject.objects.create(
        department=department,
        first_name=subject.first_name,
        last_name=subject.last_name,
        email="another@example.test",
    )
    client.post(_url(department, "reconcile"))
    [row] = client.get(home).context["rows"]
    assert row.duplicate and "Konflikt" in row.reasons and len(row.cards) == 3
    assert IdentityReconciliation.objects.filter(status="CONFLICT").count() == 2
    review = SubjectDuplicateReview.objects.get()
    url = _url(department, "identity-action", "duplicate", "subject", review.pk)
    ordinary = client.get(_url(department, "detail", "subject", subject.pk))
    comparison_url = _url(department, "matching") + f"?case=subject:{subject.pk}"
    assert b"Handlungsbedarf" in ordinary.content and comparison_url.encode() in ordinary.content
    assert url.encode() in ordinary.content
    for case in IdentityReconciliation.objects.all():
        link = _url(department, "identity-review", case.pk).encode()
        assert (link in ordinary.content) == (case.subject_id == subject.pk)
    assert client.get(comparison_url).context["comparison"]
    assert b"Einladung planen" not in ordinary.content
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
    ordinary = _url(department, "detail", kind, record.pk)
    _expected(department, actor)
    assert b"Einladung planen" not in client.get(ordinary).content
    assert b"Einladung planen" not in client.get(detail).content
    _publish(tenant)
    activate(tenant)
    for path in (ordinary, detail, detail):
        view = client.get(path)
        assert b"Einladung planen" in view.content
        assert (
            select.encode() in view.content and view.context["selection"].encode() in view.content
        )
        post = {
            "action": "add",
            "selection": view.context["selection"],
            "revision": view.context["revision"],
        }
        assert client.post(select, post).status_code == 302
        draft = client.get(_url(department, "invitations"))
        [row] = draft.context["page"]
        assert row.reason == "E-Mail fehlt" and row.entry["pk"] == str(record.pk)
        for link in (ordinary, detail):
            blocked = client.get(link)
            assert "Bereits hinzugefügt".encode() in blocked.content
            assert not blocked.context["selection"]
        client.post(
            _url(department, "invitations"),
            {"action": "remove", "entry": row.entry["id"], "revision": draft.context["revision"]},
        )
    view = client.get(ordinary)
    post.update(selection=view.context["selection"], revision=view.context["revision"])
    client.post(select, {**post, "selection": post["selection"] + "!"})
    assert client.get(_url(department, "invitations")).context["revision"] == post["revision"]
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
                assert response.context["page"].paginator.count == 1
                assert len(response.context["rows"][0].cards) == size + 1
                assert IdentityReconciliation.objects.count() == size
            if label == "consequences":
                assert response.context["kept"]["subject"] == subject
            if label in ("filtered", "candidates"):
                assert data is not None
                assert response.context["page"].paginator.count == (
                    size if label == "candidates" else 1
                )
                assert b"?q=" not in response.content
                if size > 100 and label == "candidates":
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
        "reauthentication_expired",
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
    before = _business_state()
    result = client.post(url, data)
    assert _business_state() == before
    if change == "reauthentication_expired":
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
    html = stage.content.decode()
    assert survivor.email in html.split("Verbleibende Identität")[1].split("</section>")[0]
    assert "Schritt 2 von 2" in html and 'required id="confirm-merge"' in html
    reviewed = dict(stage.context["outcomes"])[DataScope.PERSONNEL]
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
    event = EffectiveScopeConsent.objects.get(subject=survivor, scope=DataScope.PERSONNEL).event
    assert event.kind == reviewed and event.declaration_id == declaration.pk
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


def _business_state():
    return (
        list(PrivacySubject.objects.order_by("pk").values()),
        list(Person.objects.order_by("pk").values_list("pk", "privacy_subject_id")),
        list(
            PrivacyDeclaration.objects.order_by("pk").values_list(
                "pk", "subject_id", "evidence_digest"
            )
        ),
        list(EffectiveConsent.objects.order_by("pk").values()),
        list(EffectiveScopeConsent.objects.order_by("pk").values()),
        list(OperationalCleanup.objects.order_by("pk").values()),
        AuditEvent.objects.filter(action="privacy.subjects_consolidated").count(),
    )


@pytest.mark.parametrize("stage", ["comparison", "consequences"])
@pytest.mark.parametrize("age", [900, 901])
def test_signed_review_expiry(client, tenant, monkeypatch, stage, age):
    actor, department, subject = tenant
    other = PrivacySubject.objects.create(department=department, email="other@example.test")
    purpose = _version(tenant)
    _submit(tenant, _publish(tenant, purpose), {purpose.definition_id: ConsentState.GRANTED})
    Person.objects.create(department=department, privacy_subject=other)
    client.force_login(actor)
    _reauth(client)
    url = pair_url(department, subject, other)
    now = int(time())
    monkeypatch.setattr("django.core.signing.time", SimpleNamespace(time=lambda: now))
    comparison = stage == "comparison"
    data = (_compare if comparison else _merge_confirmation)(client, url, subject)
    before = _business_state()
    now += age
    _reauth(client)
    response = client.post(url, data)
    if age > 900:
        assert response.status_code == 302 and response["Location"] == url
        assert _business_state() == before
        # A fresh comparison and review succeed under the same live login.
        response = client.post(url, _merge_confirmation(client, url, subject))
    elif comparison:
        assert response.context["kept"]["subject"] == subject
        response = client.post(
            url,
            {
                **data,
                "action": "consolidate",
                "confirm": "on",
                "review_token": response.context["review_token"],
            },
        )
    assert response.status_code == 302
    other.refresh_from_db()
    assert other.merged_into_id == subject.pk


@pytest.mark.parametrize("withdraw", [False, True])
@pytest.mark.parametrize("reverse_direction", [False, True])
def test_individual_purpose_winner(client, tenant, withdraw, reverse_direction):
    actor, department, subject = tenant
    other = PrivacySubject.objects.create(
        department=department,
        first_name=subject.first_name,
        last_name=subject.last_name,
        email="other@example.test",
    )
    second = actor, department, other
    purpose = _version(tenant, title="Vereinsfotos")
    portal = _publish(tenant, purpose)
    _submit(tenant, portal, {purpose.definition_id: ConsentState.GRANTED})
    _submit(
        second,
        portal,
        {purpose.definition_id: ConsentState.GRANTED if withdraw else ConsentState.DECLINED},
    )
    if withdraw:
        _withdraw(second)
    winner = EffectiveConsent.objects.get(subject=other).event
    client.force_login(actor)
    _reauth(client)
    url = pair_url(department, subject, other)
    if reverse_direction:
        client.post(_url(department, "reconcile"))
        review = SubjectDuplicateReview.objects.get()
        url = _url(department, "identity-action", "duplicate", "subject", review.pk)
    survivor = other if reverse_direction else subject
    before = _business_state()
    comparison = client.get(url).content.decode()
    label = "Vereinsfotos · Zweckrevision 1"
    negative = "Einwilligung " + ("widerrufen" if withdraw else "abgelehnt")
    row = comparison.split(label)[1].split("</tr>")[0]
    assert "Einwilligung erteilt" in row and negative in row and row.count("Unterschied") == 1
    data = _compare(client, url, survivor)
    stage = client.post(url, data)
    assert negative in stage.content.decode().split(label)[1].split("</tr>")[0]
    assert _business_state() == before
    client.post(
        url,
        {
            **data,
            "action": "consolidate",
            "confirm": "on",
            "review_token": stage.context["review_token"],
        },
    )
    assert EffectiveConsent.objects.get(subject=survivor).event == winner
    assert PrivacySubject.objects.filter(merged_into=survivor).exists()


def test_individual_history_and_query_counts(client, tenant):
    actor, department, subject = tenant
    other = PrivacySubject.objects.create(department=department, email="other@example.test")
    client.force_login(actor)
    _reauth(client)
    url = pair_url(department, subject, other)
    scoped = _version(tenant, *DataScope, title="Technischer Dienst")
    previous = None
    versions = [scoped]
    counts: dict[str, int] = {}
    for count in (0, 1, 6):
        while len(versions) < count + 1:
            versions.append(_version(tenant, title="Fotos"))
        portal = _publish(tenant, *versions)
        previous = _submit(
            tenant,
            portal,
            {v.definition_id: ConsentState.GRANTED for v in versions},
            previous=previous,
        )
        if count == 6:
            versions[1] = _version(
                tenant, previous=versions[1], title="Fotos", markdown_body="Neue Nutzung"
            )
            _publish(tenant, *versions)
        for label, data in (("compare", None), ("consequences", _compare(client, url, subject))):
            with CaptureQueriesContext(connection) as queries:
                page = client.post(url, data) if data else client.get(url)
            print(label, "individual", count, len(queries))
            assert counts.setdefault(label, len(queries)) == len(queries)
            assert page.status_code == 200
            assert b"Technischer Dienst" not in page.content
        assert [scope for scope, _ in page.context["outcomes"]] == list(DataScope)
        results = page.context["individual"]
        assert len(results) == count
        if count:
            assert results[-1][1] == "CONSENT_GRANTED"
            assert page.context["cards"][1]["individual"][-1][1] is None
    assert results[0] == ("2. Fotos · Zweckrevision 2", None)
    assert "Für das aktuelle Formular nicht mehr anwendbar" in page.content.decode()
    assert (
        "Keine aktuelle Entscheidung"
        in page.content.decode().split("Zweckrevision 2")[1].split("</tr>")[0]
    )
    assert PrivacyDeclaration.objects.filter(subject=subject).count() == 3


def test_stale_individual_consequence(client, tenant):
    actor, department, subject = tenant
    other = PrivacySubject.objects.create(department=department, email="other@example.test")
    purpose = _version(tenant)
    _submit(tenant, _publish(tenant, purpose), {purpose.definition_id: ConsentState.GRANTED})
    client.force_login(actor)
    _reauth(client)
    url = pair_url(department, subject, other)
    data = _merge_confirmation(client, url, subject)
    _withdraw(tenant)
    before = _business_state()
    assert client.post(url, data)["Location"] == url
    assert _business_state() == before


def test_reintroduced_individual_purpose_requires_fresh_answer(client, tenant):
    actor, department, subject = tenant
    other = PrivacySubject.objects.create(department=department, email="other@example.test")
    purpose = _version(tenant, title="Fotos")
    scoped = _version(tenant, DataScope.PERSONNEL)
    _submit(tenant, _publish(tenant, purpose), {purpose.definition_id: ConsentState.GRANTED})
    _publish(tenant, scoped)
    _publish(tenant, scoped, purpose)
    client.force_login(actor)
    _reauth(client)
    url = pair_url(department, subject, other)
    for withdrawn in (False, True):
        if withdrawn:
            _withdraw(tenant)
        stage = client.post(url, _compare(client, url, other))
        assert stage.context["individual"] == [("2. Fotos · Zweckrevision 1", None)]
        assert stage.context["cards"][0]["historical"] == 1
        assert stage.context["cards"][0]["individual"][0][1] is None


def comparison_page(client, department, status="open"):
    home = _url(department, "matching")
    [case] = client.post(home, {"status": status}).context["rows"]
    page = client.get(home, {"case": case.ref})
    assert b"Datenschutzidentit" not in page.content
    assert b"Datensatz-ID" not in page.content
    return page


def test_pre_admission_pair(client, tenant):
    actor, dept, subject = tenant
    client.force_login(actor)
    home = _url(dept, "matching")
    p = Person.objects.create(department=dept, first_name="Oliver", last_name="Wendt")
    entry = PhonebookEntry.objects.create(department=dept, first_name="OLIVER", last_name="Wendt")
    client.post(_url(dept, "reconcile"))
    page = comparison_page(client, dept)
    assert b"Gleiche Person" in page.content and b"Verschiedene Personen" in page.content
    assert not IdentityReconciliation.objects.exists()
    post = {"review": page.context["review"], "decision": "different"}
    client.post(home, post)
    client.post(_url(dept, "reconcile"))
    assert not client.get(home).context["rows"]
    assert PrivacySubject.objects.get() == subject
    page = comparison_page(client, dept, "decided")
    client.post(home, {**post, "decision": "same"})
    assert not IdentityReconciliation.objects.exists()
    client.post(home, {"review": page.context["review"], "decision": "same"})
    p.refresh_from_db()
    entry.refresh_from_db()
    assert p.privacy_subject_id and p.privacy_subject_id == entry.privacy_subject_id
    assert p.privacy_subject is not None
    assert not p.privacy_subject.email and not p.privacy_subject.admitted_at
    assert not PrivacyInvitation.objects.exists() and not PrivacyDeclaration.objects.exists()
    assert not client.get(home).context["rows"]
    assert len(client.get(_url(dept)).context["rows"]) == 2
    _publish(tenant)
    activate(tenant)
    picker = client.get(_url(dept, "admit-select", "people"))
    picker = client.post(
        _url(dept, "admit-select", "people"),
        {"answers": "all", "revision": picker.context["revision"]},
    )
    assert len(picker.context["records"]) == 1


@pytest.mark.parametrize("accept", [True, False])
def test_existing_proposal_group(client, tenant, accept):
    actor, dept, subject = tenant
    client.force_login(actor)
    subject.first_name = "Jan Torben"
    subject.last_name = "Delitz"
    subject.station = None
    subject.save()
    names = dict(department=dept, first_name=subject.first_name, last_name=subject.last_name)
    person = Person.objects.create(**names, privacy_subject=subject, email=subject.email)
    phone = PhonebookEntry.objects.create(**names)
    home = _url(dept, "matching")
    before = comparison_page(client, dept)
    assert len(before.context["comparison"].visible) == 2
    assert not IdentityReconciliation.objects.exists()
    client.post(_url(dept, "reconcile"))
    page = comparison_page(client, dept)
    assert len(page.context["comparison"].visible) == 2
    for ref in (f"person:{person.pk}", f"phonebook:{phone.pk}"):
        assert (
            client.get(home, {"case": ref}).context["comparison"].stamp()
            == page.context["comparison"].stamp()
        )
    client.post(
        home, {"review": page.context["review"], "decision": "same" if accept else "different"}
    )
    phone.refresh_from_db()
    assert phone.privacy_subject_id == (subject.pk if accept else None)
    client.post(_url(dept, "reconcile"))
    assert not client.get(home).context["rows"]
    assert comparison_page(client, dept, "decided").status_code == 200


def test_confirm_different_portal_spelling(client, tenant):
    actor, dept, subject = tenant
    client.force_login(actor)
    subject.first_name = "Mathias"
    subject.last_name = "Bauster"
    subject.admitted_at = timezone.now()
    subject.save()
    purpose = _version(tenant, DataScope.PERSONNEL)
    _submit(
        tenant,
        _publish(tenant, purpose),
        {purpose.definition_id: ConsentState.GRANTED},
        first_name="Mathias",
        last_name="Bauster",
    )
    evidence = list(PrivacyDeclaration.objects.values())
    subject.refresh_from_db()
    names = dict(
        department=dept, privacy_subject=subject, first_name="Mathias", last_name="Baustert"
    )
    Person.objects.create(**names, email=subject.email)
    PhonebookEntry.objects.create(**names, personal_email=subject.email)
    client.post(_url(dept, "reconcile"))
    page = comparison_page(client, dept)
    assert len(page.context["comparison"].visible) == 3 and b"Abweichender Name" in page.content
    client.post(_url(dept, "matching"), {"review": page.context["review"], "decision": "assign"})
    client.post(_url(dept, "reconcile"))
    assert not client.get(_url(dept, "matching")).context["rows"]
    assert list(PrivacyDeclaration.objects.values()) == evidence
    assert PrivacySubject.objects.get().last_name == "Bauster"


@pytest.mark.parametrize("count", [2, 3])
def test_numbered_assignment(client, tenant, count):
    from apps.organizations.models import Station

    actor, dept, subject = tenant
    client.force_login(actor)
    home = _url(dept, "matching")
    fields = dict(first_name="Max", last_name="Müller", department=dept)
    people = [Person.objects.create(**fields) for i in range(count)]
    contacts = [
        PhonebookEntry.objects.create(
            **fields,
            station=Station.objects.create(
                department=dept, short_code=f"F{i}", name=f"Station {i}"
            ),
            function="Dienst",
        )
        for i in range(count)
    ]
    filtered = client.post(
        home, {"station": contacts[0].station_id, "q": "Müller"}, HTTP_HX_REQUEST="true"
    )
    assert len(filtered.context["rows"][0].cards) == count * 2
    page = comparison_page(client, dept)
    assert b"Dienst" in page.content and b"Gleiche Person" not in page.content
    post = {"review": page.context["review"], "decision": "assign"}
    choices = {f"group_{i + count}": str(i + 1) for i in range(count)}
    for invalid in ({}, {**choices, "group_0": "1"}, {**choices, f"group_{count}": "99"}):
        client.post(home, {**post, **invalid})
        assert not IdentityReconciliation.objects.exists() and PrivacySubject.objects.count() == 1
    if count == 2:
        # Duplicate rejection follows creation and linkage of both groups.
        before = AuditEvent.objects.count()
        with (
            patch(
                "apps.privacy.identities.record_event", side_effect=RuntimeError("audit failure")
            ),
            pytest.raises(RuntimeError, match="audit failure"),
        ):
            client.post(home, {**post, **choices})
        assert not IdentityReconciliation.objects.exists()
        assert not SubjectDuplicateReview.objects.exists()
        assert PrivacySubject.objects.get() == subject
        assert not Person.objects.exclude(privacy_subject=None).exists()
        assert not PhonebookEntry.objects.exclude(privacy_subject=None).exists()
        assert AuditEvent.objects.count() == before
    client.post(home, {**post, **choices})
    assert len(set(Person.objects.values_list("privacy_subject_id", flat=True))) == count
    for i, person in enumerate(sorted(people, key=lambda p: p.pk)):
        person.refresh_from_db()
        contacts[i].refresh_from_db()
        assert (
            person.privacy_subject_id
            and person.privacy_subject_id == contacts[i].privacy_subject_id
        )
    client.post(_url(dept, "reconcile"))
    assert not client.get(home).context["rows"]
    assert b"Zusammenf" in comparison_page(client, dept, "decided").content


def test_manual_comparison_stale_and_conflicting(client, tenant):
    from apps.organizations.models import Department, Station

    actor, dept, subject = tenant
    client.force_login(actor)
    home = _url(dept, "matching")
    person = Person.objects.create(
        department=dept, first_name="Anna", last_name="Winter", email="a@example.test"
    )
    station = Station.objects.create(department=dept, short_code="F25", name="Other")
    contacts = [
        PhonebookEntry.objects.create(
            department=dept, first_name="Anne", last_name="Winters", station=s
        )
        for s in (station, subject.station)
    ]
    manual = home + "?manual=1"
    refs = [f"person:{person.pk}", *(f"phonebook:{p.pk}" for p in contacts)]
    foreign = Department.objects.create(name="Foreign", short_code="BAD", created_by=actor)
    other = Person.objects.create(department=foreign, first_name="Anna")
    assert (
        client.post(manual, {"selected": [*refs, f"person:{other.pk}"], "compare": 1}).status_code
        == 404
    )
    assert client.post(manual, {"selected": refs, "q": "missing"}).context["carried"] == sorted(
        refs
    )

    def prepare():
        page = client.post(manual, {"selected": refs, "compare": 1})
        assert b"F25" in page.content and b"STA" in page.content
        return {
            "decision": "assign",
            "review": page.context["review"],
            "group_1": "1",
            "group_2": "1",
        }

    post = prepare()
    client.post(home, {**post, "review": post["review"] + "!"})
    contacts[0].personal_email = "b@example.test"
    contacts[0].save()
    client.post(home, post)
    client.post(home, prepare())
    assert not IdentityReconciliation.objects.exists()
    contacts[0].personal_email = None
    contacts[0].save()
    client.post(home, prepare())
    person.refresh_from_db()
    assert (
        person.privacy_subject_id
        and PhonebookEntry.objects.filter(privacy_subject=person.privacy_subject).count() == 2
    )
    assert person.privacy_subject is not None
    assert not person.privacy_subject.admitted_at and not PrivacyInvitation.objects.exists()


def test_grouped_query_budget_and_reset(client, tenant):
    actor, dept, subject = tenant
    client.force_login(actor)
    home = _url(dept, "matching")
    previous = 0
    count = None
    for size in (1, 150, 500):
        names = [
            dict(department=dept, first_name="Pair", last_name=f"{i:04}")
            for i in range(previous, size)
        ]
        Person.objects.bulk_create([Person(**row) for row in names])
        PhonebookEntry.objects.bulk_create([PhonebookEntry(**row) for row in names])
        previous = size
        start = perf_counter()
        with CaptureQueriesContext(connection) as queries:
            page = client.get(home)
        print("grouped", size, len(queries), round((perf_counter() - start) * 1000, 1))
        assert page.context["page"].paginator.count == size
        assert len(page.context["rows"]) == min(size, 100)
        if count is None:
            count = len(queries)
        assert count == len(queries)
    assert b'form="matching-reset"' in page.content and b"delay:300ms" in page.content
    data = {"q": "Pair", "page": 2}
    second = client.post(home, data, HTTP_HX_REQUEST="true")
    assert second.context["page"].number == 2 and b'name="q"' not in second.content
    assert not {r.ref for r in page.context["rows"]} & {r.ref for r in second.context["rows"]}
    reset = client.post(home, {**data, "q": "missing", "status": "decided", "reset": 1})
    assert reset.context["page"].number == 1 and reset.context["page"].paginator.count == 500


@pytest.mark.parametrize("mode", ["unique", "rejected", "ambiguous", "other_station"])
def test_direct_automatic_boundaries(client, tenant, mode):
    from apps.assignments.models import PersonnelStationAssignment
    from apps.organizations.models import Station

    actor, dept, subject = tenant
    client.force_login(actor)
    person = Person.objects.create(
        department=dept, first_name="Ada", last_name="Winter", email="ADA@example.test"
    )
    entry = PhonebookEntry.objects.create(
        department=dept,
        first_name="Ada",
        last_name="WINTER",
        personal_email="ada@example.test",
        station=subject.station,
    )
    if mode == "ambiguous":
        Person.objects.create(department=dept, first_name="Ada", last_name="Winter")
    if mode == "other_station":
        PersonnelStationAssignment.objects.create(
            person=person,
            assignment_type="HOME",
            valid_from=timezone.now(),
            created_by=actor,
            station=Station.objects.create(department=dept, name="South", short_code="F25"),
        )
    page = comparison_page(client, dept)
    assert PrivacySubject.objects.count() == 1
    if mode == "rejected":
        client.post(
            _url(dept, "matching"), {"review": page.context["review"], "decision": "different"}
        )
    client.post(_url(dept, "reconcile"))
    person.refresh_from_db()
    entry.refresh_from_db()
    if mode == "unique":
        assert person.privacy_subject and person.privacy_subject_id == entry.privacy_subject_id
        assert not person.privacy_subject.admitted_at
        assert AuditEvent.objects.filter(action="privacy.identity_match_auto_linked").count() == 2
    else:
        assert not person.privacy_subject_id and not entry.privacy_subject_id
        assert PrivacySubject.objects.count() == 1
    assert not PrivacyInvitation.objects.exists()


def test_grouped_protected_subjects_and_authority(client, tenant):
    actor, dept, subject = tenant
    client.force_login(actor)
    home = _url(dept, "matching")
    other = PrivacySubject.objects.create(
        department=dept,
        first_name=subject.first_name,
        last_name=subject.last_name,
        email="other@example.test",
    )
    client.post(_url(dept, "reconcile"))
    page = comparison_page(client, dept)
    assert b"Zusammenf" in page.content
    post = {"review": page.context["review"], "decision": "same"}
    client.post(home, post)
    assert not PrivacySubject.objects.filter(merged_into__isnull=False).exists()
    assert SubjectDuplicateReview.objects.get().status == "PROPOSED"
    DepartmentMembership.objects.filter(user=actor).delete()
    assert client.post(home, {**post, "decision": "different"}).status_code in (403, 404)
    assert SubjectDuplicateReview.objects.get().status == "PROPOSED"
    other.refresh_from_db()
    assert not other.merged_into_id


def test_manual_confirmed_candidates_and_insufficient_selection(client, tenant):
    actor, dept, subject = tenant
    client.force_login(actor)
    home = _url(dept, "matching")
    manual = home + "?manual=1"
    names = dict(department=dept, first_name="André", last_name="Hübner")
    person = Person.objects.create(
        **names, privacy_subject=subject, incident_commander_eligible=True
    )
    ref = f"subject:{subject.pk}"
    other = f"person:{person.pk}"
    audit = AuditEvent.objects.count()
    for selected in ([], [other], [ref, ref], [ref, other]):
        page = client.post(manual, {"compare": 1, "selected": selected, "q": "Hübner"})
        assert page.status_code == 200 and b"mindestens zwei verschiedene" in page.content
        [row] = page.context["rows"]
        assert row.ref == ref and row.origin == "Personal"
        assert page.context["selected"] == ([ref] if selected else [])
        destination = _url(dept, "matching-detail", "subject", subject.pk) + "?manual=1"
        cell = " ".join(page.content.decode().split()).split('<th scope="row"')[1].split("</th>")[0]
        assert f'aria-label="{row.name} auswählen"' in cell
        assert f'> <a href="{destination}">{row.name}</a>' in cell
        assert "<label" not in cell and b">Details</a>" not in page.content
        assert (" checked" in cell) == bool(selected)
        assert b"Einsatzleitung" not in page.content and b"Zuordnung best" not in page.content
    assert AuditEvent.objects.count() == audit and not IdentityReconciliation.objects.exists()
    assert client.post(manual, {"compare": 1, "selected": ["invalid"]}).status_code == 404
    for role in ("Wehrführung", "ABC-Dienst"):
        PhonebookEntry.objects.create(
            **names,
            privacy_subject=subject,
            function=role,
            personal_email="linked@example.test" if role == "ABC-Dienst" else None,
        )
    [row] = client.post(manual, {"q": "linked@example.test"}).context["rows"]
    assert row.origin == "Personal und Telefonbuch" and "ABC-Dienst" in row.role
    phone = PhonebookEntry.objects.create(**names)
    result = client.post(manual, {"q": "Hübner"})
    rows = result.context["rows"]
    unlinked = result.content.decode().split(f'value="phonebook:{phone.pk}"')[-1].split("</th>")[0]
    destination = _url(dept, "detail", "phonebook", phone.pk) + "?manual=1"
    assert f'<a href="{destination}">André Hübner</a>' in unlinked
    assert (
        f'href="{_url(dept, "matching-detail", "subject", subject.pk)}?manual=1"'
        in result.content.decode()
    )
    assert {r.ref for r in rows} == {ref, f"phonebook:{phone.pk}"}
    page = client.post(manual, {"compare": 1, "selected": [r.ref for r in rows]})
    assert b"ABC-Dienst" in page.content and b"Einsatzleitung" not in page.content


def test_previous_conflict_with_matching_current_values(client, tenant):
    actor, dept, subject = tenant
    client.force_login(actor)
    subject.first_name, subject.last_name = "Mathias", "Bauster"
    subject.station = None
    subject.save()
    names = dict(
        department=dept, privacy_subject=subject, first_name="Mathias", last_name="Baustert"
    )
    person = Person.objects.create(**names, email=subject.email)
    PhonebookEntry.objects.create(**names, personal_email=subject.email)
    client.post(_url(dept, "reconcile"))
    page = comparison_page(client, dept)
    assert b"Abweichender Name" in page.content and b"Person 1" not in page.content
    subject.last_name = "Baustert"
    subject.save(update_fields=["last_name"])
    assert b"aktuellen Angaben stimmen" in comparison_page(client, dept).content
    client.post(_url(dept, "reconcile"))
    home = _url(dept, "matching")
    invalid = client.post(
        home + "?manual=1",
        {"compare": 1, "selected": [f"person:{person.pk}", f"subject:{subject.pk}"]},
    )
    assert b"mindestens zwei verschiedene" in invalid.content
    page = comparison_page(client, dept)
    assert b"aktuellen Angaben stimmen" in page.content and b"Abweichender Name" not in page.content
    assert b"Person 1" not in page.content and b"Zuordnung best" in page.content
    assert b"row-cols-md-2" in page.content and b"row-cols-xl-3" not in page.content
    client.post(home, {"review": page.context["review"], "decision": "assign"})
    assert not client.get(home).context["rows"]


def test_manual_navigation(client, tenant):
    actor, dept, subject = tenant
    client.force_login(actor)
    manual = _url(dept, "matching") + "?manual=1"
    names = dict(department=dept, first_name="Ada", last_name="Example")
    PhonebookEntry.objects.create(**names, privacy_subject=subject)
    person = Person.objects.create(**names)
    phone = PhonebookEntry.objects.create(**names)
    destinations = {
        f"subject:{subject.pk}": _url(dept, "matching-detail", "subject", subject.pk) + "?manual=1",
        f"person:{person.pk}": _url(dept, "detail", "person", person.pk) + "?manual=1",
        f"phonebook:{phone.pk}": _url(dept, "detail", "phonebook", phone.pk) + "?manual=1",
    }
    audit = AuditEvent.objects.count()
    for page in (
        client.get(manual),
        client.post(
            manual, {"q": "Ada", "selected": [f"person:{person.pk}"]}, HTTP_HX_REQUEST="true"
        ),
    ):
        assert {row.ref for row in page.context["rows"]} == destinations.keys()
        with CaptureQueriesContext(connection) as queries:
            fragment = render_to_string(
                "privacy/_matching_results.html",
                {
                    key: page.context[key]
                    for key in ("department", "manual", "page", "rows", "selected")
                },
            )
        assert len(queries) == 0
        assert fragment in page.content.decode()
        assert ">Details</a>" not in fragment
        for row in page.context["rows"]:
            cell = fragment.split(f'value="{row.ref}"')[1].split("</th>")[0]
            assert (" checked" in cell) == (row.ref in page.context["selected"])
            assert f'<a href="{destinations[row.ref]}">{row.name}</a>' in cell
    for url in destinations.values():
        detail = client.get(url)
        assert detail.status_code == 200
        assert detail.context["nav_privacy"][2]["active"]
        assert f'href="{manual}">Zurück zum manuellen Vergleich' in detail.content.decode()
    assert PrivacySubject.objects.filter(department=dept).count() == 1
    assert not Person.objects.filter(pk=person.pk, privacy_subject__isnull=False).exists()
    assert not PhonebookEntry.objects.filter(pk=phone.pk, privacy_subject__isnull=False).exists()
    assert not IdentityReconciliation.objects.exists()
    assert AuditEvent.objects.count() == audit


def test_identity_search_cards(client, tenant):
    actor, dept, subject = tenant
    client.force_login(actor)
    phone = PhonebookEntry.objects.create(department=dept, first_name="Sample", function="Leitung")
    linked = PhonebookEntry.objects.create(
        department=dept, first_name="Linked", privacy_subject=subject
    )
    for operation, kind, source, title in (
        ("correct", "phonebook", linked, "Zuordnung korrigieren"),
        ("link", "phonebook", phone, "Datenschutzidentität zuordnen"),
        ("select", "subject", subject, "Datensatz zuordnen"),
        ("consolidate", "subject", subject, "Weitere Datenschutzidentität suchen"),
    ):
        url = _url(dept, "identity-action", operation, kind, source.pk)
        page = client.get(url)
        html = page.content.decode()
        assert page.context["nav_privacy"][2]["active"]
        assert f"<title>{title}</title>" in html and f">{title}</h2>" in html
        assert "Datensatz-ID" not in html and "Geben Sie einen Namen" in html
        assert (
            "Keine passenden Datensätze gefunden."
            in client.post(url, {"q": "no-result"}).content.decode()
        )
        if operation == "select":
            result = client.post(url, {"kind": "phonebook", "q": "Sample"}).content.decode()
            assert all(
                text in result
                for text in ("Abteilungsweit", "Leitung", "Nicht hinterlegt", "Zuordnung prüfen")
            )
    counts = []
    for start, size in ((0, 1), (1, 22)):
        PrivacySubject.objects.bulk_create(
            [
                PrivacySubject(
                    department=dept, station=subject.station, email=f"sample{n}@example.test"
                )
                for n in range(start, size)
            ]
        )
        with CaptureQueriesContext(connection) as queries:
            response = client.post(url, {"q": "sample"}, HTTP_HX_REQUEST="true")
        counts.append(len(queries))
        assert response.context["page"].paginator.count == size
        assert len(response.context["page"]) == min(size, 20)
        with CaptureQueriesContext(connection) as rendering:
            fragment = render_to_string(
                "privacy/_candidate_results.html",
                {key: response.context[key] for key in ("operation", "page", "q", "action_url")},
            )
        assert not rendering and fragment == response.content.decode()
        assert "STA" in fragment and "Person ohne Namensangabe" in fragment
        assert "Vergleichen" in fragment and "?q=" not in fragment
    assert counts[0] == counts[1]
    assert client.post(url, {"q": "sample", "page": 2}).context["page"].number == 2


def test_aligned_comparison_and_confirmation(client, tenant):
    actor, dept, subject = tenant
    client.force_login(actor)
    _reauth(client)
    other = PrivacySubject.objects.create(
        department=dept,
        first_name=subject.first_name,
        last_name=subject.last_name,
        email="different@example.test",
    )
    for role in ("Leitung", "Vertretung"):
        PhonebookEntry.objects.create(
            department=dept,
            privacy_subject=other,
            first_name="Contact",
            station=subject.station,
            function=role,
        )
    url = pair_url(dept, subject, other)
    page = client.get(url)
    html = page.content.decode()
    assert "Schritt 1 von 2" in html and "Identitäten zusammenführen" not in html
    assert "Als verschiedene Personen markieren" not in html
    assert html.count("Nachweise öffnen") == 2
    assert "Unterschied" not in html.split('fw-bold">Name')[1].split("</tr>")[0]
    phones = html.split('fw-bold">Telefonbuch')[1].split("</tr>")[0]
    assert phones.count("Unterschied") == 1 and phones.count("STA") == 2
    assert "Leitung" in phones and "Vertretung" in phones
    before = _business_state()
    data = _merge_confirmation(client, url, other)
    del data["confirm"]
    invalid = client.post(url, data)
    assert invalid.context["form"].has_error("confirm")
    assert invalid.context["kept"]["subject"] == other
    assert invalid.context["review_token"] == data["review_token"]
    assert before == _business_state()
