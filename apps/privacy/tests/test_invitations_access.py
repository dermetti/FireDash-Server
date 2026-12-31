# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from time import perf_counter, time
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.assignments.models import PersonnelStationAssignment
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.organizations.models import Department, Station, SystemImpressum
from apps.outbound_mail.runtime import MailAddress, MailSendResult, MessageRejectedError
from apps.outbound_mail.services import set_department_recipient_policy
from apps.personnel.models import Person
from apps.privacy import access, delivery
from apps.privacy.admission import Admission, admit_one, change_access
from apps.privacy.identities import (
    consolidate_privacy_subjects,
    get_subject_consolidation_fingerprint,
)
from apps.privacy.models import (
    DeliveryState,
    InvitationState,
    PrivacyAccessGrant,
    PrivacyAccessRequest,
    PrivacyInvitation,
    PrivacyPolicy,
    PrivacyPortalSession,
    PrivacyPortalVersion,
    PrivacyRateBucket,
    PrivacySubject,
)
from apps.privacy.portal_versions import (
    PortalContent,
    PortalEmailTemplate,
    _digest,
    _portal_identity,
    publish_privacy_portal_version,
)
from apps.privacy.services import create_privacy_subject
from apps.privacy.tests.portal_setup import activate, apply_state
from apps.privacy.tests.test_consent_engine import CONTENT, _publish, _submit, _version
from apps.privacy.types import ConsentState
from apps.publications.builders import build_source_payload
from apps.publications.models import DatasetScopeState, PublicationJob
from apps.publications.registry import get_dataset_definition
from apps.publications.services import mark_dirty
from apps.reference_data.models import PhonebookEntry
from apps.report_transfer.security import TokenLogFilter
from apps.report_transfer.transfers import digest

pytestmark = pytest.mark.django_db


@pytest.fixture
def scope():
    actor = User.objects.create_user("test-admin@example.test", "Test Admin")
    department = Department.objects.create(name="Beispiel", short_code="BEI", created_by=actor)
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    PrivacyPolicy.objects.create(
        department=department,
        updated_by=actor,
        portal_email_domains=["example.test"],
        portal_url=access.canonical_portal_url(department.id),
    )
    set_department_recipient_policy(
        actor=actor,
        department=department,
        restriction_enabled=True,
        approved_domains=["example.test"],
    )
    return actor, department


@pytest.fixture
def enabled(scope):
    publish_privacy_portal_version(
        actor=scope[0], department=scope[1], content=CONTENT, definition_version_ids=()
    )
    activate(scope)
    return scope


class Provider:
    sender_identity = MailAddress("Test", "sender@example.test")

    def __init__(self):
        self.messages = []
        self.failure = None

    def send(self, message):
        self.messages.append(message)
        if self.failure:
            raise self.failure
        return MailSendResult("test")


@pytest.fixture
def provider(monkeypatch):
    sender = Provider()
    monkeypatch.setattr(
        delivery,
        "resolve_department_mail_provider",
        lambda **_: SimpleNamespace(
            is_usable=True,
            provider=sender,
        ),
    )
    return sender


def _url(department, name, *args):
    return reverse(f"privacy-{name}", args=(department.id, *args))


def _admit(scope, email="member@example.test", **values):
    return admit_one(
        actor=scope[0], department=scope[1], row=Admission(email, **values), confirm=True
    )


def _reauth(client):
    session = client.session
    session["recent_reauthentication_at"] = time()
    session.save()


def _change(client, department, subject, operation, **payload):
    url = _url(department, "access-action", subject.id, operation)
    response = client.get(url)
    assert response.status_code == 200
    if operation == "correct":
        response = client.post(url, {"action": "review", **payload})
        assert response.context["expected"]
    return client.post(url, {"expected": response.context["expected"], "confirm": "yes", **payload})


def _request(department, email="member@example.test"):
    # Move the request clock forward in fixtures by letting independent sends
    # use a new rate window. The separate rate tests exercise actual limits.
    PrivacyRateBucket.objects.all().delete()
    access.enqueue_magic_request(department.id, email, "198.51.100.10")
    return PrivacyAccessRequest.objects.latest("id")


def _link(provider):
    return urlsplit(provider.messages[-1].body.strip().splitlines()[-1]).path


def _publish_invitation(scope, *, body="Bitte besuchen Sie das Datenschutzportal."):
    actor, department = scope
    return publish_privacy_portal_version(
        actor=actor,
        department=department,
        definition_version_ids=(),
        information_change="SEMANTIC",
        content=PortalContent(
            title="Datenschutz",
            preamble="Willkommen",
            privacy_information_version="1",
            privacy_information_content="Datenschutzhinweise",
            confirmation="Bestätigen",
            withdrawal="Widerruf",
            invitation_email=PortalEmailTemplate("Ihre \t\tEinladung", body),
            confirmation_email=CONTENT.confirmation_email,
        ),
    )


def _revision(client, department):
    return client.get(_url(department, "invitations")).context["revision"]


def _review(client, department, subject=None):
    url = _url(department, "invitations")
    if subject:
        client.post(
            url,
            {
                "revision": _revision(client, department),
                "action": "subjects",
                "subjects": [subject.id],
            },
        )
    return client.post(url, {"revision": _revision(client, department), "action": "preview"})


def _confirmation(review):
    return {
        "revision": review.context["revision"],
        "preview": review.context["nonce"],
        "confirm": "yes",
    }


def test_manual_modal_draft_and_fallback(client, enabled, provider):
    actor, department = enabled
    client.force_login(actor)
    station = Station.objects.create(department=department, name="Nord", short_code="N")
    foreign = Department.objects.create(name="Foreign", short_code="FOR", created_by=actor)
    outside = Station.objects.create(department=foreign, name="Extern", short_code="E")
    home = _url(department, "invitations")
    url = _url(department, "admit-manual")
    hx = {"HTTP_HX_REQUEST": "true"}
    empty = client.get(home).content.decode()
    assert "Noch keine Einladungen geplant" in empty
    assert f'href="{_url(department, "admit-select", "people")}"' in empty
    assert f'href="{url}" hx-get="{url}"' in empty
    assert 'hx-target="#manual-invitation-container"' in empty
    assert 'id="manual-invitation-container"' in empty
    for route in ("admit-csv", "csv-template"):
        assert _url(department, route) in empty
    for page in (client.get(url), client.get(url, HTTP_HX_HISTORY_RESTORE_REQUEST="true", **hx)):
        assert b"<body" in page.content and b"modal-dialog" not in page.content
        assert f'action="{url}"' in page.content.decode()
    modal = client.get(url, **hx)
    html = modal.content.decode()
    assert "no-store" in modal["Cache-Control"]
    assert {"HX-Request", "HX-History-Restore-Request"} <= set(modal["Vary"].split(", "))
    assert "<body" not in html and "modal-dialog-scrollable" in html
    assert 'aria-labelledby="manual-title"' in html and html.count('data-bs-dismiss="modal"') == 2
    assert f'action="{url}"' in html and f'hx-post="{url}" hx-target="#manual-fields"' in html
    assert 'name="csrfmiddlewaretoken"' in html and str(outside.pk) not in html
    revision = modal.context["revision"]
    payload = {"revision": revision, "first_name": "Tessa", "station": station.pk}
    for email, selected, error in (
        ("", station.pk, "email"),
        ("member@invalid.test", station.pk, "email"),
        ("member@example.test", outside.pk, "station"),
    ):
        result = client.post(url, {**payload, "email": email, "station": selected}, **hx)
        fields = result.content.decode()
        assert result.status_code == 200 and "modal-dialog" not in fields and "<form" not in fields
        assert error in result.context["form"].errors and "invalid-feedback" in fields
        assert 'value="Tessa"' in fields and f'value="{revision}"' in fields
        if error == "email":
            assert f'value="{station.pk}" selected' in fields
        assert "Noch keine Einladungen geplant" in client.get(home).content.decode()
    assert b"Tessa" not in client.get(url, **hx).content
    payload["email"] = "Member@EXAMPLE.TEST"
    assert client.post(url, payload, **hx)["HX-Redirect"] == home
    assert client.post(url, {**payload, "email": "stale@example.test"}, **hx)["HX-Redirect"] == home
    updated = client.get(home).content.decode()
    assert "1 Person" in updated and "member@example.test" in updated
    assert "stale@example.test" not in updated and "Noch keine Einladungen geplant" not in updated
    assert not PrivacySubject.objects.exists() and not PrivacyInvitation.objects.exists()
    assert not PrivacyAccessGrant.objects.exists() and not provider.messages


