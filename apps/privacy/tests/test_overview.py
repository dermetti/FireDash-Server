# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import re
from datetime import timedelta
from time import perf_counter, time
from uuid import uuid4

import pytest
from django.contrib.sessions.models import Session
from django.core.exceptions import PermissionDenied
from django.db import OperationalError, connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from lxml.html import fromstring  # type: ignore[import-untyped]

from apps.accounts.models import User
from apps.assignments.models import PersonnelStationAssignment
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.organizations.models import Department, Station
from apps.organizations.tests.test_legal_services import case as _legal_case
from apps.organizations.tests.test_legal_services import start, submit
from apps.outbound_mail.recipients import (
    ReportRecipientError,
    authorized_report_recipient_records,
    report_recipient_email,
)
from apps.outbound_mail.services import (
    get_department_recipient_policy,
    set_department_recipient_policy,
)
from apps.personnel.models import Person
from apps.privacy.access import address_digest
from apps.privacy.decisions import ConsentPurpose, _applicable_purpose_decisions
from apps.privacy.models import (
    ConsentEvent,
    IdentityReconciliation,
    OperationalCleanup,
    PrivacyDeclaration,
    PrivacyInvitation,
    PrivacyPolicy,
    PrivacySubject,
    SubjectDuplicateReview,
)
from apps.privacy.operational_need import set_no_operational_need
from apps.privacy.overview import PrivacyOverview, RowKind
from apps.privacy.tests.portal_setup import activate, apply_state
from apps.privacy.tests.test_consent_engine import (
    _merge,
    _publish,
    _state,
    _submit,
    _version,
    _withdraw,
)
from apps.privacy.tests.test_consent_engine import tenant as consent_tenant  # noqa: F401
from apps.privacy.tests.test_portal_builder import Markup
from apps.privacy.transfers import transfer_candidates
from apps.privacy.types import ConsentAuthenticationMethod, ConsentState, DataScope, DeclarationKind
from apps.reference_data.models import PhonebookEntry
from apps.tablets.models import Tablet
from deploy.tests.test_eula import release as provider_release  # noqa: F401

legal_case = _legal_case
pytestmark = pytest.mark.django_db


@pytest.fixture
def tenant(request):
    return request.getfixturevalue("consent_tenant")


def test_inventory_read_only_and_rendered_filters(client, tenant):
    actor, department, subject = tenant
    person = Person.objects.create(department=department, first_name="Unlinked", last_name="Person")
    PhonebookEntry.objects.create(
        department=department, privacy_subject=subject, first_name="Linked"
    )
    PhonebookEntry.objects.create(
        department=department, privacy_subject=subject, first_name="Second"
    )
    PhonebookEntry.objects.create(department=department, organization_unit="Dispatch")
    inventory = PrivacyOverview(actor=actor, department=department)
    assert [row["id"] for row in inventory.queryset({})] == [subject.id, person.id]
    client.force_login(actor)
    url = reverse("privacy-overview", args=(department.id,))
    response = client.get(url)
    assert response.status_code == 200
    assert b"Unlinked Person" in response.content
    assert b"Dispatch" not in response.content
    assert b"delay:300ms" in response.content
    assert b"Suche und Filter" in response.content
    assert response.content.count(b'id="privacy-metrics"') == 1
    assert b"privacy-attention-heading" not in response.content
    assert b"privacy-pick" not in response.content
    assert all(
        r.status == "Nicht erforderlich" and r.summary == "—" for r in response.context["rows"]
    )
    fragment = client.post(url, {"q": "Second"}, HTTP_HX_REQUEST="true")
    assert fragment.status_code == 200
    assert b"Initial Name" in fragment.content
    assert b"Unlinked Person" not in fragment.content
    assert b'<div id="privacy-results"' in fragment.content
    assert b'id="privacy-filter-form"' not in fragment.content
    assert b'id="privacy-search"' not in fragment.content
    assert (
        b'id="privacy-metrics"' in fragment.content and b'id="privacy-options"' in fragment.content
    )
    assert PrivacySubject.objects.count() == 1


def _url(department, name="overview", *args):
    return reverse(f"privacy-{name}", args=(department.id, *args))


def _expected(department, actor):
    return PrivacyPolicy.objects.create(
        department=department,
        updated_by=actor,
        expect_personnel_consent=True,
        expect_phonebook_consent=True,
        expect_report_recipient_consent=True,
    )


def _reauth(client):
    session = client.session
    session["recent_reauthentication_at"] = time()
    session.save()


def _confirmation(client, url, **fields):
    response = client.get(url)
    assert response.status_code == 200
    return {
        "expected_fingerprint": response.context["form"].initial["expected_fingerprint"],
        "confirm": "on",
        **fields,
    }


def _other(actor):
    department = Department.objects.create(name="Other", short_code="OTH", created_by=actor)
    return department


def test_scope_applicability_and_attention_share_filtered_rows(client, tenant):
    actor, department, subject = tenant
    _expected(department, actor)
    person_version = _version(tenant, DataScope.PERSONNEL)
    contact_version = _version(tenant, DataScope.PHONEBOOK)
    free = _version(tenant, title="Scope-free")
    first = _publish(tenant, person_version, contact_version, free)
    _submit(
        tenant,
        first,
        {
            person_version.definition_id: ConsentState.GRANTED,
            contact_version.definition_id: ConsentState.DECLINED,
            free.definition_id: ConsentState.GRANTED,
        },
    )
    person = Person.objects.create(department=department, privacy_subject=subject)
    for name in ("One contact", "Two contacts"):
        PhonebookEntry.objects.create(
            department=department, privacy_subject=subject, first_name=name
        )
    unlinked = Person.objects.create(department=department, first_name="Unlinked")
    editorial = _version(
        tenant, DataScope.PERSONNEL, previous=person_version, editorial=True, title="Clarification"
    )
    _publish(tenant, editorial, free)
    inv = PrivacyOverview(actor=actor, department=department)
    [row] = inv.queryset({"scope": DataScope.PERSONNEL, "state": ConsentState.GRANTED})
    assert row["id"] == subject.id
    assert row["state_PHONEBOOK"] == _state(tenant, DataScope.PHONEBOOK) == ConsentState.DECLINED
    assert list(inv.queryset({"scope": DataScope.PHONEBOOK, "state": ConsentState.GRANTED})) == []
    assert list(inv.queryset({"scope": DataScope.PERSONNEL, "state": ConsentState.DECLINED})) == []
    assert [r["id"] for r in inv.queryset({"attention": DataScope.PERSONNEL})] == [unlinked.id]
    semantic = _version(tenant, DataScope.PERSONNEL, previous=editorial, title="New purpose")
    _publish(tenant, semantic, free)
    inv = PrivacyOverview(actor=actor, department=department)
    client.force_login(actor)
    attention = next(item for item in inv.attention if item.text.endswith("· Personal"))
    assert attention.count == 2
    activate(tenant)
    for kind in ("person", "phonebook"):
        assert len(client.get(_url(department, "admit-select", kind)).context["records"]) == (
            2 if kind == "person" else 1
        )
    assert client.get(attention.url).context["page"].paginator.count == attention.count
    assert not any(item.text.endswith("· Telefonbuch") for item in inv.attention)
    PhonebookEntry.objects.filter(privacy_subject=subject).delete()
    person.delete()
    row = inv.row(inv.branch(RowKind.SUBJECT).values().get(pk=subject.id))
    assert row.scopes[1].state == ConsentState.DECLINED
    assert row.scopes[1].context == "Kein Datensatz"
    assert row.scopes[1].label == "Abgelehnt"
    response = client.get(_url(department, "detail", "subject", subject.id))
    assert b"Scope-free" in response.content
    assert "Zweck im veröffentlichten Formular".encode() not in response.content
    assert b"Abgelehnt" in response.content and b"Erneute Einladung planen" in response.content


def test_operational_population_search_station_and_same_email_isolation(client, tenant):
    actor, department, subject = tenant
    foreign = _other(actor)
    PrivacySubject.objects.create(department=foreign, email=subject.email, first_name="Foreign")
    Person.objects.create(department=foreign, first_name="Foreign", email=subject.email)
    home = Station.objects.create(department=department, name="Home", short_code="HOME")
    phone_station = Station.objects.create(department=department, name="Phone", short_code="PHON")
    temp = Station.objects.create(department=department, name="Temporary", short_code="TEMP")
    person = Person.objects.create(
        department=department,
        privacy_subject=subject,
        first_name="Alternate",
        last_name="Name",
        email="alias@example.test",
    )
    for station, kind in ((home, "HOME"), (temp, "TEMPORARY")):
        PersonnelStationAssignment.objects.create(
            station=station,
            person=person,
            assignment_type=kind,
            valid_from=timezone.now(),
            created_by=actor,
        )
    PhonebookEntry.objects.create(
        department=department,
        privacy_subject=subject,
        station=phone_station,
        first_name="Phone name",
        personal_email="contact@example.test",
    )
    removed = Person.objects.create(
        department=department,
        active=False,
        lifecycle_status=Person.LifecycleStatus.REMOVED,
    )
    client.force_login(actor)
    url = _url(department)
    assert set(client.get(url).context["rows"][0].stations) == {"STA", "HOME", "PHON"}
    detail = client.get(_url(department, "detail", "subject", subject.pk))
    assert all(code in detail.content for code in (b"STA", b"HOME", b"PHON"))
    assert b"TEMP" not in detail.content
    personal = detail.content.split(b"</section>")[0]
    assert b"STA" in personal and b"HOME" not in personal and b"PHON" not in personal
    for query in (
        "Alternate Name",
        "alias@example.test",
        "Phone name",
        "contact@example.test",
        subject.email,
    ):
        assert [row.id for row in client.post(url, {"q": query}).context["rows"]] == [subject.id]
    for station in (subject.station, home, phone_station):
        assert client.get(url, {"station": station.id}).context["page"].paginator.count == 1
    assert client.get(url, {"station": temp.id}).context["page"].paginator.count == 0
    assert client.post(url, {"q": "Foreign"}).context["page"].paginator.count == 0
    assert client.get(_url(foreign), {"q": subject.email}).status_code == 404
    assert (
        str(removed.id).encode()
        not in client.get(_url(department, "detail", "subject", subject.id)).content
    )
    assert client.get(_url(department, "detail", "person", removed.id)).status_code == 404
    assert client.get(_url(department, "detail", "invalid", person.id)).status_code == 404
    PrivacySubject.objects.filter(pk=subject.pk).update(station=None)
    page = client.get(_url(department, "matching-detail", "subject", subject.pk))
    assert b"Nicht zugeordnet" in page.content.split(b"</section>")[0]
    assert b"HOME" in page.content and b"PHON" in page.content
    person.privacy_subject = None
    person.save(update_fields=["privacy_subject"])
    PersonnelStationAssignment.objects.create(
        station=phone_station,
        person=person,
        assignment_type="HOME",
        valid_from=timezone.now(),
        valid_until=timezone.now() + timedelta(days=1),
        created_by=actor,
    )
    page = client.get(_url(department, "detail", "person", person.pk))
    assert set(page.context["row"].stations) == {"HOME", "PHON"}
    assert b"PHON, HOME" in page.content
    search = _url(department, "identity-action", "select", "subject", subject.pk)
    assert b"HOME, PHON" in client.post(search, {"q": "Alternate"}).content


