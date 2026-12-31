# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import io
import json
import logging
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.db import OperationalError, close_old_connections
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django_otp.oath import TOTP
from django_otp.plugins.otp_totp.models import TOTPDevice
from lxml.html import fromstring  # type: ignore[import-untyped]
from PIL import Image

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import SystemRole
from apps.outbound_mail.runtime import MailAddress, MailSendResult, MessageRejectedError
from apps.report_transfer import deletion, storage, transfers
from apps.report_transfer.contract import TransferError, decode
from apps.report_transfer.models import ReportPortalSession, ReportSubmission, ReportTransfer
from apps.report_transfer.tests.fixtures import request_context  # noqa: F401
from apps.report_transfer.tests.test_submissions import (  # noqa: F401
    content,
    context,
    encrypt,
    package,
    post,
    report_key,
)

pytestmark = pytest.mark.django_db
API = "/api/v1/tablet/report-transfers"


def submitted_photo_url(submitted):
    row, payload = submitted[3:]
    return reverse("report-portal-jpeg", args=[row.report_id, payload["attachments"][0]["id"]])


def download_events():
    return AuditEvent.objects.filter(action="report_transfer.download_completed")


def assert_access_status(response, status, heading, message, *, overview=False):
    assert response.status_code == status
    html = response.content.decode()
    assert heading in html and message in html
    assert ('href="/reports/">Zur Berichtsübersicht</a>' in html) == overview
    assert (
        "Für einen erneuten Zugriff fordern Sie bitte in der Tablet-App einen neuen Link an."
        in html
    ) != overview
    assert ("Abmelden" in html) == overview


@pytest.fixture
def mail(monkeypatch):
    provider = Mock()
    provider.sender_identity = MailAddress("FireDash", "sender@example.test")
    provider.send.return_value = MailSendResult(provider="test")
    resolution = Mock(is_usable=True, provider=provider)
    monkeypatch.setattr(
        transfers, "resolve_department_mail_provider", Mock(return_value=resolution)
    )
    return provider


@pytest.fixture
def submitted(context, report_key):  # noqa: F811
    installation, person, tablet, header = context
    payload = package(header)
    assert post(tablet, encrypt(report_key, header, payload)).status_code == 201
    return installation, person, tablet, ReportSubmission.objects.get(), payload


def issue(submitted, mail, *, request_id=None, recipient_id=None):
    _, _, tablet, row, _ = submitted
    response = tablet.post(
        API,
        data=json.dumps(
            {
                "transfer_request_id": str(request_id or uuid4()),
                "recipient_personnel_id": str(recipient_id or row.recipient_id),
            }
        ),
        content_type="application/json",
    )
    if response.status_code in (200, 201) and mail.send.called:
        match = re.search(r"https://\S+", mail.send.call_args.args[0].body)
        assert match is not None
        url = match.group()
    else:
        url = None
    return response, url


def test_report_link_uses_new_canonical_origin(submitted, mail, settings):
    settings.ALLOWED_HOSTS = ["testserver", "department.example.test"]
    settings.FIREDASH_PUBLIC_ORIGIN = "https://department.example.test"
    response, url = issue(submitted, mail)
    assert response.status_code == 201
    assert url.startswith("https://department.example.test/reports/access/")


def open_link(client, url, *, secure=False):
    path = url.removeprefix("https://firedash.test")
    start = client.get(path, secure=secure)
    assert start.status_code == 303 and not start.content
    assert start["Cache-Control"] == "private, no-store"
    assert path.split("/")[-2] not in start["Location"]
    return start["Location"]


def browser_login(url, *, csrf=False):
    client = Client(enforce_csrf_checks=csrf)
    path = open_link(client, url, secure=True)
    page = client.get(path, secure=True)
    assert page.status_code == 200 and url.split("/")[-2].encode() not in page.content
    data = {"csrfmiddlewaretoken": client.cookies["csrftoken"].value} if csrf else {}
    response = client.post(path + "redeem/", data, secure=True, HTTP_ORIGIN="https://testserver")
    return client, url.removeprefix("https://firedash.test"), response


def test_issue_replay_neutral_mail_and_hash_only(submitted, mail, caplog):
    caplog.set_level(logging.DEBUG)
    request_id = uuid4()
    response, url = issue(submitted, mail, request_id=request_id)
    assert response.status_code == 201
    row = ReportTransfer.objects.get()
    assert row.mail_state == "SENT" and row.token_expires_at - row.issued_at == timedelta(
        minutes=60
    )
    token = url.split("/")[-2]
    assert len(token) == 43 and row.token_digest == transfers.digest(token)
    assert token not in json.dumps(response.json()) and token not in caplog.text
    assert token not in str(row.__dict__)
    message = mail.send.call_args.args[0]
    assert message.subject == "FireDash – Einsatzberichte – Persönlicher Anmeldelink"
    assert message.sender == mail.sender_identity
    assert url in message.body.splitlines() and f'href="{url}"' in message.html_body
    assert ">Zu den Einsatzberichten</a>" in message.html_body
    assert submitted[3].report_id.hex not in message.html_body
    assert submitted[1].display_name not in message.html_body
    assert token not in repr(message)
    assert not message.attachments and message.recipient.email == submitted[1].email
    assert submitted[3].report_id.hex not in message.body
    assert submitted[1].display_name not in message.body
    replay, _ = issue(submitted, mail, request_id=request_id)
    assert replay.json() == response.json() and mail.send.call_count == 1
    assert ReportTransfer.objects.count() == 1


def test_scanner_get_then_exactly_one_login_and_used_revoke(submitted, mail):
    _, url = issue(submitted, mail)
    path = url.removeprefix("https://firedash.test")
    scanner = Client()
    for _ in range(3):
        assert scanner.head(path).status_code == 405
        clean = open_link(scanner, path)
        fresh = scanner.get(clean)
        assert f'action="{clean}redeem/"' in fresh.content.decode()
        assert path.split("/")[-2].encode() not in fresh.content
        assert fresh.context["token_state"] == "fresh"
    assert ReportTransfer.objects.get().consumed_at is None
    assert ReportPortalSession.objects.count() == 0
    browser, _, response = browser_login(url, csrf=True)
    assert response.status_code == 302 and response.url == "/reports/"
    assert response.cookies["sessionid"]["secure"]
    assert response.cookies["sessionid"]["httponly"]
    assert browser.get("/reports/", secure=True).status_code == 200
    assert browser.post(path + "redeem/", secure=True).status_code == 403  # CSRF rotated
    path = open_link(scanner, path)
    assert scanner.post(path + "redeem/").status_code == 409
    used = scanner.get(path)
    assert used.context["token_state"] == "used"

    assert f'action="{path}revoke/"' in used.content.decode()
    assert scanner.get(path + "revoke/").status_code == 405
    confirm = scanner.post(path + "revoke/")
    assert confirm.status_code == 200
    assert f'action="{path}revoke/"' in confirm.content.decode()
    assert url.split("/")[-2].encode() not in confirm.content
    assert f'href="{path}">Abbrechen</a>' in confirm.content.decode()
    assert scanner.get(path).context["token_state"] == "used"
    assert ReportTransfer.objects.get().revoked_at is None
    assert (
        scanner.post(
            url.removeprefix("https://firedash.test") + "revoke/", {"confirm": "yes"}
        ).status_code
        == 403
    )
    result = scanner.post(path + "revoke/", {"confirm": "yes"}, follow=True)
    assert result.redirect_chain == [("/reports/ended/", 302)]
    assert_access_status(result, 200, "Zugang beendet", "Ihr bisheriger Zugang wurde gesperrt.")
    assert_access_status(
        scanner.get("/reports/ended/"),
        200,
        "Zugang nicht verfügbar",
        "Dieser Zugang ist nicht mehr verfügbar.",
    )
    assert browser.get("/reports/", secure=True).status_code == 403


def test_replacement_invalidates_old_session_and_old_token_cannot_revoke(submitted, mail):
    _, url = issue(submitted, mail)
    browser, oldpath, _ = browser_login(url)
    oldpath = open_link(browser, oldpath)
    newer, newurl = issue(submitted, mail)
    assert newer.status_code == 201 and newurl != url
    assert browser.get("/reports/").status_code == 403
    assert browser.post(oldpath + "revoke/", {"confirm": "yes"}).status_code == 403
    current = ReportTransfer.objects.get(pk=newer.json()["transfer_id"])
    assert current.revoked_at is None
    newbrowser, _, result = browser_login(newurl)
    assert result.status_code == 302 and newbrowser.get("/reports/").status_code == 200
    assert browser.post(oldpath + "redeem/").status_code == 403