def test_manual_admission_is_explicit_normalized_and_separate_from_delivery(
    client, enabled, provider
):
    actor, department = enabled
    client.force_login(actor)
    url = _url(department, "admit-manual")
    form = client.get(url)
    assert b'name="confirm"' not in form.content
    payload = {"email": " Member@EXAMPLE.TEST ", "first_name": "Tessa"}
    client.post(url, {**payload, "confirm": "yes"})
    assert not PrivacySubject.objects.exists()
    assert client.post(url, {**payload, "revision": form.context["revision"]}).status_code == 302
    assert (
        client.post(
            url, {"email": "member@invalid.test", "revision": _revision(client, department)}
        )
        .context["form"]
        .errors
    )
    review = _review(client, department)
    assert not PrivacySubject.objects.exists()
    assert not PrivacyInvitation.objects.exists()
    assert not PrivacyAccessGrant.objects.exists()
    assert b"member@example.test" in review.content
    assert b"1 Einladung versenden" in review.content
    assert b"Separat zu" not in review.content
    send = _url(department, "send-invitations")
    client.post(send, {**_confirmation(review), "confirm": ""})
    assert not PrivacySubject.objects.exists()
    client.post(send, _confirmation(review))
    subject = PrivacySubject.objects.get()
    assert subject.email == "member@example.test" and subject.admitted_at
    assert subject.invitation_state == InvitationState.SENDING
    assert PrivacyInvitation.objects.get().subject == subject
    assert not provider.messages


def test_csv_preview_station_validation_partial_import_and_replay(client, enabled):
    actor, department = enabled
    client.force_login(actor)
    station = Station.objects.create(department=department, name="Nord", short_code="N")
    url = _url(department, "admit-csv")
    upload = SimpleUploadedFile(
        "admission.csv",
        b"email,station\nMember@EXAMPLE.TEST,N\nmember@example.test,Nord\n"
        b"wrong@different.test,N\nother@example.test,Unknown\n",
    )
    preview = client.post(
        url, {"revision": _revision(client, department), "action": "preview", "csv": upload}
    )
    assert preview.status_code == 200
    assert preview.content.count(b"Ausgeschlossen") == 3
    assert not PrivacySubject.objects.exists()
    confirmation = {
        "revision": preview.context["revision"],
        "action": "import",
        "preview": preview.context["nonce"],
    }
    assert client.post(url, confirmation).status_code == 302
    assert not PrivacySubject.objects.exists()
    [row] = client.get(_url(department, "invitations")).context["page"]
    assert row.admission.station_id == station.pk
    client.post(url, confirmation)
    assert not PrivacySubject.objects.exists()
    second = client.post(
        url,
        {
            "revision": _revision(client, department),
            "action": "preview",
            "csv": SimpleUploadedFile("next.csv", b"email,station\nsecond@example.test,N\n"),
        },
    )
    station.short_code = "New"
    station.save(update_fields=("short_code",))
    result = client.post(
        url,
        {
            "revision": second.context["revision"],
            "action": "import",
            "preview": second.context["nonce"],
        },
        follow=True,
    )
    assert b"1 Zeile ausgelassen" in result.content
    assert not PrivacySubject.objects.exists() and result.context["total"] == 1


@pytest.mark.parametrize(
    ("change", "disposition"),
    [
        ("correction", "Vorhandene Person"),
        ("reassignment", "Vorhandene Person"),
        ("creation", "Neue Person"),
        ("admission", "Vorhandene Person"),
        ("revocation", "Bereits aufgenommen"),
        ("consolidation", "Vorhandene Person"),
        ("conflict", "Vorhandene Person"),
    ],
)
def test_csv_confirmation_rejects_changed_identity_but_imports_unchanged_rows(
    client, enabled, change, disposition
):
    actor, department = enabled
    address = "member@example.test"
    subject = None
    if change != "creation":
        subject = create_privacy_subject(actor=actor, department=department, email=address)
    if change == "revocation":
        _admit(enabled, address)
    client.force_login(actor)
    _reauth(client)
    url = _url(department, "admit-csv")
    preview = client.post(
        url,
        {
            "revision": _revision(client, department),
            "action": "preview",
            "csv": SimpleUploadedFile(
                "admission.csv", b"email\nmember@example.test\nunchanged@example.test\n"
            ),
        },
    )
    assert disposition in preview.content.decode()
    if change in {"correction", "reassignment"}:
        assert (
            _change(
                client, department, subject, "correct", email="corrected@example.test"
            ).status_code
            == 302
        )
        if change == "reassignment":
            create_privacy_subject(actor=actor, department=department, email=address)
    elif change == "creation":
        create_privacy_subject(actor=actor, department=department, email=address)
    elif change == "admission":
        _admit(enabled, address)
    elif change == "revocation":
        assert _change(client, department, subject, "revoke").status_code == 302
    elif change == "consolidation":
        assert subject is not None
        survivor = create_privacy_subject(
            actor=actor, department=department, email="survivor@example.test"
        )
        consolidate_privacy_subjects(
            actor=actor,
            department=department,
            survivor_id=survivor.id,
            source_id=subject.id,
            confirm=True,
            expected_fingerprint=get_subject_consolidation_fingerprint(
                actor=actor, department=department, survivor_id=survivor.id, source_id=subject.id
            ),
        )
    elif change == "conflict":
        other = create_privacy_subject(
            actor=actor, department=department, email="other@example.test"
        )
        Person.objects.create(department=department, privacy_subject=other, email=address)
    identity_states = list(
        PrivacySubject.objects.exclude(email="unchanged@example.test")
        .order_by("pk")
        .values_list("pk", "email", "admitted_at", "access_revoked_at", "access_changed_at")
    )
    payload = {
        "revision": preview.context["revision"],
        "action": "import",
        "preview": preview.context["nonce"],
    }
    result = client.post(url, payload, follow=True)
    assert "Erstellen Sie eine neue Vorschau." in result.content.decode()
    [unchanged] = result.context["page"]
    assert unchanged.admission.email == "unchanged@example.test"
    assert not PrivacySubject.objects.filter(email="unchanged@example.test").exists()
    assert (
        list(
            PrivacySubject.objects.exclude(email="unchanged@example.test")
            .order_by("pk")
            .values_list("pk", "email", "admitted_at", "access_revoked_at", "access_changed_at")
        )
        == identity_states
    )
    client.post(url, payload)
    assert AuditEvent.objects.filter(action="privacy.identity_admitted").count() == (
        1 if change in {"admission", "revocation"} else 0
    )
    assert not PrivacyInvitation.objects.exists()


def test_csv_preview_excludes_ongoing_delivery_without_identity_warning(client, enabled):
    actor, department = enabled
    subject = _admit(enabled)
    _publish_invitation(enabled)
    client.force_login(actor)
    review = _review(client, department, subject)
    assert (
        client.post(_url(department, "send-invitations"), _confirmation(review)).status_code == 302
    )
    invitation = PrivacyInvitation.objects.get()
    for state in (DeliveryState.PENDING, DeliveryState.SENDING):
        if state == DeliveryState.SENDING:
            assert delivery._claim_invitation(invitation.pk, department.pk)
        response = client.post(
            _url(department, "admit-csv"),
            {
                "revision": _revision(client, department),
                "action": "preview",
                "csv": SimpleUploadedFile("admission.csv", b"email\nmember@example.test\n"),
            },
        )
        html = response.content.decode()
        assert "Ausgeschlossen: Versand läuft bereits" in html
        assert "Identitätskonflikt" not in html
        assert "Zugang gesperrt" not in html
        assert "Zugang entzogen" not in html
        assert response.context["accepted"] == 0
        assert response.context["skipped"] == 1
        assert PrivacyInvitation.objects.get().delivery == state
        assert PrivacySubject.objects.get() == subject


def test_csv_preview_shows_conflicts_revocation_and_invalid_rows_without_writes(client, enabled):
    actor, department = enabled
    revoked = _admit(enabled, "revoked@example.test")
    other = _admit(enabled, "other@example.test")
    Person.objects.create(
        department=department,
        privacy_subject=other,
        email="conflict@example.test",
    )
    client.force_login(actor)
    _reauth(client)
    assert _change(client, department, revoked, "revoke").status_code == 302
    response = client.post(
        _url(department, "admit-csv"),
        {
            "revision": _revision(client, department),
            "action": "preview",
            "csv": SimpleUploadedFile(
                "admission.csv", b"email\nrevoked@example.test\nconflict@example.test\ninvalid\n"
            ),
        },
    )
    assert response.context["accepted"] == 0
    assert response.context["skipped"] == 3
    html = response.content.decode()
    assert "Ausgeschlossen: Zugang entzogen" in html
    assert "Ausgeschlossen: Die Angaben widersprechen einer vorhandenen Identität." in html
    assert (
        "Ungültige Angaben · Ausgeschlossen: Geben Sie eine gültige dienstliche E-Mail-Adresse ein."
        in html
    )
    assert not PrivacyInvitation.objects.exists()
    assert PrivacySubject.objects.count() == 2
    assert AuditEvent.objects.filter(action="privacy.identity_admitted").count() == 2