@pytest.mark.parametrize("restricted", [False, True])
def test_reporting_relevance_matches_recipient_authorization(tenant, restricted):
    actor, department, _ = tenant
    _expected(department, actor)
    if restricted:
        set_department_recipient_policy(
            actor=actor,
            department=department,
            restriction_enabled=True,
            approved_domains=["example.test", "example.123"],
        )
    addresses = [
        None,
        "",
        "missing-at",
        "Good@EXAMPLE.TEST",
        "x@example.123",
        "x@sub.example.test",
        "x@localhost",
        "a..b@example.test",
        "x@[127.0.0.1]",
        "x@[127.0.0]",
        "x@[::1]",
        "x@[bad::x]",
        " x@example.test",
        '"x@y"@example.test',
        "x@bücher.example",
    ]
    people = [
        Person.objects.create(
            department=department,
            first_name=f"Commander {number}",
            incident_commander_eligible=True,
            email=address,
        )
        for number, address in enumerate(addresses)
    ]
    people.append(Person.objects.create(department=department, email="x@example.test"))
    policy = get_department_recipient_policy(department=department)
    expected = set()
    for person in people:
        try:
            report_recipient_email(person=person, policy=policy)
        except ReportRecipientError:
            continue
        expected.add(person.id)
    assert (
        set(authorized_report_recipient_records(department).values_list("pk", flat=True))
        == expected
    )
    inventory = PrivacyOverview(actor=actor, department=department)
    rows = list(inventory.queryset({"attention": DataScope.REPORT_RECIPIENT}))
    assert {row["id"] for row in rows} == expected
    assert next(
        item for item in inventory.attention if item.text.endswith("· Berichtsempfänger")
    ).count == len(expected)
    assert inventory.row(inventory.branch(RowKind.PERSON).values().get(pk=people[0].id)).scopes[
        -1
    ].context == ("E-Mail für Berichtsempfang fehlt oder ist nicht zugelassen")


def test_stable_pagination_and_bounded_queries(client, tenant):
    actor, department, _ = tenant
    _expected(department, actor)
    client.force_login(actor)
    url = _url(department)
    seed = Person.objects.create(department=department, first_name="Same", last_name="Name")

    def measure_full(size):
        start = perf_counter()
        with CaptureQueriesContext(connection) as queries:
            assert client.post(url, {"q": "same"}).status_code == 200
        print("Full", size, len(queries), perf_counter() - start)

    start = perf_counter()
    with CaptureQueriesContext(connection) as small:
        assert client.post(url, {"q": "same"}, HTTP_HX_REQUEST="true").status_code == 200
    print("Fragment", 1, len(small), perf_counter() - start)
    measure_full(1)
    seed.delete()
    ids = sorted(uuid4() for _ in range(225))
    Person.objects.bulk_create(
        [
            Person(id=pk, department=department, first_name="  SAME  ", last_name=" Name")
            for pk in reversed(ids)
        ]
    )
    start = perf_counter()
    with CaptureQueriesContext(connection) as large:
        first = client.post(url, {"q": "same"}, HTTP_HX_REQUEST="true")
    print("Fragment", 225, len(large), perf_counter() - start)
    measure_full(225)
    assert len(large) == len(small) == 12  # No general attention on fragments.
    assert [row.id for row in first.context["rows"]] == ids[:100]
    second = client.post(url, {"q": "same", "page": 2})
    assert [row.id for row in second.context["rows"]] == ids[100:200]
    assert b'name="page" value="3"' in second.content
    assert b"q=same" not in second.content
    assert b"change target:select" in second.content
    assert b'hx-sync="this:replace"' in second.content
    assert len(client.post(url, {"q": "", "page": 1}).context["rows"]) == 100
    assert b"Filter anwenden" in second.content
    restored = client.post(
        url, {"q": "same"}, HTTP_HX_REQUEST="true", HTTP_HX_HISTORY_RESTORE_REQUEST="true"
    )
    assert (
        b'id="privacy-filter-form"' in restored.content and b"hx-push-url" not in restored.content
    )
    restore = client.get(url, HTTP_HX_REQUEST="true", HTTP_HX_HISTORY_RESTORE_REQUEST="true")
    assert b'id="privacy-filter-form"' in restore.content
    for page in (second, restored, restore):
        _assert_general_attention(
            page.content.decode(), 1, "1 general item requires attention. Open Overview."
        )
        assert page.context["nav_attention_total"]() == 1


def test_reconcile_match_review_modal_reject_and_confirm(client, tenant):
    actor, department, subject = tenant
    subject.station = None
    subject.save()
    record = Person.objects.create(
        department=department,
        first_name=subject.first_name,
        last_name=subject.last_name,
        incident_commander_eligible=True,
    )
    client.force_login(actor)
    reconcile = _url(department, "reconcile")
    assert client.get(reconcile).status_code == 405
    assert client.post(reconcile).status_code == 302
    case = IdentityReconciliation.objects.get()
    url = _url(department, "identity-review", case.id)
    ordinary = client.get(_url(department, "detail", "person", record.pk))
    comparison_url = _url(department, "matching") + f"?case=person:{record.pk}"
    assert b"Handlungsbedarf" in ordinary.content and comparison_url.encode() in ordinary.content
    assert client.get(comparison_url).context["comparison"]
    response = client.get(url, HTTP_HX_REQUEST="true")
    assert b'aria-labelledby="privacy-match-title"' in response.content
    assert b'data-bs-dismiss="modal"' in response.content
    assert "Für Einsatzleitung zugelassen".encode() in response.content
    assert str(record.id).encode() in response.content
    assert "Anderen Datensatz auswählen".encode() in client.get(url).content
    record.refresh_from_db()
    assert record.privacy_subject_id is None
    invalid = client.post(url, {"action": "confirm"}, HTTP_HX_REQUEST="true")
    assert b'role="alert"' in invalid.content
    rejected = client.post(
        url,
        {
            "action": "reject",
            "expected_fingerprint": case.identity_fingerprint,
            "expected_conflict": case.conflict,
        },
        HTTP_HX_REQUEST="true",
    )
    assert rejected["HX-Redirect"] == _url(department, "matching-detail", "subject", subject.id)
    case.refresh_from_db()
    assert case.status == IdentityReconciliation.Status.REJECTED
    record.email = "different@example.test"
    record.save()
    client.post(reconcile)
    case.refresh_from_db()
    assert case.status in (
        IdentityReconciliation.Status.PROPOSED,
        IdentityReconciliation.Status.CONFLICT,
    )
    stale = client.post(
        url,
        {"action": "confirm", "expected_fingerprint": "0" * 64, "expected_conflict": case.conflict},
    )
    assert "Identitätsmerkmale haben sich geändert".encode() in stale.content
    assert (
        client.post(
            url,
            {
                "action": "confirm",
                "expected_fingerprint": case.identity_fingerprint,
                "expected_conflict": case.conflict,
            },
        ).status_code
        == 302
    )
    record.refresh_from_db()
    assert record.privacy_subject_id == subject.id


def test_select_correct_and_detach_use_scoped_confirmation(client, tenant):
    actor, department, subject = tenant
    other = PrivacySubject.objects.create(department=department, email="choice@example.test")
    entry = PhonebookEntry.objects.create(department=department, first_name="Needs linking")
    client.force_login(actor)
    select = _url(department, "identity-action", "select", "subject", subject.id)
    results = client.post(select, {"q": "Needs", "kind": "phonebook"})
    assert b"Needs linking" in results.content
    select += f"?kind=phonebook&candidate={entry.id}"
    data = _confirmation(client, select)
    entry.first_name = "Changed evidence"
    entry.save()
    assert "Identitätsmerkmale haben sich geändert".encode() in client.post(select, data).content
    assert client.post(select, _confirmation(client, select)).status_code == 302
    entry.refresh_from_db()
    assert entry.privacy_subject_id == subject.id
    correct = _url(department, "identity-action", "correct", "phonebook", entry.id)
    url = correct + f"?candidate={other.id}"
    data = _confirmation(client, url)
    assert client.post(url, data)["Location"].startswith(reverse("accounts-reauthenticate"))
    entry.refresh_from_db()
    assert entry.privacy_subject_id == subject.id
    _reauth(client)
    assert client.post(url, data).status_code == 302
    entry.refresh_from_db()
    assert entry.privacy_subject_id == other.id
    assert entry.first_name == "Changed evidence"
    url = correct + "?detach=1"
    assert client.post(url, _confirmation(client, url)).status_code == 302
    entry.refresh_from_db()
    assert entry.privacy_subject_id is None
    assert IdentityReconciliation.objects.get(subject=other, phonebook_entry=entry).status == (
        IdentityReconciliation.Status.REJECTED
    )
    link = _url(department, "identity-action", "link", "phonebook", entry.id)
    assert b"choice@example.test" in client.post(link, {"q": "choice"}).content


def _compare(client, url, survivor):
    page = client.get(url)
    assert page.status_code == 200
    choices = Markup(page).find("input", type="radio", name="survivor")
    assert len(choices) == 2 and all("checked" not in choice for choice in choices)
    return {
        "action": "review",
        "survivor": str(survivor.pk),
        "expected_fingerprint": page.context["form"].initial["expected_fingerprint"],
        "review_token": page.context["review_token"],
    }


def _merge_confirmation(client, url, survivor):
    data = _compare(client, url, survivor)
    page = client.post(url, data)
    assert page.context["kept"]["subject"] == survivor
    return {
        **data,
        "action": "consolidate",
        "confirm": "on",
        "review_token": page.context["review_token"],
    }


