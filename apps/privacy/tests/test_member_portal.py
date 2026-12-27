# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import hashlib
from base64 import b64encode
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership
from apps.organizations.models import Department, Station
from apps.personnel.models import Person
from apps.privacy import access, delivery
from apps.privacy.decisions import _scope_state
from apps.privacy.evidence import verified_evidence, verified_identity
from apps.privacy.identities import (
    consolidate_privacy_subjects,
    get_subject_consolidation_fingerprint,
)
from apps.privacy.models import (
    DeliveryState,
    EffectiveConsent,
    PrivacyConfirmation,
    PrivacyDeclaration,
    PrivacyInvitation,
    PrivacyPolicy,
    PrivacyPortalSession,
    PrivacyPortalVersion,
    PrivacySubject,
)
from apps.privacy.portal_versions import (
    PortalEmailTemplate,
    _digest,
    _portal_identity,
    _utc_timestamp,
    canonical_portal_bytes,
)
from apps.privacy.services import update_privacy_policy
from apps.privacy.tests import test_invitations_access as invitation_fixtures
from apps.privacy.tests.portal_setup import activate, apply_state
from apps.privacy.tests.test_consent_engine import (
    CONTENT,
    DECLINED,
    GRANTED,
    PERSONNEL,
    REPORT,
    _publish,
    _submit,
    _version,
)
from apps.privacy.tests.test_invitations_access import (
    _admit,
    _change,
    _link,
    _reauth,
    _request,
    _url,
)
from apps.privacy.tests.test_portal_builder import Markup
from apps.privacy.types import ConsentEventKind, ConsentState

scope = invitation_fixtures.scope
provider = invitation_fixtures.provider

pytestmark = pytest.mark.django_db

GERMAN = replace(
    CONTENT,
    title="Erklärung zum Datenschutz",
    preamble="Willkommen.\n\nZweiter Absatz.",
    privacy_information_content="Ursprüngliche Informationen <script>verboten</script>",
    confirmation="Bitte bestätigen Sie alle Antworten.",
    withdrawal="Sie können künftig widerrufen.",
    confirmation_email=PortalEmailTemplate(
        "Ihre Datenschutzbestätigung", "Ihre Erklärung wurde erfasst."
    ),
)


def _browser(department, provider, email):
    browser = Client(enforce_csrf_checks=True)
    job = _request(department, email)
    delivery.deliver_magic(job.id, department.id)
    activation = _link(provider)
    assert browser.get(activation, secure=True).status_code == 200
    assert _post(browser, activation, {}).status_code == 302
    provider.messages.clear()
    return browser


def _post(browser, url, data):
    return browser.post(
        url,
        {**data, "csrfmiddlewaretoken": browser.cookies["csrftoken"].value},
        secure=True,
        HTTP_ORIGIN="https://testserver",
    )


def _form(browser, department, versions, *, value=GRANTED, **fields):
    url = _url(department, "member-declaration")
    page = browser.get(url, secure=True)
    assert page.status_code == 200
    form = page.context["form"]
    if any(
        form[k].value() and form[k].value() != v
        for k, v in (("first_name", "Ada"), ("last_name", "Muster"))
    ):
        page = _post(
            browser,
            url,
            {
                "presentation": page.context["presentation"],
                "edit_name": "1",
                **{name: form[name].value() for name in ("first_name", "last_name")},
                **(
                    {} if page.context["assigned_station"] else {"station": form["station"].value()}
                ),
                **_checked_answers(page),
            },
        )
        assert page.status_code == 200
    data = {
        "presentation": page.context["presentation"],
        "first_name": "Ada",
        "last_name": "Muster",
        **({} if page.context["assigned_station"] else {"station": "none"}),
        "confirm": "on",
        **{f"answer-{version.definition_id}": value for version in versions},
        **fields,
    }
    return page, url, data


def _checked_answers(page):
    return {
        radio["name"]: radio["value"]
        for radio in Markup(page).find("input", type="radio")
        if "checked" in radio
    }


def _withdraw(browser, department, version=None):
    if version is None:
        url = _url(department, "member-withdraw-all")
    else:
        url = _url(department, "member-withdraw", version.definition_id, version.purpose_revision)
    page = browser.get(url, secure=True)
    assert page.status_code == 200
    assert (
        _post(
            browser, url, {"presentation": page.context["presentation"], "confirm": "on"}
        ).status_code
        == 200
    )


@pytest.fixture
def member(scope, provider):
    actor, department = scope
    station = Station.objects.create(department=department, name="Nord", short_code="N")
    subject = _admit(scope, first_name="Alter", last_name="Name", station_id=station.id)
    tenant = actor, department, subject
    versions = (
        _version(
            tenant,
            PERSONNEL,
            title="Personal",
            accept_label="Ich stimme zu",
            decline_label="Ich lehne ab",
        ),
        _version(
            tenant, title="Ehrenamt", accept_label="Einverstanden", decline_label="Nein danke"
        ),
    )
    portal = _publish(tenant, *versions, content=GERMAN)
    activate(tenant)
    return tenant, versions, portal, _browser(department, provider, subject.email), station


def test_admitted_member_grant_transfer_and_withdrawal(
    member, client, django_capture_on_commit_callbacks
):
    (actor, department, subject), versions, _, browser, station = member
    transfer = reverse("privacy-transfer-subject", args=(department.id, "personnel", subject.id))
    client.force_login(actor)
    assert client.get(transfer).status_code == 404

    _, declaration, data = _form(browser, department, versions)
    assert _post(browser, declaration, data).status_code == 200
    assert _scope_state(subject, PERSONNEL) == GRANTED

    outside = User.objects.create_user("outside-transfer@example.test", "Foreign administrator")
    other = Department.objects.create(name="Foreign transfer", short_code="FOR", created_by=outside)
    DepartmentMembership.objects.create(user=outside, department=other, created_by=outside)
    foreign = Client()
    foreign.force_login(outside)
    assert foreign.get(transfer).status_code == 404
    assert (
        client.get(
            reverse("privacy-transfer-subject", args=(other.id, "personnel", subject.id))
        ).status_code
        == 404
    )

    form = client.get(transfer)
    assert form.status_code == 200
    values = {
        "presentation": form.context["presentation"],
        "first_name": data["first_name"],
        "last_name": data["last_name"],
        "home_station": station.id,
    }
    assert client.post(transfer, values).status_code == 302
    person = Person.objects.get(privacy_subject=subject, department=department, active=True)

    with django_capture_on_commit_callbacks(execute=True):
        _withdraw(browser, department, versions[0])
    assert _scope_state(subject, PERSONNEL) == DECLINED
    assert not Person.objects.filter(pk=person.pk).exists()
    assert client.post(transfer, values).status_code == 404
    assert browser.get(_url(department, "member-history"), secure=True).status_code == 200


def test_public_and_disabled_boundaries(client, member):
    (_, department, subject), _, _, browser, _ = member
    response = client.get(_url(department, "public"), secure=True)
    assert response.status_code == 200
    html = response.content.decode()
    assert "Zugangslink anfordern" in html and "Dienstliche E-Mail-Adresse" in html
    assert GERMAN.title not in html and GERMAN.privacy_information_content not in html
    for name in ("member", "member-information", "member-history", "member-declaration"):
        assert (
            "nicht mehr gültig" in client.get(_url(department, name), secure=True).content.decode()
        )
    apply_state(member[0], False)
    assert (
        "Zugangslink anfordern"
        not in browser.get(_url(department, "public"), secure=True).content.decode()
    )
    assert (
        "Meine Entscheidungen"
        not in browser.get(_url(department, "member"), secure=True).content.decode()
    )
    assert not PrivacyDeclaration.objects.filter(subject=subject).exists()