@pytest.mark.parametrize("used", [False, True])
def test_token_sixty_minute_boundary(submitted, mail, used):
    _, url = issue(submitted, mail)
    path = url.removeprefix("https://firedash.test")
    if used:
        browser_login(url)
    client = Client()
    confirm = open_link(client, path)
    ReportTransfer.objects.update(token_expires_at=timezone.now())
    assert_access_status(
        client.get(open_link(client, path)),
        200,
        "Zugang nicht verfügbar",
        "Dieser Zugangslink ist ungültig, abgelaufen oder wurde gesperrt.",
    )
    assert client.post(confirm + "redeem/").status_code == 403
    assert client.post(confirm + "revoke/", {"confirm": "yes"}).status_code == 403
    assert ReportTransfer.objects.get().revoked_at is None


def test_unconsumed_token_cannot_revoke(submitted, mail):
    _, url = issue(submitted, mail)
    client = Client()
    assert client.post(open_link(client, url) + "revoke/", {"confirm": "yes"}).status_code == 403
    assert ReportTransfer.objects.get().revoked_at is None


@pytest.mark.parametrize(
    "mutation",
    [
        "inactive",
        "invalid_email",
        "ineligible",
        "mailbox",
        "revoked_installation",
        "station",
        "department",
        "expired",
        "policy",
    ],
)
def test_live_authorization_on_each_portal_access(submitted, mail, mutation, report_key):  # noqa: F811
    installation, person, _, row, payload = submitted
    if mutation in ("department", "expired"):
        # Exercise individual-report denial while the grant still has another
        # eligible member. Empty authorized grants use their terminal page.
        add_submission(submitted, report_key)
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    if mutation == "inactive":
        person.active = False
        person.lifecycle_status = "REMOVED"
        person.first_name = person.last_name = person.personnel_number = person.email = None
        person.display_name = ""
        person.incident_commander_eligible = False
    elif mutation == "invalid_email":
        person.email = "invalid-address"
    elif mutation == "ineligible":
        person.incident_commander_eligible = False
    elif mutation == "mailbox":
        person.email = "other@example.test"
    elif mutation == "revoked_installation":
        installation.status = installation.Status.REVOKED
        installation.revoked_at = timezone.now()
        installation.save()
    elif mutation in ("station", "department"):
        from apps.organizations.models import Department, Station

        other = (
            Department.objects.create(
                name="Other", short_code="other", created_by=row.department.created_by
            )
            if mutation == "department"
            else Station.objects.create(department=row.department, name="Other", short_code="O")
        )
        setattr(row, mutation, other)
        row.save()
    elif mutation == "expired":
        row.expires_at = timezone.now()
        row.save()
    elif mutation == "policy":
        from apps.outbound_mail.models import DepartmentRecipientPolicy

        DepartmentRecipientPolicy.objects.create(
            department=row.department, restriction_enabled=True
        )
    person.save()
    root = f"/reports/{row.report_id}/"
    photo = payload["attachments"][0]["id"]
    for path in (
        root,
        root + "complete/",
        root + f"photos/{photo}/",
        root + f"photos/{photo}/preview/",
    ):
        assert browser.get(path).status_code in (403, 404, 409, 410)


@pytest.mark.django_db(transaction=True)
def test_jpeg_preview_and_retention(submitted, mail):
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    row, payload = submitted[3:]
    root = f"/reports/{row.report_id}/"
    overview = browser.get("/reports/")
    report = overview.context["reports"][0]
    assert browser.get(root).context["document"]["report_type"] == "arbitrary.future-report"
    photo = payload["attachments"][0]["id"]
    preview = browser.get(root + f"photos/{photo}/preview/")
    assert preview.status_code == 200 and preview["Content-Type"] == "image/jpeg"
    with Image.open(io.BytesIO(preview.content)) as image:
        assert image.width <= 640 and image.height <= 480
    assert download_events().count() == 0
    jpeg = browser.get(report["photos"][0]["download_url"])
    assert b"".join(jpeg.streaming_content) == decode(payload["attachments"][0]["data"])
    jpeg.close()
    assert download_events().count() == 1
    assert browser.get(root + "pdf/").status_code == 404
    assert ReportSubmission.objects.get(pk=row.pk).expires_at == row.expires_at


@pytest.mark.django_db(transaction=True)
def test_interrupted_stream_does_not_count(submitted, mail):
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    submitted[3]
    response = browser.get(submitted_photo_url(submitted))
    stream = iter(response.streaming_content)
    assert next(stream).startswith(b"\xff\xd8")
    response.close()  # No normal exhaustion, even though this image fits one chunk.
    assert not download_events().exists()


def test_csrf_headers_logout_and_idle_timeout(submitted, mail):
    _, url = issue(submitted, mail)
    browser, path, _ = browser_login(url, csrf=True)
    for address in (path, "/reports/", f"/reports/{submitted[3].report_id}/"):
        response = browser.get(address, secure=True)
        assert response["Cache-Control"] == "private, no-store"
        assert response["Referrer-Policy"] == "strict-origin"
        assert "frame-ancestors 'none'" in response["Content-Security-Policy"]
        assert response["X-Frame-Options"] == "DENY"
    assert browser.get("/reports/logout/").status_code == 405
    assert browser.post("/reports/logout/", secure=True).status_code == 403
    ReportPortalSession.objects.update(last_seen_at=timezone.now() - timedelta(minutes=30))
    assert browser.get("/reports/", secure=True).status_code == 403
    assert (
        browser.post(
            "/reports/logout/",
            {"csrfmiddlewaretoken": browser.cookies["csrftoken"].value},
            secure=True,
            HTTP_ORIGIN="https://testserver",
        ).status_code
        == 403
    )
    assert ReportTransfer.objects.get().revoked_at is None


def test_tablet_revoke_and_anonymous_foreign_uuid_denied(submitted, mail):
    response, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    _, _, tablet, row, payload = submitted
    root = f"/reports/{row.report_id}/"
    photo_url = root + f"photos/{payload['attachments'][0]['id']}/"
    assert Client().get(root + "complete/").status_code == 403
    assert Client().get(photo_url).status_code == 403
    assert browser.get(f"/reports/{uuid4()}/complete/").status_code == 404
    assert browser.get(root + f"photos/{uuid4()}/").status_code == 404
    assert tablet.post(f"{API}/{uuid4()}/revoke").status_code == 404
    revoked = tablet.post(f"{API}/{response.json()['transfer_id']}/revoke")
    assert revoked.status_code == 200 and revoked.json()["status"] == "REVOKED"
    assert browser.get(root + "complete/").status_code == 403
    assert browser.get(photo_url).status_code == 403
    assert row.payload_key


@pytest.mark.parametrize("bad", ["email", "submission_ids", "missing", "foreign", "bad_uuid"])
def test_invalid_transfer_contract(submitted, mail, bad):
    _, _, tablet, row, _ = submitted
    data: dict[str, object] = {
        "transfer_request_id": str(uuid4()),
        "recipient_personnel_id": str(row.recipient_id),
    }
    if bad in ("email", "submission_ids"):
        data[bad] = "not-accepted"
    elif bad == "missing":
        del data["recipient_personnel_id"]
    elif bad == "foreign":
        data["recipient_personnel_id"] = str(uuid4())
    else:
        data["transfer_request_id"] = 123
    assert tablet.post(API, json.dumps(data), content_type="application/json").status_code in (
        400,
        403,
    )
    assert mail.send.call_count == 0 and ReportTransfer.objects.count() == 0


@pytest.mark.parametrize(
    "invalid",
    [
        "inactive",
        "invalid_email",
        "ineligible",
        "missing_email",
        "expired",
        "lease",
        "wrong_station",
    ],
)
def test_issue_rechecks_authorization(submitted, mail, invalid):
    installation, person, _, row, _ = submitted
    if invalid == "inactive":
        person.active = False
        person.lifecycle_status = "REMOVED"
        person.first_name = person.last_name = person.personnel_number = person.email = None
        person.display_name = ""
        person.incident_commander_eligible = False
    elif invalid == "invalid_email":
        person.email = "invalid-address"
    elif invalid == "ineligible":
        person.incident_commander_eligible = False
    elif invalid == "missing_email":
        person.email = ""
    elif invalid == "expired":
        row.expires_at = timezone.now()
        row.save()
    elif invalid == "lease":
        installation.authorization_valid_until = timezone.now() - timedelta(seconds=1)
        installation.save()
    else:
        from apps.organizations.models import Station

        row.station = Station.objects.create(
            department=row.department, name="Other", short_code="O"
        )
        row.save()
    person.save()
    response, _ = issue(submitted, mail)
    assert response.status_code in (403, 404, 409, 410) and mail.send.call_count == 0