def test_duplicate_review_stale_checks_and_consolidation(client, tenant):
    actor, department, subject = tenant
    duplicate = PrivacySubject.objects.create(
        department=department,
        email="duplicate@example.test",
        first_name=subject.first_name,
        last_name=subject.last_name,
    )
    client.force_login(actor)
    client.post(_url(department, "reconcile"))
    review = SubjectDuplicateReview.objects.get()
    url = _url(department, "identity-action", "duplicate", "subject", review.id)
    data = _compare(client, url, subject)
    assert client.post(url, data)["Location"].startswith(reverse("accounts-reauthenticate"))
    _reauth(client)
    data = _merge_confirmation(client, url, subject)
    person = Person.objects.create(department=department, privacy_subject=duplicate)
    assert b"Automatisch abgleichen" in client.get(url).content
    assert (
        "Merkmale der Dublette haben sich geändert".encode()
        in client.post(url, data, follow=True).content
    )
    client.post(_url(department, "reconcile"))
    other_person = Person.objects.create(department=department, privacy_subject=subject)
    client.post(_url(department, "reconcile"))
    manual = _url(department, "identity-action", "consolidate", "subject", subject.pk)
    for path in (url, manual + f"?candidate={duplicate.pk}"):
        html = client.get(path).content.decode()
        assert "Persönliche Angaben" in html and "Zugeordnete Datensätze" in html
        assert "Einwilligungen und Nachweise" in html
        assert "Zusammenführung nicht möglich" in html and "Person 2 öffnen" in html
        assert "Schritt 1" not in html and 'name="survivor"' not in html
        assert "Folgen prüfen" not in html and "Identitäten zusammenführen" not in html
        assert ("Als verschiedene Personen markieren" in html) == (path == url)
    other_person.delete()
    client.post(_url(department, "reconcile"))
    assert client.post(url, _merge_confirmation(client, url, subject))["Location"] == (
        _url(department, "matching-detail", "subject", subject.id)
    )
    duplicate.refresh_from_db()
    person.refresh_from_db()
    assert duplicate.merged_into_id == subject.id
    assert person.privacy_subject_id == subject.id
    assert not PrivacyDeclaration.objects.exists()


def test_evidence_from_original_family_snapshot_and_plain_text_export(client, tenant):
    actor, department, subject = tenant
    original = "First line <script>alert(1)</script>\r\n\r\nSecond line"
    version = _version(tenant, DataScope.PERSONNEL, markdown_body=original)
    portal = _publish(tenant, version)
    declaration = _submit(tenant, portal, {version.definition_id: ConsentState.GRANTED})
    withdrawal = _withdraw(tenant)
    original_digest = declaration.evidence_digest
    survivor = PrivacySubject.objects.create(department=department, email="survivor@example.test")
    client.force_login(actor)
    _reauth(client)
    consolidation = _url(department, "identity-action", "consolidate", "subject", survivor.id)
    consolidation += f"?candidate={subject.id}"
    assert (
        client.post(
            consolidation,
            _merge_confirmation(client, consolidation, survivor),
        ).status_code
        == 302
    )
    result = client.post(_url(department), {"status": "declared", "state": "WITHDRAWN"})
    assert [row.id for row in result.context["rows"]] == [survivor.id]
    assert result.context["rows"][0].scopes[0].label == "Widerrufen"
    assert not client.post(_url(department), {"state": "DECLINED"}).context["rows"]
    url = _url(department, "evidence", survivor.id, declaration.id)
    ordinary = client.get(_url(department, "detail", "subject", survivor.pk))
    assert b"Widerrufen" in ordinary.content and url.encode() in ordinary.content
    assert b"Einladung planen" not in ordinary.content
    detail = client.get(url)
    assert detail.status_code == 200
    assert b"&lt;script&gt;alert(1)&lt;/script&gt;" in detail.content
    assert b"<p>Second line</p>" in detail.content
    assert b"Confirmed Name" in detail.content
    assert b"survivor@example.test" not in detail.content
    txt = client.get(url, {"download": "txt"})
    assert original.encode() in txt.content
    assert txt["X-Content-Type-Options"] == "nosniff"
    assert "no-store" in txt["Cache-Control"]
    assert txt["Content-Disposition"].startswith("attachment;")
    canonical = client.get(url, {"download": "json"})
    from apps.privacy.portal_versions import _digest

    assert _digest(canonical.json()["core"]) == original_digest
    assert (
        "Ursprüngliche Einwilligung".encode()
        in client.get(_url(department, "evidence", survivor.id, withdrawal.id)).content
    )
    assert client.get(_url(department, "evidence", subject.id, declaration.id)).status_code == 404
    with (
        pytest.raises(OperationalError, match="Privacy evidence is immutable"),
        transaction.atomic(),
    ):
        PrivacyDeclaration.objects.filter(pk=declaration.id).update(evidence_digest="0" * 64)
    assert PrivacyDeclaration.objects.get(pk=declaration.id).evidence_digest == original_digest
    assert ConsentEvent.objects.count() == 2


@pytest.mark.parametrize("enabled", [False, True])
def test_roles_tenant_and_csrf(client, tenant, enabled):
    actor, department, subject = tenant
    foreign = _other(actor)
    foreign_subject = PrivacySubject.objects.create(department=foreign, email=subject.email)
    overview, detail, reconcile = (
        _url(department),
        _url(department, "detail", "subject", subject.id),
        _url(department, "reconcile"),
    )
    assert client.get(overview).status_code == 302
    system = User.objects.create_user("system-overview@example.test", "System")
    SystemRole.objects.create(user=system)
    station = User.objects.create_user("station-overview@example.test", "Station")
    StationAdminAssignment.objects.create(user=station, station=subject.station, created_by=actor)
    if enabled:
        _expected(department, actor)
        _publish(tenant)
        activate(tenant)
    for user in (system, station):
        client.force_login(user)
        dashboard = client.get(reverse("dashboard"))
        assert b"Datenschutzverwaltung" not in dashboard.content
        assert b"privacy-attention-heading" not in dashboard.content
        assert not hasattr(dashboard.wsgi_request, "_firedash_privacy_overview")
        for route in ("overview", "invitations", "matching"):
            assert client.get(_url(department, route), HTTP_HX_REQUEST="true").status_code == 403
            assert client.get(_url(department, route)).status_code == 403
        assert client.post(overview, HTTP_HX_REQUEST="true").status_code == 403
        assert client.get(detail).status_code == 403
        for path in (
            _url(department, "matching"),
            _url(department, "matching-detail", "subject", subject.pk),
            _url(department, "access-action", subject.pk, "correct"),
            _url(department, "access-action", subject.pk, "release"),
            _url(department, "access-action", subject.pk, "readmit"),
            _url(department, "identity-action", "select", "subject", subject.pk),
            _url(department, "identity-action", "consolidate", "subject", subject.pk),
        ):
            assert client.get(path, HTTP_HX_REQUEST="true").status_code == 403
            if path != _url(department, "matching-detail", "subject", subject.pk):
                assert client.post(path, {"q": "secret"}, HTTP_HX_REQUEST="true").status_code == 403
        assert client.post(reconcile).status_code == 403
        with pytest.raises(PermissionDenied):
            PrivacyOverview(actor=user, department=department)
    csrf = Client(enforce_csrf_checks=True)
    csrf.force_login(actor)
    assert csrf.get(overview).status_code == 200
    for route in ("overview", "invitations", "matching"):
        assert csrf.get(_url(foreign, route), HTTP_HX_REQUEST="true").status_code == 404
    assert csrf.post(overview, {"q": "abc"}, HTTP_HX_REQUEST="true").status_code == 403
    assert csrf.post(_url(department, "access-action", subject.pk, "correct")).status_code == 403
    assert csrf.post(reconcile).status_code == 403
    assert csrf.post(reconcile, HTTP_X_CSRFTOKEN=csrf.cookies["csrftoken"].value).status_code == 302
    assert csrf.get(_url(department, "detail", "subject", foreign_subject.id)).status_code == 404
    assert (
        csrf.get(_url(department, "matching-detail", "subject", foreign_subject.id)).status_code
        == 404
    )
    foreign_record = Person.objects.create(department=foreign, first_name="Foreign")
    assert (
        csrf.get(_url(department, "matching-detail", "person", foreign_record.id)).status_code
        == 404
    )
    assert (
        csrf.get(
            _url(department, "identity-action", "select", "subject", subject.pk),
            {"candidate": str(foreign_record.pk), "kind": "person"},
        ).status_code
        == 404
    )
    assert (
        csrf.get(
            _url(department, "identity-action", "consolidate", "subject", subject.id),
            {"candidate": str(foreign_subject.id)},
        ).status_code
        == 404
    )
    User.objects.filter(pk=actor.pk).update(is_active=False)
    assert csrf.get(overview).status_code in (302, 403)
    with pytest.raises(PermissionDenied):
        PrivacyOverview(actor=actor, department=department)


def test_review_and_configuration_attention_in_department_navigation(client, tenant):
    actor, department, subject = tenant
    _expected(department, actor)
    _publish(tenant)
    activate(tenant)
    other = PrivacySubject.objects.create(
        department=department,
        email="duplicate@example.test",
        first_name=subject.first_name,
        last_name=subject.last_name,
    )
    person = Person.objects.create(
        department=department, first_name=subject.first_name, last_name=subject.last_name
    )
    client.force_login(actor)
    assert client.post(_url(department, "reconcile")).status_code == 302
    dashboard = client.get(reverse("dashboard"))
    group = next(
        group for group in dashboard.context["nav_sections"] if group["label"] == "Administration"
    )
    assert [item["label"] for item in group["children"]] == [
        "Administrator Accounts",
        "System Settings",
        "Datenschutzverwaltung",
        "Feedback / Tickets",
        "Audit Logs",
        "Legal",
    ]
    attention = {item.text: item for item in dashboard.context["privacy_attention"]}
    assert not any(item.text in attention for item in dashboard.context["nav_attention"]())
    identity = attention["Offene Identitätszuordnungen"]
    assert identity.url.startswith(_url(department, "matching"))
    legacy = client.get(_url(department), {"attention": "identity"})
    assert "Aktiv: Hinweise · Offene Identitätszuordnungen" in legacy.content.decode()
    assert b'name="attention" value="identity"' in legacy.content
    assert (
        b"Offene Identit"
        not in client.post(_url(department), {"attention": "identity", "reset": 1}).content
    )
    assert {row.id for row in legacy.context["rows"]} == {person.id, subject.id, other.id}
    assert client.post(_url(department), {"status": "open"}).context["page"].paginator.count == 1
    action = client.post(_url(department), {"status": "action"})
    assert action.context["page"].paginator.count == 3
    assert identity.count == 1 and IdentityReconciliation.objects.count() == 2
    assert {row.source.pk for row in client.get(identity.url).context["rows"][0].cards} == {
        person.id,
        subject.id,
        other.id,
    }
    duplicates = attention["Offene Prüfungen doppelter Datenschutzidentitäten"]
    assert duplicates.count == SubjectDuplicateReview.objects.count() == 1
    assert {row.source.pk for row in client.get(duplicates.url).context["rows"][0].cards} == {
        subject.id,
        other.id,
        person.id,
    }
    mapping = attention["Erwartete Einwilligungen ohne veröffentlichten Block"]
    html = dashboard.content.decode()
    assert html.count('id="privacy-attention-heading"') == 1
    group_html = html.split('id="privacy-attention-heading"')[1].split("</section>")[0]
    for item in attention.values():
        assert f'href="{item.url}"' in group_html
        assert f"<strong>{item.count}</strong> · {item.text}" in group_html
    assert group_html.count("Prüffälle") == 1
    assert mapping.count == 3
    assert mapping.url == reverse("privacy-portal-builder", args=(department.id,))
    assert not PrivacyDeclaration.objects.exists()
    assert Person.objects.get(pk=person.pk).privacy_subject_id is None