@pytest.mark.parametrize("kind", ["person", "phonebook"])
def test_operational_selection_and_explicit_missing_address(client, enabled, kind, provider):
    actor, department = enabled
    client.force_login(actor)
    record: Person | PhonebookEntry
    if kind == "person":
        record = Person.objects.create(
            department=department,
            first_name="Tessa",
            last_name="Nord",
            email="member@example.test",
        )
    else:
        record = PhonebookEntry.objects.create(
            department=department, first_name="Tessa", last_name="Nord"
        )
        PhonebookEntry.objects.create(
            department=department,
            organization_unit="Leitstelle",
            personal_email="dispatch@example.test",
        )
    url = _url(department, "admit-select", kind)
    default = client.get(url)
    assert len(default.context["records"]) == 1
    candidates = client.post(url, {"q": "Tessa", "revision": default.context["revision"]})
    [selected] = candidates.context["records"]
    assert b"Leitstelle" not in candidates.content
    request = {
        "revision": default.context["revision"],
        "selection": selected["token"],
        "action": "add",
    }
    assert client.post(url, request).status_code == 302
    home = _url(department, "invitations")
    if kind == "phonebook":
        page = client.get(home)
        [row] = page.context["page"]
        assert row.reason == "E-Mail fehlt"
        client.post(
            home,
            {
                "action": "complete",
                "revision": page.context["revision"],
                "entry": row.entry["id"],
                "email": "member@example.test",
            },
        )
    review = _review(client, department)
    record.refresh_from_db()
    assert not record.privacy_subject_id and not PrivacySubject.objects.exists()
    assert not PrivacyInvitation.objects.exists()
    client.post(_url(department, "send-invitations"), _confirmation(review))
    record.refresh_from_db()
    subject = PrivacySubject.objects.get()
    assert record.privacy_subject_id == subject.id and subject.admitted_at
    assert subject.email == "member@example.test"
    assert PrivacyInvitation.objects.get().subject == subject
    if isinstance(record, PhonebookEntry):
        assert record.personal_email is None


def test_authority_csrf_and_cross_department_selection(enabled):
    _, department = enabled
    other = User.objects.create_user("other@example.test", "Other")
    foreign = Department.objects.create(name="Foreign", short_code="FOR", created_by=other)
    DepartmentMembership.objects.create(user=other, department=foreign, created_by=other)
    station = Station.objects.create(department=department, name="Nord", short_code="N")
    station_user = User.objects.create_user("station@example.test", "Station")
    StationAdminAssignment.objects.create(user=station_user, station=station, created_by=other)
    system = User.objects.create_user("system@example.test", "System")
    SystemRole.objects.create(user=system, role=SystemRole.Role.SYSTEM_ADMIN, created_by=other)
    url = _url(department, "admit-manual")
    picker = _url(department, "admit-select", "people")
    for actor in (other, station_user, system):
        browser = Client()
        browser.force_login(actor)
        assert browser.get(url).status_code in (403, 404)
        assert browser.get(url, HTTP_HX_REQUEST="true").status_code in (403, 404)
        assert browser.post(url, HTTP_HX_REQUEST="true").status_code in (403, 404)
        assert browser.post(picker, {"action": "all"}, HTTP_HX_REQUEST="true").status_code in (
            403,
            404,
        )
        assert browser.post(url, {"email": "x@example.test", "confirm": "yes"}).status_code in (
            403,
            404,
        )
    browser = Client(enforce_csrf_checks=True)
    browser.force_login(enabled[0])
    assert browser.post(url, {"email": "x@example.test", "confirm": "yes"}).status_code == 403
    assert browser.post(picker, {"action": "all"}).status_code == 403
    assert Client().get(url).status_code == 302
    assert not PrivacySubject.objects.exists()


def test_disabled_portal_and_publication(client, scope, provider):
    actor, department = scope
    subject = _admit(scope)
    client.force_login(actor)
    portal = _url(department, "public")
    response = client.get(portal, secure=True)
    assert "derzeit nicht verfügbar" in response.content.decode()
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert "no-store" in response.headers["Cache-Control"]
    assert client.post(portal, {"email": subject.email}, secure=True).status_code == 200
    assert not PrivacyAccessRequest.objects.exists()
    _publish_invitation(scope)
    url = _url(department, "send-invitations")
    assert client.post(url, {"subjects": [subject.id]}).status_code == 403
    assert client.get(_url(department, "admit-manual")).status_code == 403
    assert client.get(_url(department, "admit-manual"), HTTP_HX_REQUEST="true").status_code == 403
    assert b"manual-invitation-container" not in client.get(_url(department, "invitations")).content
    assert b"Einladungen versenden" not in client.get(_url(department, "overview")).content
    assert not PrivacyInvitation.objects.exists()
    delivery.run_delivery_batch()
    assert provider.messages == []
    assert not PrivacyPolicy.objects.get(department=department).portal_enabled


def test_sender_change_requires_new_invitation_review(client, enabled, provider):
    actor, department = enabled
    subject = _admit(enabled)
    _publish_invitation(enabled)
    client.force_login(actor)
    payload = _confirmation(_review(client, department, subject))
    provider.sender_identity = MailAddress("Changed", "changed@example.test")
    client.post(_url(department, "send-invitations"), payload)
    assert not PrivacyInvitation.objects.exists()


def test_invitation_uses_published_content_and_canonical_address_once(client, enabled, provider):
    actor, department = enabled
    subject = _admit(enabled)
    publication = _publish_invitation(enabled)
    client.force_login(actor)
    url = _url(department, "send-invitations")
    review = _review(client, department, subject)
    payload = _confirmation(review)
    assert client.post(url, payload).status_code == 302
    assert client.post(url, payload).status_code == 302
    attempt = PrivacyInvitation.objects.get()
    assert attempt.requested_version == publication and attempt.delivery == DeliveryState.PENDING
    assert not provider.messages
    delivery.run_delivery_batch()
    delivery.run_delivery_batch()
    [message] = provider.messages
    assert (
        message.subject
        == review.context["title"]
        == "FireDash – Datenschutzportal – Ihre Einladung"
    )
    assert message.body == review.context["body"]
    assert message.sender == provider.sender_identity
    assert f'href="{access.canonical_portal_url(department.id)}"' in message.html_body
    assert "Bitte besuchen Sie das Datenschutzportal." in message.html_body
    assert (
        message.body
        == "Bitte besuchen Sie das Datenschutzportal.\n\n"
        + access.canonical_portal_url(department.id)
    )
    assert not PrivacyAccessGrant.objects.exists()
    subject.refresh_from_db()
    assert subject.invitation_state == InvitationState.SENT and subject.invitation_sent_at


def test_public_requests_are_neutral_and_worker_rates_are_separate(client, enabled, provider):
    _, department = enabled
    known = _admit(enabled)
    revoked = _admit(enabled, "revoked@example.test")
    PrivacySubject.objects.filter(pk=revoked.pk).update(access_revoked_at=timezone.now())
    url = _url(department, "public")
    mailboxes = [
        known.email,
        "unknown@example.test",
        revoked.email,
        "not-allowed@other.test",
        known.email,
    ]
    responses = [
        client.post(url, {"email": email}, secure=True, REMOTE_ADDR="198.51.100.5")
        for email in mailboxes
    ]
    assert all(r.status_code == 200 and r.content == responses[0].content for r in responses)
    assert "einen persönlichen Zugangslink" in responses[0].content.decode()
    assert not provider.messages
    assert PrivacyAccessRequest.objects.count() == 4
    assert all(
        len(value) == 64
        for value in PrivacyAccessRequest.objects.values_list("email_digest", flat=True)
    )
    delivery.run_delivery_batch()
    assert len(provider.messages) == 1
    grant = PrivacyAccessGrant.objects.get()
    assert grant.token_digest == digest(_link(provider).strip("/").rsplit("/", 1)[-1])
    assert grant.expires_at - grant.issued_at == timedelta(minutes=60)