@pytest.mark.parametrize(
    "failure,state",
    [(TimeoutError("sensitive-provider-data"), "UNKNOWN"), (MessageRejectedError(), "FAILED")],
)
def test_mail_failure_no_retries(submitted, mail, failure, state, caplog):
    mail.send.side_effect = failure
    request_id = uuid4()
    response, _ = issue(submitted, mail, request_id=request_id)
    assert response.json()["status"] == state
    assert issue(submitted, mail, request_id=request_id)[0].json() == response.json()
    assert mail.send.call_count == 1 and "sensitive-provider-data" not in caplog.text
    mail.send.side_effect = None
    replacement, _ = issue(submitted, mail)
    assert replacement.json()["status"] == "SENT"


@pytest.mark.parametrize("dimension", ["minute", "hour"])
def test_rate_limit_allows_replacement_but_bounds_mail(
    submitted, mail, settings, monkeypatch, dimension
):
    settings.REPORT_TRANSFER_MAILS_PER_MINUTE = 3 if dimension == "minute" else 100
    settings.REPORT_TRANSFER_MAILS_PER_HOUR = 3 if dimension == "hour" else 100
    request_id = uuid4()
    for _ in range(2):
        assert issue(submitted, mail)[0].status_code == 201
    accepted, _ = issue(submitted, mail, request_id=request_id)
    assert accepted.status_code == 201
    active = ReportTransfer.objects.get(revoked_at__isnull=True)
    assert set(active.submissions.values_list("pk", flat=True)) == {submitted[3].pk}
    transfers_before = list(ReportTransfer.objects.order_by("pk").values())
    events_before = list(AuditEvent.objects.order_by("pk").values())
    memberships_before = list(ReportTransfer.submissions.through.objects.order_by("pk").values())
    load_payload = Mock(side_effect=AssertionError("Rate-limited requests must not load payloads"))
    monkeypatch.setattr("apps.report_transfer.exports.load_verified_payload", load_payload)

    rejected, _ = issue(submitted, mail)
    assert rejected.status_code == 429
    assert rejected.json()["code"] == "transfer_rate_limited"
    replay, _ = issue(submitted, mail, request_id=request_id)
    assert replay.status_code == 200 and replay.json() == accepted.json()
    conflict, _ = issue(submitted, mail, request_id=request_id, recipient_id=uuid4())
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "idempotency_conflict"
    load_payload.assert_not_called()
    assert list(ReportTransfer.objects.order_by("pk").values()) == transfers_before
    assert list(AuditEvent.objects.order_by("pk").values()) == events_before
    assert (
        list(ReportTransfer.submissions.through.objects.order_by("pk").values())
        == memberships_before
    )
    assert mail.send.call_count == 3
    assert ReportTransfer.objects.get(revoked_at__isnull=True).pk == active.pk
    assert submitted[2].post(f"{API}/{active.pk}/revoke").status_code == 200


def test_access_errors_never_log_bearer_paths(submitted, mail, caplog):
    caplog.set_level(logging.DEBUG)
    _, url = issue(submitted, mail)
    path = url.removeprefix("https://firedash.test")
    token = path.split("/")[-2]
    client = Client(enforce_csrf_checks=True)
    client.post(path + "redeem/", secure=True)
    client.get(path + "revoke/", secure=True)
    start = client.get(path.rstrip("/"), secure=True)
    assert start.status_code == 303 and token not in start["Location"]
    assert client.get(path + "invalid/", secure=True).status_code == 404
    assert token not in caplog.text


@pytest.mark.django_db(transaction=True)
def test_parallel_redemption_only_once(submitted, mail):
    _, url = issue(submitted, mail)
    path = url.removeprefix("https://firedash.test")
    barrier = Barrier(2)

    def worker():
        close_old_connections()
        try:
            client = Client()
            confirm = open_link(client, path)
            barrier.wait(timeout=10)
            return client.post(confirm + "redeem/").status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: worker(), range(2)))
    assert sorted(results) == [302, 409]
    assert ReportPortalSession.objects.count() == 1
    assert AuditEvent.objects.filter(action="report_transfer.login_succeeded").count() == 1
    assert AuditEvent.objects.filter(action="report_transfer.login_failed").count() == 1


@pytest.mark.django_db(transaction=True)
def test_parallel_issue_replay_only_one_mail(submitted, mail):
    installation, _, _, row, _ = submitted
    request_id = str(uuid4())
    barrier = Barrier(2)

    def worker():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return transfers.request_transfer(
                installation=installation,
                data={
                    "transfer_request_id": request_id,
                    "recipient_personnel_id": str(row.recipient_id),
                },
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: worker(), range(2)))
    assert sorted(created for _, created in results) == [False, True]
    assert mail.send.call_count == 1 and ReportTransfer.objects.count() == 1
    assert AuditEvent.objects.filter(action="report_transfer.created").count() == 1
    assert AuditEvent.objects.filter(action="report_transfer.link_issued").count() == 1


def add_submission(
    submitted,
    report_key,  # noqa: F811
    *,
    recipient=None,
    full_document=False,
    jpeg=True,
):
    installation, person, client, _, _ = submitted
    header = {
        "typ": "firedash-report+jwe",
        "alg": "RSA-OAEP-256",
        "enc": "A256GCM",
        "kid": "test-1",
        "package_version": 1,
        "schema_version": "transport-json-v1",
        "submission_id": str(uuid4()),
        "report_id": str(uuid4()),
        "recipient_personnel_id": str((recipient or person).pk),
        "installation_id": str(installation.pk),
        "department_id": str(installation.tablet.department_id),
        "station_id": str(submitted[3].station_id),
    }
    payload = package(header, jpeg=jpeg)
    if full_document:
        from apps.report_transfer.contract import decode

        document = json.loads(decode(payload["report"]["data"]))
        document["title"] = 'Beliebiger Typ & "Zitat"'
        document["header"][0]["label"] = "Test-Einsatznummer"
        document["header"][0]["value"]["value"] = "TEST / SIMULATED"
        document["attachments"][0]["title"] = '&lt;Foto&gt; & "Original"'
        document["sections"][0]["blocks"][0]["text"] = "Fiktiver Einsatzort TEST / SIMULATED"
        document["sections"][0]["blocks"].extend(
            [
                {
                    "kind": "fields",
                    "key": "f",
                    "fields": [
                        {
                            "key": "bool",
                            "label": "Bestätigt",
                            "value": {"type": "boolean", "value": True},
                        }
                    ],
                },
                {
                    "kind": "table",
                    "key": "t",
                    "columns": [{"key": "a", "label": "Spalte"}],
                    "rows": [[{"type": "text", "value": "&lt;script&gt;alert(1)&lt;/script&gt;"}]],
                },
                {
                    "kind": "attachment_refs",
                    "key": "a",
                    "attachment_ids": [payload["attachments"][0]["id"]],
                },
            ]
        )
        document["sections"].append(
            {
                "key": "photos_only",
                "title": "Original attachment references",
                "blocks": [
                    {
                        "kind": "attachment_refs",
                        "key": "photos",
                        "attachment_ids": [payload["attachments"][0]["id"]],
                    }
                ],
            }
        )
        payload["report"].update(content(json.dumps(document).encode()))
    assert post(client, encrypt(report_key, header, payload)).status_code == 201
    return ReportSubmission.objects.get(submission_id=str(header["submission_id"]))


def test_multiple_reports_all_blocks_safe_html_and_conflicting_replay(submitted, mail, report_key):  # noqa: F811
    second = add_submission(submitted, report_key, full_document=True)
    request_id = uuid4()
    response, url = issue(submitted, mail, request_id=request_id)
    assert response.status_code == 201
    assert issue(submitted, mail, request_id=request_id)[0].status_code == 200
    assert mail.send.call_count == 1
    assert issue(submitted, mail, request_id=request_id, recipient_id=uuid4())[0].status_code == 409
    browser, _, _ = browser_login(url)
    assert len(browser.get("/reports/").context["reports"]) == 2
    html = browser.get(f"/reports/{second.report_id}/").content.decode()
    assert "&amp;lt;script&amp;gt;" in html and "<script>" not in html
    assert "Beliebiger Typ &amp; &quot;Zitat&quot;" in html