@pytest.mark.parametrize(
    "case", ["available", "disabled", "cleanup", "duplicate", "present", "dismissed"]
)
def test_prospective_records_are_distinct_from_attention_and_authorization(client, tenant, case):
    actor, department, subject = tenant
    scope = DataScope.PERSONNEL
    _expected(department, actor)
    block = _version(tenant, scope, DataScope.PHONEBOOK)
    portal = _publish(tenant, block)
    _submit(tenant, portal, {block.definition_id: ConsentState.GRANTED})
    client.force_login(actor)
    if case != "disabled":
        activate(tenant)
    if case == "cleanup":
        OperationalCleanup.objects.create(
            subject=subject,
            scope=scope,
            target_id=uuid4(),
            target_created_at=timezone.now(),
            retry_at=timezone.now(),
        )
    elif case == "duplicate":
        subject.refresh_from_db()
        PrivacySubject.objects.create(
            department=department,
            email="duplicate@example.test",
            first_name=subject.first_name,
            last_name=subject.last_name,
        )
        client.post(_url(department, "reconcile"))
        assert SubjectDuplicateReview.objects.filter(status="PROPOSED").exists()
    elif case == "present":
        Person.objects.create(department=department, privacy_subject=subject)
    elif case == "dismissed":
        set_no_operational_need(
            actor=actor,
            department=department,
            subject_id=subject.id,
            scope=scope,
            dismiss=True,
        )

    url = _url(department)
    response = client.get(url)
    assert "Übernahme möglich".encode() not in response.content
    row = next(row for row in response.context["rows"] if row.id == subject.id)
    status = next(item for item in row.scopes if item.scope == scope)
    assert status.state == ConsentState.GRANTED
    assert status.context == ("Datensatz vorhanden" if case == "present" else "Kein Datensatz")
    dashboard = client.get(reverse("dashboard"))
    links = [
        item
        for item in dashboard.context.get("privacy_attention", [])
        if "attention=transfer_PERSONNEL" in item.url
    ]
    if case == "cleanup":
        assert b"Blockierte Datenbereinigung" not in response.content
        for state in ("CONFLICT", "FAILED"):
            OperationalCleanup.objects.filter(subject=subject).update(status=state)
            blocked = client.get(url)
            assert b"Blockierte Datenbereinigung" in blocked.content
            assert (_url(department, "compliance") + "?view=cleanup").encode() in blocked.content
        dashboard = client.get(reverse("dashboard"))
        cleanup = next(
            item
            for item in dashboard.context["privacy_attention"]
            if item.description == "Bereinigung"
        )
        assert cleanup.count == 1
        assert cleanup.url == _url(department, "compliance") + "?view=cleanup"
    detail = client.get(_url(department, "matching-detail", "subject", subject.pk))
    if case == "cleanup":
        assert cleanup.url.encode() in detail.content
        assert (scope, False) not in detail.context["transfer_dispositions"]
    elif case == "available":
        assert b"Derzeit kein Bedarf" in detail.content
    elif case == "dismissed":
        assert b"Bedarf wieder anzeigen" in detail.content
    assert bool(links) == (case == "available")
    if links:
        html = dashboard.content.decode()
        group = html.split('aria-labelledby="privacy-attention-heading"')[1]
        assert f'href="{links[0].url}">Hinweis · ' in html
        assert "Warnung · " in group
        assert links[0].level == "info" and "Übernahmebedarf prüfen" in links[0].text
        assert [r.id for r in client.get(links[0].url).context["rows"]] == [subject.id]
    for purpose in (scope, DataScope.PHONEBOOK):
        filtered = client.get(url, {"presence": "transfer", "scope": purpose})
        excluded = purpose == scope and case in {"cleanup", "present"}
        assert [r.id for r in filtered.context["rows"]] == ([] if excluded else [subject.id])
    if case == "disabled":
        with pytest.raises(PermissionDenied):
            transfer_candidates(actor=actor, department=department, scope=scope)
    else:
        candidates = transfer_candidates(actor=actor, department=department, scope=scope)
        assert candidates.filter(pk=subject.id).exists() == (case in {"available", "dismissed"})


def test_evidence_digest_failure_and_foreign_reference_are_closed(client, tenant):
    actor, department, subject = tenant
    block = _version(tenant, DataScope.PERSONNEL)
    portal = _publish(tenant, block)
    corrupted = PrivacyDeclaration.objects.create(
        department=department,
        subject=subject,
        portal_version=portal,
        sequence=1,
        kind=DeclarationKind.SUBMISSION,
        authentication_method=ConsentAuthenticationMethod.MAGIC_LINK,
        recorded_at=timezone.now(),
        evidence_snapshot={"format": "firedash-privacy-declaration-v2"},
        evidence_digest="0" * 64,
        idempotency_key=uuid4(),
    )
    from apps.privacy.tests.test_consent_engine import _test_supplement

    _test_supplement(corrupted)
    client.force_login(actor)
    url = _url(department, "evidence", subject.id, corrupted.id)
    for download in ("", "txt", "json"):
        response = client.get(url, {"download": download})
        assert response.status_code == 409
        assert "Content-Disposition" not in response
    stranger = PrivacySubject.objects.create(department=department, email="stranger@example.test")
    assert client.get(_url(department, "evidence", stranger.id, corrupted.id)).status_code == 404
    other = _other(actor)
    other_admin = User.objects.create_user("other-evidence@example.test", "Other Administrator")
    DepartmentMembership.objects.create(user=other_admin, department=other, created_by=actor)
    client.force_login(other_admin)
    foreign = PrivacySubject.objects.create(department=other, email=subject.email)
    assert (
        client.get(
            _url(other, "evidence", foreign.id, corrupted.id), {"download": "txt"}
        ).status_code
        == 404
    )


def test_builder_general_initially_expanded_and_version_help_is_permanent(client, tenant):
    actor, department, _ = tenant
    client.force_login(actor)
    url = reverse("privacy-portal-builder", args=(department.id,))
    page = client.get(url)
    assert [section["id"] for section in page.context["sections"] if section["open"]] == ["general"]
    assert (
        "FireDash vergibt die Version automatisch bei Veröffentlichung."
    ).encode() in page.content
    page = client.get(url, {"section": "blocks"})
    assert [section["id"] for section in page.context["sections"] if section["open"]] == ["blocks"]


