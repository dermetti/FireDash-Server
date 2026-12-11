# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from uuid import uuid4

import pytest
from django.contrib.sessions.models import Session
from django.db import OperationalError, connections
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.organizations.models import Department
from apps.personnel.models import Person
from apps.report_transfer import deletion, storage
from apps.report_transfer.contract import TransferError
from apps.report_transfer.models import ReportPortalSession, ReportSubmission, ReportTransfer
from apps.report_transfer.portal import download_response
from apps.report_transfer.tests.fixtures import request_context  # noqa: F401
from apps.report_transfer.tests.test_portal import (  # noqa: F401
    add_submission,
    browser_login,
    issue,
    mail,
    submitted,
    submitted_photo_url,
)
from apps.report_transfer.tests.test_submissions import (  # noqa: F401
    URL,
    context,
    post,
    report_key,
)
from apps.tablets.models import AppInstallation

pytestmark = pytest.mark.django_db


def completion_url(row):
    return reverse("report-portal-complete", args=[row.report_id])


def purge_events(row):
    return AuditEvent.objects.filter(action=deletion.PURGED_ACTION, target_uuid=row.submission_id)


def test_confirm_exactly_one_and_keep_minimal_replay_record(submitted, mail, report_key):  # noqa: F811
    second = add_submission(submitted, report_key)
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url, csrf=True)
    _, _, tablet, row, _ = submitted
    original = json.loads(storage.payload_path(row.payload_key).read_bytes())
    # Change a full Base64url sextet and keep the tag canonical.
    first = "A" if original["tag"][0] != "A" else "B"
    conflict = {**original, "tag": first + original["tag"][1:]}
    path = completion_url(row)
    browser.defaults["HTTP_ORIGIN"] = "https://testserver"
    status = f"{URL}/{row.submission_id}/status"
    detail = reverse("report-portal-detail", args=[row.report_id])

    confirm = browser.get(path, secure=True, HTTP_SEC_PURPOSE="prefetch")
    assert confirm.status_code == 200 and b"Abbrechen" in confirm.content
    assert confirm["Cache-Control"] == "private, no-store"
    assert confirm["Content-Security-Policy"] == (
        "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    )
    for csrf in ({}, {"csrfmiddlewaretoken": "invalid"}):
        assert browser.post(path, {"confirm": "yes", **csrf}, secure=True).status_code == 403
    assert Client().post(path, {"confirm": "yes"}).status_code == 403
    data = {"csrfmiddlewaretoken": browser.cookies["csrftoken"].value}
    assert browser.post(path, data, secure=True).status_code == 200
    assert browser.get("/reports/", secure=True).status_code == 200  # Standalone cancel.
    assert storage.payload_path(row.payload_key).exists()
    assert not purge_events(row).exists()
    assert tablet.get(status).json()["state"] == "READY"

    response = browser.post(path, {"confirm": "yes", **data}, secure=True, follow=True)
    assert response.redirect_chain == [("/reports/", 302)]
    assert "Der Bericht wurde gelöscht.".encode() in response.content
    assert len(response.context["reports"]) == 1
    assert response.context["reports"][0]["report_id"] == str(second.report_id)
    assert b"Der Bericht wurde" not in browser.get("/reports/", secure=True).content
    assert browser.get(detail, secure=True).status_code == 404
    assert browser.get(submitted_photo_url(submitted), secure=True).status_code == 404
    assert browser.post(path, {"confirm": "yes", **data}, secure=True).status_code == 404
    assert storage.payload_path(second.payload_key).exists()
    assert not storage.payload_path(row.payload_key).exists()
    assert not ReportTransfer.submissions.through.objects.filter(
        reportsubmission_id=row.pk
    ).exists()

    compact = ReportSubmission.objects.filter(pk=row.pk).values().get()
    assert {key for key, value in compact.items() if value is not None and value != ""} == {
        "id",
        "installation_id",
        "submission_id",
        "report_id",
        "state",
        "payload_digest",
        "created_at",
        "expires_at",
    }
    assert compact["created_at"] == row.created_at
    assert compact["expires_at"] <= row.expires_at
    assert compact["payload_digest"] == row.payload_digest
    audit = purge_events(row).get()
    assert audit.department_id == row.department_id and audit.station_id == row.station_id
    assert audit.metadata == {
        "reason": "recipient_completed",
        "installation_id": str(row.installation_id),
    }
    replay = post(tablet, original)
    assert replay.status_code == 200 and replay.json() == tablet.get(status).json()
    assert replay.json() == {
        "submission_id": str(row.submission_id),
        "report_id": str(row.report_id),
        "state": "EXPIRED",
        "expires_at": compact["expires_at"].isoformat(),
    }
    assert post(tablet, conflict).status_code == 409
    assert ReportSubmission.objects.filter(pk=row.pk).values().get() == compact
    deletion.cleanup(now=row.created_at + timedelta(hours=96))
    assert tablet.get(status).status_code == 404
    assert purge_events(row).get().pk == audit.pk


def test_last_report_and_valid_unconsumed_link_end_without_access(submitted, mail, report_key):  # noqa: F811
    _, person, _, row, _ = submitted
    first_id = uuid4()
    _, url = issue(submitted, mail, request_id=first_id)
    browser, _, _ = browser_login(url)
    response = browser.post(completion_url(row), {"confirm": "yes"}, follow=True)
    assert b"Der Bericht wurde" in response.content
    assert b"Keine Berichte vorhanden" in response.content
    assert b"48 Stunden" in response.content
    assert b"Abmelden" not in response.content and b"Diesen Zugang sperren" not in response.content
    assert "report_portal" not in browser.session
    assert ReportPortalSession.objects.get().logged_out_at is not None

    # A rejected empty request preserves the accepted generation and its replay.
    with override_settings(REPORT_TRANSFER_MAILS_PER_MINUTE=1):
        no_reports, _ = issue(submitted, mail)
    assert no_reports.status_code == 409 and no_reports.json() == {"code": "no_reports_available"}
    replay, _ = issue(submitted, mail, request_id=first_id)
    assert replay.status_code == 200 and replay.json()["status"] == "SENT"
    assert mail.send.call_count == ReportTransfer.objects.count() == 1

    second = add_submission(submitted, report_key)
    _, fresh_url = issue(submitted, mail)
    ReportSubmission.objects.filter(pk=second.pk).update(expires_at=timezone.now())
    assert deletion.cleanup()["expired"] == 1
    later = add_submission(submitted, report_key)
    scanner = Client().get(fresh_url.removeprefix("https://firedash.test"))
    assert scanner.context["token_state"] == "fresh"

    # Recipient authorization is still required on the empty snapshot.
    person.incident_commander_eligible = False
    person.save(update_fields=["incident_commander_eligible"])
    assert browser_login(fresh_url)[2].status_code == 403
    person.incident_commander_eligible = True
    person.save(update_fields=["incident_commander_eligible"])
    empty_browser, link_path, empty = browser_login(fresh_url)
    assert empty.status_code == 200 and b"Keine Berichte vorhanden" in empty.content
    assert b"Der Bericht wurde" not in empty.content
    assert "report_portal" not in empty_browser.session
    assert (
        empty_browser.get(reverse("report-portal-detail", args=[later.report_id])).status_code
        == 403
    )
    assert empty_browser.post(link_path + "redeem/").status_code == 409
    assert mail.send.call_count == 2


def test_exact_deadline_denies_stream_and_portal_before_cleanup(submitted, mail, monkeypatch):  # noqa: F811
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    _, _, tablet, row, _ = submitted
    deadline = row.created_at + timedelta(hours=48)
    assert row.expires_at == deadline
    ReportPortalSession.objects.update(last_seen_at=deadline - timedelta(minutes=1))
    Session.objects.update(expire_date=deadline + timedelta(minutes=1))
    AppInstallation.objects.filter(pk=row.installation_id).update(
        authorization_valid_until=deadline + timedelta(hours=1),
    )
    monkeypatch.setattr(timezone, "now", lambda: deadline)
    assert tablet.get(f"{URL}/{row.submission_id}/status").json()["state"] == "EXPIRED"
    assert browser.post(completion_url(row), {"confirm": "yes"}).status_code == 404
    assert browser.get(submitted_photo_url(submitted)).status_code == 404
    assert browser.get(submitted_photo_url(submitted) + "preview/").status_code == 404
    empty = browser.get("/reports/")
    assert empty.status_code == 200 and b"Keine Berichte vorhanden" in empty.content
    assert storage.payload_path(row.payload_key).exists() and not purge_events(row).exists()
    assert deletion.cleanup()["expired"] == 1
    assert not storage.payload_path(row.payload_key).exists()
    assert purge_events(row).get().metadata["reason"] == "retention_expiry"


@pytest.mark.parametrize("fault", ["unlink", "finalize", "interrupted"])
def test_failed_physical_deletion_keeps_cutoff_and_retries(submitted, mail, monkeypatch, fault):  # noqa: F811
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    row = submitted[3]
    path = storage.payload_path(row.payload_key)

    def fail(*args, **kwargs):
        raise error

    error: BaseException
    with monkeypatch.context() as patches:
        if fault == "unlink":
            error = OSError("private diagnostic")
            patches.setattr(storage, "remove_payload", fail)
        elif fault == "finalize":
            error = OperationalError("private diagnostic")
            patches.setattr(deletion, "record_event", fail)
        else:
            error = KeyboardInterrupt()
            patches.setattr(deletion, "purge", fail)
        if fault == "interrupted":
            with pytest.raises(KeyboardInterrupt):
                browser.post(completion_url(row), {"confirm": "yes"})
        else:
            failed = browser.post(completion_url(row), {"confirm": "yes"})
            assert failed.status_code == 503
            assert b"private diagnostic" not in failed.content
            assert b"Der Bericht wurde" not in failed.content

    current = ReportSubmission.objects.get(pk=row.pk)
    assert current.state == "EXPIRED" and current.deletion_reason == "recipient_completed"
    assert current.payload_key == row.payload_key
    assert current.recipient_id is None and current.document_schema_version is None
    assert not current.document_digest and not current.key_version
    assert path.exists() == (fault != "finalize")
    assert browser.get(submitted_photo_url(submitted)).status_code == 404
    assert not purge_events(row).exists()
    assert deletion.cleanup()["expired"] == 1
    assert deletion.cleanup()["expired"] == 0
    assert not path.exists()
    assert purge_events(row).get().metadata["reason"] == "recipient_completed"


def test_cutoff_database_failure_never_unlinks(submitted, mail, monkeypatch):  # noqa: F811
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    row = submitted[3]
    mark = deletion.mark_for_deletion

    def fail(*args, **kwargs):
        mark(*args, **kwargs)
        raise OperationalError("private diagnostic")

    monkeypatch.setattr(deletion, "mark_for_deletion", fail)
    response = browser.post(completion_url(row), {"confirm": "yes"})
    assert response.status_code == 503 and b"Der Bericht wurde" not in response.content
    assert storage.payload_path(row.payload_key).exists()
    assert browser.get(reverse("report-portal-detail", args=[row.report_id])).status_code == 200
    assert not purge_events(row).exists()


def test_completion_cannot_cross_recipient_or_department(submitted, mail, report_key):  # noqa: F811
    installation, person, _, row, _ = submitted
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    department = installation.tablet.department
    other = Person.objects.create(
        department=department,
        display_name="Other IC",
        incident_commander_eligible=True,
        incident_commander_email="other@example.test",
    )
    foreign = Department.objects.create(
        name="Other Department",
        short_code="FD2",
        created_by=department.created_by,
    )
    other_report = add_submission(submitted, report_key, recipient=other)
    assert browser.post(completion_url(other_report), {"confirm": "yes"}).status_code == 404
    # Even corrupt loaded snapshot scope must fail closed.
    ReportSubmission.objects.filter(pk=row.pk).update(department=foreign)
    assert browser.post(completion_url(row), {"confirm": "yes"}).status_code == 404
    ReportSubmission.objects.filter(pk=row.pk).update(department=department)
    ReportTransfer.objects.filter(recipient=person).update(revoked_at=timezone.now())
    assert browser.post(completion_url(row), {"confirm": "yes"}).status_code == 403
    assert not purge_events(row).exists() and storage.payload_path(row.payload_key).exists()


@pytest.mark.django_db(transaction=True)
def test_parallel_confirmation_replay_stream_and_expiry_cleanup(submitted, mail, monkeypatch):  # noqa: F811
    from django.test import RequestFactory

    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    row = submitted[3]
    original = json.loads(storage.payload_path(row.payload_key).read_bytes())
    request = RequestFactory().get("/reports/")
    request.session = browser.session
    response = download_response(request, row, b"x" * 600_000, filename="test.jpg")
    stream = iter(response.streaming_content)
    assert len(next(stream)) == 256 * 1024
    cutoff_committed = Event()
    runner_barrier = Barrier(2, timeout=10)
    original_purge = deletion.purge

    def pause_manual_purge(pk, *, now):
        cutoff_committed.set()
        runner_barrier.wait()
        return original_purge(pk, now=now)

    monkeypatch.setattr(deletion, "purge", pause_manual_purge)

    def confirm():
        client = Client()
        client.cookies = browser.cookies.copy()
        try:
            return client.post(completion_url(row), {"confirm": "yes"}).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(confirm)
        try:
            assert cutoff_committed.wait(10)
            assert browser.post(completion_url(row), {"confirm": "yes"}).status_code == 404
            with pytest.raises(TransferError):
                next(stream)
            assert post(submitted[2], original).json()["state"] == "EXPIRED"
            # Scheduled cleanup finishes the same committed cutoff while the
            # original request is interrupted between cutoff and purge.
            with monkeypatch.context() as patch:
                patch.setattr(deletion, "purge", original_purge)
                assert deletion.cleanup(now=row.expires_at)["expired"] == 1
        finally:
            runner_barrier.wait()
        assert future.result(timeout=10) == 302
    response.close()
    assert purge_events(row).count() == 1
    assert not storage.payload_path(row.payload_key).exists()


def test_tampered_package_remains_unreadable(submitted, mail):  # noqa: F811
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    row = submitted[3]
    storage.payload_path(row.payload_key).write_bytes(b"tampered")
    assert browser.get(reverse("report-portal-detail", args=[row.report_id])).status_code == 409
    assert browser.get(submitted_photo_url(submitted)).status_code == 409


@pytest.mark.parametrize("state", ["idle", "logged_out", "replaced", "recipient_changed"])
def test_completion_denies_ended_or_invalid_session(submitted, mail, state):  # noqa: F811
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    _, person, _, row, _ = submitted
    if state == "idle":
        ReportPortalSession.objects.update(last_seen_at=timezone.now() - timedelta(minutes=30))
    elif state == "logged_out":
        ReportPortalSession.objects.update(logged_out_at=timezone.now())
    elif state == "replaced":
        assert issue(submitted, mail)[0].status_code == 201
    else:
        person.incident_commander_email = "changed@example.test"
        person.save(update_fields=["incident_commander_email"])
    assert browser.post(completion_url(row), {"confirm": "yes"}).status_code == 403
    assert storage.payload_path(row.payload_key).exists()
    assert not purge_events(row).exists()
    deletion.cleanup()
    if state in ("idle", "logged_out"):
        assert not ReportPortalSession.objects.exists()
        assert browser.get("/reports/").status_code == 403


@pytest.mark.parametrize("state", ["expired", "revoked"])
def test_empty_snapshot_rejects_expired_or_revoked_token(submitted, mail, state):  # noqa: F811
    _, url = issue(submitted, mail)
    row = submitted[3]
    ReportSubmission.objects.filter(pk=row.pk).update(expires_at=timezone.now())
    assert deletion.cleanup()["expired"] == 1
    if state == "revoked":
        ReportTransfer.objects.update(revoked_at=timezone.now())
    else:
        ReportTransfer.objects.update(token_expires_at=timezone.now())
    browser, _, result = browser_login(url)
    assert result.status_code == 403
    assert "report_portal" not in browser.session
    assert ReportTransfer.objects.get().consumed_at is None