@pytest.mark.parametrize(
    ("zone", "finalized"),
    [("UTC", "28.10.2026 13:30 UTC"), ("Europe/Berlin", "28.10.2026 14:30 CET")],
)
def test_compact_overview_links_escaping_and_timezone(
    submitted,
    mail,
    report_key,  # noqa: F811
    monkeypatch,
    zone,
    finalized,
):
    from apps.report_transfer import portal

    custom = add_submission(submitted, report_key, full_document=True)
    no_photos = add_submission(submitted, report_key, jpeg=False)
    add_submission(submitted, report_key)
    add_submission(submitted, report_key)
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    jpeg_decoder = Mock(side_effect=AssertionError("Overview must not decode JPEGs"))
    monkeypatch.setattr(portal, "decode", jpeg_decoder)
    with timezone.override(zone):
        response = browser.get("/reports/")
    assert response.status_code == 200
    html = response.content.decode()
    reports = response.context["reports"]
    cards = re.findall(r"<article\b[^>]*>(.*?)</article>", html, re.S)
    assert len(cards) == len(reports) == 5
    assert reports == sorted(reports, key=lambda item: (item["finalized_at"], item["report_id"]))
    for report, card in zip(reports, cards, strict=True):
        report_id = report["report_id"]
        assert f"<h2>{escape(report['title'])}</h2>" in card
        detail_link = f'href="{reverse("report-portal-detail", args=[report_id])}"'
        completion_url = reverse("report-portal-complete", args=[report_id])
        assert card.count(detail_link) == 1
        assert card.count(f'href="{completion_url}"') == 1
        assert card.count("Bericht geschrieben") == 1
        assert "<form" not in card and "<dialog" not in card
        assert "PDF" not in card
        assert finalized in card
        assert "Verfügbar bis:" in card
        if report_id == str(no_photos.report_id):
            assert report["photos"] == [] and report["photo_count"] == 0
            assert "<details" not in card
        else:
            assert card.count("<details") == 1
            downloads_match = re.search(r"<details\b[^>]*>(.*?)</details>", card, re.S)
            assert downloads_match is not None
            downloads_html = downloads_match.group(1)
            assert "Dateien herunterladen (1 Foto)" in downloads_html
            destinations = fromstring(downloads_html).xpath(".//a/@href")
            assert Counter(destinations) == Counter(
                photo["download_url"] for photo in report["photos"]
            )
            for photo in report["photos"]:
                link = f'href="{photo["download_url"]}"'
                assert card.count(link) == 1
                assert escape(photo["title"]) in downloads_html
        if report_id == str(custom.report_id):
            assert "&amp;lt;Foto&amp;gt; &amp; &quot;Original&quot;" in card
        assert "<img" not in card
        assert " open" not in card
    for removed in (
        "BERICHTSTRANSFER",
        "SyBOS",
        "arbitrary.future-report",
        "Test-Einsatznummer",
        "Report narrative",
        "Dokumentprüfsumme",
        "Serverannahme",
    ):
        assert removed not in html
    jpeg_decoder.assert_not_called()
    assert not AuditEvent.objects.filter(action="report_transfer.download_completed").exists()


def test_detail_preserves_original_content_and_downloads(submitted, mail, report_key):  # noqa: F811
    row = add_submission(submitted, report_key, full_document=True)
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    response = browser.get(reverse("report-portal-detail", args=[row.report_id]))
    assert response.status_code == 200
    html = response.content.decode()
    document = response.context["document"]
    for text in (
        document["title"],
        "Test-Einsatznummer",
        "TEST / SIMULATED",
        "Fiktiver Einsatzort TEST / SIMULATED",
        "Summary",
        "Bestätigt",
        "Ja",
        "Spalte",
        "Test Author",
        "client-author-1",
        str(row.report_id),
        row.document_digest,
        "Serverannahme",
        "Verfügbar bis:",
        "Anschließend wird der Bericht automatisch gelöscht.",
        "Bericht geschrieben",
    ):
        assert escape(text) in html
    assert "&amp;lt;script&amp;gt;alert(1)&amp;lt;/script&amp;gt;" in html
    completion_url = reverse("report-portal-complete", args=[row.report_id])
    gallery_start = html.index(f"Bilder ({len(response.context['photos'])})")
    assert html.index("Berichtsdaten") < html.index("Summary") < gallery_start
    gallery = html[gallery_start : html.index(f'href="{completion_url}"')]
    assert "Original attachment references" not in html
    assert document["sections"][-1]["blocks"][0]["kind"] == "attachment_refs"
    assert document["sections"][-1]["title"] == "Original attachment references"
    assert all(
        section["blocks"] and all(block["kind"] != "attachment_refs" for block in section["blocks"])
        for section in response.context["sections"]
    )
    for photo in response.context["photos"]:
        assert f'src="{photo["preview_url"]}"' in html
        assert html.count(f'href="{photo["download_url"]}"') == 1
        assert f'href="{photo["download_url"]}"' in gallery
        assert escape(photo["title"]) in html and escape(photo["caption"]) in html
    assert "PDF" not in html
    assert html.count(f'href="{completion_url}"') == 1
    assert html.count("Bericht geschrieben") == 1 and "<dialog" not in html
    assert 'href="/reports/"' in html
    assert "SyBOS" not in html and "arbitrary.future-report" not in html


def test_detail_without_photos_keeps_completion_card(submitted, mail, report_key):  # noqa: F811
    row = add_submission(submitted, report_key, jpeg=False)
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    response = browser.get(reverse("report-portal-detail", args=[row.report_id]))
    assert response.status_code == 200
    html = response.content.decode()
    assert "PDF" not in html
    completion_url = reverse("report-portal-complete", args=[row.report_id])
    assert html.count(f'href="{completion_url}"') == 1
    assert html.count("Bericht geschrieben") == 1
    assert html.index("Bilder (0)") < html.index(f'href="{completion_url}"')
    assert "Keine Bilder vorhanden." in html
    assert "JPEG herunterladen" not in html and "<img" not in html


def test_distinct_recipients_isolated_and_mixed_request_rejected(submitted, mail, report_key):  # noqa: F811
    from apps.personnel.models import Person

    other = Person.objects.create(
        department=submitted[3].department,
        display_name="Other commander",
        incident_commander_eligible=True,
        email="other@example.test",
    )
    second = add_submission(submitted, report_key, recipient=other)
    _, first_url = issue(submitted, mail)
    first_browser, _, _ = browser_login(first_url)
    first_transfer = ReportTransfer.objects.get()
    assert list(first_transfer.submissions.values_list("pk", flat=True)) == [submitted[3].pk]
    second_response, second_url = issue(submitted, mail, recipient_id=other.pk)
    assert second_response.status_code == 201
    second_browser, _, _ = browser_login(second_url)
    assert first_browser.get("/reports/").status_code == 200
    assert first_browser.get(f"/reports/{second.report_id}/complete/").status_code == 404
    second_detail = second_browser.get(f"/reports/{second.report_id}/")
    assert second_detail.status_code == 200
    assert first_browser.get(second_detail.context["photos"][0]["download_url"]).status_code == 404
    assert second_browser.get(f"/reports/{submitted[3].report_id}/").status_code == 404


def test_other_installation_cannot_issue_or_revoke(submitted, mail):
    import hashlib
    import hmac

    from django.conf import settings

    from apps.assignments.models import TabletVehicleAssignment
    from apps.tablets.models import Tablet

    response, url = issue(submitted, mail)
    installation, _, _, row, _ = submitted
    tablet = Tablet.objects.create(
        department=installation.tablet.department, display_name="Other tablet", status="ACTIVE"
    )
    assignment = TabletVehicleAssignment.objects.get(tablet=installation.tablet)
    TabletVehicleAssignment.objects.create(
        tablet=tablet,
        vehicle=assignment.vehicle,
        valid_from=timezone.now() - timedelta(minutes=1),
        created_by=row.department.created_by,
    )
    installation.pk = None
    installation.tablet = tablet
    installation.installation_uuid = uuid4()
    installation.credential_hash = hmac.new(
        settings.SECRET_KEY.encode(), b"other-credential", hashlib.sha256
    ).hexdigest()
    installation.save(force_insert=True)
    client = Client(HTTP_AUTHORIZATION="Bearer other-credential")
    request = {"transfer_request_id": str(uuid4()), "recipient_personnel_id": str(row.recipient_id)}
    assert client.post(API, json.dumps(request), content_type="application/json").status_code == 409
    assert client.post(f"{API}/{response.json()['transfer_id']}/revoke").status_code == 404
    assert Client().post(API, json.dumps(request), content_type="application/json").status_code in (
        401,
        403,
    )
    assert Client(HTTP_AUTHORIZATION="Bearer invalid").post(
        API, json.dumps(request), content_type="application/json"
    ).status_code in (401, 403)
    assert mail.send.call_count == 1
    assert ReportTransfer.objects.get().revoked_at is None