@pytest.mark.django_db(transaction=True)
def test_admin_evidence_verification_releases_source_lock_before_offboarding(tenant, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import close_old_connections

    from apps.personnel.tests.test_lifecycle import confirmed_offboard
    from apps.privacy import overview_views

    actor, department, subject = tenant
    block = _version(tenant, DataScope.PERSONNEL)
    portal = _publish(tenant, block)
    declaration = _submit(tenant, portal, {block.definition_id: ConsentState.GRANTED})
    evidence_url = _url(department, "evidence", subject.id, declaration.id)
    offboard_url = reverse("privacy-subject-offboard", args=(department.id, subject.id))
    reader = Client()
    reader.force_login(actor)
    verifying, release = Event(), Event()
    verify = overview_views.verified_evidence

    def pause_verification(record):
        verifying.set()
        assert release.wait(10)
        return verify(record)

    def download():
        try:
            return reader.get(evidence_url, {"download": "json"})
        finally:
            close_old_connections()

    monkeypatch.setattr(overview_views, "verified_evidence", pause_verification)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(download)
        try:
            assert verifying.wait(10)
            assert confirmed_offboard(Client(), actor, offboard_url).status_code == 302
            assert not future.done()
        finally:
            release.set()
        response = future.result(timeout=10)
    assert response.status_code == 200
    assert response.json()["identity_status"] == "retained"
    reduced = reader.get(evidence_url, {"download": "json"})
    assert reduced.status_code == 200 and reduced.json()["identity_status"] == "removed"


def test_management_navigation_and_disabled_workflows(client, tenant):
    actor, department, subject = tenant
    client.force_login(actor)
    routes = ("overview", "invitations", "matching")
    for route in routes:
        page = client.get(_url(department, route))
        assert page.status_code == 200 and "no-store" in page["Cache-Control"]
        assert [link["url"] for link in page.context["nav_privacy"]] == [
            _url(department, name) for name in routes
        ]
        html = page.content.decode()
        links = re.findall(
            r'<a [^>]*href="([^"]+)"[^>]*>'
            r"(?:Personen &amp; Einwilligungen|Einladungen|Datenabgleich)</a>",
            html,
        )
        assert links == [_url(department, name) for name in routes] * 3
        assert f'href="{_url(department)}">Datenschutzverwaltung</a>' in html
        current = f'href="{_url(department, route)}" aria-current="page"'
        assert page.content.decode().count(current) == 3
        assert reverse("portal-department-privacy", args=[department.id]).encode() in page.content
        assert b"deaktiviert" in page.content and b"privacy-pick" not in page.content
        assert _url(department, "admit-manual").encode() not in page.content
    assert client.get(_url(department, "send-invitations")).status_code == 405
    assert client.post(_url(department, "admit-manual")).status_code == 403
    assert client.post(_url(department, "send-invitations")).status_code == 403
    assert client.post(_url(department, "reconcile")).status_code == 302
    detail = client.get(_url(department, "detail", "subject", subject.id))
    assert detail.context["nav_privacy"][0]["active"]
    builder = client.get(_url(department, "portal-builder"))
    assert not builder.context["nav_privacy"]
    assert not PrivacyPolicy.objects.filter(department=department, portal_enabled=True).exists()
    with CaptureQueriesContext(connection) as queries:
        page = client.get(reverse("portal-data-hub", args=[department.id]))
    assert page.status_code == 200
    assert not any('FROM "privacy_' in q["sql"] for q in queries)


def test_post_filter_privacy_and_anonymous_references(client, tenant):
    actor, department, subject = tenant
    client.force_login(actor)
    url = _url(department)
    PrivacySubject.objects.filter(pk=subject.pk).update(first_name="", last_name="")
    contact = PhonebookEntry.objects.create(department=department, personal_email=subject.email)
    person = Person.objects.create(department=department, email=subject.email)
    neutral = client.post(url, {"state": "UNDECIDED"})
    assert {row.id for row in neutral.context["rows"]} == {person.id, contact.id}
    assert all(
        "Nicht erforderlich" in {s.label for s in row.scopes} for row in neutral.context["rows"]
    )
    assert not client.post(url, {"status": "open"}).context["rows"]
    assert client.head(url).status_code == 200
    assert client.get(url, {"q": "ignored"}).context["page"].paginator.count == 3
    for hx in ("false", "true"):
        response = client.post(url, {"q": subject.email}, HTTP_HX_REQUEST=hx)
        assert "no-store" in response["Cache-Control"]
        assert "HX-History-Restore-Request" in response["Vary"]
        assert b'hx-history="false"' in response.content
        assert b"hx-push-url" not in response.content
        assert all(
            subject.email not in link
            for link in re.findall(
                r'(?:href|action|hx-post|hx-get)="([^"]*)"', response.content.decode()
            )
        )
        rows = response.context["rows"]
        assert {r.id for r in rows} == {subject.id, contact.id, person.id}
        assert len({r.name for r in rows}) == 3
        table = response.content.split(b"<thead>")[1].split(b"</table>")[0]
        assert subject.email.encode() not in table
        assert re.findall(rb'<th scope="col">([^<]+)', table) == [
            b"Person",
            b"Wache",
            b"Status",
            b"Einwilligungen",
        ]
    foreign = Station.objects.create(department=_other(actor), name="Other", short_code="OT")
    for key, value in (("station", foreign.pk), ("status", "bad"), ("q", "a" * 256)):
        response = client.post(url, {key: value}, HTTP_HX_REQUEST="true")
        assert key in response.context["filter_form"].errors
        assert b"invalid-feedback" in response.content
        assert not response.context["rows"]
    invalid = client.post(url, {"station": subject.email}, HTTP_HX_REQUEST="true")
    assert b"invalid-feedback" in invalid.content and subject.email.encode() not in invalid.content
    reset = client.post(url, {"reset": "1", "q": "none", "status": "bad"}, HTTP_HX_REQUEST="true")
    assert len(reset.context["rows"]) == 3 and b'hx-swap-oob="true"' in reset.content


def test_only_full_pages_render_the_search_input(client, tenant):
    actor, department, subject = tenant
    client.force_login(actor)
    url = _url(department)
    full = client.post(url, {"q": subject.email})
    form = full.content.split(b'id="privacy-filter-form"', 1)[1].split(b"</form>")[0]
    assert b"hidden" in form.split(b"<button", 1)[1].split(b">", 1)[0]
    assert b'id="filter-apply"' in form.split(b"<noscript>")[1].split(b"</noscript>")[0]
    assert full.content.count(b'id="id_q"') == 1
    assert b'aria-describedby="id_q_error"' in full.content
    assert b"input target:#id_q delay:300ms, change target:select" in full.content
    assert b"privacy-reset" not in full.content
    assert b'form="overview-reset"' in form
    reset = full.content.split(b'<form id="overview-reset"', 1)[1].split(b"</form>", 1)[0]
    assert b'method="post"' in reset and b"hx-disable" in reset
    assert b"csrfmiddlewaretoken" in reset and b"hx-post" not in reset
    for data in (
        {"reset": "1", "q": subject.email, "status": "open", "page": 2},
        {"q": "x" * 256},
        {"q": subject.email},
        {"q": subject.email, "quick": "all", "status": "open", "state": "GRANTED"},
        {"q": subject.email, "station": subject.station_id, "status": "unsent"},
        {"q": subject.email, "page": 1},
        {"reset": "1"},
    ):
        response = client.post(url, data, HTTP_HX_REQUEST="true")
        assert (
            b'id="id_q"' not in response.content and b'id="privacy-search"' not in response.content
        )
        feedback = response.content.split(b'id="id_q_error"', 1)[1]
        attributes, body = feedback.split(b">", 1)
        assert b'role="alert"' in attributes and b'hx-swap-oob="true"' in attributes
        form = response.context["filter_form"]
        assert bool(form.errors) == (len(data.get("q", "")) > 255)
        assert (b"searchInvalid = true" in attributes) == bool(form.errors)
        if form.errors:
            assert b"255" in body.split(b"</div>", 1)[0]
        elif "reset" in data:
            assert not form.data and response.context["page"].number == 1
        else:
            assert form.cleaned_data["q"] == subject.email
            assert form.cleaned_data["status"] == (
                "" if "quick" in data else data.get("status", "")
            )
            assert not form.cleaned_data["state"]
            if "station" in data:
                assert form.cleaned_data["station"] == subject.station
    fallback = client.post(
        url,
        {
            "reset": "1",
            "q": subject.email,
            "status": "open",
            "station": subject.station_id,
            "consent": "partial",
            "state": "GRANTED",
            "page": 2,
        },
    )
    assert fallback.context["page"].number == 1 and not fallback.context["advanced"]
    assert not fallback.context["filter_form"].data and b'id="id_q"' in fallback.content


def test_overlapping_metrics_and_advanced_decisions(client, tenant):
    actor, department, subject = tenant
    _expected(department, actor)
    version = _version(tenant, DataScope.PERSONNEL)
    contact = _version(tenant, DataScope.PHONEBOOK)
    portal = _publish(tenant, version, contact)
    activate(tenant)
    _submit(
        tenant,
        portal,
        {version.definition_id: ConsentState.GRANTED, contact.definition_id: ConsentState.DECLINED},
    )
    Person.objects.create(department=department, privacy_subject=subject)
    Person.objects.create(department=department, first_name="Initial")
    PrivacySubject.objects.filter(pk=subject.pk).update(invitation_state="FAILED")
    client.force_login(actor)
    url = _url(department)
    before = client.post(url, {"station": subject.station_id})
    assert before.context["rows"][0].scopes[0].label == "Eingewilligt"
    assert before.context["rows"][0].status == "Geantwortet"
    assert before.context["rows"][0].summary == "Teilweise"
    answered = client.get(_url(department, "detail", "subject", subject.pk))
    assert b"Erneute Einladung planen" in answered.content and b"Abgelehnt" in answered.content
    assert before.context["rows"][0].stations == (subject.station.short_code,)
    assert subject.station.name not in before.content.decode().split('id="privacy-options"', 1)[1]
    assert not client.post(url, {"status": "open", "station": subject.station_id}).context["rows"]
    _publish(tenant, _version(tenant, DataScope.PERSONNEL, previous=version, title="Revised"))
    revised = client.get(_url(department, "detail", "subject", subject.pk))
    assert b"Einladung planen" in revised.content and b"Abgelehnt" in revised.content
    assert b"Fehlgeschlagen" in revised.content
    base = {"q": "Initial", "station": subject.station_id}
    filters = {**base, "state": "GRANTED", "presence": "present", "status": "unsent"}
    response = client.post(url, filters)
    assert not response.context["rows"]
    assert len(response.context["metrics"]) == 4
    for key, _, count in response.context["metrics"]:
        assert count == int(key != "complete")
        quick = client.post(url, {**filters, "quick": key, "page": 3}, HTTP_HX_REQUEST="true")
        assert quick.context["page"].number == 1
        assert quick.context["page"].paginator.count == count
        if not count:
            assert not quick.context["rows"]
            continue
        [row] = quick.context["rows"]
        assert row.id == subject.id
        assert [item.label for item in row.scopes] == ["Offen", "Abgelehnt", "Nicht erforderlich"]
    assert not client.post(url, {"state": "DECLINED", "presence": "present"}).context["rows"]
    assert (
        len(
            client.post(
                url, {"scope": "PERSONNEL", "state": "OPEN", "presence": "present"}
            ).context["rows"]
        )
        == 2
    )


def test_overlapping_consent_rows_share_one_dashboard_group(client, tenant, monkeypatch):
    actor, department, subject = tenant
    _expected(department, actor)
    _publish(tenant)
    activate(tenant)
    Person.objects.create(department=department, privacy_subject=subject)
    Person.objects.create(department=department, first_name="Unlinked")
    PhonebookEntry.objects.create(
        department=department, privacy_subject=subject, first_name="Contact"
    )
    client.force_login(actor)

    inventories = []
    original = PrivacyOverview.__init__

    def tracked(self, **kwargs):
        original(self, **kwargs)
        inventories.append(self)

    monkeypatch.setattr(PrivacyOverview, "__init__", tracked)
    dashboard = client.get(reverse("dashboard"))
    (inventory,) = inventories
    assert dashboard.context["privacy_attention"] is inventory.attention
    html = dashboard.content.decode()
    assert html.count('id="privacy-attention-heading"') == 1
    group = html.split('id="privacy-attention-heading"')[1].split("</section>")[0]
    assert group.count("Verknüpfte Identitäten und nicht verknüpfte Datensätze") == 1
    for scope, count in (("PERSONNEL", 2), ("PHONEBOOK", 1)):
        href = f'href="{_url(department)}?attention={scope}">'
        assert href in group
        link = group.split(href)[1].split("</a>")[0]
        assert f"<strong>{count}</strong>" in link
    assert "1 general item requires attention." in html


def test_privacy_fragments_skip_general_attention(client, tenant, monkeypatch):
    from apps.portal import overview

    actor, department, _ = tenant
    _publish(tenant)
    activate(tenant)
    client.force_login(actor)
    picker = _url(department, "admit-select", "people")
    revision = client.get(picker).context["revision"]

    def unexpected(*args):
        pytest.fail("Unused general attention on a privacy fragment")

    monkeypatch.setattr(overview, "department_attention", unexpected)
    monkeypatch.setattr(overview, "_legal_attention", unexpected)
    for url, data in (
        (_url(department), {"q": "same", "page": 2}),
        (_url(department), {"quick": "open"}),
        (_url(department, "matching"), {"q": "same"}),
        (_url(department, "matching") + "?manual=1", {"q": "same"}),
        (picker, {"revision": revision, "answers": "all"}),
    ):
        page = client.post(url, data, HTTP_HX_REQUEST="true")
        assert page.status_code == 200
        assert b'aria-label="Top bar"' not in page.content


def _assert_general_attention(html, total, label):
    (link,) = fromstring(html).xpath(
        "//nav//a[@href=$url and @aria-label=$label]", url=reverse("dashboard"), label=label
    )
    text = " ".join(link.xpath(".//text()[not(ancestor::*[@hidden])]"))
    assert "Attention" in text
    assert re.findall(r"\d+", text) == ([str(total)] if total else [])


def test_badge_routes(client, tenant, monkeypatch):
    from apps.portal import overview

    calls = []
    original = overview.department_attention

    def tracked(department):
        calls.append(department.pk)
        return original(department)

    monkeypatch.setattr(overview, "department_attention", tracked)

    actor, department, _ = tenant
    _expected(department, actor)
    _publish(tenant)
    client.force_login(actor)
    foreign = _other(actor)
    Tablet.objects.create(department=foreign, display_name="Foreign")
    OperationalCleanup.objects.create(
        subject=PrivacySubject.objects.create(department=foreign, email="foreign@example.test"),
        scope=DataScope.PERSONNEL,
        target_id=uuid4(),
        target_created_at=timezone.now(),
        retry_at=timezone.now(),
    )
    Tablet.objects.create(department=department, display_name="One")
    Tablet.objects.create(department=department, display_name="Two")
    for route in (
        "disabled",
        "dashboard",
        "tablet-list",
        "portal-data-hub",
        "publications-list",
        "portal-department-settings",
        "privacy-overview",
        "privacy-invitations",
        "privacy-matching",
    ):
        if route == "dashboard":
            activate(tenant)
        url = (
            reverse("dashboard")
            if route in ("disabled", "dashboard")
            else reverse(route, args=(department.id,))
        )
        with CaptureQueriesContext(connection) as queries:
            page = client.get(url)
        assert page.status_code == 200
        print(route, len(queries))
        assert calls == [department.pk]
        calls.clear()
        general = page.context["nav_attention"]()
        assert [item.count for item in general] == [2, 1]
        assert "Supplementary" in general[1].text
        assert page.context["nav_attention_total"]() == 3
        html = page.content.decode()
        _assert_general_attention(html, 3, "3 general items require attention. Open Overview.")
        if route == "dashboard":
            assert page.context["attention"] is general
            inventory = page.wsgi_request._firedash_privacy_overview[department.pk]
            assert page.context["privacy_attention"] is inventory.attention
            (mapping,) = inventory.attention
            assert mapping.count == 3
            before, privacy = html.split('aria-labelledby="privacy-attention-heading"')
            assert general[0].text in before and mapping.text not in before
            privacy = privacy.split("</section>")[0]
            assert f'href="{mapping.url}"' in privacy
            assert f"<strong>3</strong> · {mapping.text}" in privacy
            assert mapping.description in privacy
        elif not route.startswith("privacy-"):
            assert not hasattr(page.wsgi_request, "_firedash_privacy_overview")
            assert "privacy-attention-heading" not in html
            for model in (
                PrivacySubject,
                IdentityReconciliation,
                SubjectDuplicateReview,
                OperationalCleanup,
            ):
                assert not any(
                    f'FROM "{model._meta.db_table}"' in query["sql"] for query in queries
                )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["none", "missing", "transfer"])