def test_decline_repeat_replay_and_original_evidence(member, provider):
    (_, department, subject), versions, portal, browser, station = member
    page, url, data = _form(browser, department, versions, value=DECLINED)
    html = page.content.decode()
    assert "privacy_contact" not in html and "Datenschutzkontakt" not in html
    assert "Verantwortliche Stelle" not in html
    assert 'lang="de"' in html and f">{subject.email}</dd>" in html and 'type="email"' not in html
    assert "Zweiter Absatz." in html and "&lt;script&gt;" in html and 'value="Alter"' in html
    assert "checked" not in html
    markup = Markup(page)
    radios = markup.find("input", type="radio")
    assert len(radios) == 4 and len({radio["id"] for radio in radios}) == 4
    assert all(markup.find("label", **{"for": radio["id"]}) for radio in radios)
    assert "Ich lehne ab" in html and "Ehrenamt" in html
    assert "Nord (N)" in html and "id_station" not in html and "station:true" in html
    assert browser.post(url, data, secure=True).status_code == 403
    assert _post(browser, url, {**data, "email": "other@example.test"}).status_code == 400
    assert (
        _post(
            browser, url, {**data, f"answer-{versions[0].definition_id}": [GRANTED, DECLINED]}
        ).status_code
        == 400
    )
    invalid = _post(browser, url, {**data, "last_name": ""})
    assert invalid.status_code == 400 and b'value="Ada"' in invalid.content
    assert b"vorgemerkt" in _post(browser, url, data).content
    assert _post(browser, url, data).status_code == 200
    assert PrivacyConfirmation.objects.count() == 1
    assert not provider.messages
    first = PrivacyDeclaration.objects.get()
    subject.refresh_from_db()
    assert (subject.first_name, subject.last_name, subject.station_id) == (
        "Ada",
        "Muster",
        station.id,
    )
    assert first.supplement.snapshot["station"]["id"] == str(station.id)
    assert set(first.events.values_list("kind", flat=True)) == {ConsentEventKind.CONSENT_DECLINED}
    assert _scope_state(subject, PERSONNEL) == DECLINED
    repeated, _, second_data = _form(browser, department, versions, value=DECLINED)
    assert _checked_answers(repeated) == {
        f"answer-{version.definition_id}": DECLINED for version in versions
    }
    assert 'value="Ada"' in repeated.content.decode()
    overview = browser.get(_url(department, "member"), secure=True)
    assert overview.content.count(b">Abgelehnt<") == 2 and b">Widerrufen<" not in overview.content
    assert _post(browser, url, second_data).status_code == 200
    assert PrivacyDeclaration.objects.count() == PrivacyConfirmation.objects.count() == 2
    assert AuditEvent.objects.filter(action="privacy.declaration_recorded").count() == 2
    address = _url(department, "member-evidence", first.id)
    for query in ("json", "JSON", "json&download=txt", "txt&download=json", "", "txt&format=json"):
        denied = browser.get(address + "?download=" + query, secure=True)
        assert denied.status_code == 400 and denied["X-Content-Type-Options"] == "nosniff"
        assert "no-store" in denied["Cache-Control"]
        assert not denied.has_header("Content-Disposition") and "json" not in denied["Content-Type"]
    assert b"download=json" not in browser.get(address, secure=True).content
    core = verified_evidence(first)
    assert hashlib.sha256(canonical_portal_bytes(core)).hexdigest() == first.evidence_digest
    assert verified_identity(first).digest == first.supplement.digest
    txt = browser.get(address + "?download=txt", secure=True).content.decode()
    assert "Ada Muster" in txt and GERMAN.privacy_information_content in txt
    assert (
        b"privacy_contact" not in canonical_portal_bytes(core) and "Datenschutzkontakt" not in txt
    )
    assert "privacy_contact" not in portal.content_snapshot["content"]
    assert first.portal_version_id == portal.id
    delivery.run_delivery_batch()
    assert len(provider.messages) == 2
    assert all(
        message.subject == "FireDash – Datenschutzportal – " + GERMAN.confirmation_email.subject
        and message.sender == provider.sender_identity
        and f'href="{access.canonical_portal_url(department.id)}"' in message.html_body
        and GERMAN.confirmation_email.markdown_body in message.html_body
        and message.body.splitlines()[-1] == access.canonical_portal_url(department.id)
        and "/access/" not in message.body
        for message in provider.messages
    )
    assert browser.get(_url(department, "member-history"), secure=True).status_code == 200
    delivery.run_delivery_batch()
    assert len(provider.messages) == 2


def test_stale_station_declaration_session_and_publication(member, provider):
    tenant, versions, original_portal, browser, station = member
    _, department, subject = tenant
    _, url, data = _form(browser, department, versions)
    station.name = "Süd"
    station.save()
    assert _post(browser, url, data).status_code == 409
    _, _, initial = _form(browser, department, versions)
    _, _, parallel = _form(browser, department, versions)
    other_browser = _browser(department, provider, subject.email)
    assert _post(other_browser, url, initial).status_code == 409
    assert _post(browser, url, initial).status_code == 200
    assert _post(browser, url, parallel).status_code == 409
    _, _, stale = _form(browser, department, versions)
    editorial = _version(
        tenant, PERSONNEL, previous=versions[0], editorial=True, title="Bezeichnung"
    )
    _publish(tenant, editorial, versions[1], content=GERMAN)
    assert _post(browser, url, stale).status_code == 409
    original_information = _url(department, "member-information") + (
        f"?download=txt&version={original_portal.id}"
    )
    assert browser.get(original_information, secure=True).status_code == 409
    updated, _, decline = _form(browser, department, (editorial, versions[1]), value=DECLINED)
    assert "checked" in updated.content.decode()
    assert _post(browser, url, decline).status_code == 200
    recorded = PrivacyDeclaration.objects.order_by("-sequence").first()
    assert recorded is not None
    assert {event.kind for event in recorded.events.all()} == {ConsentEventKind.CONSENT_WITHDRAWN}
    assert all(
        item["original_grant"] and item["answer_label"]
        for item in recorded.evidence_snapshot["decisions"]
    )
    semantic = _version(tenant, PERSONNEL, previous=editorial, title="Neuer Zweck")
    _publish(tenant, semantic, content=GERMAN)
    new, _, _ = _form(browser, department, (semantic,))
    assert "checked" not in new.content.decode()
    assert "Erneute Entscheidung erforderlich" in new.content.decode()
    assert _scope_state(subject, PERSONNEL) == DECLINED


def test_historical_contact_stays_in_canonical_evidence_only(member):
    (actor, department, _), versions, portal, browser, _ = member
    old_contact = "separately-authored-contact@example.test"
    old = PrivacyPortalVersion(
        department=department, published_by=actor, published_at=timezone.now(), version_number=2
    )
    old.content_snapshot = {
        **portal.content_snapshot,
        **_portal_identity(old),
        "content": {
            **portal.content_snapshot["content"],
            "privacy_contact": old_contact,
            "privacy_information_version": "Stand Frühjahr 2024",
            "controller": "Historische Stelle",
        },
    }
    old.content_snapshot.pop("information_revision")
    old.content_digest = _digest(old.content_snapshot)
    old.save()
    page, url, data = _form(browser, department, versions)
    assert old_contact.encode() not in page.content
    assert b"Historische Stelle" in page.content
    assert _post(browser, url, data).status_code == 200
    recorded = PrivacyDeclaration.objects.get()
    evidence_url = _url(department, "member-evidence", recorded.id)
    for path in (evidence_url, evidence_url + "?download=txt"):
        page = browser.get(path, secure=True)
        assert page.status_code == 200 and old_contact.encode() not in page.content
        assert "Ursprüngliche Informationen" in page.content.decode()
        assert b"Historische Stelle" in page.content
        assert "Stand Frühjahr 2024" in page.content.decode()
    exact = browser.get(evidence_url + "?download=json", secure=True)
    assert exact.status_code == 400 and old_contact.encode() not in exact.content
    assert old_contact.encode() in canonical_portal_bytes(verified_evidence(recorded))
    assert _digest(verified_evidence(recorded)) == recorded.evidence_digest


def test_historical_and_scope_free_withdrawal_and_new_grant(member):
    tenant, versions, _, browser, _ = member
    _, department, subject = tenant
    _, url, data = _form(browser, department, versions)
    assert _post(browser, url, data).status_code == 200
    _publish(tenant, content=replace(GERMAN, privacy_information_content="Neue Informationen"))
    all_url = _url(department, "member-withdraw-all")
    confirm = browser.get(all_url, secure=True)
    assert b"Ehrenamt" in confirm.content and b"Personal" in confirm.content
    individual = _url(
        department, "member-withdraw", versions[0].definition_id, versions[0].purpose_revision
    )
    overview = browser.get(_url(department, "member"), secure=True)
    assert b"Weitere widerrufbare Einwilligungen (2)" in overview.content
    assert len(Markup(overview).find("a", href=individual)) == 1
    assert len(Markup(overview).find("a", href=all_url)) == 1
    assert not any("open" in detail for detail in Markup(overview).find("details"))
    choice = browser.get(individual, secure=True)
    assert b"Ehrenamt" not in choice.content
    assert (
        _post(
            browser, individual, {"presentation": choice.context["presentation"], "confirm": "on"}
        ).status_code
        == 200
    )
    assert (
        _post(
            browser, all_url, {"presentation": confirm.context["presentation"], "confirm": "on"}
        ).status_code
        == 409
    )
    fresh = browser.get(all_url, secure=True)
    request = {"presentation": fresh.context["presentation"], "confirm": "on"}
    assert (
        _post(browser, all_url, request).status_code
        == _post(browser, all_url, request).status_code
        == 200
    )
    assert PrivacyDeclaration.objects.count() == PrivacyConfirmation.objects.count() == 3
    last = PrivacyDeclaration.objects.order_by("-sequence").first()
    assert last is not None
    attempt = PrivacyConfirmation.objects.get(declaration=last)
    assert attempt.template_version.version_number == 2
    assert list(last.events.values_list("scopes", flat=True)) == [[]]
    assert _scope_state(subject, PERSONNEL) == DECLINED
    archive = browser.get(
        _url(department, "member-evidence", last.id) + "?download=txt", secure=True
    ).content.decode()
    assert "Ursprüngliche Informationen" in archive and "Neue Informationen" not in archive
    _publish(tenant, *versions, content=GERMAN)
    _, _, grant_again = _form(browser, department, versions)
    assert _post(browser, url, grant_again).status_code == 200
    assert _scope_state(subject, PERSONNEL) == GRANTED
    assert not Person.objects.filter(department=department).exists()