def test_policy_revocation_and_mail_provider_unavailable(submitted, mail, monkeypatch):
    from apps.outbound_mail.models import DepartmentRecipientPolicy

    policy = DepartmentRecipientPolicy.objects.create(
        department=submitted[3].department, restriction_enabled=True
    )
    assert issue(submitted, mail)[0].status_code == 403
    policy.delete()
    monkeypatch.setattr(
        transfers, "resolve_department_mail_provider", Mock(return_value=Mock(is_usable=False))
    )
    response, _ = issue(submitted, mail)
    assert response.json()["status"] == "FAILED"
    assert ReportTransfer.objects.get().mail_code == "provider_unavailable"
    assert mail.send.call_count == 0


def test_logout_revokes_all_sessions_without_touching_reports(submitted, mail, report_key):  # noqa: F811
    from apps.personnel.models import Person

    issued, url = issue(submitted, mail)
    browser, path, _ = browser_login(url, csrf=True)
    cookie = browser.cookies["sessionid"].value
    transfer = ReportTransfer.objects.get(pk=issued.json()["transfer_id"])
    second_browser = Client()
    session = second_browser.session
    second_portal = ReportPortalSession.objects.create(
        transfer=transfer,
        session_digest=transfers.digest(session.session_key),
        last_seen_at=timezone.now(),
    )
    session["report_portal"] = str(second_portal.pk)
    session.save()
    assert second_browser.get("/reports/").status_code == 200
    other = Person.objects.create(
        department=submitted[3].department,
        display_name="Other commander",
        incident_commander_eligible=True,
        email="other@example.test",
    )
    add_submission(submitted, report_key, recipient=other)
    unrelated, unrelated_url = issue(submitted, mail, recipient_id=other.pk)
    unrelated_browser, _, _ = browser_login(unrelated_url)
    before = list(ReportSubmission.objects.order_by("pk").values())
    payload = storage.payload_path(submitted[3].payload_key)
    original = payload.read_bytes()
    overview = browser.get("/reports/", secure=True).content.decode()
    assert overview.count("Abmelden") == 1 and "Diesen Zugang sperren" not in overview
    logout_url = reverse("report-portal-logout")
    assert browser.post("/reports/revoke/").status_code == 404
    assert browser.get(logout_url).status_code == 405
    browser.defaults["HTTP_ORIGIN"] = "https://testserver"
    for data in ({}, {"csrfmiddlewaretoken": "invalid"}):
        assert browser.post(logout_url, data, secure=True).status_code == 403
    transfer.refresh_from_db()
    assert transfer.revoked_at is None
    data = {"csrfmiddlewaretoken": browser.cookies["csrftoken"].value}
    result = browser.post(logout_url, data, secure=True, follow=True)
    assert result.redirect_chain == [("/reports/ended/", 302)]
    assert_access_status(result, 200, "Zugang beendet", "Ihr bisheriger Zugang wurde gesperrt.")
    assert_access_status(
        browser.get("/reports/ended/"),
        200,
        "Zugang nicht verfügbar",
        "Dieser Zugang ist nicht mehr verfügbar.",
    )
    replay = Client()
    replay.cookies["sessionid"] = cookie
    assert replay.get("/reports/").status_code == 403
    assert second_browser.get("/reports/").status_code == 403
    assert second_browser.post(logout_url).status_code == 403
    assert replay.post(logout_url).status_code == 403
    assert unrelated_browser.get("/reports/").status_code == 200
    assert ReportTransfer.objects.get(pk=unrelated.json()["transfer_id"]).revoked_at is None
    transfer.refresh_from_db()
    assert transfer.revoked_at is not None
    audit = AuditEvent.objects.get(action="report_transfer.revoked")
    assert audit.target_uuid == transfer.pk and audit.metadata["source"] == "portal"
    assert (
        ReportPortalSession.objects.filter(transfer=transfer)
        .exclude(pk=second_portal.pk)
        .get()
        .logged_out_at
    )
    assert transfer.submissions.get().pk == submitted[3].pk
    assert list(ReportSubmission.objects.order_by("pk").values()) == before
    assert payload.read_bytes() == original
    assert_access_status(
        browser.get(open_link(browser, path)),
        200,
        "Zugang nicht verfügbar",
        "Dieser Zugangslink ist ungültig, abgelaufen oder wurde gesperrt.",
    )


def test_logout_database_failure_rolls_back_revocation(submitted, mail, monkeypatch, caplog):
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    with monkeypatch.context() as patch:
        patch.setattr(
            transfers, "record_event", Mock(side_effect=OperationalError("private database data"))
        )
        failed = browser.post("/reports/logout/")
    assert failed.status_code == 503
    assert "Die Sperrung des Zugangs konnte nicht bestätigt werden." in failed.content.decode()
    assert "private database data" not in failed.content.decode() + caplog.text
    assert "Location" not in failed and b"Zugang beendet" not in failed.content
    assert ReportTransfer.objects.get().revoked_at is None
    assert ReportPortalSession.objects.get().logged_out_at is None
    assert not AuditEvent.objects.filter(action="report_transfer.revoked").exists()
    assert_access_status(
        browser.get("/reports/ended/?success=true"),
        200,
        "Zugang nicht verfügbar",
        "Dieser Zugang ist nicht mehr verfügbar.",
    )
    assert browser.get("/reports/").status_code == 200
    assert browser.post("/reports/logout/").status_code == 302


def test_access_status_requires_authorization_to_link_to_overview(submitted, mail):
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    anonymous = Client()
    report, attachment = uuid4(), uuid4()
    assert_access_status(
        anonymous.get(open_link(anonymous, "/reports/access/invalid/")),
        200,
        "Zugang nicht verfügbar",
        "Dieser Zugangslink ist ungültig, abgelaufen oder wurde gesperrt.",
    )
    assert_access_status(
        anonymous.post(open_link(anonymous, "/reports/access/invalid/") + "redeem/"),
        403,
        "Zugang nicht verfügbar",
        "Dieser Zugangslink ist ungültig, abgelaufen oder wurde gesperrt.",
    )
    for request in (
        lambda client: client.get(f"/reports/{report}/"),
        lambda client: client.get(f"/reports/{report}/complete/"),
        lambda client: client.post(f"/reports/{report}/complete/", {"confirm": "yes"}),
    ):
        assert_access_status(
            request(browser),
            404,
            "Bericht nicht verfügbar",
            "Dieser Bericht steht nicht mehr zur Verfügung.",
            overview=True,
        )
        assert_access_status(
            request(anonymous),
            403,
            "Zugang nicht verfügbar",
            "Dieser Zugang ist nicht mehr verfügbar.",
        )
    for path in (f"/reports/{report}/photos/{attachment}/", submitted_photo_url(submitted)):
        denied = anonymous.get(path)
        assert denied.status_code == 403
        assert b"Dieser Zugang oder Bericht ist nicht" in denied.content
        assert "Zur Berichtsübersicht".encode() not in denied.content


def test_session_rotates_and_cannot_carry_admin_identity(submitted, mail):
    _, url = issue(submitted, mail)
    browser = Client()
    browser.force_login(submitted[3].department.created_by)
    old_key = browser.cookies["sessionid"].value
    path = url.removeprefix("https://firedash.test")
    assert browser.post(open_link(browser, path) + "redeem/").status_code == 302
    assert browser.cookies["sessionid"].value != old_key
    assert "_auth_user_id" not in browser.session
    assert browser.get("/reports/").status_code == 200
    assert browser.post("/reports/logout/").status_code == 302
    assert browser.get("/reports/").status_code == 403