def test_get_head_csrf_redemption_rotation_expiry_and_logout(enabled, provider):
    actor, department = enabled
    _admit(enabled)
    browser = Client(enforce_csrf_checks=True)
    browser.force_login(actor)
    old_admin_cookie = browser.cookies["sessionid"].value
    pending = _request(department)
    delivery.deliver_magic(pending.id, department.id)
    link = _link(provider)
    [message] = provider.messages
    assert message.subject == "FireDash – Datenschutzportal – Persönlicher Anmeldelink"
    assert message.sender == provider.sender_identity
    url = message.body.splitlines()[-1]
    assert message.html_body.count(f'href="{url}"') == 1
    assert ">Zum Datenschutzportal</a>" in message.html_body
    assert link not in repr(message)
    head = browser.head(link, secure=True)
    assert head.status_code == 200 and not head.cookies
    start = browser.get(link, secure=True)
    assert start.status_code == 303 and not start.content
    token = link.split("/")[-2]
    link = start["Location"]
    page = browser.get(link, secure=True)
    assert token not in link and token.encode() not in page.content
    assert f'action="{link}"' in page.content.decode()
    assert browser.cookies["sessionid"].value == old_admin_cookie
    assert not AuditEvent.objects.filter(action="privacy.portal_login").exists()
    assert b"Datenschutzportal" in page.content
    assert not PrivacyPortalSession.objects.exists()
    assert not PrivacyAccessGrant.objects.get().consumed_at
    assert browser.post(link, secure=True).status_code == 403
    csrf = browser.cookies["csrftoken"].value
    result = browser.post(
        link, {"csrfmiddlewaretoken": csrf}, secure=True, HTTP_ORIGIN="https://testserver"
    )
    assert result.status_code == 302
    assert result.cookies[next(iter(start.cookies))]["max-age"] == 0
    assert result.cookies[access.COOKIE]["httponly"] and result.cookies[access.COOKIE]["secure"]
    assert result.cookies[access.COOKIE]["samesite"] == "Lax"
    assert browser.cookies["csrftoken"].value != csrf
    assert browser.cookies["sessionid"].value != old_admin_cookie
    assert browser.get(reverse("dashboard"), secure=True).status_code == 302
    grant = PrivacyAccessGrant.objects.get()
    now = timezone.now()
    PrivacyAccessGrant.objects.filter(pk=grant.pk).update(
        issued_at=now - timedelta(hours=2), expires_at=now - timedelta(minutes=1)
    )
    member_url = _url(department, "member")
    overview = browser.get(member_url, secure=True)
    assert b"Meine Entscheidungen" in overview.content
    assert _url(department, "member-declaration") in overview.content.decode()
    assert (
        b"nicht mehr"
        in browser.post(
            link,
            {"csrfmiddlewaretoken": browser.cookies["csrftoken"].value},
            secure=True,
            HTTP_ORIGIN="https://testserver",
        ).content
    )
    logout_url = _url(department, "public-logout")
    assert browser.get(logout_url, secure=True).status_code == 405
    assert (
        browser.post(
            logout_url,
            {"csrfmiddlewaretoken": browser.cookies["csrftoken"].value},
            secure=True,
            HTTP_ORIGIN="https://testserver",
        ).status_code
        == 302
    )
    assert PrivacyPortalSession.objects.get().revoked_at


@pytest.mark.parametrize("failure", [MessageRejectedError(), RuntimeError("uncertain")])
def test_failed_replacement_preserves_old_link_and_success_keeps_sessions(
    enabled, provider, failure
):
    _, department = enabled
    _admit(enabled)
    first = _request(department)
    delivery.deliver_magic(first.id, department.id)
    old_token = _link(provider).strip("/").rsplit("/", 1)[-1]
    provider.failure = failure
    second = _request(department)
    delivery.deliver_magic(second.id, department.id)
    assert not PrivacyAccessGrant.objects.get(request_sequence=first.id).revoked_at
    assert access.redeem(department.id, old_token)
    provider.failure = None
    third = _request(department)
    delivery.deliver_magic(third.id, department.id)
    assert not PrivacyPortalSession.objects.get().revoked_at
    assert not PrivacyAccessGrant.objects.get(request_sequence=first.id).revoked_at


def test_out_of_order_delivery_does_not_replace_newer_success(enabled, provider):
    _, department = enabled
    _admit(enabled)
    a = _request(department)
    b = _request(department)
    earlier = delivery._claim_magic(a.id, department.id)
    later = delivery._claim_magic(b.id, department.id)
    assert earlier and later
    delivery._finish_magic(later[0], department.id, DeliveryState.SENT)
    delivery._finish_magic(earlier[0], department.id, DeliveryState.SENT)
    assert PrivacyAccessGrant.objects.get(pk=earlier[0]).revoked_at
    assert access.redeem(department.id, earlier[2]) is None
    assert access.redeem(department.id, later[2])


def test_correction_reassignment_preserves_original_evidence_and_revokes(client, enabled, provider):
    actor, department = enabled
    subject = _admit(enabled, first_name="Tessa", last_name="Nord")
    tenant = (actor, department, subject)
    version = _version(tenant)
    form = _publish(tenant, version)
    original = _submit(tenant, form, {version.definition_id: ConsentState.GRANTED})
    person = Person.objects.create(
        department=department,
        privacy_subject=subject,
        email=subject.email,
        first_name="Tessa",
    )
    with_address = PhonebookEntry.objects.create(
        department=department,
        privacy_subject=subject,
        first_name="Tessa",
        last_name="Nord",
        phone_number="123",
        personal_email=subject.email,
    )
    no_address = PhonebookEntry.objects.create(
        department=department, privacy_subject=subject, first_name="Tessa"
    )
    pending = _request(department)
    delivery.deliver_magic(pending.id, department.id)
    key = access.redeem(department.id, _link(provider).strip("/").rsplit("/", 1)[-1])
    assert key
    _request(department)
    client.force_login(actor)
    assert _change(
        client, department, subject, "correct", email="corrected@example.test"
    ).url.startswith("/accounts/reauthenticate/")
    _reauth(client)
    assert (
        _change(client, department, subject, "correct", email="corrected@example.test").status_code
        == 302
    )
    subject.refresh_from_db()
    assert subject.email == "corrected@example.test" and subject.access_email_digest
    person.refresh_from_db()
    with_address.refresh_from_db()
    no_address.refresh_from_db()
    assert person.email == subject.email
    assert with_address.personal_email == subject.email and no_address.personal_email is None
    assert (
        PrivacyPortalSession.objects.get().revoked_at and not PrivacyAccessRequest.objects.exists()
    )
    replacement = _admit(enabled, first_name="Nele", last_name="West")
    assert replacement.id != subject.id
    original.refresh_from_db()
    assert original.evidence_snapshot["email"] == "member@example.test"
    assert original.subject_id == subject.id


def _operational_identity(scope, subject):
    actor, department = scope
    person = Person.objects.create(
        department=department,
        privacy_subject=subject,
        email=subject.email,
        first_name="Tessa",
        last_name="Nord",
        display_name="Originaler Anzeigename",
        incident_commander_eligible=True,
    )
    stations = [
        Station.objects.create(department=department, name=code, short_code=code)
        for code in ("Heimat", "Einsatz", "Ende")
    ]
    for station, kind, ended in zip(
        stations, ("HOME", "TEMPORARY", "TEMPORARY"), (False, False, True), strict=True
    ):
        now = timezone.now()
        PersonnelStationAssignment.objects.create(
            person=person,
            station=station,
            assignment_type=kind,
            valid_from=now - timedelta(days=1),
            valid_until=now - timedelta(seconds=1) if ended else None,
            created_by=actor,
        )
    contacts = [
        PhonebookEntry.objects.create(
            department=department,
            station=station,
            privacy_subject=subject,
            first_name="Tessa",
            last_name="Nord",
            phone_number="123",
            personal_email=email,
        )
        for station, email in ((None, subject.email), (stations[0], subject.email), (None, None))
    ]
    return person, stations, contacts


def test_email_correction_preserves_sources_and_digital_eligibility(client, scope):
    actor, department = scope
    subject = _admit(scope)
    person, stations, contacts = _operational_identity(scope, subject)
    untouched_at = contacts[-1].updated_at
    phonebook_scopes = (
        (get_dataset_definition("department_phonebook"), None),
        (get_dataset_definition("station_phonebook"), stations[0]),
    )
    original_phonebooks = [
        build_source_payload(definition=definition, department=department, station=station)
        for definition, station in phonebook_scopes
    ]
    personnel_scopes = [
        mark_dirty(department=department, station=station, dataset_type_code="station_personnel")
        for station in stations[:2]
    ]
    initial_revisions = [item.source_revision for item in personnel_scopes]
    client.force_login(actor)
    _reauth(client)
    for address in ("new@example.test", "another@example.test"):
        assert _change(client, department, subject, "correct", email=address).status_code == 302
        subject.refresh_from_db()
        person.refresh_from_db()
        for entry in contacts:
            entry.refresh_from_db()
        assert subject.email == person.email == address
        assert person.display_name == "Originaler Anzeigename"
        assert [entry.personal_email for entry in contacts] == [address, address, None]
        assert contacts[-1].updated_at == untouched_at
        assert DatasetScopeState.objects.filter(department=department).count() == 2
        assert person.incident_commander_eligible
        for item, initial_revision in zip(personnel_scopes, initial_revisions, strict=True):
            item.refresh_from_db()
            assert item.source_revision == initial_revision
            payload = build_source_payload(
                definition=get_dataset_definition("station_personnel"),
                department=department,
                station=item.station,
            )
            assert payload["people"] == [
                {
                    "id": str(person.pk),
                    "display_name": person.display_name,
                    "incident_commander_eligible": True,
                }
            ]
        assert [
            build_source_payload(definition=definition, department=department, station=station)
            for definition, station in phonebook_scopes
        ] == original_phonebooks
    assert AuditEvent.objects.filter(action="personnel.updated", target_uuid=person.id).count() == 2
    for entry in contacts[:2]:
        assert (
            AuditEvent.objects.filter(
                action="reference_data.phonebook_updated", target_uuid=entry.id
            ).count()
            == 2
        )
    assert not AuditEvent.objects.filter(target_uuid=contacts[-1].id).exists()