@pytest.mark.parametrize("complete", [False, True])
def test_standalone_withdrawal_preselection_and_explicit_regrant(member, complete):
    tenant, (personnel, scope_free), _, browser, _ = member
    _, department, subject = tenant
    _, url, data = _form(browser, department, (personnel, scope_free))
    assert _post(browser, url, data).status_code == 200
    _withdraw(browser, department, None if complete else personnel)
    withdrawn = PrivacyDeclaration.objects.get(kind="WITHDRAWAL")
    assert withdrawn.portal_version_id is None
    archive = _url(department, "member-evidence", withdrawn.id) + "?download=json"
    assert browser.get(archive, secure=True).status_code == 400
    original_evidence = verified_evidence(withdrawn)

    editorial = _version(
        tenant, PERSONNEL, previous=personnel, editorial=True, title="Personal – Erläuterung"
    )
    expected = {
        f"answer-{personnel.definition_id}": DECLINED,
        f"answer-{scope_free.definition_id}": DECLINED if complete else GRANTED,
    }
    for version in (personnel, editorial):
        if version == editorial:
            _publish(tenant, editorial, scope_free, content=GERMAN)
        page, _, regrant = _form(browser, department, (version, scope_free))
        assert _checked_answers(page) == expected
        overview = browser.get(_url(department, "member"), secure=True).content
        assert overview.count(b">Widerrufen<") == (2 if complete else 1)
        assert overview.count(b">Eingewilligt<") == (0 if complete else 1)
        assert (
            b">Abgelehnt<" not in overview and b"Erneute Entscheidung erforderlich" not in overview
        )
        assert _scope_state(subject, PERSONNEL) == DECLINED

    assert _post(browser, url, regrant).status_code == 200
    assert _scope_state(subject, PERSONNEL) == GRANTED
    assert browser.get(archive, secure=True).status_code == 400
    withdrawn.refresh_from_db()
    assert verified_evidence(withdrawn) == original_evidence
    assert _digest(original_evidence) == withdrawn.evidence_digest


@pytest.mark.parametrize("change", ["semantic", "reintroduced", "reassigned"])
def test_withdrawal_restriction_outlives_applicability(member, change):
    tenant, (personnel, scope_free), _, browser, _ = member
    _, department, subject = tenant
    _, url, data = _form(browser, department, (personnel, scope_free))
    data[f"answer-{scope_free.definition_id}"] = DECLINED
    assert _post(browser, url, data).status_code == 200
    _withdraw(browser, department, personnel)

    if change == "semantic":
        replacement = _version(tenant, PERSONNEL, previous=personnel, title="Neuer Zweck")
    elif change == "reintroduced":
        _publish(tenant, scope_free, content=GERMAN)
        replacement = personnel
    else:
        replacement = _version(tenant, PERSONNEL, title="Anderer Zweck")
    _publish(tenant, replacement, scope_free, content=GERMAN)
    page, _, _ = _form(browser, department, (replacement, scope_free))
    assert _checked_answers(page) == {f"answer-{scope_free.definition_id}": DECLINED}
    overview = browser.get(_url(department, "member"), secure=True).content.decode()
    assert "Erneute Entscheidung erforderlich" in overview
    assert "Eine frühere Ablehnung oder ein Widerruf bleibt" in overview
    if change == "reintroduced":
        assert "Widerrufen · Erneute Entscheidung erforderlich" in overview
    assert ">Abgelehnt<" in overview and ">Eingewilligt<" not in overview
    assert _scope_state(subject, PERSONNEL) == DECLINED


def test_standalone_withdrawal_preselection_after_consolidation(member, provider):
    (actor, department, subject), versions, _, browser, _ = member
    _, url, data = _form(browser, department, versions)
    assert _post(browser, url, data).status_code == 200
    survivor = _admit((actor, department), "survivor@example.test")
    fingerprint = get_subject_consolidation_fingerprint(
        actor=actor, department=department, survivor_id=survivor.id, source_id=subject.id
    )
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS privacy_canonical_change_valid DEFERRED")
    consolidate_privacy_subjects(
        actor=actor,
        department=department,
        survivor_id=survivor.id,
        source_id=subject.id,
        expected_fingerprint=fingerprint,
        confirm=True,
    )
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS privacy_canonical_change_valid IMMEDIATE")
    assert b"nicht mehr" in browser.get(url, secure=True).content
    browser = _browser(department, provider, survivor.email)
    _withdraw(browser, department)
    page, _, _ = _form(browser, department, versions)
    assert _checked_answers(page) == {
        f"answer-{version.definition_id}": DECLINED for version in versions
    }
    assert browser.get(_url(department, "member"), secure=True).content.count(b">Widerrufen<") == 2
    withdrawal = PrivacyDeclaration.objects.get(subject=survivor, kind="WITHDRAWAL")
    original = PrivacyDeclaration.objects.get(subject=subject)
    assert withdrawal.evidence_snapshot["decisions"][0]["original_grant"]["declaration_id"] == str(
        original.id
    )
    assert _scope_state(survivor, PERSONNEL) == DECLINED


@pytest.mark.parametrize("invalid", ["other-purpose", "other-family", "portal-digest"])
def test_invalid_standalone_grant_reference_fails_closed(member, invalid):
    (actor, department, subject), versions, _, browser, _ = member
    _, url, data = _form(browser, department, versions)
    assert _post(browser, url, data).status_code == 200
    grant = PrivacyDeclaration.objects.get()
    if invalid == "other-family":
        outsider = _admit((actor, department), "other@example.test")
        portal = grant.portal_version
        assert portal is not None
        grant = _submit(
            (actor, department, outsider),
            portal,
            {version.definition_id: GRANTED for version in versions},
        )
    _withdraw(browser, department, versions[0])
    withdrawal = PrivacyDeclaration.objects.get(kind="WITHDRAWAL")
    snapshot = deepcopy(withdrawal.evidence_snapshot)
    forged_id = uuid4()
    snapshot.update(id=str(forged_id), previous_id=str(withdrawal.id), sequence=3)
    reference = snapshot["decisions"][0]["original_grant"]
    if invalid == "other-purpose":
        reference["event_id"] = grant.events.get(definition=versions[1].definition).id
    elif invalid == "other-family":
        reference.update(
            event_id=grant.events.get(definition_id=versions[0].definition_id).id,
            declaration_id=str(grant.id),
            evidence_digest=grant.evidence_digest,
        )
    else:
        reference["portal_digest"] = "0" * 64
    recorded_at = timezone.now()
    snapshot["recorded_at"] = _utc_timestamp(recorded_at)
    forged = PrivacyDeclaration.objects.create(
        id=forged_id,
        department=department,
        subject=subject,
        previous=withdrawal,
        sequence=3,
        kind=withdrawal.kind,
        authentication_method=withdrawal.authentication_method,
        recorded_at=recorded_at,
        evidence_snapshot=snapshot,
        evidence_digest=_digest(snapshot),
        idempotency_key=uuid4(),
    )
    from apps.privacy.tests.test_consent_engine import _test_supplement

    _test_supplement(forged)
    event = withdrawal.events.get()
    bogus_event = forged.events.create(
        subject=subject,
        department=department,
        definition_id=event.definition_id,
        definition_version_id=event.definition_version_id,
        purpose_revision=event.purpose_revision,
        position=event.position,
        kind=event.kind,
        scopes=event.scopes,
    )
    EffectiveConsent.objects.filter(subject=subject, definition_id=event.definition_id).update(
        event=bogus_event
    )
    page = browser.get(url, secure=True)
    assert page.status_code == 409 and not _checked_answers(page)
    overview = browser.get(_url(department, "member"), secure=True)
    assert b"derzeit nicht" in overview.content and b">Eingewilligt<" not in overview.content
    assert _scope_state(subject, PERSONNEL) == DECLINED