def test_stale_administrator_sign_in_recovers_after_portal_redemption(submitted, mail):
    password = "test-administrator-password"
    user = User.objects.create_user(
        "csrf-recovery@example.test", "Test administrator", password, mfa_enabled=True
    )
    SystemRole.objects.create(user=user)
    device = TOTPDevice.objects.create(user=user, name="default", confirmed=True)
    issued, url = issue(submitted, mail)
    assert issued.status_code == 201
    access_path = url.removeprefix("https://firedash.test")
    login_path = reverse("accounts-login")
    browser = Client(enforce_csrf_checks=True, HTTP_ORIGIN="https://testserver")

    old_form = browser.get(login_path, secure=True)
    assert old_form.status_code == 200
    old_token = str(old_form.context["csrf_token"])
    access_path = open_link(browser, access_path, secure=True)
    access = browser.get(access_path, secure=True)
    assert access.status_code == 200
    redeemed = browser.post(
        f"{access_path}redeem/",
        {"csrfmiddlewaretoken": str(access.context["csrf_token"])},
        secure=True,
    )
    assert redeemed.status_code == 302
    portal_path = reverse("report-portal-list")
    assert redeemed["Location"] == portal_path
    assert browser.get(portal_path, secure=True).status_code == 200

    credentials = {"email": user.email, "password": password}
    rejected = browser.post(
        login_path, {**credentials, "csrfmiddlewaretoken": old_token}, secure=True
    )
    assert rejected.status_code == 403
    assert "403_csrf.html" in [template.name for template in rejected.templates]
    links = re.findall(rb'<a\b[^>]*\bhref="([^"]+)"', rejected.content)
    assert login_path.encode() in links
    assert "Location" not in rejected
    for submitted_value in (user.email, password, old_token):
        assert submitted_value.encode() not in rejected.content
    assert "pending_mfa_user_id" not in browser.session

    fresh_form = browser.get(login_path, secure=True)
    assert fresh_form.status_code == 200
    assert "pending_mfa_user_id" not in browser.session
    pending = browser.post(
        login_path,
        {**credentials, "csrfmiddlewaretoken": str(fresh_form.context["csrf_token"])},
        secure=True,
    )
    assert pending.status_code == 302
    mfa_path = reverse("accounts-mfa-verify")
    assert pending["Location"] == mfa_path
    assert browser.session["pending_mfa_user_id"] == str(user.pk)
    assert "_auth_user_id" not in browser.session

    mfa_form = browser.get(mfa_path, secure=True)
    assert mfa_form.status_code == 200
    totp = TOTP(device.bin_key, step=device.step, t0=device.t0, digits=device.digits)
    verified = browser.post(
        mfa_path,
        {
            "token": f"{totp.token():0{device.digits}d}",
            "csrfmiddlewaretoken": str(mfa_form.context["csrf_token"]),
        },
        secure=True,
    )
    assert verified.status_code == 302
    assert verified["Location"] == reverse("dashboard")
    assert browser.session["_auth_user_id"] == str(user.pk)
    assert "pending_mfa_user_id" not in browser.session


def test_csrf_revoke_requires_valid_origin_and_token(submitted, mail):
    _, url = issue(submitted, mail)
    browser, path, response = browser_login(url, csrf=True)
    assert response.status_code == 302
    path = open_link(browser, path, secure=True)
    token = browser.cookies["csrftoken"].value
    rejected = browser.post(
        path + "revoke/", {"confirm": "yes"}, secure=True, HTTP_ORIGIN="https://testserver"
    )
    assert rejected.status_code == 403
    assert "403_csrf.html" in [template.name for template in rejected.templates]
    assert rejected["Cache-Control"] == "private, no-store"
    assert rejected["Referrer-Policy"] == "strict-origin"
    assert "frame-ancestors 'none'" in rejected["Content-Security-Policy"]
    assert rejected["X-Frame-Options"] == "DENY"
    assert rejected["X-Content-Type-Options"] == "nosniff"
    assert rejected["X-Robots-Tag"] == "noindex, nofollow, noarchive"
    assert b"/reports/access/" not in rejected.content
    assert path.split("/")[-2].encode() not in rejected.content
    assert token.encode() not in rejected.content
    assert (
        browser.post(
            path + "revoke/",
            {"confirm": "yes", "csrfmiddlewaretoken": token},
            secure=True,
            HTTP_ORIGIN="https://evil.test",
        ).status_code
        == 403
    )
    assert ReportTransfer.objects.get().revoked_at is None
    assert (
        browser.post(
            path + "revoke/",
            {"confirm": "yes", "csrfmiddlewaretoken": token},
            secure=True,
            HTTP_ORIGIN="https://testserver",
        ).status_code
        == 302
    )


def test_revoked_download_finishes_without_chunk_queries(submitted, mail):
    from django.db import connection
    from django.test import RequestFactory
    from django.test.utils import CaptureQueriesContext

    from apps.report_transfer.portal import download_response

    response, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    request = RequestFactory().get("/reports/")
    request.session = browser.session
    row = submitted[3]
    grant, _ = transfers.portal_context(request, report_id=row.report_id)
    stream_response = download_response(
        request, row, b"x" * 600_000, filename="test-report.jpg", transfer_id=grant.pk
    )
    stream = iter(stream_response.streaming_content)
    assert len(next(stream)) == 256 * 1024
    submitted[2].post(f"{API}/{response.json()['transfer_id']}/revoke")
    assert browser.get(submitted_photo_url(submitted)).status_code == 403
    with CaptureQueriesContext(connection) as queries:
        assert len(next(stream)) == 256 * 1024
        assert len(next(stream)) == 600_000 - 2 * 256 * 1024
    assert len(queries) == 0
    assert list(stream) == []
    assert download_events().count() == 1


def test_unexpected_token_failure_is_sanitized(submitted, mail, monkeypatch, caplog):
    _, url = issue(submitted, mail)
    path = url.removeprefix("https://firedash.test")
    token = path.split("/")[-2]
    monkeypatch.setattr(
        transfers,
        "token_transfer",
        Mock(side_effect=RuntimeError("private-report-marker " + token)),
    )
    response = Client().get(path)
    assert response.status_code == 503
    assert token not in caplog.text and "private-report-marker" not in caplog.text


@pytest.mark.django_db(transaction=True)
def test_old_revoke_waiting_for_issue_cannot_revoke_new_generation(submitted, mail, monkeypatch):
    from threading import Event

    from django.db import transaction

    _, url = issue(submitted, mail)
    browser_login(url)
    token = url.split("/")[-2]
    started = Event()
    real_lock = transfers.lock_installation

    def waiting_lock(pk):
        started.set()
        return real_lock(pk)

    def revoke_worker():
        close_old_connections()
        try:
            with pytest.raises(TransferError):
                transfers.revoke_token(token)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            real_lock(submitted[0].pk)
            monkeypatch.setattr(transfers, "lock_installation", waiting_lock)
            future = pool.submit(revoke_worker)
            assert started.wait(timeout=10)
            new, _ = issue(submitted, mail)
            assert new.status_code == 201
        future.result(timeout=10)
    assert ReportTransfer.objects.get(pk=new.json()["transfer_id"]).revoked_at is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("replacement_first", [False, True])
def test_logout_racing_replacement_never_revokes_new_grant(
    submitted, mail, monkeypatch, replacement_first
):
    from threading import Event

    from django.db import transaction

    issued, url = issue(submitted, mail)
    old_id = issued.json()["transfer_id"]
    browser, _, _ = browser_login(url)
    cookie = browser.cookies["sessionid"].value
    reached = Event()
    resume = Event()
    real_lock = transfers.lock_installation
    real_logout = transfers.logout

    def waiting_lock(pk):
        reached.set()
        return real_lock(pk)

    def paused_logout(request):
        reached.set()
        assert resume.wait(timeout=10)
        return real_logout(request)

    def logout_worker():
        close_old_connections()
        try:
            worker = Client()
            worker.cookies["sessionid"] = cookie
            return worker.post("/reports/logout/").status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        if replacement_first:
            with transaction.atomic():
                real_lock(submitted[0].pk)
                monkeypatch.setattr(transfers, "lock_installation", waiting_lock)
                future = pool.submit(logout_worker)
                assert reached.wait(timeout=10)
                replacement, new_url = issue(submitted, mail)
        else:
            monkeypatch.setattr(transfers, "logout", paused_logout)
            future = pool.submit(logout_worker)
            try:
                assert reached.wait(timeout=10)
                # The worker is still inside logout, but the main connection
                # can see revocation before local session termination.
                assert ReportTransfer.objects.get(pk=old_id).revoked_at is not None
                assert ReportPortalSession.objects.get(transfer_id=old_id).logged_out_at is None
                replacement, new_url = issue(submitted, mail)
            finally:
                resume.set()
        assert future.result(timeout=10) == (403 if replacement_first else 302)
    assert replacement.status_code == 201
    assert ReportTransfer.objects.get(pk=replacement.json()["transfer_id"]).revoked_at is None
    event = AuditEvent.objects.get(action="report_transfer.revoked")
    assert str(event.target_uuid) == old_id
    assert event.metadata["source"] == ("replacement" if replacement_first else "portal")
    new_browser, _, _ = browser_login(new_url)
    assert new_browser.get("/reports/").status_code == 200


