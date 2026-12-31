# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Barrier, Event, current_thread
from uuid import uuid4

import pytest
from django.contrib.sessions.models import Session
from django.db import OperationalError, connection, connections, transaction
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from lxml.html import fromstring  # type: ignore[import-untyped]

from apps.audit.models import AuditEvent
from apps.organizations.models import Department
from apps.personnel.models import Person
from apps.report_transfer import deletion, portal, storage
from apps.report_transfer.contract import TransferError
from apps.report_transfer.models import ReportPortalSession, ReportSubmission, ReportTransfer
from apps.report_transfer.portal import download_response
from apps.report_transfer.tests.fixtures import request_context  # noqa: F401
from apps.report_transfer.tests.test_portal import (  # noqa: F401
    add_submission,
    browser_login,
    issue,
    mail,
    open_link,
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
    assert b'href="/reports/">Abbrechen</a>' in confirm.content
    assert b"Incident report" in confirm.content
    (form,) = fromstring(confirm.content.decode()).xpath("//form[@action=$path]", path=path)
    assert form.method == "POST"
    (button,) = form.xpath(".//button[@type='submit' and @name='confirm' and @value='yes']")
    assert not button.xpath("ancestor-or-self::*[@hidden or @disabled]")
    assert "form" not in button.attrib or button.get("form") == form.get("id")
    assert (
        button.get("formaction", path) == path
        and button.get("formmethod", "post").lower() == "post"
    )
    assert "Bestätigen" in button.text_content()
    (token,) = form.xpath(".//input[@name='csrfmiddlewaretoken' and not(@disabled)]/@value")
    assert token
    assert confirm["Cache-Control"] == "private, no-store"
    assert confirm["Content-Security-Policy"] == (
        "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    )
    for csrf in ({}, {"csrfmiddlewaretoken": "invalid"}):
        assert browser.post(path, {"confirm": "yes", **csrf}, secure=True).status_code == 403
    assert Client().post(path, {"confirm": "yes"}).status_code == 403
    data = {"csrfmiddlewaretoken": token}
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
    assert ReportTransfer.objects.get().revoked_at is None
    assert not AuditEvent.objects.filter(action="report_transfer.revoked").exists()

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
    scanner = Client()
    confirm = open_link(scanner, fresh_url, secure=True)
    page = scanner.get(confirm, secure=True)
    assert page.status_code == 200 and page.context["token_state"] == "fresh"
    assert not ReportPortalSession.objects.filter(logged_out_at__isnull=True).exists()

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
    confirm = open_link(empty_browser, link_path, secure=True)
    page = empty_browser.get(confirm, secure=True)
    assert page.status_code == 200 and page.context["token_state"] == "used"
    assert empty_browser.post(confirm + "redeem/", secure=True).status_code == 409
    assert not ReportPortalSession.objects.filter(logged_out_at__isnull=True).exists()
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
    assert browser.get(submitted_photo_url(submitted)).status_code == 404
    assert browser.get(submitted_photo_url(submitted) + "preview/").status_code == 404
    empty = browser.post(completion_url(row), {"confirm": "yes"})
    assert empty.status_code == 200 and b"Keine Berichte vorhanden" in empty.content
    assert storage.payload_path(row.payload_key).exists() and not purge_events(row).exists()
    assert deletion.cleanup()["expired"] == 1
    assert not storage.payload_path(row.payload_key).exists()
    assert purge_events(row).get().metadata["reason"] == "retention_expiry"


@pytest.mark.parametrize("navigation", ["detail", "confirm_get", "confirm_post"])
@pytest.mark.parametrize("race", ["expired", "deletion", "revocation", "remaining"])
def test_unavailable_html_reauthorizes_snapshot(
    submitted,  # noqa: F811
    mail,  # noqa: F811
    report_key,  # noqa: F811
    monkeypatch,
    navigation,
    race,
):
    row = submitted[3]
    if race == "remaining":
        add_submission(submitted, report_key)
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    original_mark = deletion.mark_for_deletion

    def remove_availability():
        if race == "deletion":
            original_mark(row.pk, reason=deletion.RECIPIENT_COMPLETED, now=timezone.now())
        else:
            ReportSubmission.objects.filter(pk=row.pk).update(expires_at=timezone.now())
        if race == "revocation":
            ReportTransfer.objects.update(revoked_at=timezone.now())

    def unavailable(*args, **kwargs):
        raise TransferError("submission_expired", 410)

    if navigation == "confirm_post":
        # Fail after the initial authorization, like expiry while awaiting the
        # submission lock. Apply the simulated external change after rollback.
        monkeypatch.setattr(deletion, "mark_for_deletion", unavailable)
    else:
        monkeypatch.setattr(portal, "load_portal_submission", unavailable)
    original_context = portal.transfers.portal_context

    def reauthorize(request, **kwargs):
        if kwargs.get("end_if_empty"):
            remove_availability()
        return original_context(request, **kwargs)

    monkeypatch.setattr(portal.transfers, "portal_context", reauthorize)
    if navigation == "detail":
        result = browser.get(reverse("report-portal-detail", args=[row.report_id]))
    elif navigation == "confirm_get":
        result = browser.get(completion_url(row))
    else:
        result = browser.post(completion_url(row), {"confirm": "yes"})

    empty = race in ("expired", "deletion")
    assert result.status_code == (200 if empty else 403 if race == "revocation" else 410)
    assert (b"Keine Berichte vorhanden" in result.content) == empty
    assert (ReportPortalSession.objects.get().logged_out_at is not None) == empty
    assert ("report_portal" not in browser.session) == empty
    assert b"Der Bericht wurde" not in result.content
    assert storage.payload_path(row.payload_key).exists()
    assert not purge_events(row).exists()


@pytest.mark.parametrize("resource", ["", "preview/"])
def test_unavailable_resource_does_not_render_empty_or_end_session(submitted, mail, resource):  # noqa: F811
    _, link = issue(submitted, mail)
    browser, _, _ = browser_login(link)
    row = submitted[3]
    ReportSubmission.objects.filter(pk=row.pk).update(expires_at=timezone.now())
    response = browser.get(submitted_photo_url(submitted) + resource)
    assert response.status_code == 404 and b"Keine Berichte vorhanden" not in response.content
    assert ReportPortalSession.objects.get().logged_out_at is None
    assert "report_portal" in browser.session


@pytest.mark.parametrize("fault", ["unlink", "fsync", "finalize", "interrupted"])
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
        elif fault == "fsync":
            error = OSError("private diagnostic")
            patches.setattr(storage, "sync_directory", fail)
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
            assert "Die vollständige Löschung konnte noch nicht bestätigt werden.".encode() in (
                failed.content
            )
            assert b"Zur Berichts" not in failed.content
            assert "report_portal" not in browser.session
            assert ReportPortalSession.objects.get().logged_out_at is not None

    current = ReportSubmission.objects.get(pk=row.pk)
    assert current.state == "EXPIRED" and current.deletion_reason == "recipient_completed"
    assert current.payload_key == row.payload_key
    assert current.recipient_id is None and current.document_schema_version is None
    assert not current.document_digest and not current.key_version
    assert path.exists() == (fault in ("unlink", "interrupted"))
    assert browser.get(submitted_photo_url(submitted)).status_code == 403
    assert not purge_events(row).exists()
    assert deletion.cleanup()["expired"] == 1
    assert deletion.cleanup()["expired"] == 0
    assert not path.exists()
    assert purge_events(row).get().metadata["reason"] == "recipient_completed"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("first", ["completion", "purge"])
def test_spool_lock_arbitrates_completion_and_purge(submitted, mail, monkeypatch, first):  # noqa: F811
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    row = submitted[3]
    response = browser.get(submitted_photo_url(submitted))
    stream = iter(response.streaming_content)
    assert next(stream).startswith(b"\xff\xd8")
    cutoff = timezone.now()
    with transaction.atomic():
        deletion.mark_for_deletion(row.pk, reason=deletion.RECIPIENT_COMPLETED, now=cutoff)

    lock_spool_directory = storage.lock_spool_directory
    lock_taken = Event()
    other_waiting = Event()
    release_first = Event()

    @contextmanager
    def controlled_lock():
        worker = current_thread().name.split("_")[0]
        if worker != first:
            assert lock_taken.wait(10)
            other_waiting.set()
        with lock_spool_directory() as directory:
            if worker == first and not lock_taken.is_set():
                lock_taken.set()
                assert release_first.wait(10)
            yield directory

    def exhaust():
        try:
            assert list(stream) == []
        finally:
            connections.close_all()

    def purge():
        try:
            assert deletion.purge(row.pk, now=cutoff)
        finally:
            connections.close_all()

    monkeypatch.setattr(storage, "lock_spool_directory", controlled_lock)
    with (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="completion") as completions,
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="purge") as purges,
    ):
        completion = completions.submit(exhaust)
        purged = purges.submit(purge)
        try:
            assert other_waiting.wait(10)
        finally:
            release_first.set()
        completion.result(timeout=10)
        purged.result(timeout=10)
    response.close()
    download_count = int(first == "completion")
    events = AuditEvent.objects.filter(
        action="report_transfer.download_completed", target_uuid=row.submission_id
    )
    assert events.count() == download_count
    assert purge_events(row).count() == 1
    assert not list(storage.root().iterdir())
    with monkeypatch.context() as patch:
        patch.setattr(storage, "lock_spool_directory", lock_spool_directory)
        portal.complete_download(row, transfer_id=ReportTransfer.objects.get().pk)
        assert not list(storage.root().iterdir())
        assert events.count() == download_count
        current = ReportSubmission.objects.get(pk=row.pk)
        assert current.created_at == row.created_at and current.expires_at == cutoff
        horizon = row.created_at + timedelta(hours=96)
        deletion.cleanup(now=horizon - timedelta(microseconds=1))
        assert ReportSubmission.objects.filter(pk=row.pk).exists()
        deletion.cleanup(now=horizon)
        assert not ReportSubmission.objects.filter(pk=row.pk).exists()
        assert events.count() == download_count and purge_events(row).count() == 1


