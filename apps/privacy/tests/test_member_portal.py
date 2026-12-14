# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import hashlib
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership
from apps.organizations.models import Department, Station
from apps.personnel.models import Person
from apps.privacy import access, delivery
from apps.privacy.decisions import _scope_state
from apps.privacy.identities import (
    consolidate_privacy_subjects,
    get_subject_consolidation_fingerprint,
)
from apps.privacy.models import (
    DeliveryState,
    EffectiveConsent,
    PrivacyConfirmation,
    PrivacyDeclaration,
    PrivacyPolicy,
    PrivacyPortalSession,
    PrivacyPortalVersion,
)
from apps.privacy.portal_versions import (
    PortalEmailTemplate,
    _digest,
    _portal_identity,
    _utc_timestamp,
    canonical_portal_bytes,
)
from apps.privacy.tests import test_invitations_access as invitation_fixtures
from apps.privacy.tests.test_consent_engine import (
    CONTENT,
    DECLINED,
    GRANTED,
    PERSONNEL,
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
enabled = invitation_fixtures.enabled
provider = invitation_fixtures.provider

pytestmark = pytest.mark.django_db

GERMAN = replace(
    CONTENT,
    title="Erklärung zum Datenschutz",
    preamble="Willkommen.\n\nZweiter Absatz.",
    controller="Feuerwehr",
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
    data = {
        "presentation": page.context["presentation"],
        "first_name": "Ada",
        "last_name": "Muster",
        "station": "none",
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
def member(enabled, provider):
    actor, department = enabled
    station = Station.objects.create(department=department, name="Nord", short_code="N")
    subject = _admit(enabled, first_name="Alter", last_name="Name", station_id=station.id)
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
    return tenant, versions, portal, _browser(department, provider, subject.email), station


def test_admitted_member_grant_transfer_and_withdrawal(
    member, client, django_capture_on_commit_callbacks
):
    (actor, department, subject), versions, _, browser, station = member
    transfer = reverse("privacy-transfer-subject", args=(department.id, "personnel", subject.id))
    client.force_login(actor)
    assert client.get(transfer).status_code == 404

    _, declaration, data = _form(browser, department, versions, station=str(station.id))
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
    PrivacyPolicy.objects.filter(department=department).update(portal_enabled=False)
    assert (
        "Zugangslink anfordern"
        not in browser.get(_url(department, "public"), secure=True).content.decode()
    )
    assert (
        "Meine Datenschutzentscheidungen"
        not in browser.get(_url(department, "member"), secure=True).content.decode()
    )
    assert not PrivacyDeclaration.objects.filter(subject=subject).exists()


def test_decline_repeat_replay_and_original_evidence(member, provider):
    (_, department, subject), versions, portal, browser, station = member
    page, url, data = _form(browser, department, versions, value=DECLINED, station=str(station.id))
    html = page.content.decode()
    assert "privacy_contact" not in html and "Datenschutzkontakt" not in html
    assert 'lang="de"' in html and 'for="member-email"' in html and "readonly" in html
    assert "Zweiter Absatz." in html and "&lt;script&gt;" in html and "Alter" not in html
    assert "checked" not in html
    markup = Markup(page)
    radios = markup.find("input", type="radio")
    assert len(radios) == 4 and len({radio["id"] for radio in radios}) == 4
    assert all(markup.find("label", **{"for": radio["id"]}) for radio in radios)
    assert "Ich lehne ab" in html and "Ehrenamt" in html
    assert f'value="{station.id}" selected' in html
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
    assert 'value="Ada"' not in repeated.content.decode()
    overview = browser.get(_url(department, "member"), secure=True)
    assert overview.content.count(b">Abgelehnt<") == 2 and b">Widerrufen<" not in overview.content
    assert _post(browser, url, second_data).status_code == 200
    assert PrivacyDeclaration.objects.count() == PrivacyConfirmation.objects.count() == 2
    assert AuditEvent.objects.filter(action="privacy.declaration_recorded").count() == 2
    address = _url(department, "member-evidence", first.id)
    exact = browser.get(address + "?download=json", secure=True)
    assert exact.status_code == 200 and exact["X-Content-Type-Options"] == "nosniff"
    assert "no-store" in exact["Cache-Control"]
    downloaded = exact.json()
    assert (
        hashlib.sha256(canonical_portal_bytes(downloaded["core"])).hexdigest()
        == first.evidence_digest
    )
    assert downloaded["identity"]["digest"] == first.supplement.digest
    txt = browser.get(address + "?download=txt", secure=True).content.decode()
    assert "Ada Muster" in txt and GERMAN.privacy_information_content in txt
    assert b"privacy_contact" not in exact.content and "Datenschutzkontakt" not in txt
    assert "privacy_contact" not in portal.content_snapshot["content"]
    assert first.portal_version_id == portal.id
    delivery.run_delivery_batch()
    assert len(provider.messages) == 2
    assert all(
        message.subject == GERMAN.confirmation_email.subject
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
    assert "Neue Entscheidung erforderlich" in new.content.decode()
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
        "content": {**portal.content_snapshot["content"], "privacy_contact": old_contact},
    }
    old.content_digest = _digest(old.content_snapshot)
    old.save()
    page, url, data = _form(browser, department, versions)
    assert old_contact.encode() not in page.content
    assert _post(browser, url, data).status_code == 200
    recorded = PrivacyDeclaration.objects.get()
    evidence_url = _url(department, "member-evidence", recorded.id)
    for path in (evidence_url, evidence_url + "?download=txt"):
        page = browser.get(path, secure=True)
        assert page.status_code == 200 and old_contact.encode() not in page.content
        assert "Ursprüngliche Informationen" in page.content.decode()
    exact = browser.get(evidence_url + "?download=json", secure=True)
    assert exact.status_code == 200 and old_contact.encode() in exact.content
    assert _digest(exact.json()["core"]) == recorded.evidence_digest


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
    original_evidence = browser.get(archive, secure=True).json()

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
        assert b">Abgelehnt<" not in overview and b"Neue Entscheidung erforderlich" not in overview
        assert _scope_state(subject, PERSONNEL) == DECLINED

    assert _post(browser, url, regrant).status_code == 200
    assert _scope_state(subject, PERSONNEL) == GRANTED
    assert browser.get(archive, secure=True).json() == original_evidence
    assert _digest(original_evidence["core"]) == withdrawn.evidence_digest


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
    assert "Neue Entscheidung erforderlich" in overview
    assert "Eine frühere Ablehnung oder ein Widerruf bleibt" in overview
    if change == "reintroduced":
        assert "Widerrufen · Neue Entscheidung erforderlich" in overview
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
    PrivacyPolicy.objects.filter(department=other_department).update(portal_enabled=True)
    other_subject = _admit((other_actor, other_department), subject.email)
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
    # The enabled fixture makes pending DDL constraints immediate before
    # dropping the test-only guard. Use production timing for this trigger.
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
def test_parallel_declarations_and_confirmation_workers(scope, provider, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    actor, department = scope
    monkeypatch.setattr(access, "portal_available", lambda tenant, _: tenant.id == department.id)
    monkeypatch.setattr(delivery, "portal_available", lambda tenant, _: tenant.id == department.id)
    subject = _admit(scope)
    tenant = actor, department, subject
    version = _version(tenant, PERSONNEL)
    _publish(tenant, version, content=GERMAN)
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
    assert "Neue Entscheidung erforderlich" in page.content.decode()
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
        privacy_information_version="Alt",
        privacy_information_content="Information für frühere Einwilligungen. Grüße",
    )
    _publish(tenant, personnel, scope_free, content=before)
    _, url, data = _form(browser, department, (personnel, scope_free))
    assert _post(browser, url, data).status_code == 200
    after = replace(
        GERMAN,
        privacy_information_version="Aktuell",
        privacy_information_content="Ausgeschlossenes zusätzliches Dokument",
    )
    _publish(tenant, personnel, scope_free, content=after)
    _withdraw(browser, department)
    delivery.run_delivery_batch()
    assert len(provider.messages) == 2
    for message in provider.messages:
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
        GERMAN, privacy_information_version="Erste", privacy_information_content="Erster Wortlaut"
    )
    second = replace(
        GERMAN, privacy_information_version="Zweite", privacy_information_content="Zweiter Wortlaut"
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
    monkeypatch.setattr(access, "portal_available", lambda tenant, _: tenant.id == department.id)
    monkeypatch.setattr(delivery, "portal_available", lambda tenant, _: tenant.id == department.id)
    subject = _admit(scope)
    tenant = actor, department, subject
    version = _version(tenant, PERSONNEL)
    _publish(tenant, version, content=GERMAN)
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