def test_revocation_readmission_policy_restoration_and_expired_session(client, enabled, provider):
    actor, department = enabled
    subject = _admit(enabled)
    first = _request(department)
    delivery.deliver_magic(first.id, department.id)
    token = _link(provider).strip("/").rsplit("/", 1)[-1]
    key = access.redeem(department.id, token)
    assert key
    PrivacyPortalSession.objects.update(last_seen_at=timezone.now() - timedelta(minutes=30))
    browser = Client()
    browser.cookies[access.COOKIE] = key
    assert (
        "nicht mehr gültig" in browser.get(_url(department, "member"), secure=True).content.decode()
    )
    client.force_login(actor)
    _reauth(client)
    assert _change(client, department, subject, "revoke").status_code == 302
    assert _admit(enabled).access_revoked_at
    assert _change(client, department, subject, "readmit").status_code == 302
    assert access.redeem(department.id, token) is None
    queued = _request(department)
    claimed = delivery._claim_magic(queued.id, department.id)
    assert claimed
    for domain in ("other.test", "example.test"):
        set_department_recipient_policy(
            actor=actor, department=department, restriction_enabled=True, approved_domains=[domain]
        )
    delivery._finish_magic(claimed[0], department.id, DeliveryState.SENT)
    assert access.redeem(department.id, claimed[2]) is None


def test_consolidation_cancels_both_families_access_without_moving_credentials(
    client, enabled, provider
):
    actor, department = enabled
    survivor = _admit(enabled, "member@example.test", first_name="Tessa")
    source = _admit(enabled, "old@example.test", first_name="Tessa")
    tokens = []
    for subject in (survivor, source):
        pending = _request(department, subject.email)
        delivery.deliver_magic(pending.id, department.id)
        tokens.append(_link(provider).strip("/").rsplit("/", 1)[-1])
        assert access.redeem(department.id, tokens[-1])
        _request(department, subject.email)
    consolidate_privacy_subjects(
        actor=actor,
        department=department,
        survivor_id=survivor.id,
        source_id=source.id,
        expected_fingerprint=get_subject_consolidation_fingerprint(
            actor=actor, department=department, survivor_id=survivor.id, source_id=source.id
        ),
        confirm=True,
    )
    assert PrivacyPortalSession.objects.filter(revoked_at__isnull=False).count() == 2
    assert not PrivacyAccessRequest.objects.exists()
    assert all(access.redeem(department.id, token) is None for token in tokens)
    source.refresh_from_db()
    assert source.access_email_digest is None and source.email == "old@example.test"

    client.force_login(actor)
    assert _change(client, department, source, "release").url.startswith(
        "/accounts/reauthenticate/"
    )
    _reauth(client)
    matching = _url(department, "matching-detail", "subject", survivor.pk)
    assert (
        _url(department, "access-action", source.pk, "release")
        in client.get(matching).content.decode()
    )
    assert client.get(_url(department, "access-action", source.pk, "correct")).status_code == 404
    collision = client.post(
        _url(department, "access-action", survivor.pk, "correct"),
        {"action": "review", "email": source.email},
    )
    assert matching in collision.content.decode() and not collision.context["expected"]
    release = _url(department, "access-action", source.pk, "release")
    assert release.encode() in collision.content
    stale = client.get(release).context["expected"]
    foreign = Department.objects.create(name="Foreign", short_code="FOR", created_by=actor)
    foreign_url = _url(foreign, "access-action", source.pk, "release")
    assert client.get(foreign_url).status_code in (403, 404)
    assert client.post(foreign_url, {"expected": stale, "confirm": "yes"}).status_code in (403, 404)
    assert client.post(release, {"expected": stale + "!", "confirm": "yes"}).url == release
    PrivacySubject.objects.filter(pk=survivor.pk).update(first_name="Changed")
    assert client.post(release, {"expected": stale, "confirm": "yes"}).url == release
    assert PrivacySubject.objects.get(pk=source.pk).email == "old@example.test"
    assert _change(client, department, source, "release").url == matching
    survivor.refresh_from_db()
    assert survivor.email == "member@example.test"
    assert client.get(release).status_code == 404
    assert client.post(release, {"expected": stale, "confirm": "yes"}).status_code == 404
    assert _admit(enabled, "old@example.test", first_name="Other").pk not in (
        source.pk,
        survivor.pk,
    )
    assert all(access.redeem(department.id, token) is None for token in tokens)


def test_identical_email_two_departments_and_db_tenant_keys(enabled, provider):
    actor, department = enabled
    subject = _admit(enabled)
    foreign = Department.objects.create(name="Foreign", short_code="FOR", created_by=actor)
    other = PrivacySubject.objects.create(department=foreign, email=subject.email)
    pending = _request(department)
    delivery.deliver_magic(pending.id, department.id)
    grant = PrivacyAccessGrant.objects.get()
    with pytest.raises(IntegrityError, match="privacy_grant_token_digest"), transaction.atomic():
        PrivacyAccessGrant.objects.filter(pk=grant.pk).update(token_digest="raw-token")

    with pytest.raises(IntegrityError, match="privacy_grant_subject_fk"), transaction.atomic():
        PrivacyAccessGrant.objects.filter(pk=grant.pk).update(subject=other)
    with pytest.raises(IntegrityError, match="privacy_session_grant_fk"), transaction.atomic():
        PrivacyPortalSession.objects.create(
            department=foreign,
            subject=other,
            grant=grant,
            session_digest="0" * 64,
            last_seen_at=timezone.now(),
        )
    token = _link(provider).strip("/").rsplit("/", 1)[-1]
    assert access.redeem(foreign.id, token) is None
    assert access.redeem(department.id, token)


def test_privacy_logging_and_shared_impressum(scope, client):
    department = scope[1]
    url = _url(department, "activate", "inert-example")
    impressum = SystemImpressum.objects.create(
        mode=SystemImpressum.Mode.EXTERNAL, external_url="https://example.test/legal"
    )
    confirm = client.get(url, secure=True)["Location"]
    for path in [_url(department, "public"), confirm, f"{url}unexpected", "/privacy/malformed"]:
        response = client.get(path, secure=True)
        assert b'href="https://example.test/legal" rel="noreferrer"' in response.content
        assert response.headers["Referrer-Policy"] == "no-referrer"
    impressum.mode = SystemImpressum.Mode.LOCAL
    impressum.external_url = ""
    impressum.content = "Unser Impressum"
    impressum.contact_email = "impressum@example.test"
    impressum.save()
    assert b'href="/impressum/" rel="noreferrer"' in client.get(confirm, secure=True).content
    assert b"Unser Impressum" in client.get(reverse("accounts-impressum"), secure=True).content
    impressum.delete()
    assert b"Impressum" not in client.get(confirm, secure=True).content
    record = logging.LogRecord(
        "gunicorn.error",
        logging.ERROR,
        __file__,
        1,
        "%s",
        (f"Referer: {url.replace('/', '%252f')}?opaque=invalid",),
        None,
    )
    assert TokenLogFilter().filter(record)
    assert "inert-example" not in record.getMessage()


@pytest.mark.django_db(transaction=True)
def test_concurrent_rate_limits_and_single_use(enabled, provider):
    _, department = enabled
    _admit(enabled)

    def call(function):
        close_old_connections()
        try:
            return function()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(
            pool.map(
                lambda i: call(
                    lambda: access.enqueue_magic_request(
                        department.id, "member@example.test", f"198.51.100.{i + 1}"
                    )
                ),
                range(4),
            )
        )
        queued = PrivacyAccessRequest.objects.get()
        delivery.deliver_magic(queued.id, department.id)
        token = _link(provider).strip("/").rsplit("/", 1)[-1]
        results = list(
            pool.map(lambda _: call(lambda: access.redeem(department.id, token)), range(4))
        )
    assert sum(value is not None for value in results) == 1
    assert PrivacyPortalSession.objects.count() == 1