@pytest.mark.django_db(transaction=True)
def test_download_database_failure_journal_preserves_deadline_and_cleanup_retries(
    submitted, mail, monkeypatch, caplog
):
    from django.db import OperationalError

    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    row = submitted[3]
    real_record = deletion.record_download
    monkeypatch.setattr(
        deletion,
        "record_download",
        Mock(side_effect=OperationalError("secret-driver-diagnostic")),
    )
    response = browser.get(submitted_photo_url(submitted))
    assert b"".join(response.streaming_content).startswith(b"\xff\xd8")
    assert not download_events().exists()
    receipts = list(storage.root().glob("*.receipt"))
    assert len(receipts) == 1 and "secret-driver-diagnostic" not in caplog.text
    assert ReportSubmission.objects.get(pk=row.pk).expires_at == row.expires_at
    monkeypatch.setattr(deletion, "record_download", real_record)

    receipt = receipts[0]
    original_unlink = type(receipt).unlink

    def fail_receipt_unlink(path, *args, **kwargs):
        if path == receipt:
            raise OSError("private diagnostic")
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(type(receipt), "unlink", fail_receipt_unlink)
        assert deletion.cleanup()["failed"] == 1
    assert receipt.exists() and download_events().count() == 1
    assert deletion.cleanup()["failed"] == 0
    assert download_events().count() == 1
    assert ReportSubmission.objects.get(pk=row.pk).expires_at == row.expires_at
    assert not list(storage.root().glob("*.receipt"))
    assert deletion.cleanup()["failed"] == 0


@pytest.mark.django_db(transaction=True)
def test_revocation_after_last_chunk_preserves_completed_handoff(submitted, mail):
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    row = submitted[3]
    response = browser.get(submitted_photo_url(submitted))
    stream = iter(response.streaming_content)
    assert next(stream).startswith(b"\xff\xd8")
    ReportTransfer.objects.update(revoked_at=timezone.now())
    assert list(stream) == []
    response.close()
    assert download_events().count() == 1
    assert browser.get(submitted_photo_url(submitted)).status_code == 403
    assert ReportSubmission.objects.get(pk=row.pk).expires_at == row.expires_at


def test_late_receipt_recovery_and_interrupted_receipt_file_cleanup(submitted):
    import os

    row = submitted[3]
    now = timezone.now()
    ReportSubmission.objects.filter(pk=row.pk).update(
        created_at=now - timedelta(days=4), expires_at=now + timedelta(days=3)
    )
    storage.write_download_receipt(row.pk, now - timedelta(days=3))
    temporary = storage.root() / f"{row.pk}-{uuid4()}.receipt-tmp"
    temporary.write_bytes(b"interrupted")
    old = (now - timedelta(hours=2)).timestamp()
    os.utime(temporary, (old, old))
    result = deletion.cleanup()
    assert result == {
        "expired": 1,
        "failed": 0,
        "orphans": 0,
        "transfers": 0,
        "removed_personnel": 0,
    }
    assert not ReportSubmission.objects.filter(pk=row.pk).exists()
    assert not temporary.exists() and not list(storage.root().glob("*.receipt"))


def test_used_token_revoke_does_not_depend_on_remaining_recipient_eligibility(submitted, mail):
    _, url = issue(submitted, mail)
    browser, path, _ = browser_login(url)
    person = submitted[1]
    person.incident_commander_eligible = False
    person.save()
    other = Client()
    path = open_link(other, path)
    assert other.get(path).context["token_state"] == "used"
    assert other.post(path + "revoke/", {"confirm": "yes"}).status_code == 302
    assert ReportTransfer.objects.get().revoked_at is not None
    assert browser.get("/reports/").status_code == 403


def test_prefetch_never_counts_as_explicit_download(submitted, mail):
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    submitted[3]
    assert (
        browser.get(submitted_photo_url(submitted), HTTP_SEC_PURPOSE="prefetch").status_code == 400
    )
    assert not download_events().exists()


@pytest.mark.django_db(transaction=True)
def test_asgi_stream_records_only_after_full_iteration(submitted, mail):
    import asyncio

    from asgiref.sync import sync_to_async
    from django.db import connections
    from django.test import AsyncClient

    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    submitted[3]

    async def consume():
        client = AsyncClient()
        client.cookies = browser.cookies
        try:
            response = await client.get(submitted_photo_url(submitted), secure=True)
            from django.http import StreamingHttpResponse

            assert isinstance(response, StreamingHttpResponse)
            assert response.status_code == 200 and response.is_async
            return b"".join([chunk async for chunk in response.streaming_content])
        finally:
            # AsyncClient's ORM executor outlives the event loop. Explicitly
            # release its test connection so PostgreSQL teardown stays isolated.
            await sync_to_async(connections.close_all)()

    assert asyncio.run(consume()).startswith(b"\xff\xd8")
    assert download_events().count() == 1


def test_partial_expiry_does_not_hide_remaining_selected_reports(submitted, mail, report_key):  # noqa: F811
    second = add_submission(submitted, report_key)
    _, url = issue(submitted, mail)
    ReportSubmission.objects.filter(pk=submitted[3].pk).update(expires_at=timezone.now())
    browser, _, response = browser_login(url)
    assert response.status_code == 302
    assert len(browser.get("/reports/").context["reports"]) == 1
    assert browser.get(f"/reports/{second.report_id}/").status_code == 200
    assert browser.get(f"/reports/{submitted[3].report_id}/").status_code == 404


@pytest.mark.parametrize(
    "session_id", [None, 123, "malformed", pytest.param(str(uuid4()), id="unknown_uuid")]
)
def test_invalid_portal_session_id_is_denied(session_id):
    browser = Client()
    session = browser.session
    session["report_portal"] = session_id
    session.save()
    assert browser.get("/reports/", secure=True).status_code == 403


@pytest.mark.parametrize("loss", ["mailbox", "commander", "domain", "department", "tablet"])
def test_authoritative_loss_does_not_revive_generation_on_restore(submitted, mail, loss):
    from apps.authorization.models import DepartmentMembership
    from apps.authorization.services import change_department_status
    from apps.outbound_mail.services import set_department_recipient_policy
    from apps.personnel.services import set_commander_eligibility, update_person
    from apps.tablets.services import activate_tablet, deactivate_tablet

    installation, person, _, row, _ = submitted
    department = installation.tablet.department
    actor = department.created_by
    DepartmentMembership.objects.get_or_create(
        user=actor, department=department, defaults={"created_by": actor}
    )
    if loss == "department":
        SystemRole.objects.create(user=actor, role=SystemRole.Role.SYSTEM_ADMIN)
    request_id = uuid4()
    _, url = issue(submitted, mail, request_id=request_id)
    browser, token_path, _ = browser_login(url)
    token_path = open_link(browser, token_path)
    transfer = ReportTransfer.objects.get()
    assert browser.get("/reports/").status_code == 200

    if loss == "mailbox":
        from apps.assignments.models import PersonnelStationAssignment
        from apps.organizations.models import Station
        from apps.publications.services import mark_dirty

        station = Station.objects.create(department=department, name="Home", short_code="HM")
        PersonnelStationAssignment.objects.create(
            person=person,
            station=station,
            assignment_type=PersonnelStationAssignment.AssignmentType.HOME,
            valid_from=timezone.now(),
            created_by=actor,
        )
        scope = mark_dirty(
            department=department, station=station, dataset_type_code="station_personnel"
        )
        revision = scope.source_revision
        for address in ("changed@example.test", person.email):
            update_person(
                actor=actor,
                person=person,
                first_name=person.display_name,
                last_name="",
                personnel_number=None,
                email=address,
            )
            scope.refresh_from_db()
            assert scope.source_revision == revision
    elif loss == "commander":
        set_commander_eligibility(actor=actor, person=person, eligible=False)
        set_commander_eligibility(actor=actor, person=person, eligible=True)
    elif loss == "domain":
        for restricted in (True, False):
            set_department_recipient_policy(
                actor=actor,
                department=department,
                restriction_enabled=restricted,
                approved_domains=["excluded.example.test"],
            )
    elif loss == "department":
        change_department_status(
            actor=actor, department=department, status=department.Status.SUSPENDED
        )
        change_department_status(
            actor=actor, department=department, status=department.Status.ACTIVE
        )
    else:
        deactivate_tablet(actor=actor, tablet=installation.tablet)
        activate_tablet(actor=actor, tablet=installation.tablet)
    transfer.refresh_from_db()
    assert transfer.revoked_at is not None
    assert browser.get("/reports/").status_code == 403
    assert browser.post(token_path + "redeem/").status_code == 403
    assert issue(submitted, mail, request_id=request_id)[0].json()["status"] == "REVOKED"
    assert mail.send.call_count == 1
    assert ReportSubmission.objects.get(pk=row.pk).expires_at == row.expires_at
    replacement, _ = issue(submitted, mail)
    assert replacement.status_code == 201 and replacement.json()["status"] == "SENT"