def test_zero_general_attention(client, legal_case, kind):
    actor, department = legal_case.actor, legal_case.department
    submit(legal_case, start(legal_case))
    subject = PrivacySubject.objects.create(department=department, email="member@example.test")
    tenant = actor, department, subject
    PrivacyPolicy.objects.create(
        department=department, updated_by=actor, expect_personnel_consent=kind != "none"
    )
    if kind == "transfer":
        block = _version(tenant, DataScope.PERSONNEL)
        portal = _publish(tenant, block)
        _submit(tenant, portal, {block.definition_id: ConsentState.GRANTED})
    else:
        _publish(tenant)
    activate(tenant)
    client.force_login(actor)
    page = client.get(reverse("dashboard"))
    assert page.context["nav_attention_total"]() == 0
    assert page.context["attention"] == []
    html = page.content.decode()
    _assert_general_attention(html, 0, "No general items require attention. Open Overview.")
    items = page.context["privacy_attention"]
    if kind == "none":
        assert not items and "privacy-attention-heading" not in html
        assert "No current attention items require action." in html
    else:
        assert "No general attention items require action." not in html
        assert "No current attention items require action." not in html
        assert "privacy-attention-heading" in html
        (item,) = items
        assert item.text in html and item.count == 1
        if kind == "transfer":
            assert item.level == "info"
            assert "attention=transfer_PERSONNEL" in item.url
        else:
            assert item.level == "warning"


def test_reference_details(client, tenant):
    actor, department, subject = tenant
    _expected(department, actor)
    blocks = [_version(tenant, scope, title=scope.label) for scope in DataScope]
    portal = _publish(tenant, *blocks)
    activate(tenant)
    answers = {block.definition_id: ConsentState.GRANTED for block in blocks}
    declaration = _submit(tenant, portal, answers)
    person = Person.objects.create(
        department=department,
        privacy_subject=subject,
        first_name="Linked",
        incident_commander_eligible=True,
        email=subject.email,
    )
    contact = PhonebookEntry.objects.create(
        department=department, privacy_subject=subject, first_name="Contact"
    )
    client.force_login(actor)

    def visit(label, kind, record):
        for route in ("detail", "matching-detail"):
            with CaptureQueriesContext(connection) as queries:
                response = client.get(_url(department, route, kind, record.pk))
            budgets = {
                "privacy": 32,
                "reservation": 34,
                "complete": 35,
                "history": 35,
                "person": 36,
                "phonebook": 25,
            }
            assert len(queries) <= budgets[label]
            assert "privacy/detail.html" in [template.name for template in response.templates]
            assert response.context["nav_privacy"][2 if route == "matching-detail" else 0]["active"]
            assert (
                "Zurück zum Datenabgleich".encode()
                if route == "matching-detail"
                else "Zurück zur Personenliste".encode()
            ) in response.content
            for target in ("detail", "matching-detail"):
                destination = _url(department, target, kind, record.pk)
                assert f'href="{destination}"'.encode() not in response.content
            assert response.status_code == 200
        return response

    other = PrivacySubject.objects.create(department=department, email="other@example.test")
    only = visit("privacy", "subject", other)
    assert b"Mitgliedschaft beenden" in only.content and b"Handlungsbedarf" not in only.content
    assert b">Aktion</th>" not in only.content
    former = PrivacySubject.objects.create(department=department, email="former@example.test")
    _merge((actor, department, other), former)
    reservation = visit("reservation", "subject", other)
    assert _url(department, "access-action", former.pk, "release").encode() in reservation.content
    complete = visit("complete", "subject", subject)
    PhonebookEntry.objects.create(
        department=department, privacy_subject=subject, first_name="Other", station=subject.station
    )
    _submit(tenant, portal, answers, previous=declaration)
    history = visit("history", "subject", subject)
    for kind, source in (
        (
            "person",
            Person.objects.create(
                department=department,
                first_name="New",
                email="new@example.test",
                incident_commander_eligible=True,
            ),
        ),
        ("phonebook", PhonebookEntry.objects.create(department=department, first_name="Another")),
    ):
        page = visit(kind, kind, source)
        assert "Identität suchen" in page.content.decode()
        assert page.context["row"].id == source.pk
        assert b"Einladung planen" in page.content
        assert page.content.count(b">Offen<") == (2 if kind == "person" else 1)
        assert _url(department, "matching-detail", kind, source.pk).encode() not in page.content
        assert "Erklärungen und Nachweise".encode() not in page.content
        assert all(
            f">{scope}<" in page.content.decode()
            for scope in ("Personal", "Telefonbuch", "Berichtsempfänger")
        )
        assert page.content.count(b">Nicht erforderlich<") == (1 if kind == "person" else 2)
    html = complete.content.decode()
    assert html.count("Zuordnung korrigieren") == 2
    assert "Weitere Identität suchen und vergleichen" in html and ">Aktionen<" in html
    assert "Personal zuordnen" not in html and "Telefonbucheintrag zuordnen" in html
    assert html.count(">Eingewilligt<") == 3
    assert "Berechtigter Berichtsempfänger" not in html
    assert "Zugeordnete Datensätze" in html and "Erklärungen und Nachweise" in html
    assert reverse("personnel-detail", args=[department.pk, person.pk]) in html
    assert reverse("reference-data-phonebook-detail", args=[contact.pk]) in html
    assert _url(department, "evidence", subject.pk, declaration.pk) in html
    assert "no-store" in complete["Cache-Control"] and 'hx-history="false"' in html
    assert not any(
        label in html
        for label in (
            "Handlungsbedarf",
            "Einladung planen",
            "Portalzugang aktiv",
            "Identität und Kontext",
            "Zur Datenschutzverwaltung",
            "Stillgelegte Identitäten",
            "Endgültiges Ausscheiden",
            "E-Mail-Adresse ändern",
            "Zugang entziehen",
            "Datensatz auswählen",
            "Identitätsverknüpfung korrigieren",
            "Datensatz vorhanden",
        )
    )
    assert str(subject.pk) not in re.sub("<[^>]+>", "", html)
    assert b"Other" in history.content and b"Abteilungsweit" in history.content
    assert history.context["lists"]["history"].paginator.count == 2
    assert html.count(subject.email) == 1
    assert _url(department, "identity-action", "correct", "phonebook", contact.pk) in html
    assert _url(department, "identity-action", "correct", "person", person.pk) in html
    assert _url(department, "identity-action", "consolidate", "subject", subject.pk) in html
    PhonebookEntry.objects.bulk_create(
        [
            PhonebookEntry(
                department=department,
                privacy_subject=subject,
                first_name="Contact",
                function=f"Role {n}",
                personal_email="distinct@example.test",
            )
            for n in range(20)
        ]
    )
    url = _url(department, "matching-detail", "subject", subject.pk)
    first = client.get(url)
    last = client.get(url, {"list": "contacts", "page": 2})
    assert b"Role " in first.content and b"distinct@example.test" in first.content
    assert (
        len(first.context["lists"]["contacts"]) == 20
        and len(last.context["lists"]["contacts"]) == 2
    )
    assert last.context["lists"]["history"].number == 1
    manual = client.get(url, {"manual": 1, "q": "private-search"})
    assert b"?page=2&amp;list=contacts&amp;manual=1" in manual.content
    assert b"private-search" not in manual.content
    assert b"manual=1" not in first.content