def test_rate_windows_and_department_delivery_ceiling(enabled, provider, settings, monkeypatch):
    _, department = enabled
    first = _admit(enabled)
    second = _admit(enabled, "second@example.test")
    settings.PRIVACY_MAGIC_IP_MINUTE = 2
    settings.PRIVACY_MAGIC_EMAIL_HOUR = 2
    settings.PRIVACY_MAGIC_DEPARTMENT_HOUR = 1
    clock = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: clock)
    access.enqueue_magic_request(department.id, first.email, "198.51.100.1")
    access.enqueue_magic_request(department.id, first.email, "198.51.100.1")
    access.enqueue_magic_request(department.id, second.email, "198.51.100.1")
    assert PrivacyAccessRequest.objects.count() == 1
    clock += timedelta(minutes=1, seconds=1)
    access.enqueue_magic_request(department.id, first.email, "198.51.100.1")
    access.enqueue_magic_request(department.id, second.email, "198.51.100.1")
    assert PrivacyAccessRequest.objects.count() == 3
    clock += timedelta(minutes=1, seconds=1)
    access.enqueue_magic_request(department.id, first.email, "198.51.100.1")
    assert PrivacyAccessRequest.objects.count() == 3
    delivery.run_delivery_batch()
    assert len(provider.messages) == 1
    assert not PrivacyAccessRequest.objects.exists()
    clock += timedelta(hours=1, seconds=1)
    delivery.cleanup_transient()
    assert not PrivacyRateBucket.objects.exists()
    access.enqueue_magic_request(department.id, second.email, "198.51.100.1")
    delivery.run_delivery_batch()
    assert len(provider.messages) == 2


def test_pending_work_does_not_survive_portal_disable_or_address_correction(
    client, enabled, provider
):
    actor, department = enabled
    subject = _admit(enabled)
    queued = _request(department)
    apply_state(enabled, False)
    apply_state(enabled, True)
    delivery.deliver_magic(queued.id, department.id)
    assert not provider.messages
    newer = _request(department)
    claim = delivery._claim_magic(newer.id, department.id)
    assert claim
    client.force_login(actor)
    _reauth(client)
    assert (
        _change(client, department, subject, "correct", email="new@example.test").status_code == 302
    )
    delivery._finish_magic(claim[0], department.id, DeliveryState.SENT)
    assert access.redeem(department.id, claim[2]) is None
    subject.refresh_from_db()
    assert subject.email == "new@example.test"


@pytest.mark.parametrize("change", ["portal", "domain", "department", "url"])
def test_obsolete_invitation_attempts_stay_terminal_after_policy_restoration(
    enabled, provider, change
):
    actor, department = enabled
    policy = PrivacyPolicy.objects.filter(department=department)
    set_department_recipient_policy(
        actor=actor,
        department=department,
        restriction_enabled=True,
        approved_domains=["example.test", "allowed.test"],
    )
    pending = _admit(enabled, "pending@example.test")
    sending = _admit(enabled, "sending@example.test")
    completed = _admit(enabled, "completed@example.test")
    unrelated_domain = _admit(enabled, "unrelated@allowed.test")
    _publish_invitation(enabled)

    def queue(identities, *, resend=False, batch=None):
        for identity in identities:
            identity.refresh_from_db()
        return delivery.queue_invitations(
            actor=actor,
            department=department,
            subjects=[identity.id for identity in identities],
            batch_id=batch or uuid4(),
            confirm=True,
            resend=resend,
            expected={
                identity.id: delivery.invitation_confirmation(identity) for identity in identities
            },
        )

    batch = uuid4()
    subjects = [pending, sending, completed, unrelated_domain]
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        assert queue(subjects, batch=batch) == 4
    assert sum('FROM "outbound_mail_departmentrecipientpolicy"' in q["sql"] for q in queries) == 1
    attempts = {
        row.subject_id: row for row in PrivacyInvitation.objects.filter(department=department)
    }
    done = attempts[completed.id]
    claimed = attempts[sending.id]
    delivery.deliver_invitation(done.id, department.id)
    done.refresh_from_db()
    assert done.delivery == DeliveryState.SENT
    assert delivery._claim_invitation(claimed.id, department.id)
    pending.refresh_from_db()
    attempted_at = pending.invitation_attempted_at

    def change_eligibility(restored):
        if change == "portal":
            policy.update(portal_enabled=restored)
        elif change == "domain":
            set_department_recipient_policy(
                actor=actor,
                department=department,
                restriction_enabled=True,
                approved_domains=["example.test", "allowed.test"] if restored else ["allowed.test"],
            )
        elif change == "department":
            Department.objects.filter(pk=department.pk).update(
                status=Department.Status.ACTIVE if restored else Department.Status.SUSPENDED
            )
        else:
            url = access.canonical_portal_url(department.id)
            policy.update(portal_url=url if restored else f"{url}other/")

    # Invalidation and latest-status writes belong to the same policy transaction.
    with transaction.atomic():
        change_eligibility(False)
        assert PrivacyInvitation.objects.get(pk=claimed.pk).delivery == DeliveryState.UNKNOWN
        transaction.set_rollback(True)
    assert PrivacyInvitation.objects.get(pk=claimed.pk).delivery == DeliveryState.SENDING
    assert PrivacySubject.objects.get(pk=sending.id).invitation_state == InvitationState.SENDING
    change_eligibility(False)
    change_eligibility(True)

    for subject, result in ((pending, DeliveryState.FAILED), (sending, DeliveryState.UNKNOWN)):
        attempt = attempts[subject.id]
        attempt.refresh_from_db()
        subject.refresh_from_db()
        assert attempt.delivery == result and attempt.finished_at
        assert subject.invitation_state == result
    assert pending.invitation_attempted_at == attempted_at
    assert pending.invitation_sent_at is None and sending.invitation_sent_at is None
    other_attempt = attempts[unrelated_domain.id]
    other_attempt.refresh_from_db()
    assert other_attempt.delivery == (
        DeliveryState.PENDING if change == "domain" else DeliveryState.FAILED
    )
    done_time = done.finished_at
    done.refresh_from_db()
    assert done.delivery == DeliveryState.SENT and done.finished_at == done_time

    # Neither a worker nor the original browser POST can revive the old attempt.
    for subject in (pending, sending):
        delivery.deliver_invitation(attempts[subject.id].id, department.id)
    assert len(provider.messages) == 1
    assert queue(subjects, batch=batch) == 0
    assert queue([sending], resend=True) == 1
    replacement = PrivacyInvitation.objects.get(subject=sending, delivery=DeliveryState.PENDING)
    delivery.deliver_invitation(replacement.id, department.id)
    delivery._finish_invitation_delivery(claimed.id, department.id, DeliveryState.SENT)
    claimed.refresh_from_db()
    sending.refresh_from_db()
    replacement.refresh_from_db()
    assert claimed.delivery == DeliveryState.UNKNOWN
    assert replacement.delivery == sending.invitation_state == DeliveryState.SENT
    assert sending.invitation_sent_at == replacement.finished_at


def test_rejected_invitation_cannot_bypass_provider_or_trusted_url(
    client, enabled, provider, monkeypatch
):
    actor, department = enabled
    subject = _admit(enabled)
    _publish_invitation(enabled)
    client.force_login(actor)
    send = _url(department, "send-invitations")
    page = _review(client, department, subject)
    payload = _confirmation(page)
    monkeypatch.setattr(
        delivery,
        "resolve_department_mail_provider",
        lambda **_: SimpleNamespace(is_usable=False, provider=None),
    )
    response = client.post(send, payload, follow=True)
    assert "kein geprüfter E-Mail-Versand" in response.content.decode()
    PrivacyPolicy.objects.filter(department=department).update(
        portal_url="https://other.example.test/privacy/"
    )
    response = client.post(
        _url(department, "invitations"),
        {"action": "preview", "revision": _revision(client, department)},
        follow=True,
    )
    assert "kein geprüfter E-Mail-Versand" in response.content.decode()
    monkeypatch.setattr(access.settings, "FIREDASH_PUBLIC_ORIGIN", "http://invalid.test")
    response = client.post(
        _url(department, "invitations"),
        {"action": "preview", "revision": _revision(client, department)},
        follow=True,
    )
    assert "seine Adresse ist ungültig" in response.content.decode()
    assert not PrivacyInvitation.objects.exists()
    assert not provider.messages


def test_invitation_template_refuses_bearer_link(client, enabled, provider):
    actor, department = enabled
    subject = _admit(enabled)
    canonical = access.canonical_portal_url(department.id)
    body = "Unzulässiger Link: " + canonical + "access/inert-test-token/"
    with pytest.raises(ValidationError):
        _publish_invitation(enabled, body=body)
    # Reproduce an intact pre-validation snapshot to exercise runtime rejection.
    legacy = PrivacyPortalVersion(
        department=department, published_by=actor, published_at=timezone.now(), version_number=2
    )
    legacy.content_snapshot = {
        **PrivacyPortalVersion.objects.get().content_snapshot,
        **_portal_identity(legacy),
    }
    legacy.content_snapshot["content"]["invitation_email"]["markdown_body"] = body
    legacy.content_snapshot.pop("information_revision")
    legacy.content_digest = _digest(legacy.content_snapshot)
    legacy.save()
    client.force_login(actor)
    page = _review(client, department, subject)
    response = client.get(page.url)
    assert "Einladungsvorlage ist ungültig" in response.content.decode()
    assert not PrivacyInvitation.objects.exists()
    assert not provider.messages