@pytest.mark.parametrize("scope_name", ["PERSONNEL", "REPORT_RECIPIENT", "PHONEBOOK", None])
def test_withdrawal_revokes_only_report_processing_before_cleanup(
    submitted, mail, django_capture_on_commit_callbacks, scope_name
):
    from apps.authorization.models import DepartmentMembership
    from apps.outbound_mail.recipients import authorized_report_recipient_records
    from apps.personnel.services import set_commander_eligibility
    from apps.privacy.decisions import ConsentPurpose
    from apps.privacy.models import ConsentDefinitionVersion, OperationalCleanup, PrivacySubject
    from apps.privacy.tests.test_consent_engine import (
        GRANTED,
        _publish,
        _submit,
        _version,
        _withdraw,
    )
    from apps.privacy.types import DataScope

    installation, person, _, row, _ = submitted
    department = installation.tablet.department
    actor = department.created_by
    DepartmentMembership.objects.get_or_create(
        user=actor, department=department, defaults={"created_by": actor}
    )
    subject = PrivacySubject.objects.create(
        department=department, email=person.email, first_name="Confirmed", last_name="Name"
    )
    person.privacy_subject = subject
    person.save(update_fields=("privacy_subject",))
    tenant = actor, department, subject
    personnel = _version(tenant, DataScope.PERSONNEL)
    definitions: tuple[ConsentDefinitionVersion, ...] = (personnel,)
    if scope_name == DataScope.PERSONNEL:
        target = personnel
    else:
        target = _version(tenant, *((DataScope(scope_name),) if scope_name else ()))
        definitions = (personnel, target)
    published = _publish(tenant, *definitions)
    grants = {definition.definition_id: GRANTED for definition in definitions}
    _submit(tenant, published, grants)
    request_id = uuid4()
    _, url = issue(submitted, mail, request_id=request_id)
    browser, token_path, _ = browser_login(url)
    token_path = open_link(browser, token_path)
    transfer = ReportTransfer.objects.get()
    affected = scope_name in (DataScope.PERSONNEL, DataScope.REPORT_RECIPIENT)
    with django_capture_on_commit_callbacks(execute=True):
        withdrawal = _withdraw(tenant, ConsentPurpose(target.definition_id, 1))
        transfer.refresh_from_db()
        assert bool(transfer.revoked_at) == affected
        assert OperationalCleanup.objects.filter(target_id=person.pk).exists() == affected
        assert (
            authorized_report_recipient_records(department).filter(pk=person.pk).exists()
            != affected
        )
        assert browser.get("/reports/").status_code == (403 if affected else 200)
    assert storage.payload_path(row.payload_key).exists()
    if affected:
        assert issue(submitted, mail, request_id=request_id)[0].json()["status"] == "REVOKED"
        assert mail.send.call_count == 1
        assert browser.post(token_path + "redeem/").status_code == 403
    if scope_name == DataScope.REPORT_RECIPIENT:
        _submit(tenant, published, grants, previous=withdrawal)
        person.refresh_from_db()
        assert not person.incident_commander_eligible
        set_commander_eligibility(actor=actor, person=person, eligible=True)
        assert browser.get("/reports/").status_code == 403
        assert issue(submitted, mail)[0].json()["status"] == "SENT"


@pytest.mark.django_db(transaction=True)
def test_authorization_mutation_can_finish_while_issuance_verifies_payload(
    submitted, mail, monkeypatch
):
    from threading import Event

    from apps.authorization.models import DepartmentMembership
    from apps.personnel.services import set_commander_eligibility
    from apps.report_transfer import exports

    installation, person, _, _, _ = submitted
    department = installation.tablet.department
    actor = department.created_by
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    first, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    entered, finish = Event(), Event()
    verify = exports.load_verified_payload

    def blocked_verification(row):
        entered.set()
        assert finish.wait(timeout=10)
        return verify(row)

    def try_issue():
        try:
            return issue(submitted, mail)[0].status_code
        finally:
            close_old_connections()

    def remove_eligibility():
        try:
            set_commander_eligibility(actor=actor, person=person, eligible=False)
        finally:
            close_old_connections()

    monkeypatch.setattr(exports, "load_verified_payload", blocked_verification)
    with ThreadPoolExecutor(max_workers=2) as pool:
        request = pool.submit(try_issue)
        try:
            assert entered.wait(timeout=5)
            pool.submit(remove_eligibility).result(timeout=5)
            assert not request.done()
        finally:
            finish.set()
        assert request.result(timeout=5) == 403
    assert ReportTransfer.objects.get(pk=first.json()["transfer_id"]).revoked_at is not None
    assert ReportTransfer.objects.count() == mail.send.call_count == 1
    assert browser.get("/reports/").status_code == 403


def test_download_stops_at_known_deadline_without_session_checks(submitted, mail, monkeypatch):
    from django.test import RequestFactory

    from apps.report_transfer import portal

    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    row = submitted[3]
    request = RequestFactory().get("/reports/")
    request.session = browser.session
    grant, _ = transfers.portal_context(request, report_id=row.report_id)
    response = portal.download_response(
        request, row, b"x" * 600_000, filename="test.jpg", transfer_id=grant.pk
    )
    stream = iter(response.streaming_content)
    assert len(next(stream)) == 256 * 1024
    with monkeypatch.context() as patch:
        patch.setattr(portal.timezone, "now", lambda: row.expires_at)
        assert list(stream) == []
    assert not download_events().exists()


def test_report_overview_recipient_queries_do_not_scale_with_reports(submitted, mail, report_key):  # noqa: F811
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    with CaptureQueriesContext(connection) as one_report:
        assert len(browser.get("/reports/").context["reports"]) == 1
    add_submission(submitted, report_key)
    add_submission(submitted, report_key)
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    with CaptureQueriesContext(connection) as three_reports:
        assert len(browser.get("/reports/").context["reports"]) == 3
    assert len(one_report) == len(three_reports)
    print(f"Report overview: {len(one_report)} queries for one report and for three reports")


def test_domain_revocation_leaves_approved_recipients_in_the_same_installation(
    submitted,
    mail,
    report_key,  # noqa: F811
):
    from apps.authorization.models import DepartmentMembership
    from apps.outbound_mail.services import set_department_recipient_policy
    from apps.personnel.models import Person

    installation, person, _, _, _ = submitted
    department = installation.tablet.department
    actor = department.created_by
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    other = Person.objects.create(
        department=department,
        email="commander@approved.example.teſt",
        incident_commander_eligible=True,
    )
    add_submission(submitted, report_key, recipient=other)
    first, first_url = issue(submitted, mail)
    second, second_url = issue(submitted, mail, recipient_id=other.pk)
    first_browser, _, _ = browser_login(first_url)
    second_browser, _, _ = browser_login(second_url)
    set_department_recipient_policy(
        actor=actor,
        department=department,
        restriction_enabled=True,
        approved_domains=["approved.example.test"],
    )
    assert ReportTransfer.objects.get(pk=first.json()["transfer_id"], recipient=person).revoked_at
    assert (
        ReportTransfer.objects.get(pk=second.json()["transfer_id"], recipient=other).revoked_at
        is None
    )
    assert first_browser.get("/reports/").status_code == 403
    assert second_browser.get("/reports/").status_code == 200