def test_detail_withdrawn_and_blocked(client, tenant):
    actor, department, subject = tenant
    _expected(department, actor)
    block = _version(tenant, DataScope.PERSONNEL)
    portal = _publish(tenant, block)
    activate(tenant)
    _submit(tenant, portal, {block.definition_id: ConsentState.GRANTED})
    _withdraw(tenant)
    Person.objects.create(department=department, privacy_subject=subject)
    client.force_login(actor)
    url = _url(department, "detail", "subject", subject.pk)
    page = client.get(url)
    assert b"Widerrufen" in page.content and b"Einladung planen" not in page.content
    assert not client.get(_url(department, "admit-select", "person")).context["records"]
    PhonebookEntry.objects.create(department=department, privacy_subject=subject, first_name="New")
    assert b"Einladung planen" in client.get(url).content
    PrivacySubject.objects.filter(pk=subject.pk).update(invitation_state="SENDING")
    busy = client.get(url)
    assert b"Im Versand" in busy.content and b"Einladung planen" not in busy.content
    PrivacySubject.objects.filter(pk=subject.pk).update(
        access_revoked_at=timezone.now(), invitation_state="UNSENT"
    )
    blocked = client.get(url)
    assert (
        b"Portalzugang entzogen" in blocked.content and b"Einladung planen" not in blocked.content
    )


def _active_member(department, subject):
    subject.access_changed_at = subject.admitted_at = timezone.now()
    subject.access_email_digest = address_digest(department.pk, subject.email)
    return subject


def test_individual_inventory(client, tenant):
    actor, department, subject = tenant
    _active_member(department, subject).save()
    Person.objects.create(department=department, privacy_subject=subject, first_name="Linked")
    PhonebookEntry.objects.create(
        department=department, privacy_subject=subject, first_name="Linked"
    )
    a, b, c = [_version(tenant, title="Fotos") for _ in range(3)]
    first = _publish(tenant, a, b)
    activate(tenant)
    client.force_login(actor)
    person = Person.objects.create(department=department, first_name="Other")
    url = _url(department, "detail", "subject", subject.pk)

    def check(labels):
        applicable_before = PrivacyDeclaration.objects.exists()
        inv = PrivacyOverview(actor=actor, department=department)
        expected = int("Offen" in labels)
        assert inv.totals({})["open"] == expected
        assert [r["id"] for r in inv.queryset({"status": "open"})] == [subject.pk] * expected
        assert (
            sum(item.count for item in inv.attention if "Individuelle Zwecke" in item.text)
            == expected
        )
        response = client.get(url)
        assert [label for _, label, _ in response.context["purposes"]] == labels
        html = response.content.decode()
        assert html.count(">Fotos<") == sum(
            block["title"] == "Fotos" for block in inv.individual_blocks
        )
        assert [item["id"] for item in inv.queryset({"attention": "individual"})] == [
            subject.pk
        ] * expected
        mixed = "Eingewilligt" in labels and any(
            label in labels for label in ("Abgelehnt", "Widerrufen")
        )
        assert (b"Einladung planen" in response.content) == bool(expected or mixed)
        summary = "partial" if mixed else "declined" if "Abgelehnt" in labels else "none"
        [item] = inv.queryset({"consent": summary, "identity": "linked"})
        assert item["id"] == subject.pk
        assert item["response_status"] == (
            "renew" if expected and applicable_before else "never" if expected else "answered"
        )
        applicable = _applicable_purpose_decisions(subject, inv.blocks)
        assert [block["definition_id"] in applicable for block in inv.individual_blocks] == [
            label != "Offen" for label in labels
        ]
        for kind in ("people", "person", "phonebook"):
            picker = _url(department, "admit-select", kind)
            page = client.get(picker)
            assert len(page.context["records"]) == expected + int(kind in ("person", "people"))
            payload = {"revision": page.context["revision"], "answers": "all"}
            expanded = client.post(picker, payload, HTTP_HX_REQUEST="true")
            assert len(expanded.context["records"]) == 1 + int(kind in ("person", "people"))

    check(["Offen", "Offen"])
    unlinked = client.get(_url(department, "detail", "person", person.pk))
    assert unlinked.content.count(b">Nicht erforderlich<") == 5
    _submit(
        tenant,
        first,
        {a.definition_id: ConsentState.GRANTED, b.definition_id: ConsentState.DECLINED},
    )
    check(["Eingewilligt", "Abgelehnt"])
    _publish(tenant, b, a, c)
    check(["Abgelehnt", "Eingewilligt", "Offen"])
    _withdraw(tenant, ConsentPurpose(a.definition_id, a.purpose_revision))
    check(["Abgelehnt", "Widerrufen", "Offen"])
    _publish(tenant, b)
    check(["Abgelehnt"])
    revised = _version(tenant, previous=b, title="Neu")
    _publish(tenant, a, revised)
    check(["Offen", "Offen"])
    assert Person.objects.filter(pk=person.pk, privacy_subject=None).exists()
    apply_state(tenant, False)
    assert not PrivacyOverview(actor=actor, department=department).totals({})["open"]
    disabled = client.get(url)
    assert b"Einladung planen" not in disabled.content
    assert disabled.content.count(b">Nicht erforderlich<") == 5


def test_individual_budget(client, tenant):
    actor, department, subject = tenant
    _active_member(department, subject).save()
    _publish(tenant)
    activate(tenant)
    client.force_login(actor)
    blocks = [_version(tenant, title=f"Fotos {i}") for i in range(12)]
    previous = None
    for size in (1, 225):
        if size > 1:
            PrivacySubject.objects.bulk_create(
                [
                    _active_member(
                        department,
                        PrivacySubject(
                            department=department,
                            first_name="Initial",
                            email=f"case{i}@example.test",
                        ),
                    )
                    for i in range(224)
                ]
            )
        for n in (0, 1, 4, 12):
            portal = _publish(tenant, *blocks[:n])
            if n:
                previous = _submit(
                    tenant,
                    portal,
                    {block.definition_id: ConsentState.GRANTED for block in blocks[:n]},
                    previous=previous,
                    first_name="Initial",
                )
            start = perf_counter()
            with CaptureQueriesContext(connection) as queries:
                result = client.post(_url(department), {"q": "initial"}, HTTP_HX_REQUEST="true")
            print("Individual", size, n, len(queries), round(1000 * (perf_counter() - start), 1))
            assert len(queries) == 12
            metrics = {k: v for k, _, v in result.context["metrics"]}
            assert metrics["all"] == size
            assert metrics["open"] == (size - 1 if n else 0)


def test_individual_family_and_full_withdrawal(client, tenant):
    actor, department, subject = tenant
    _active_member(department, subject).save()
    other = PrivacySubject.objects.create(department=department, email="other@example.test")
    blocks = [_version(tenant, title=title) for title in ("Fotos", "Vereinsblatt")]
    portal = _publish(tenant, *blocks)
    activate(tenant)
    declaration = _submit(
        (actor, department, other),
        portal,
        {block.definition_id: ConsentState.GRANTED for block in blocks},
    )
    _merge(tenant, other)
    client.force_login(actor)
    for label in ("Eingewilligt", "Widerrufen"):
        response = client.get(_url(department, "detail", "subject", subject.pk))
        assert response.content.count(f">{label}<".encode()) == 2
        assert _url(department, "evidence", subject.pk, declaration.pk).encode() in response.content
        assert not PrivacyOverview(actor=actor, department=department).totals({})["open"]
        [row] = client.post(_url(department), {"quick": "complete"}).context["rows"]
        assert row.summary == ("Vollständig" if label == "Eingewilligt" else label)
        assert not response.context["subject_token"]
        if label == "Eingewilligt":
            _withdraw(tenant)
    declaration.refresh_from_db()
    assert declaration.subject_id == other.pk


def test_subject_picker_carried(client, tenant):
    actor, department, subject = tenant
    _active_member(department, subject).save()
    _publish(tenant, _version(tenant))
    activate(tenant)
    PrivacySubject.objects.bulk_create(
        [
            _active_member(
                department,
                PrivacySubject(
                    department=department, email=f"person{i}@example.test", first_name=f"Demo{i:03}"
                ),
            )
            for i in range(100)
        ]
    )
    foreign = _other(actor)
    _active_member(foreign, PrivacySubject(department=foreign, email="foreign@example.test")).save()
    client.force_login(actor)
    picker = _url(department, "admit-select", "subject")

    drafts = Session.objects.filter(session_key__startswith="iv:")
    assert not drafts.exists()
    client.post(_url(department), {"select": "1", "identity": "admitted"})
    assert not drafts.exists()
    page = client.get(picker)
    assert page.context["page"].paginator.count == 101
    first = page.context["records"][0]
    payload = {"revision": page.context["revision"], "selection": first["token"]}
    second = client.post(picker, {**payload, "page": 2})
    assert second.context["carried"] == [first["token"]]
    [last] = second.context["records"]
    payload["selection"] = [first["token"], last["token"]]
    filtered = client.post(picker, {**payload, "q": "absent"}, HTTP_HX_REQUEST="true")
    assert filtered.context["carried"] == payload["selection"]
    assert not filtered.context["records"] and b"hx-post" not in filtered.content
    PrivacySubject.objects.filter(pk=first["candidate"].pk).update(first_name="Changed")
    home = _url(department, "invitations")
    client.post(picker, {**payload, "action": "add"})
    assert client.get(home).context["total"] == 0
    client.post(picker, {**payload, "action": "add", "selection": [last["token"]] * 2})
    assert client.get(home).context["total"] == 1


def test_subject_picker_station_context(client, tenant):
    actor, department, subject = tenant
    _active_member(department, subject).save()
    _publish(tenant, _version(tenant))
    activate(tenant)
    client.force_login(actor)
    url = _url(department, "admit-select", "people")
    response = client.get(url)
    assert response.context["records"][0]["stations"] == [subject.station.short_code]
    home, phone = [
        Station.objects.create(department=department, name=code, short_code=code)
        for code in ("HOME", "TEL")
    ]
    person = Person.objects.create(department=department, privacy_subject=subject, first_name="Ada")
    assignment = PersonnelStationAssignment.objects.create(
        person=person,
        station=home,
        assignment_type="HOME",
        valid_from=timezone.now(),
        created_by=actor,
    )
    subject.station = None
    subject.save()
    assert client.get(url).context["records"][0]["stations"] == ["HOME"]
    payload = {"revision": response.context["revision"], "answers": "all"}

    def filter_by(station, **extra):
        return client.post(url, {**payload, "station": station.pk, **extra}, HTTP_HX_REQUEST="true")

    counts = []
    members = [subject]
    for size in (1, 100):
        if size > 1:
            members = PrivacySubject.objects.bulk_create(
                [
                    _active_member(
                        department,
                        PrivacySubject(department=department, email=f"test{i}@example.test"),
                    )
                    for i in range(size - 1)
                ]
            )
        PhonebookEntry.objects.bulk_create(
            [
                PhonebookEntry(
                    department=department, privacy_subject=member, station=station, first_name="Ada"
                )
                for member in members
                for station in (phone, home, phone)
            ]
        )
        for fragment in (False, True):
            start = perf_counter()
            with CaptureQueriesContext(connection) as queries:
                result = (
                    filter_by(phone)
                    if fragment
                    else client.post(url, {**payload, "station": phone.pk})
                )
            print("picker", size, fragment, len(queries), round(1000 * (perf_counter() - start), 1))
            counts.append(len(queries))
            records = result.context["records"]
            assert len(records) == size and all(
                row["stations"] == ["HOME", "TEL"] for row in records
            )
            assert result.content.count(b"HOME, TEL") == size
    assert counts[:2] == counts[2:]
    own = Station.objects.create(department=department, name="Other", short_code="OWN")
    subject.station = own
    subject.save()
    [first] = filter_by(own).context["records"]
    for station in (own, home, phone):
        rows = filter_by(station, selection=first["token"]).context["records"]
        [checked] = [row for row in rows if row["checked"]]
        assert checked["stations"] == ["OWN", "HOME", "TEL"]
    PhonebookEntry.objects.filter(privacy_subject=subject, station=home).delete()
    assignment.valid_until = timezone.now()
    assignment.save()
    assert filter_by(own).context["records"][0]["stations"] == ["OWN", "TEL"]
    subject.station = None
    subject.save()
    assert next(
        row for row in filter_by(phone).context["records"] if row["candidate"].pk == subject.pk
    )["stations"] == ["TEL"]