@pytest.mark.parametrize("old_origin", [False, True])
def test_native_privacy_form_keeps_csrf_with_no_referrer(
    enabled, settings, old_origin, monkeypatch, tmp_path
):
    import json
    from uuid import uuid4

    from apps.tablets import domain_transition

    _, department = enabled
    settings.ALLOWED_HOSTS = ["firedash.test"]
    if old_origin:
        settings.ALLOWED_HOSTS = ["new.test", "firedash.test"]
        settings.FIREDASH_PUBLIC_ORIGIN = "https://new.test"
        path = tmp_path / "announcement"
        path.write_text(
            json.dumps(
                {
                    "migration_id": str(uuid4()),
                    "previous_origin": "https://firedash.test",
                    "new_origin": "https://new.test",
                }
            )
        )
        monkeypatch.setattr(domain_transition, "ANNOUNCEMENT", path)
    browser = Client(enforce_csrf_checks=True)
    url = _url(department, "public")
    response = browser.get(url, secure=True, HTTP_HOST="firedash.test")
    assert response.headers["Referrer-Policy"] == "no-referrer"
    token = browser.cookies["csrftoken"].value

    def post(data: dict[str, str], site: str):
        return browser.post(
            url,
            data,
            secure=True,
            HTTP_HOST="firedash.test",
            HTTP_ORIGIN="null",
            HTTP_SEC_FETCH_MODE="navigate",
            HTTP_SEC_FETCH_DEST="document",
            HTTP_SEC_FETCH_SITE=site,
        )

    data = {"csrfmiddlewaretoken": token, "email": "member@example.test"}
    for site in ("same-site", "cross-site", ""):
        assert post(data, site).status_code == 403
    assert post({"email": "member@example.test"}, "same-origin").status_code == 403
    assert post(data, "same-origin").status_code == 200


@pytest.mark.parametrize("audit", ["apps.privacy.admission", "apps.reference_data.services"])
def test_access_change_rolls_back_credentials_and_addresses_on_audit_failure(
    client, enabled, provider, monkeypatch, audit
):
    actor, department = enabled
    subject = _admit(enabled)
    pending = _request(department)
    delivery.deliver_magic(pending.id, department.id)
    person, _, contacts = _operational_identity(enabled, subject)
    client.force_login(actor)
    _reauth(client)

    def fail(**_):
        raise RuntimeError("Synthetic audit failure")

    monkeypatch.setattr(f"{audit}.record_event", fail)
    with pytest.raises(RuntimeError, match="Synthetic audit failure"):
        _change(client, department, subject, "correct", email="corrected@example.test")
    subject.refresh_from_db()
    assert subject.email == "member@example.test"
    person.refresh_from_db()
    assert person.email == subject.email
    for entry in contacts[:2]:
        entry.refresh_from_db()
        assert entry.personal_email == subject.email
    assert not DatasetScopeState.objects.filter(department=department).exists()
    assert not PublicationJob.objects.filter(department=department).exists()
    assert not AuditEvent.objects.filter(
        action__in=("personnel.updated", "reference_data.phonebook_updated")
    ).exists()
    assert PrivacyAccessGrant.objects.get().revoked_at is None


def test_ordinary_operational_email_changes_cannot_bypass_identity_correction(scope):
    from apps.personnel.services import PersonnelError, update_person
    from apps.reference_data.services import update_phonebook_entry

    actor, _ = scope
    subject = _admit(scope)
    person, _, contacts = _operational_identity(scope, subject)
    for address in ("another@example.test", ""):
        with pytest.raises(PersonnelError, match="Dienstliche E-Mail-Adresse ändern"):
            update_person(
                actor=actor,
                person=person,
                personnel_number=person.personnel_number,
                first_name=person.first_name,
                last_name=person.last_name,
                email=address,
            )
        with pytest.raises(ValidationError, match="Dienstliche E-Mail-Adresse ändern"):
            update_phonebook_entry(actor=actor, entry=contacts[0], personal_email=address)
    subject.refresh_from_db()
    person.refresh_from_db()
    contacts[0].refresh_from_db()
    assert person.email == subject.email == contacts[0].personal_email
    assert not AuditEvent.objects.filter(action="personnel.updated", target_uuid=person.pk).exists()


def test_settings_display_only_canonical_address_for_enabled_tenant(client, enabled, settings):
    actor, department = enabled
    client.force_login(actor)
    PrivacyPolicy.objects.filter(department=department).update(
        portal_url="https://legacy.example.test/"
    )
    url = reverse("portal-department-privacy", args=(department.id,))
    html = client.get(url, {"portal_url": "https://query.example.test/"}).content.decode()
    assert f'href="{access.canonical_portal_url(department.id)}"' in html
    assert "legacy.example.test" not in html and "query.example.test" not in html
    settings.FIREDASH_PUBLIC_ORIGIN = "https://example.test/invalid"
    assert client.get(url).context["portal_address"] is None


def test_inventory_selection_and_delivery_outcomes(client, enabled, provider):
    actor, department = enabled
    client.force_login(actor)
    entry = client.get(_url(department, "invitations"))
    for source in ("manual", "csv"):
        assert _url(department, "admit-" + source).encode() in entry.content
    for kind in ("person", "phonebook", "subject"):
        assert _url(department, "admit-select", kind).encode() not in entry.content
    assert entry.content.count("Personen auswählen".encode()) == 1
    assert _url(department, "csv-template").encode() in entry.content
    subject = _admit(enabled)
    url = _url(department, "overview")
    picker = _url(department, "admit-select", "people")
    assert picker.encode() in entry.content
    selection = client.post(url, {"select": "1", "identity": "admitted"})
    assert b'id="privacy-filter-form"' in selection.content
    assert b"privacy-invitation-selection" not in selection.content
    assert b"privacy-pick" not in selection.content and "revision" not in selection.context
    assert b"<noscript>" in selection.content
    assert not client.get(picker).context["records"]
    revision = entry.context["revision"]
    data = {"revision": revision, "answers": "all"}
    [row] = client.post(picker, data).context["records"]
    assert row["candidate"].pk == subject.pk
    for invalid in ({"selection": row["token"] + "!"}, {"revision": "old"}):
        client.post(picker, {**data, "action": "add", "selection": row["token"], **invalid})
        assert _revision(client, department) == revision
    client.post(picker, {**data, "action": "add", "selection": row["token"]})
    assert not PrivacyInvitation.objects.exists()
    draft = client.get(_url(department, "invitations")).content.decode()
    assert "Adresse korrigieren" not in draft
    assert _url(department, "access-action", subject.pk, "correct") not in draft
    send = _url(department, "send-invitations")
    review = _review(client, department)
    assert review.context["nav_privacy"][1]["active"]
    assert client.post(send, _confirmation(review)).status_code == 302
    for state, label in (("PENDING", "Vorgemerkt"), ("SENDING", "Im Versand")):
        PrivacyInvitation.objects.filter(subject=subject).update(delivery=state)
        [row] = client.post(url, {"invitation": state}).context["rows"]
        assert row.invitation_status == label
        assert row.status == "Versand ausstehend"
        assert not client.post(picker, {**data, "revision": _revision(client, department)}).context[
            "records"
        ]
    PrivacyInvitation.objects.filter(subject=subject).delete()
    for state, label in (
        ("FAILED", "Fehlgeschlagen"),
        ("UNKNOWN", "Versand unklar"),
        ("SENT", "Versendet"),
    ):
        PrivacySubject.objects.filter(pk=subject.pk).update(
            invitation_state=state, access_revoked_at=timezone.now(), access_email_digest=None
        )
        [row] = client.post(url, {"invitation": state}).context["rows"]
        assert row.invitation_status == label and row.prerequisite == "Zugang entzogen"
        assert not client.post(picker, {**data, "revision": _revision(client, department)}).context[
            "records"
        ]
        problems = client.post(url, {"status": "problem"})
        assert len(problems.context["rows"]) == int(state != "SENT")