def test_quota_failure_and_address_change(member, provider):
    (_, department, subject), versions, _, browser, _ = member
    for _ in range(5):
        _, url, data = _form(browser, department, versions)
        assert _post(browser, url, data).status_code == 200
    _, _, data = _form(browser, department, versions)
    quota_result = _post(browser, url, data)
    assert quota_result.status_code == 200 and "Limit von fünf" in quota_result.content.decode()
    attempt = PrivacyConfirmation.objects.order_by("pk").first()
    assert attempt is not None
    provider.failure = RuntimeError("sensitive provider diagnostics")
    delivery.deliver_confirmation(attempt.id, department.id)
    attempt.refresh_from_db()
    assert attempt.delivery == DeliveryState.UNKNOWN
    delivery.deliver_confirmation(attempt.id, department.id)
    assert len(provider.messages) == 1
    assert PrivacyDeclaration.objects.count() == 6 and PrivacyConfirmation.objects.count() == 5
    withdraw = _url(department, "member-withdraw-all")
    confirmation = browser.get(withdraw, secure=True)
    result = _post(
        browser, withdraw, {"presentation": confirmation.context["presentation"], "confirm": "on"}
    )
    assert result.status_code == 200 and b"Limit von" in result.content
    assert _scope_state(subject, PERSONNEL) == DECLINED
    # A corrected address receives fresh credentials. Old delivery work and
    # the existing rolling quota still belong to the same identity.
    admin = Client()
    admin.force_login(department.created_by)
    _reauth(admin)
    subject.refresh_from_db()
    assert (
        _change(admin, department, subject, "correct", email="new@example.test").status_code == 302
    )
    delivery.run_delivery_batch()
    assert len(provider.messages) == 1
    assert PrivacyConfirmation.objects.filter(delivery=DeliveryState.FAILED).count() == 4
    provider.failure = None
    corrected_browser = _browser(department, provider, "new@example.test")
    _, new_url, new_data = _form(corrected_browser, department, versions)
    assert b"Limit von" in _post(corrected_browser, new_url, new_data).content
    assert not provider.messages
    assert PrivacyConfirmation.objects.count() == 5
    original = PrivacyDeclaration.objects.order_by("sequence").first()
    assert original is not None
    assert original.evidence_snapshot["email"] == "member@example.test"


def test_consolidation_personal_family_quota_and_tenant_denial(member, provider):
    (actor, department, subject), versions, _, browser, _ = member
    _, url, data = _form(browser, department, versions)
    assert _post(browser, url, data).status_code == 200
    previous = PrivacyDeclaration.objects.get()
    other_actor = User.objects.create_user("other-admin@example.test", "Other Administrator")
    other_department = Department.objects.create(
        name="Andere", short_code="AND", created_by=other_actor
    )
    DepartmentMembership.objects.create(
        user=other_actor, department=other_department, created_by=other_actor
    )
    PrivacyPolicy.objects.create(
        department=other_department,
        updated_by=other_actor,
        portal_email_domains=["example.test"],
        portal_url=access.canonical_portal_url(other_department.id),
    )
    other_subject = _admit((other_actor, other_department), subject.email)
    other_tenant = other_actor, other_department, other_subject
    _publish(other_tenant)
    activate(other_tenant)
    other_browser = _browser(other_department, provider, other_subject.email)
    assert (
        other_browser.get(
            _url(other_department, "member-evidence", previous.id), secure=True
        ).status_code
        == 404
    )
    survivor = _admit((actor, department), "survivor@example.test")
    survivor_browser = _browser(department, provider, survivor.email)
    assert (
        survivor_browser.get(
            _url(department, "member-evidence", previous.id), secure=True
        ).status_code
        == 404
    )
    for _ in range(4):
        _, survivor_url, survivor_data = _form(survivor_browser, department, versions)
        assert _post(survivor_browser, survivor_url, survivor_data).status_code == 200
    fingerprint = get_subject_consolidation_fingerprint(
        actor=actor, department=department, survivor_id=survivor.id, source_id=subject.id
    )
    consolidate_privacy_subjects(
        actor=actor,
        department=department,
        survivor_id=survivor.id,
        source_id=subject.id,
        expected_fingerprint=fingerprint,
        confirm=True,
    )
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS privacy_canonical_change_valid IMMEDIATE")
    assert not PrivacyPortalSession.objects.filter(
        department=department, revoked_at__isnull=True
    ).exists()
    assert _post(browser, url, data).status_code == 200
    survivor_browser = _browser(department, provider, survivor.email)
    archived = survivor_browser.get(_url(department, "member-evidence", previous.id), secure=True)
    assert archived.status_code == 200 and b"Ada" in archived.content
    _, survivor_url, survivor_data = _form(survivor_browser, department, versions)
    assert b"Limit von" in _post(survivor_browser, survivor_url, survivor_data).content
    assert PrivacyConfirmation.objects.count() == 5


def test_publication_not_required_for_withdrawal_and_no_public_download(member):
    tenant, versions, _, browser, _ = member
    _, department, _ = tenant
    _, url, data = _form(browser, department, versions)
    assert _post(browser, url, data).status_code == 200
    recorded = PrivacyDeclaration.objects.get()
    anonymous_url = _url(department, "member-historical-information", recorded.id) + "?download=txt"
    assert b"Urspr" not in Client().get(anonymous_url, secure=True).content
    invalid = browser.get(_url(department, "member-evidence", uuid4()), secure=True)
    assert invalid.status_code == 404
    assert (
        browser.get(anonymous_url, secure=True)
        .content.decode()
        .endswith(GERMAN.privacy_information_content + "\n")
    )


def test_identity_projection_audit_and_delivery_rollback(member, monkeypatch):
    (_, department, subject), versions, _, browser, original_station = member
    original_station.active = False
    original_station.save()
    target = Station.objects.create(department=department, name="Ost", short_code="OST")
    _, url, data = _form(browser, department, versions, station=str(target.id))

    def fail(**_):
        from django.core.exceptions import ValidationError

        raise ValidationError("Synthetic write failure.")

    with monkeypatch.context() as patch:
        patch.setattr(PrivacyConfirmation.objects, "create", fail)
        assert _post(browser, url, data).status_code == 409
    subject.refresh_from_db()
    assert subject.first_name == "Alter" and subject.station_id == original_station.id
    assert _scope_state(subject, PERSONNEL) == ConsentState.UNDECIDED
    assert not PrivacyDeclaration.objects.exists()
    assert not AuditEvent.objects.filter(action="privacy.declaration_recorded").exists()
    assert not PrivacyConfirmation.objects.exists()
    assert _post(browser, url, data).status_code == 200
    subject.refresh_from_db()
    assert subject.first_name == "Ada" and subject.station_id == target.id


@pytest.mark.django_db(transaction=True)
def test_parallel_declarations_and_confirmation_workers(scope, provider):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    actor, department = scope
    subject = _admit(scope)
    tenant = actor, department, subject
    version = _version(tenant, PERSONNEL)
    _publish(tenant, version, content=GERMAN)
    activate(tenant)
    left = _browser(department, provider, subject.email)
    right = _browser(department, provider, subject.email)
    for _ in range(4):
        _, url, data = _form(left, department, (version,))
        assert _post(left, url, data).status_code == 200
    _, url, left_data = _form(left, department, (version,))
    _, _, right_data = _form(right, department, (version,))
    ready = Barrier(2)

    def submit(request):
        close_old_connections()
        try:
            ready.wait(timeout=10)
            browser, data = request
            return _post(browser, url, data).status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, ((left, left_data), (right, right_data)))) == [200, 409]
    _, url, data = _form(right, department, (version,))
    assert b"Limit von" in _post(right, url, data).content
    assert PrivacyDeclaration.objects.count() == 6 and PrivacyConfirmation.objects.count() == 5

    attempt = PrivacyConfirmation.objects.order_by("pk").first()
    assert attempt is not None
    ready = Barrier(2)

    def send(_):
        close_old_connections()
        try:
            ready.wait(timeout=10)
            delivery.deliver_confirmation(attempt.id, department.id)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(send, range(2)))
    assert len(provider.messages) == 1
    attempt.refresh_from_db()
    assert attempt.delivery == DeliveryState.SENT