def test_picker_decision_defaults(client, tenant):
    actor, department, subject = tenant
    _active_member(department, subject).save()
    block = _version(tenant, title="Fotos")
    portal = _publish(tenant, block)
    activate(tenant)
    _submit(tenant, portal, {block.definition_id: ConsentState.DECLINED})
    client.force_login(actor)
    members = [subject]
    counts = []
    for size in (1, 100):
        members.extend(
            PrivacySubject.objects.bulk_create(
                [
                    _active_member(
                        department,
                        PrivacySubject(department=department, email=f"other{i}@example.test"),
                    )
                    for i in range(len(members), size + 1)
                ]
            )
        )
        subject.refresh_from_db()
        added = members if size == 1 else members[2:]
        Person.objects.bulk_create(
            [
                Person(
                    department=department, privacy_subject=m, first_name=m.first_name, email=m.email
                )
                for m in added
            ]
        )
        PhonebookEntry.objects.bulk_create(
            [
                PhonebookEntry(
                    department=department,
                    privacy_subject=m,
                    first_name=m.first_name or "Other",
                    personal_email=m.email,
                )
                for m in added
            ]
        )
        for kind in ("person", "phonebook", "people"):
            url = _url(department, "admit-select", kind)
            start = perf_counter()
            with CaptureQueriesContext(connection) as queries:
                page = client.get(url)
            print("mixed", kind, size, len(queries), round(1000 * (perf_counter() - start), 1))
            counts.append(len(queries))
            assert page.context["page"].paginator.count == size
            assert b"Antwort offen" in page.content
            payload = {"revision": page.context["revision"]}
            expanded = client.post(url, {**payload, "answers": "all"})
            assert expanded.context["page"].paginator.count == size + 1
            if size == 1:
                [token] = [
                    r["token"]
                    for r in expanded.context["records"]
                    if r["candidate"].email == subject.email
                ]
                reset = client.post(url, {**payload, "action": "reset", "selection": token})
                assert reset.context["carried"] == [token]
                client.post(url, {**payload, "action": "add", "selection": token})
                [entry] = client.get(_url(department, "invitations")).context["page"]
                assert entry.admission.email == subject.email
                home = _url(department, "invitations")
                client.post(
                    home,
                    {
                        "action": "clear",
                        "clear": "yes",
                        "revision": client.get(home).context["revision"],
                    },
                )
    assert counts[:3] == counts[3:]
    home = _url(department, "invitations")
    for kind in ("person", "phonebook", "people"):
        url = _url(department, "admit-select", kind)
        revision = client.get(home).context["revision"]
        client.post(home, {"action": "clear", "clear": "yes", "revision": revision})
        revision = client.get(url).context["revision"]
        client.post(url, {"action": "all", "revision": revision})
        draft = client.get(home)
        assert draft.context["total"] == 100
        assert {row.admission.email for row in draft.context["page"]} == {
            member.email for member in members[1:]
        }


def test_response_status_and_repeats(client, tenant):
    actor, department, subject = tenant
    _active_member(department, subject).save()
    a, b = [_version(tenant, title="Fotos") for _ in range(2)]
    portal = _publish(tenant, a, b)
    activate(tenant)
    client.force_login(actor)
    url = _url(department)
    detail = _url(department, "detail", "subject", subject.pk)

    def verify(status, consent, label, badge):
        response = client.post(url, {"status": status, "consent": consent}, HTTP_HX_REQUEST="true")
        assert response.context["page"].paginator.count == 1
        [row] = response.context["rows"]
        assert (row.status, row.summary) == (label, badge)
        assert label in response.content.decode() and badge in response.content.decode()
        return row

    verify("never", "none", "Nicht eingeladen", "—")
    subjects = PrivacySubject.objects.filter(pk=subject.pk)
    subjects.update(invitation_state="SENT")
    verify("waiting", "none", "Antwort offen", "—")
    subjects.update(invitation_state="UNKNOWN", invitation_attempted_at=timezone.now())
    assert verify("problem", "none", "Versandproblem", "—").hint == "Versand unklar"
    first = _submit(tenant, portal, {v.definition_id: ConsentState.GRANTED for v in (a, b)})
    verify("answered", "full", "Geantwortet", "Vollständig")
    assert not client.get(detail).context["subject_token"]
    assert not client.post(url, {"quick": "problem"}).context["rows"]
    _withdraw(tenant, ConsentPurpose(a.definition_id, a.purpose_revision))
    verify("answered", "partial", "Geantwortet", "Teilweise")
    assert not client.post(url, {"quick": "open"}).context["rows"]
    response = client.get(detail)
    assert b"Erneute Einladung planen" in response.content
    assert not client.get(_url(department, "admit-select", "subject")).context["records"]
    assert "Datenabgleich öffnen" not in response.content.decode()
    home = _url(department, "invitations")
    token = response.context["subject_token"]
    assert (
        client.post(home, {"action": "prepare_subject", "reference": token + "!"}).status_code
        == 302
    )
    prepared = client.post(home, {"action": "prepare_subject", "reference": token})
    assert prepared.context["subject_token"] and client.get(home).context["total"] == 0
    assert PrivacyDeclaration.objects.get(pk=first.pk).evidence_digest == first.evidence_digest
    apply_state(tenant, False)
    assert not client.get(detail).context["subject_token"]
    apply_state(tenant, True)
    subjects.update(invitation_state="FAILED", invitation_attempted_at=timezone.now())
    assert verify("problem", "partial", "Versandproblem", "Teilweise").hint == "Geantwortet"
    assert client.post(url, {"quick": "complete"}).context["page"].paginator.count == 1
    assert client.post(home, {"action": "prepare_subject", "reference": token}).status_code == 302
    assert not PrivacyInvitation.objects.exists()
    subjects.update(invitation_state="SENDING")
    verify("pending", "partial", "Versand ausstehend", "Teilweise")
    assert not client.get(detail).context["subject_token"]
    subjects.update(
        invitation_state="SENT", access_revoked_at=timezone.now(), access_email_digest=None
    )
    assert verify("answered", "partial", "Geantwortet", "Teilweise").hint == "Zugang entzogen"
    assert not client.get(detail).context["subject_token"]
    subjects.update(email=None)
    assert verify("answered", "partial", "Geantwortet", "Teilweise").hint == "E-Mail fehlt"
    assert not client.get(detail).context["subject_token"]


def test_inventory_mixed_population(client, tenant):
    actor, department, subject = tenant
    _expected(department, actor)
    _active_member(department, subject).save()
    block = _version(tenant, DataScope.PERSONNEL, DataScope.PHONEBOOK)
    other = _version(tenant, title="Fotos")
    portal = _publish(tenant, block, other)
    activate(tenant)
    client.force_login(actor)
    for i in range(45):
        member = (
            subject
            if not i
            else _active_member(
                department, PrivacySubject(department=department, email=f"mix{i}@example.test")
            )
        )
        if i:
            member.save()
        case = (actor, department, member)
        _submit(
            case,
            portal,
            {
                block.definition_id: ConsentState.GRANTED if i % 4 != 1 else ConsentState.DECLINED,
                other.definition_id: ConsentState.DECLINED
                if i % 4 in (1, 2)
                else ConsentState.GRANTED,
            },
        )
        if i % 4 == 3:
            _withdraw(case)
        if i % 4 == 0:
            Person.objects.create(department=department, privacy_subject=member)
    Person.objects.bulk_create(
        [Person(department=department, first_name="Person") for _ in range(90)]
    )
    PhonebookEntry.objects.bulk_create(
        [
            PhonebookEntry(
                department=department,
                first_name="Kontakt",
                personal_email=f"contact{i}@example.test",
            )
            for i in range(90)
        ]
    )
    url = _url(department)
    for filters, expected in (
        ({}, 225),
        ({"status": "missing", "consent": "none"}, 90),
        ({"status": "never", "consent": "none"}, 90),
        ({"status": "answered", "consent": "partial"}, 11),
        ({"consent": "full"}, 12),
        ({"consent": "declined"}, 11),
        ({"consent": "withdrawn"}, 11),
        ({"quick": "open"}, 180),
        ({"quick": "complete"}, 45),
    ):
        start = perf_counter()
        with CaptureQueriesContext(connection) as queries:
            response = client.post(url, filters, HTTP_HX_REQUEST="true")
        print("Mixed", filters, len(queries), round(1000 * (perf_counter() - start), 1))
        assert len(queries) == 12
        assert response.context["page"].paginator.count == expected
        assert len(response.context["rows"]) == min(100, expected)
        assert {k: n for k, _, n in response.context["metrics"]} == {
            "all": 225,
            "open": 180,
            "complete": 45,
            "problem": 0,
        }
    set_department_recipient_policy(
        actor=actor,
        department=department,
        restriction_enabled=True,
        approved_domains=["other.test"],
    )
    blocked = client.post(url, {"status": "never"})
    assert all(r.hint == "E-Mail-Adresse nicht zugelassen" for r in blocked.context["rows"])
    assert len(blocked.context["rows"]) == 90
    _publish(tenant, block, other, _version(tenant, title="Fotos"))
    renewed = client.post(url, {"status": "renew", "consent": "partial"})
    assert renewed.context["page"].paginator.count == 23
    assert all(
        r.status == "Erneute Antwort erforderlich" and r.summary == "Teilweise"
        for r in renewed.context["rows"]
    )
    detail = client.get(_url(department, "detail", "subject", subject.pk))
    assert detail.context["address_blocked"] and not detail.context["subject_token"]