def test_access_review_binding(client, scope):
    actor, department = scope
    subject = _admit(scope)
    reserved = _admit(scope, "taken@example.test")
    person, stations, contacts = _operational_identity(scope, subject)
    client.force_login(actor)
    url = _url(department, "access-action", subject.pk, "correct")
    for detail in (
        reverse("personnel-detail", args=(department.id, person.id)),
        reverse("reference-data-phonebook-detail", args=(contacts[0].id,)),
    ):
        assert url in client.get(detail).content.decode()
    matching = _url(department, "matching-detail", "subject", subject.pk)
    html = client.get(matching).content.decode()
    assert url not in html and "Endgültiges Ausscheiden" not in html
    for edit, field in (
        (reverse("personnel-edit", args=(department.id, person.id)), "email"),
        (reverse("reference-data-phonebook-edit", args=(contacts[0].id,)), "personal_email"),
    ):
        assert client.get(edit).context["form"].fields[field].widget.attrs["readonly"]
    assert not client.get(url).context["expected"]
    for invalid in ("", "invalid", "test@invalid.test", subject.email):
        assert client.post(url, {"action": "review", "email": invalid}).url == url

    def review(email):
        response = client.post(url, {"action": "review", "email": email})
        assert response.status_code == 200 and "no-store" in response["Cache-Control"]
        html = response.content.decode()
        assert email in html and subject.email in html and stations[0].short_code in html
        assert "Bleibt ohne Adresse" in html
        assert all(
            reverse("reference-data-phonebook-detail", args=(c.pk,)) in html for c in contacts
        )
        return {"expected": response.context["expected"], "confirm": "yes", "email": email}

    start = perf_counter()
    with CaptureQueriesContext(connection) as queries:
        data = review("fresh@example.test")
    print("preflight", 1 + len(contacts), len(queries), round(1000 * (perf_counter() - start), 1))
    assert client.post(url, data).url.startswith("/accounts/reauthenticate/")
    _reauth(client)
    for payload in ({"email": "different@example.test"}, {"confirm": ""}, {"expected": ""}):
        assert client.post(url, data | payload).url == url
    collision = client.post(url, {"action": "review", "email": reserved.email})
    assert not collision.context["expected"]
    assert _url(department, "matching-detail", "subject", reserved.pk) in collision.content.decode()
    taken = review("later@example.test")
    _admit(scope, taken["email"])
    assert client.post(url, taken).url == url
    other = Client()
    other.force_login(actor)
    _reauth(other)
    assert other.post(url, data)["Location"] == url
    PhonebookEntry.objects.filter(pk=contacts[-1].pk).update(station=stations[1])
    assert client.post(url, data).url == url

    def blocked(label, destination=None):
        response = client.post(url, {"action": "review", "email": data["email"]})
        assert response.status_code == 200 and not response.context["expected"]
        html = response.content.decode()
        assert label in html and (destination or matching) in html and data["email"] in html
        assert 'name="expected"' not in html and 'name="confirm"' not in html

    fresh = review(data["email"])
    outsider = Person.objects.create(department=department, email=data["email"], first_name="Other")
    blocked("Personal", reverse("personnel-detail", args=(department.id, outsider.pk)))
    assert client.post(url, fresh).url == url
    Person.objects.filter(pk=outsider.pk).update(email=None)
    external = PhonebookEntry.objects.create(
        department=department, personal_email=data["email"], first_name="Other"
    )
    blocked("Telefonbuch", reverse("reference-data-phonebook-detail", args=(external.pk,)))
    PhonebookEntry.objects.filter(pk=external.pk).update(privacy_subject=reserved)
    blocked("Telefonbuch", reverse("reference-data-phonebook-detail", args=(external.pk,)))
    PhonebookEntry.objects.filter(pk=external.pk).update(personal_email=None)
    Person.objects.filter(pk=person.pk).update(email="different@example.test")
    blocked("Personal")
    Person.objects.filter(pk=person.pk).update(email=subject.email)
    fresh = review(data["email"])
    PhonebookEntry.objects.filter(pk=contacts[0].pk).update(personal_email="conflict@example.test")
    blocked("Telefonbuch")
    assert client.post(url, fresh).url == url
    subject.refresh_from_db()
    person.refresh_from_db()
    assert subject.email == person.email == "member@example.test"
    assert not AuditEvent.objects.filter(action="privacy.identity_access_changed").exists()
    foreign = Department.objects.create(name="Foreign", short_code="FOR", created_by=actor)
    target = PrivacySubject.objects.create(department=foreign, email=subject.email)
    assert (
        client.post(_url(department, "access-action", target.pk, "correct"), data).status_code
        == 404
    )
    assert client.get(_url(foreign, "access-action", target.pk, "correct")).status_code in (
        403,
        404,
    )


@pytest.mark.parametrize("linked", [True, False])
def test_current_address_cannot_be_released(client, scope, linked):
    actor, department = scope
    subject = _admit(scope)
    if linked:
        _operational_identity(scope, subject)
    client.force_login(actor)
    _reauth(client)
    url = _url(department, "access-action", subject.pk, "release")
    assert client.get(url).status_code == 404
    assert client.post(url, {"confirm": "yes"}).status_code == 404
    page = client.get(_url(department, "detail", "subject", subject.pk))
    assert url.encode() not in page.content
    for operation in ("correct", "release"):
        with pytest.raises(ValidationError, match="Bestätigen"):
            change_access(
                request=page.wsgi_request,
                department=department,
                subject_id=subject.pk,
                operation=operation,
                expected="",
                confirm=True,
                return_url=url,
            )
    subject.refresh_from_db()
    assert subject.email == "member@example.test"


def test_exceptional_actions(client, scope):
    actor, department = scope
    subject = _admit(scope)
    client.force_login(actor)
    _reauth(client)
    matching = _url(department, "matching-detail", "subject", subject.pk)
    correction = _url(department, "access-action", subject.pk, "correct")
    departure = _url(department, "subject-offboard", subject.pk)
    recovery = _url(department, "access-action", subject.pk, "readmit")
    html = client.get(matching).content.decode()
    assert correction in html and departure in html and recovery not in html
    assert "Zugang entziehen" not in html and "Zugangsberechtigt" not in html
    assert _change(client, department, subject, "revoke").url == matching
    assert recovery in client.get(matching).content.decode()
    # Legacy revoked identity with no current address.
    PrivacySubject.objects.filter(pk=subject.pk).update(email=None)
    assert recovery not in client.get(matching).content.decode()
    assert client.get(recovery).status_code == 404
    PhonebookEntry.objects.create(department=department, privacy_subject=subject, first_name="Ada")
    html = client.get(matching).content.decode()
    assert correction not in html and departure not in html
    assert client.get(departure).status_code == 409
    assert (
        _change(client, department, subject, "correct", email="replacement@example.test").url
        == matching
    )
    subject.refresh_from_db()
    assert subject.access_revoked_at and not subject.access_email_digest
    assert not PhonebookEntry.objects.get(privacy_subject=subject).personal_email
    assert recovery in client.get(matching).content.decode()
    assert _change(client, department, subject, "readmit").url == matching
    subject.refresh_from_db()
    assert not subject.access_revoked_at and subject.access_email_digest
    assert not PrivacyInvitation.objects.exists() and not PrivacyAccessRequest.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_address_reviews(scope):
    from threading import Barrier

    actor, department = scope
    subject = _admit(scope)
    person, _, contacts = _operational_identity(scope, subject)
    url = _url(department, "access-action", subject.pk, "correct")
    matching = _url(department, "matching-detail", "subject", subject.pk)
    reviews = []
    for address in ("one@example.test", "two@example.test"):
        browser = Client()
        browser.force_login(actor)
        _reauth(browser)
        page = browser.post(url, {"action": "review", "email": address})
        reviews.append(
            (browser, {"expected": page.context["expected"], "confirm": "yes", "email": address})
        )

    start = Barrier(2)

    def submit(review):
        browser, data = review
        try:
            start.wait(timeout=10)
            return browser.post(url, data)["Location"], data["email"]
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(pool.map(submit, reviews))
    assert set(results) == {url, matching}
    subject.refresh_from_db()
    person.refresh_from_db()
    assert person.email == subject.email == results[matching]
    for entry in contacts:
        entry.refresh_from_db()
    assert [entry.personal_email for entry in contacts] == [subject.email, subject.email, None]
    assert AuditEvent.objects.filter(action="privacy.identity_access_changed").count() == 1


def test_one_token_for_both_alternatives(enabled, provider):
    from unittest.mock import patch

    _, department = enabled
    _admit(enabled)
    pending = _request(department)
    with patch.object(
        delivery.secrets, "token_urlsafe", wraps=delivery.secrets.token_urlsafe
    ) as generate:
        delivery.deliver_magic(pending.id, department.id)
    generate.assert_called_once_with(32)
    [message] = provider.messages
    grant = PrivacyAccessGrant.objects.get()
    assert grant.delivery == DeliveryState.SENT and grant.revoked_at is None
    url = message.body.splitlines()[-1]
    assert grant.token_digest == digest(url.rstrip("/").rsplit("/", 1)[-1])
    assert f'href="{url}"' in message.html_body


@pytest.mark.parametrize("change", ["revoked", "policy"])
def test_activation_rechecks_access_after_confirmation(enabled, provider, change):
    actor, department = enabled
    _admit(enabled)
    delivery.deliver_magic(_request(department).id, department.id)
    browser = Client()
    link = _link(provider)
    confirm = browser.get(link, secure=True)["Location"]
    assert browser.get(confirm, secure=True).context["state"] == "activate"
    assert browser.post(link, secure=True).context["state"] == "expired"
    if change == "revoked":
        PrivacyAccessGrant.objects.update(revoked_at=timezone.now())
    else:
        set_department_recipient_policy(
            actor=actor,
            department=department,
            restriction_enabled=True,
            approved_domains=["other.test"],
        )
    assert browser.post(confirm, secure=True).context["state"] == "invalid"
    assert not PrivacyPortalSession.objects.exists()
    assert PrivacyAccessGrant.objects.get().consumed_at is None