def test_confirmation_rolling_quota_and_unavailable_provider(member, provider, monkeypatch):
    (_, department, _), versions, _, browser, _ = member
    for _ in range(5):
        _, url, data = _form(browser, department, versions)
        assert _post(browser, url, data).status_code == 200
    now = timezone.now()
    attempts = PrivacyConfirmation.objects.order_by("pk")
    oldest = attempts.first()
    assert oldest is not None
    PrivacyConfirmation.objects.filter(pk=oldest.pk).update(queued_at=now - timedelta(hours=25))
    with monkeypatch.context() as patch:
        patch.setattr(delivery, "resolve_department_mail_provider", lambda **_: None)
        delivery.run_delivery_batch()
    assert not provider.messages
    assert set(PrivacyConfirmation.objects.values_list("delivery", flat=True)) == {
        DeliveryState.FAILED
    }
    _, url, data = _form(browser, department, versions)
    assert b"vorgemerkt" in _post(browser, url, data).content
    _, url, data = _form(browser, department, versions)
    assert b"Limit von" in _post(browser, url, data).content
    assert PrivacyDeclaration.objects.count() == 7


def test_mixed_answers_scope_reassignment_and_station_isolation(member):
    tenant, versions, _, browser, station = member
    actor, department, subject = tenant
    other = Department.objects.create(name="Fremd", short_code="FRE", created_by=actor)
    foreign = Station.objects.create(department=other, name="Fremde Wache", short_code="F")
    _, url, data = _form(browser, department, versions, station=str(foreign.id))
    assert _post(browser, url, data).status_code == 409
    station.active = False
    station.save(update_fields=("active", "updated_at"))
    page, _, mixed = _form(browser, department, versions)
    assert 'value="" selected' in page.content.decode()
    assert "Keine Wachzuordnung" in page.content.decode()
    mixed[f"answer-{versions[1].definition_id}"] = DECLINED
    assert _post(browser, url, mixed).status_code == 200
    subject.refresh_from_db()
    assert subject.station_id is None
    record = PrivacyDeclaration.objects.get()
    assert list(record.events.order_by("position").values_list("kind", flat=True)) == [
        ConsentEventKind.CONSENT_GRANTED,
        ConsentEventKind.CONSENT_DECLINED,
    ]
    new = _version(tenant, PERSONNEL, title="Personal – geänderter Verarbeitungszweck")
    _publish(tenant, new, content=GERMAN)
    page, _, _ = _form(browser, department, (new,))
    assert "checked" not in page.content.decode()
    assert "Erneute Entscheidung erforderlich" in page.content.decode()
    overview = browser.get(_url(department, "member"), secure=True)
    assert "Historischer Verarbeitungszweck" in overview.content.decode()
    assert _scope_state(subject, PERSONNEL) == ConsentState.UNDECIDED


def test_corrupt_evidence_fails_closed(member):
    (_, department, subject), versions, portal, browser, _ = member
    _, url, data = _form(browser, department, versions)
    assert _post(browser, url, data).status_code == 200
    previous = PrivacyDeclaration.objects.get()
    corrupt = PrivacyDeclaration.objects.create(
        department=department,
        subject=subject,
        portal_version=portal,
        previous=previous,
        sequence=2,
        kind=previous.kind,
        authentication_method=previous.authentication_method,
        recorded_at=timezone.now(),
        evidence_snapshot={"format": "firedash-privacy-declaration-v2", "email": "Confidential"},
        evidence_digest="a" * 64,
        idempotency_key=uuid4(),
    )
    from apps.privacy.tests.test_consent_engine import _test_supplement

    _test_supplement(corrupt)
    for name in ("member-evidence", "member-historical-information"):
        response = browser.get(_url(department, name, corrupt.id) + "?download=txt", secure=True)
        assert response.status_code == 409 and b"Confidential" not in response.content


def test_confirmation_contains_only_deduplicated_applicable_information(member, provider):
    tenant, (personnel, scope_free), _, browser, _ = member
    _, department, _ = tenant
    before = replace(
        GERMAN,
        confirmation_email=replace(
            GERMAN.confirmation_email, subject="FireDash\t– Datenschutzportal –"
        ),
        privacy_information_version="2.0",
        privacy_information_content="Information für frühere Einwilligungen. Grüße",
    )
    _publish(tenant, personnel, scope_free, content=before)
    _, url, data = _form(browser, department, (personnel, scope_free))
    assert _post(browser, url, data).status_code == 200
    after = replace(
        GERMAN,
        confirmation_email=replace(
            GERMAN.confirmation_email, subject="FireDash\t– Datenschutzportal –"
        ),
        privacy_information_version="Aktuell",
        privacy_information_content="Ausgeschlossenes zusätzliches Dokument",
    )
    _publish(tenant, personnel, scope_free, content=after)
    _withdraw(browser, department)
    delivery.run_delivery_batch()
    assert len(provider.messages) == 2
    for message in provider.messages:
        assert message.subject == "FireDash – Datenschutzportal – Bestätigung deiner Entscheidungen"
        (attached,) = message.attachments
        assert (
            attached.filename == "Datenschutzinformationen.txt"
            and attached.mime_type == "text/plain"
        )
        payload = attached.content.decode("utf-8")
        assert (
            payload
            == f"{before.privacy_information_version}\n\n{before.privacy_information_content}\n"
        )
        assert not any(word in payload for word in ("Ada", "Muster", "/access/", "Widerrufen"))


def test_confirmation_and_member_evidence_do_not_follow_closed_mailbox(member, provider, client):
    tenant, versions, _, browser, _ = member
    actor, department, subject = tenant
    _, url, data = _form(browser, department, versions)
    assert _post(browser, url, data).status_code == 200
    declaration = PrivacyDeclaration.objects.get()
    email = subject.email
    from apps.personnel.tests.test_lifecycle import confirmed_offboard

    assert (
        confirmed_offboard(
            client, actor, reverse("privacy-subject-offboard", args=(department.id, subject.pk))
        ).status_code
        == 302
    )
    assert PrivacyConfirmation.objects.get().delivery == DeliveryState.FAILED
    assert subject.privacyaccessgrant_set.filter(revoked_at__isnull=False).exists()
    assert subject.privacyportalsession_set.filter(revoked_at__isnull=False).exists()
    delivery.run_delivery_batch()
    assert not provider.messages
    closed_evidence = _url(department, "member-evidence", declaration.id)
    assert b"Datenschutzerkl" not in browser.get(closed_evidence, secure=True).content
    replacement = _admit((actor, department), email=email)
    assert replacement.id != subject.id
    new_browser = _browser(department, provider, email)
    assert new_browser.get(closed_evidence, secure=True).status_code == 404


def test_confirmation_contains_multiple_historical_information_versions(member, provider):
    tenant, (personnel, scope_free), _, browser, _ = member
    _, department, _ = tenant
    first = replace(
        GERMAN, privacy_information_version="2.0", privacy_information_content="Erster Wortlaut"
    )
    second = replace(
        GERMAN, privacy_information_version="3.0", privacy_information_content="Zweiter Wortlaut"
    )
    latest = replace(
        GERMAN,
        privacy_information_version="Dritte",
        privacy_information_content="Aktueller Wortlaut",
    )
    for purpose, content in ((personnel, first), (scope_free, second)):
        _publish(tenant, purpose, content=content)
        _, url, data = _form(browser, department, (purpose,))
        assert _post(browser, url, data).status_code == 200
    _publish(tenant, content=latest)
    _withdraw(browser, department)
    delivery.run_delivery_batch()
    assert len(provider.messages) == 3
    (attached,) = provider.messages[-1].attachments
    text = attached.content.decode("utf-8")
    assert (
        text.count(f"{first.privacy_information_version}\n\n{first.privacy_information_content}")
        == 1
    )
    assert (
        text.count(f"{second.privacy_information_version}\n\n{second.privacy_information_content}")
        == 1
    )
    assert latest.privacy_information_content not in text


@pytest.mark.django_db(transaction=True)
def test_confirmation_provider_does_not_hold_department_lock(scope, provider, monkeypatch, client):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import close_old_connections

    actor, department = scope
    subject = _admit(scope)
    tenant = actor, department, subject
    version = _version(tenant, PERSONNEL)
    _publish(tenant, version, content=GERMAN)
    activate(tenant)
    browser = _browser(department, provider, subject.email)
    _, url, data = _form(browser, department, (version,))
    assert _post(browser, url, data).status_code == 200
    attempt = PrivacyConfirmation.objects.get()
    entered, finish = Event(), Event()
    send = provider.send

    def blocked_provider(message):
        assert not connection.in_atomic_block
        entered.set()
        assert finish.wait(timeout=10)
        return send(message)

    def send_in_worker():
        try:
            delivery.deliver_confirmation(attempt.pk, department.pk)
        finally:
            close_old_connections()

    def correct_address():
        try:
            client.force_login(actor)
            _reauth(client)
            return _change(
                client, department, subject, "correct", email="corrected@example.test"
            ).status_code
        finally:
            close_old_connections()

    monkeypatch.setattr(provider, "send", blocked_provider)
    with ThreadPoolExecutor(max_workers=2) as pool:
        delivery_task = pool.submit(send_in_worker)
        try:
            assert entered.wait(timeout=5)
            assert pool.submit(correct_address).result(timeout=5) == 302
            assert not delivery_task.done()
            attempt.grant.refresh_from_db()
            assert attempt.grant.revoked_at is not None
        finally:
            finish.set()
        delivery_task.result(timeout=5)

    assert len(provider.messages) == 1
    assert (
        b"Datenschutzerkl"
        not in browser.get(_url(department, "member-history"), secure=True).content
    )
    delivery.deliver_confirmation(attempt.pk, department.pk)
    assert len(provider.messages) == 1