def test_temporary_sweep_waits_for_receipt_publication(submitted, monkeypatch):  # noqa: F811
    row = submitted[3]
    path = storage.root() / f"{row.pk}-{uuid4()}.receipt-tmp"
    published = path.with_suffix(".receipt")
    now = timezone.now()
    waiting = Event()
    lock_spool_directory = storage.lock_spool_directory

    @contextmanager
    def observe_sweep():
        waiting.set()
        with lock_spool_directory() as directory:
            yield directory

    with ThreadPoolExecutor(max_workers=1) as pool:
        with lock_spool_directory():
            path.touch()
            old = (now - timedelta(hours=2)).timestamp()
            os.utime(path, (old, old))
            monkeypatch.setattr(storage, "lock_spool_directory", observe_sweep)
            formerly_temporary = pool.submit(deletion.sweep_temporary_receipt, path, now=now)
            assert waiting.wait(10)
            path.rename(published)
        assert formerly_temporary.result(timeout=10) is False
    assert published.is_file()


@pytest.mark.django_db(transaction=True)
def test_receipt_is_durable_before_first_completion_query(submitted, mail, caplog):  # noqa: F811
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    row = submitted[3]
    response = browser.get(submitted_photo_url(submitted))
    stream = iter(response.streaming_content)
    assert next(stream).startswith(b"\xff\xd8")
    receipts = []

    def offline(*args):
        receipts.extend(storage.root().glob("*.receipt"))
        raise OperationalError("private diagnostic")

    with connection.execute_wrapper(offline):
        assert list(stream) == []
    assert len(receipts) == 1 and receipts[0].is_file()
    assert "private diagnostic" not in caplog.text
    assert deletion.cleanup()["failed"] == 0
    assert deletion.cleanup()["failed"] == 0
    assert not receipts[0].exists()
    assert (
        AuditEvent.objects.filter(
            action="report_transfer.download_completed", target_uuid=row.submission_id
        ).count()
        == 1
    )
    current = ReportSubmission.objects.get(pk=row.pk)
    assert current.created_at == row.created_at and current.expires_at == row.expires_at