def test_retention_preserves_grant_dependencies_and_declaration_replay(member, provider):
    (_, department, subject), versions, _, browser, _ = member
    _, url, data = _form(browser, department, versions)
    assert _post(browser, url, data).status_code == 200
    delivery.run_delivery_batch()
    assert len(provider.messages) == 1

    session = PrivacyPortalSession.objects.get(subject=subject)
    grant = session.grant
    now = timezone.now()
    aged = now - timedelta(days=8)
    attempt = PrivacyConfirmation.objects.get(subject=subject)
    PrivacyConfirmation.objects.filter(pk=attempt.pk).update(
        queued_at=aged, claimed_at=aged, finished_at=aged
    )
    type(grant).objects.filter(pk=grant.pk).update(
        issued_at=aged, consumed_at=aged, expires_at=aged + timedelta(hours=1)
    )
    delivery.cleanup_transient()
    assert not PrivacyConfirmation.objects.filter(pk=attempt.pk).exists()
    assert type(grant).objects.filter(pk=grant.pk).exists()
    assert _post(browser, url, data).status_code == 200
    assert PrivacyDeclaration.objects.filter(subject=subject).count() == 1
    assert not PrivacyConfirmation.objects.filter(subject=subject).exists()

    PrivacyPortalSession.objects.filter(pk=session.pk).update(
        last_seen_at=now - timedelta(hours=24, minutes=29)
    )
    delivery.cleanup_transient()
    assert PrivacyPortalSession.objects.filter(pk=session.pk).exists()
    PrivacyPortalSession.objects.filter(pk=session.pk).update(
        last_seen_at=now - timedelta(hours=24, minutes=31)
    )
    delivery.cleanup_transient()
    assert not PrivacyPortalSession.objects.filter(pk=session.pk).exists()
    assert not type(grant).objects.filter(pk=grant.pk).exists()
    assert PrivacyDeclaration.objects.filter(subject=subject).exists()


def test_member_navigation_and_declaration_script_boundary(member):
    (_, department, _), versions, _, browser, _ = member
    page, url, data = _form(browser, department, versions)
    base = (
        "default-src 'none'; style-src 'self'; img-src 'self'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    )
    asset = Path("static/vendor/alpine/csp.min.js").read_bytes()
    integrity = "sha384-" + b64encode(hashlib.sha384(asset).digest()).decode()
    for response in (page, _post(browser, url, {**data, "last_name": ""})):
        assert response["Content-Security-Policy"] == base + f"; script-src '{integrity}'"
        (script,) = Markup(response).find("script")
        assert script["integrity"] == integrity and script["src"].endswith(
            "/vendor/alpine/csp.min.js"
        )
        assert response["Referrer-Policy"] == "no-referrer"
        assert "no-store" in response["Cache-Control"]
        markup = Markup(response)
        assert markup.find("progress")[0]["max"] == "2"
        submit = markup.find("button", type="submit")[-1]
        assert "disabled" not in submit and "x-bind:disabled" in submit
        assert "required" in markup.find("input", name="first_name")[0]
    saved = _post(browser, url, data)
    record = PrivacyDeclaration.objects.get()
    assert saved["Content-Security-Policy"] == base
    for route, section, args in (
        ("member", "member", ()),
        ("member-withdraw-all", "member", ()),
        ("member-history", "member-history", ()),
        ("member-evidence", "member-history", (record.id,)),
        ("member-historical-information", "member-history", (record.id,)),
        ("member-information", "member-information", ()),
    ):
        response = browser.get(_url(department, route, *args), secure=True)
        assert response.status_code == 200
        assert response["Content-Security-Policy"] == base
        markup = Markup(response)
        assert not markup.find("script")
        (active,) = markup.find("a", **{"aria-current": "page"})
        assert active["href"] == _url(department, section)
        assert markup.find("form", method="post", action=_url(department, "public-logout"))
        assert department.name in response.content.decode()
    for route in ("public", "member-declaration"):
        anonymous = Client().get(_url(department, route), secure=True)
        assert anonymous["Content-Security-Policy"] == base and not Markup(anonymous).find("script")


def _error_summary(response):
    html = response.content.decode()
    assert html.count('aria-labelledby="declaration-errors"') == 1
    summary = html.split('aria-labelledby="declaration-errors"', 1)[1].split("</section>", 1)[0]
    assert "Bitte überprüfen Sie Ihre Angaben." in summary
    return summary


def test_declaration_error_summary(member):
    tenant, _, _, browser, _ = member
    _, department, _ = tenant
    PrivacySubject.objects.filter(pk=tenant[2].pk).update(station=None)
    title = "Kontakt & <Daten>"
    versions = [_version(tenant, PERSONNEL, REPORT, title=title), _version(tenant, title=title)]
    _publish(tenant, *versions, content=GERMAN)
    page, url, data = _form(browser, department, versions)
    assert b"declaration-errors" not in page.content
    response = _post(
        browser,
        url,
        {
            "presentation": data["presentation"],
            "station": "invalid",
            "unexpected": "extra",
            f"answer-{versions[1].definition_id}": "invalid",
        },
    )
    assert response.status_code == 400
    summary = _error_summary(response)
    assert summary.count("<li>") == 7
    assert summary.count("Bestätigen Sie Ihre Erklärung.") == 1
    assert response.content.decode().count("Die Erklärung enthält unerwartete Angaben") == 1
    assert "Die Erklärung enthält unerwartete Angaben" in summary
    targets = [
        "id_first_name",
        "id_last_name",
        "id_station",
        "purpose-1",
        "purpose-2",
        "id_confirm",
    ]
    assert [part.split('"')[0] for part in summary.split('href="#')[1:]] == targets
    markup = Markup(response)
    for tag, target in zip(
        ["input", "input", "select", "fieldset", "fieldset", "input"], targets, strict=True
    ):
        assert len(markup.find(tag, id=target)) == 1
    for position in (1, 2):
        assert f'#purpose-{position}">{position}. Kontakt &amp; &lt;Daten&gt;</a>' in summary
        assert markup.find("div", id=f"error-{position}")
    assert markup.find("div", id="id_first_name_error")
    assert not PrivacyDeclaration.objects.exists() and not PrivacyConfirmation.objects.exists()
    corrected = _post(browser, url, data)
    assert corrected.status_code == 200 and b"declaration-errors" not in corrected.content
    assert PrivacyDeclaration.objects.count() == PrivacyConfirmation.objects.count() == 1


def test_report_first_separate_and_combined(member):
    tenant, versions, _, browser, _ = member
    _, department, subject = tenant
    personnel = versions[0]
    report = _version(tenant, REPORT, title="Unabhängiger Titel")
    _publish(tenant, report, personnel, content=GERMAN)
    page, url, data = _form(browser, department, [report, personnel])
    radios = Markup(page).find("input", type="radio")
    assert radios[0]["x-bind:disabled"] == "a2 != 'GRANTED'"
    assert all("x-bind:disabled" not in item for item in radios[1:])
    assert "setzt die Einwilligung" in page.content.decode()
    key = f"answer-{personnel.definition_id}"
    for answer in ("", DECLINED, "invalid", [GRANTED, DECLINED]):
        response = _post(browser, url, {**data, key: answer})
        assert response.status_code == 400
        assert f"answer-{report.definition_id}" not in _checked_answers(response)
        assert not PrivacyDeclaration.objects.exists()
        assert not EffectiveConsent.objects.filter(subject=subject).exists()
        if not isinstance(answer, list):
            summary = _error_summary(response)
            assert 'href="#purpose-1">1. Unabhängiger Titel</a>' in summary
            assert "Berichtsfunktion" in summary
            assert b"Berichtsfunktion" in response.content.split(b'id="error-1"', 1)[1]
            assert not PrivacyConfirmation.objects.exists()
    assert (
        _post(
            browser, url, {**data, key: DECLINED, f"answer-{report.definition_id}": DECLINED}
        ).status_code
        == 200
    )
    combined = _version(tenant, REPORT, PERSONNEL)
    _publish(tenant, combined, content=GERMAN)
    page, url, data = _form(browser, department, [combined])
    markup = Markup(page)
    assert markup.find("progress")[0]["max"] == "1"
    assert all("x-bind:disabled" not in item for item in markup.find("input", type="radio"))
    assert _post(browser, url, data).status_code == 200
    assert _scope_state(subject, PERSONNEL) == _scope_state(subject, REPORT) == GRANTED


def test_member_page_query_scaling(member, client):
    tenant, versions, portal, browser, _ = member
    _, department, _ = tenant
    previous = None
    baseline: dict[str, int] = {}
    for size, history in ((2, 1), (12, 26)):
        if size > 2:
            versions = (*versions, *(_version(tenant, title=f"Zweck {i}") for i in range(size - 2)))
            portal = _publish(tenant, *versions, content=GERMAN)
        for _ in range(history - (previous.sequence if previous else 0)):
            previous = _submit(
                tenant, portal, {v.definition_id: GRANTED for v in versions}, previous=previous
            )
        for route in ("member", "member-declaration", "member-history"):
            start = perf_counter()
            with CaptureQueriesContext(connection) as queries:
                response = browser.get(_url(department, route), secure=True)
            print(route, size, history, len(queries), round(1000 * (perf_counter() - start), 1))
            assert response.status_code == 200
            assert len(queries) <= baseline.setdefault(route, len(queries))
            if route == "member-history":
                assert len(response.context["history"]) == min(history, 25)
            elif route == "member":
                assert response.content.count(b">Eingewilligt<") == size
            else:
                assert len(_checked_answers(response)) == size
    actor, _, subject = tenant
    client.force_login(actor)
    detail = _url(department, "matching-detail", "subject", subject.pk)
    first = client.get(detail)
    second = client.get(detail, {"list": "history", "page": 2})
    assert previous is not None
    assert len(first.context["purposes"]) == sum(not version.scopes for version in versions)
    assert len(first.context["lists"]["history"]) == 20
    assert first.context["lists"]["history"][0].pk == previous.pk
    assert len(second.context["lists"]["history"]) == 6
    assert second.context["lists"]["history"][0].pk != previous.pk


def test_report_rechecks_changed_personnel_requirement(member):
    tenant, versions, _, browser, _ = member
    _, department, _ = tenant
    personnel = versions[0]
    report = _version(tenant, REPORT, title="Berichte")
    _publish(tenant, personnel, report, content=GERMAN)
    page, url, data = _form(browser, department, [personnel, report])
    assert len([d for d in Markup(page).find("details") if "open" in d]) == 2
    assert _post(browser, url, data).status_code == 200
    updated, _, _ = _form(browser, department, [personnel, report])
    assert len(_checked_answers(updated)) == 2
    assert not any("open" in d for d in Markup(updated).find("details"))
    replacement = _version(tenant, PERSONNEL, previous=personnel, title="Neuer Zweck")
    _publish(tenant, replacement, report, content=GERMAN)
    overview = browser.get(_url(department, "member"), secure=True)
    assert overview.context["missing"] == 2
    assert b">Eingewilligt<" not in overview.content
    assert b"Weitere widerrufbare Einwilligungen (2)" in overview.content
    page, _, _ = _form(browser, department, [replacement, report])
    assert not _checked_answers(page)
    assert PrivacyDeclaration.objects.count() == 1


def test_invitation_through_member_withdrawal_in_inventory(scope, provider, client):
    """Follow one operational UUID through the admin and member HTTP boundaries."""
    actor, department = scope

    update_privacy_policy(actor=actor, department=department, expect_personnel_consent=True)
    setup = actor, department, None
    block = _version(setup, PERSONNEL)
    _publish(setup, block)
    activate(scope)
    person = Person.objects.create(
        department=department, first_name="Ada", last_name="Muster", email="ada@example.test"
    )
    client.force_login(actor)
    select = _url(department, "admit-select", "person")
    revision = client.get(select).context["revision"]
    assert client.post(select, {"action": "all", "revision": revision}).status_code == 302
    preview = invitation_fixtures._review(client, department)
    person.refresh_from_db()
    assert person.privacy_subject_id is None
    assert not PrivacySubject.objects.exists() and not PrivacyInvitation.objects.exists()
    assert (
        client.post(
            _url(department, "send-invitations"), invitation_fixtures._confirmation(preview)
        ).status_code
        == 302
    )
    person.refresh_from_db()
    subject = person.privacy_subject
    assert subject is not None
    attempt = PrivacyInvitation.objects.get(subject=subject)
    assert not provider.messages and not PrivacyDeclaration.objects.exists()
    delivery.deliver_invitation(attempt.pk, department.pk)
    assert len(provider.messages) == 1
    assert access.canonical_portal_url(department.pk) in provider.messages[0].body
    assert (
        client.post(_url(department, "overview"), {"status": "open"}).context["rows"][0].id
        == subject.pk
    )
    browser = Client(enforce_csrf_checks=True)
    entry = _url(department, "public")
    assert browser.get(entry, secure=True).status_code == 200
    assert _post(browser, entry, {"email": person.email}).status_code == 200
    delivery.run_delivery_batch()
    assert len(provider.messages) == 2
    link = _link(provider)
    assert browser.get(link, secure=True).status_code == 200
    assert _post(browser, link, {}).status_code == 302
    _, url, data = _form(browser, department, [block])
    assert _post(browser, url, data).status_code == 200
    declaration = PrivacyDeclaration.objects.get(subject=subject)
    confirmation = PrivacyConfirmation.objects.get(declaration=declaration)
    delivery.deliver_confirmation(confirmation.pk, department.pk)
    confirmation.refresh_from_db()
    assert confirmation.delivery == DeliveryState.SENT and len(provider.messages) == 3

    def check_inventory(label):
        response = client.post(_url(department, "overview"), {"status": "declared"})
        rows = response.context["rows"]
        assert [row.id for row in rows] == [subject.pk]
        assert rows[0].scopes[0].label == label
        assert {key: count for key, _, count in response.context["metrics"]}["open"] == 0

    check_inventory("Eingewilligt")
    _withdraw(browser, department)
    check_inventory("Widerrufen")
    original = PrivacyDeclaration.objects.get(pk=declaration.pk)
    assert (
        original.subject_id == subject.pk
        and original.evidence_digest == declaration.evidence_digest
    )
    verified_evidence(original)


def test_prefill_correction_and_signed_name_state(member):
    (_, department, subject), versions, _, browser, station = member
    subject.first_name, subject.last_name = "Mathias", "Bauster"
    subject.save(update_fields=("first_name", "last_name"))
    url = _url(department, "member-declaration")
    page = browser.get(url, secure=True)
    for name, value in (("first_name", "Mathias"), ("last_name", "Bauster")):
        [field] = Markup(page).find("input", name=name)
        assert "readonly" in field and field["value"] == value
    html = " ".join(page.content.decode().split())
    assert html.count("member-personal") == 1
    panel = html.split("member-personal")[1].split("</section>")[0]
    assert "<h2 " in panel and ">Persönliche Angaben</h2>" in panel
    assert panel.count("form-control-plaintext") == 2
    action, email = panel.split("<dl", 1)
    assert action.endswith("Name korrigieren</button> </div> ")
    assert action.rsplit("<div", 1)[1].split(">", 1)[1].startswith(' <button type="submit"')
    assert '<dt class="form-label">Dienstliche E-Mail-Adresse</dt>' in email
    assert panel.count('class="form-label') == 4
    assert email.count('<dd class="fw-normal ') == 2
    assert html.count("bg-body-tertiary border rounded-3 p-3 p-md-4") >= len(versions) + 2
    for i, version in enumerate(versions, 1):
        fieldset = html.split(f'<fieldset id="purpose-{i}"')[1].split("</fieldset>")[0]
        assert fieldset.split(">", 1)[1].strip().startswith("<legend ")
        assert version.title + "</legend>" in fieldset
        assert version.accept_label in fieldset and version.decline_label in fieldset
    final = html.split("Erklärung abschließen</h2>")[1].split("</section>")[0]
    summary = final.split("</ul>")[0]
    assert 'name="confirm"' in final and 'type="submit"' in final
    assert "Ich stimme zu" not in summary and "Nein danke" not in summary
    for i in range(1, len(versions) + 1):
        assert f'href="#purpose-{i}"' in summary
    for color, word in (
        ("success", "Ja"),
        ("danger", "Nein"),
        ("warning-emphasis", "Antwort fehlt"),
    ):
        assert summary.count(f'class="fw-bold text-{color}">{word}</span>') == len(versions)
    assert summary.count("hidden x-bind:hidden") == 3 * len(versions)
    data = {
        "presentation": page.context["presentation"],
        "first_name": "Mathias",
        "last_name": "Bauster",
        "confirm": "on",
        **{f"answer-{v.definition_id}": DECLINED for v in versions},
    }
    for change in (
        {"last_name": "Baustert"},
        {"last_name": ["Bauster", "Baustert"]},
        {"edit_name": ["1", "1"]},
        {"presentation": data["presentation"] + "!"},
    ):
        assert _post(browser, url, {**data, **change}).status_code == 409
    assert not PrivacyDeclaration.objects.exists()
    assert _post(browser, url, data).status_code == 200
    first = PrivacyDeclaration.objects.get()
    original = verified_identity(first).digest, first.evidence_digest
    fresh = browser.get(url, secure=True)
    edit = _post(
        browser, url, {**data, "presentation": fresh.context["presentation"], "edit_name": "1"}
    )
    assert _checked_answers(edit) == _checked_answers(fresh)
    assert len(Markup(edit).find("input", type="checkbox")) == 1
    assert "readonly" not in Markup(edit).find("input", name="first_name")[0]
    unchanged = _post(
        browser,
        url,
        {
            **data,
            "presentation": edit.context["presentation"],
            "last_name": " Bauster ",
            "confirm": "",
        },
    )
    assert unchanged.status_code == 400 and b"Schreibweise" not in unchanged.content
    assert PrivacyDeclaration.objects.count() == 1
    corrected = {**data, "presentation": edit.context["presentation"], "last_name": "Baustert"}
    invalid = _post(browser, url, {**corrected, "first_name": ""})
    assert invalid.status_code == 400 and b"#id_first_name" in invalid.content
    [field] = Markup(invalid).find("input", name="last_name")
    assert "readonly" not in field and field["value"] == "Baustert"
    assert b"Nord (N)" in invalid.content and b"id_station" not in invalid.content
    assert _post(browser, url, {**corrected, "station": "none"}).status_code == 409
    saved = _post(browser, url, corrected)
    assert saved.status_code == 200 and b"Schreibweise" in saved.content
    subject.refresh_from_db()
    assert subject.station_id == station.pk
    assert (
        verified_identity(PrivacyDeclaration.objects.get(sequence=2)).snapshot["last_name"]
        == "Baustert"
    )
    assert _post(browser, url, data).status_code == 200
    first.refresh_from_db()
    assert verified_identity(first).snapshot["last_name"] == "Bauster"
    assert (first.supplement.digest, first.evidence_digest) == original
    verified_evidence(first)
    stale = browser.get(url, secure=True)
    PrivacySubject.objects.filter(pk=subject.pk).update(last_name="Winter")
    assert (
        _post(
            browser, url, {**corrected, "presentation": stale.context["presentation"]}
        ).status_code
        == 409
    )


@pytest.mark.parametrize("known", ["", "Mathias"])
def test_missing_member_names(member, known):
    (_, department, subject), versions, _, browser, _ = member
    PrivacySubject.objects.filter(pk=subject.pk).update(first_name=known, last_name="")
    url = _url(department, "member-declaration")
    page = browser.get(url, secure=True)
    assert (b"Name korrigieren" in page.content) == bool(known)
    assert ("readonly" in Markup(page).find("input", name="first_name")[0]) == bool(known)
    assert "readonly" not in Markup(page).find("input", name="last_name")[0]
    data = {
        "presentation": page.context["presentation"],
        "first_name": "Mathias",
        "last_name": "",
        "confirm": "on",
        **{f"answer-{v.definition_id}": DECLINED for v in versions},
    }
    assert _post(browser, url, data).status_code == 400
    assert _post(browser, url, {**data, "last_name": "Baustert"}).status_code == 200


@pytest.mark.parametrize(
    ("month", "local"), [(12, "26.12.2026 00:10:15 CET"), (7, "26.07.2026 01:10:15 CEST")]
)
def test_department_local_member_evidence(member, monkeypatch, month, local):
    tenant, versions, portal, browser, _ = member
    _, department, _ = tenant
    instant = datetime(2026, month, 25, 23, 10, 15, tzinfo=UTC)
    with monkeypatch.context() as patch:
        patch.setattr(timezone, "now", lambda: instant)
        record = _submit(tenant, portal, {v.definition_id: GRANTED for v in versions})
    evidence = verified_evidence(record)
    assert evidence["recorded_at"] == instant.isoformat(timespec="microseconds")
    detail = _url(department, "member-evidence", record.pk)
    history = _url(department, "member-history")
    for url in (detail, history):
        assert local in browser.get(url, secure=True).content.decode()
    assert local[:10] in browser.get(_url(department, "member"), secure=True).content.decode()
    withdrawal = browser.get(_url(department, "member-withdraw-all"), secure=True)
    assert local.replace(":15 ", " ") in withdrawal.content.decode()
    department.timezone = "Europe/London"
    department.save(update_fields=["timezone"])
    london = "25.12.2026 23:10:15 GMT" if month == 12 else "26.07.2026 00:10:15 BST"
    for url in (detail, history):
        assert london in browser.get(url, secure=True).content.decode()
    record.refresh_from_db()
    assert record.recorded_at == instant and verified_evidence(record) == evidence


def test_station_lock_stale_assignment_and_exact_replay(member):
    (_, department, subject), versions, _, browser, station = member
    target = Station.objects.create(department=department, name="West", short_code="W")
    inactive = Station.objects.create(
        department=department, name="Alt", short_code="A", active=False
    )
    url = _url(department, "member-declaration")
    initial = browser.get(url, secure=True)
    edit = {
        "presentation": initial.context["presentation"],
        "first_name": "Alter",
        "last_name": "Name",
        "edit_name": "1",
    }
    assert _post(browser, url, {**edit, "station": str(target.pk)}).status_code == 409
    _, _, data = _form(browser, department, versions)
    assert "station" not in data
    for value in ("none", "", str(target.pk), str(inactive.pk), [str(station.pk), str(target.pk)]):
        assert _post(browser, url, {**data, "station": value}).status_code == 409
    subjects = PrivacySubject.objects.filter(pk=subject.pk)
    subjects.update(station=target)
    for payload in (edit, data):
        assert _post(browser, url, payload).status_code == 409
    _, _, stale = _form(browser, department, versions)
    target.active = False
    target.save()
    assert _post(browser, url, stale).status_code == 409
    subjects.update(station=None)
    page, _, choose = _form(browser, department, versions, station=str(station.pk))
    assert b'id="id_station"' in page.content
    assert _post(browser, url, {**choose, "station": str(inactive.pk)}).status_code == 409
    subjects.update(station=station)
    assert _post(browser, url, {**choose, "station": "none"}).status_code == 409
    subject.refresh_from_db()
    assert (
        subject.station_id == station.pk
        and _scope_state(subject, PERSONNEL) == ConsentState.UNDECIDED
    )
    assert not PrivacyDeclaration.objects.exists() and not PrivacyConfirmation.objects.exists()
    assert not AuditEvent.objects.filter(action="privacy.declaration_recorded").exists()
    subjects.update(station=None)
    assert _post(browser, url, choose).status_code == 200
    page, _, locked = _form(browser, department, versions)
    assert b"id_station" not in page.content and b"Nord (N)" in page.content
    assert _post(browser, url, locked).status_code == 200
    subjects.update(station=None, last_name="Winter")
    for accepted in (choose, locked):
        assert _post(browser, url, accepted).status_code == 200
        assert _post(browser, url, {**accepted, "station": "none"}).status_code == 409
    subject.refresh_from_db()
    assert subject.station_id is None and subject.last_name == "Winter"
    assert PrivacyConfirmation.objects.count() == PrivacyDeclaration.objects.count() == 2
    for record in PrivacyDeclaration.objects.all():
        assert verified_identity(record).snapshot["station"]["id"] == str(station.pk)
        verified_evidence(record)


def test_retired_station_requires_explicit_choice_and_permits_original_replay(member):
    (_, department, subject), versions, _, browser, station = member
    _, url, original = _form(browser, department, versions)
    assert _post(browser, url, original).status_code == 200
    station.active = False
    station.retired_at = timezone.now()
    station.save()
    assert _post(browser, url, original).status_code == 200
    page, _, replacement = _form(browser, department, versions)
    assert "Bitte wählen" in page.content.decode() and b"Nord (N)" not in page.content
    invalid = _post(browser, url, {**replacement, "station": ""})
    assert invalid.status_code == 400 and b"#id_station" in invalid.content
    assert _post(browser, url, {**replacement, "station": str(station.pk)}).status_code == 409
    assert PrivacyDeclaration.objects.count() == PrivacyConfirmation.objects.count() == 1
    assert _post(browser, url, replacement).status_code == 200
    subject.refresh_from_db()
    assert subject.station_id is None