@pytest.mark.parametrize("fault", ["receipt_sync", "database"])
def test_purge_keeps_pending_record_at_horizon_until_receipt_is_reconciled(
    submitted,  # noqa: F811
    mail,  # noqa: F811
    monkeypatch,
    fault,
):
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    row = submitted[3]
    stream = iter(browser.get(submitted_photo_url(submitted)).streaming_content)
    assert next(stream).startswith(b"\xff\xd8")

    def fail(*args, **kwargs):
        raise error

    error: Exception
    with monkeypatch.context() as patch:
        if fault == "receipt_sync":
            # A failed directory sync follows rename. The file may be visible
            # locally and can be reconciled if it survives the storage failure.
            error = OSError("private diagnostic")
            patch.setattr(storage, "sync_directory", fail)
        else:
            error = OperationalError("private diagnostic")
            patch.setattr(deletion, "record_download", fail)
        assert list(stream) == []
    receipts = list(storage.root().glob("*.receipt"))
    assert len(receipts) == 1
    horizon = row.created_at + timedelta(hours=96)
    with monkeypatch.context() as patch:
        error = OperationalError("private diagnostic")
        patch.setattr(deletion, "record_download", fail)
        assert deletion.cleanup(now=horizon)["failed"] > 0
    assert not storage.payload_path(row.payload_key).exists()
    assert receipts[0].exists()
    assert ReportSubmission.objects.filter(pk=row.pk).get().deletion_reason
    assert not purge_events(row).exists()
    assert deletion.cleanup(now=horizon)["expired"] == 1
    assert not ReportSubmission.objects.filter(pk=row.pk).exists()
    assert not receipts[0].exists() and purge_events(row).count() == 1
    assert (
        AuditEvent.objects.filter(
            action="report_transfer.download_completed", target_uuid=row.submission_id
        ).count()
        == 1
    )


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
    add_submission(submitted, report_key)
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    department = installation.tablet.department
    other = Person.objects.create(
        department=department,
        display_name="Other IC",
        incident_commander_eligible=True,
        email="other@example.test",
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
def test_parallel_confirmation_replay_stream_and_expiry_cleanup(
    submitted,  # noqa: F811
    mail,  # noqa: F811
    monkeypatch,
    report_key,  # noqa: F811
):
    from django.test import RequestFactory

    add_submission(submitted, report_key)
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    row = submitted[3]
    original = json.loads(storage.payload_path(row.payload_key).read_bytes())
    request = RequestFactory().get("/reports/")
    request.session = browser.session
    grant, _ = portal.transfers.portal_context(request, report_id=row.report_id)
    response = download_response(
        request, row, b"x" * 600_000, filename="test.jpg", transfer_id=grant.pk
    )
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
            assert browser.get(submitted_photo_url(submitted)).status_code == 404
            response.close()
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
        person.email = "changed@example.test"
        person.save(update_fields=["email"])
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
