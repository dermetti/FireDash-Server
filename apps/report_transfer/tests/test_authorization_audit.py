# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Issued grants retain historical scope; audit only observed server events."""

# Imported pytest fixtures intentionally share names with test arguments.
# ruff: noqa: F811

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.db import close_old_connections
from django.test import Client
from django.utils import timezone

from apps.assignments.models import TabletVehicleAssignment
from apps.audit.models import AuditEvent
from apps.organizations.models import Station, Vehicle
from apps.report_transfer import storage
from apps.report_transfer.deletion import cleanup
from apps.report_transfer.models import ReportTransfer
from apps.report_transfer.tests.fixtures import request_context  # noqa: F401
from apps.report_transfer.tests.test_portal import (  # noqa: F401
    browser_login,
    issue,
    mail,
    open_link,
    submitted,
    submitted_photo_url,
)
from apps.report_transfer.tests.test_submissions import (  # noqa: F401
    context,
    encrypt,
    package,
    post,
    report_key,
)

pytestmark = pytest.mark.django_db


def events(suffix):
    return AuditEvent.objects.filter(action="report_transfer." + suffix)


def move_tablet(installation):
    now = timezone.now()
    TabletVehicleAssignment.objects.filter(tablet=installation.tablet).update(ended_at=now)
    department = installation.tablet.department
    station = Station.objects.create(department=department, name="New station", short_code="N")
    vehicle = Vehicle.objects.create(department=department, station=station, display_name="New car")
    TabletVehicleAssignment.objects.create(
        tablet=installation.tablet,
        vehicle=vehicle,
        valid_from=now,
        created_by=department.created_by,
    )
    return station


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["expired_lease", "stale", "assignment", "station_retired"])
@pytest.mark.parametrize("already_logged_in", [False, True])
def test_issued_portal_access_survives_operational_changes(
    submitted, mail, change, already_logged_in
):
    installation, _, _, row, payload = submitted
    _, url = issue(submitted, mail)
    if already_logged_in:
        browser, _, response = browser_login(url)
        assert response.status_code == 302
    if change == "assignment":
        move_tablet(installation)
    elif change == "station_retired":
        from apps.authorization.models import DepartmentMembership
        from apps.organizations.services import retire_station, retire_vehicle

        admin = row.department.created_by
        DepartmentMembership.objects.get_or_create(
            user=admin, department=row.department, defaults={"created_by": admin}
        )
        retire_vehicle(actor=admin, vehicle=row.station.vehicles.get())
        retire_station(actor=admin, station=row.station)
    else:
        installation.authorization_valid_until = timezone.now() - timedelta(seconds=1)
        if change == "stale":
            installation.status = "STALE"
            installation.stale_at = timezone.now()
        installation.save()
    if not already_logged_in:
        browser, _, response = browser_login(url)
        assert response.status_code == 302
    root = f"/reports/{row.report_id}/"
    photo = payload["attachments"][0]["id"]
    for path in ("/reports/", root, root + "complete/", root + f"photos/{photo}/preview/"):
        assert browser.get(path).status_code == 200
    response = browser.get(root + f"photos/{photo}/")
    assert response.status_code == 200
    assert b"".join(response.streaming_content)
    response.close()
    # Only issuance continues to require today's operational authorization/scope.
    denied, _ = issue(submitted, mail)
    assert denied.status_code == (201 if change == "assignment" else 403)
    assert mail.send.call_count == (2 if change == "assignment" else 1)


def test_historical_scope_stays_bound_to_original_report(submitted, mail, report_key):  # noqa: F811
    installation, _, tablet, row, _ = submitted
    original_station = row.station_id
    _, url = issue(submitted, mail)
    new_station = move_tablet(installation)
    header = {
        "typ": "firedash-report+jwe",
        "alg": "RSA-OAEP-256",
        "enc": "A256GCM",
        "kid": "test-1",
        "package_version": 1,
        "schema_version": "transport-json-v1",
        "submission_id": str(uuid4()),
        "report_id": str(uuid4()),
        "recipient_personnel_id": str(row.recipient_id),
        "installation_id": str(installation.pk),
        "department_id": str(row.department_id),
        "station_id": str(new_station.pk),
    }
    envelope = encrypt(report_key, header, package(header))
    assert post(tablet, envelope).status_code == 201
    browser, _, response = browser_login(url)
    assert response.status_code == 302
    assert browser.get(f"/reports/{row.report_id}/").status_code == 200
    assert browser.get(f"/reports/{header['report_id']}/").status_code == 404
    row.refresh_from_db()
    assert row.station_id == original_station
    # An altered historical reference is not accepted as valid report scope.
    row.station = new_station
    row.save()
    assert browser.get(f"/reports/{row.report_id}/").status_code == 409
    assert browser.get(submitted_photo_url(submitted)).status_code == 409


@pytest.mark.parametrize("already_logged_in", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        "REVOKED",
        "REPLACED",
        "LOST",
        "RETIRED",
        "INACTIVE",
        "disabled",
        "department",
        "recipient",
        "transfer",
    ],
)
def test_explicit_security_revocations_still_block_access(
    submitted, mail, change, already_logged_in
):
    installation, person, _, row, payload = submitted
    _, url = issue(submitted, mail)
    if already_logged_in:
        browser, _, _ = browser_login(url)
    else:
        browser = Client()
        confirm = open_link(browser, url)
    if change in ("REVOKED", "REPLACED"):
        installation.status = change
        installation.save()
    elif change in ("LOST", "RETIRED", "INACTIVE", "disabled"):
        tablet = installation.tablet
        if change == "disabled":
            tablet.active = False
        else:
            tablet.status = change
        tablet.save()
    elif change == "department":
        row.department.status = "DEACTIVATED"
        row.department.save()
    elif change == "recipient":
        person.incident_commander_eligible = False
        person.save()
    else:
        ReportTransfer.objects.update(revoked_at=timezone.now())
    if not already_logged_in:
        assert browser.post(confirm + "redeem/").status_code == 403
        assert events("login_succeeded").count() == 0
    else:
        root = f"/reports/{row.report_id}/"
        photo = payload["attachments"][0]["id"]
        for path in (
            "/reports/",
            root,
            root + "complete/",
            root + f"photos/{photo}/",
            root + f"photos/{photo}/preview/",
        ):
            assert browser.get(path).status_code in (403, 404)
    assert events("download_completed").count() == 0


@pytest.mark.django_db(transaction=True)
def test_observed_lifecycle_audit_and_safe_metadata(submitted, mail):
    installation, person, tablet, row, envelope = submitted
    accepted = events("submission_accepted").get()
    assert accepted.actor_installation_uuid == installation.installation_uuid
    assert accepted.target_uuid == row.submission_id
    request_id = uuid4()
    first, url = issue(submitted, mail, request_id=request_id)
    assert first.status_code == 201
    assert issue(submitted, mail, request_id=request_id)[0].status_code == 200
    assert events("created").count() == events("link_issued").count() == 1
    assert events("link_issued").get().metadata == {"result": "SENT", "code": "delivered"}
    assert events("created").get().actor_installation_uuid == installation.installation_uuid
    browser, path, response = browser_login(url)
    assert response.status_code == 302
    assert events("login_succeeded").count() == 1
    other = Client()
    path = open_link(other, path)
    assert other.post(path + "redeem/").status_code == 409
    assert events("login_failed").get().metadata == {"code": "access_used"}
    root = f"/reports/{row.report_id}/"
    photo = envelope["attachments"][0]["id"]
    assert browser.get(root).status_code == 200
    assert browser.get(root + f"photos/{photo}/preview/").status_code == 200
    assert events("download_completed").count() == 0
    response = browser.get(root + f"photos/{photo}/")
    assert events("download_completed").count() == 0
    assert b"".join(response.streaming_content)
    response.close()
    event = events("download_completed").get(metadata__file_type="jpeg")
    assert event.metadata["transfer_id"] == first.json()["transfer_id"]
    assert event.actor_user_id is None and event.actor_installation_uuid is None
    assert other.post(path + "revoke/", {"confirm": "yes"}).status_code == 302
    assert events("revoked").get().metadata["source"] == "consumed_token"
    assert browser.get(root + "complete/").status_code == 403
    assert issue(submitted, mail)[0].status_code == 201
    row.expires_at = timezone.now() - timedelta(seconds=1)
    row.save()
    assert cleanup()["expired"] == 1
    assert cleanup()["expired"] == 0
    assert events("content_purged").count() == 1
    # Explicit allowlist prevents content/identities/credentials entering metadata.
    allowed = {
        "report_id",
        "installation_id",
        "accepted_at",
        "issued_at",
        "reason",
        "result",
        "code",
        "consumed_at",
        "source",
        "revoked_at",
        "file_type",
        "transfer_id",
        "download_id",
        "completed_at",
    }
    for event in AuditEvent.objects.filter(action__startswith="report_transfer."):
        assert set(event.metadata) <= allowed
        assert event.actor_user_id is None
        assert not event.source_ip and not event.user_agent
        serialized = json.dumps(event.metadata)
        for secret in (
            person.email,
            person.display_name,
            url.split("/")[-2],
            ReportTransfer.objects.get(pk=first.json()["transfer_id"]).token_digest,
            row.payload_digest,
            envelope["report"]["data"],
            envelope["attachments"][0]["data"],
            browser.session.session_key,
        ):
            assert secret not in serialized


@pytest.mark.parametrize("source", ["tablet", "portal", "replacement"])
def test_revocation_audit_source_and_idempotency(submitted, mail, source):
    _, url = issue(submitted, mail)
    transfer = ReportTransfer.objects.get()
    if source == "tablet":
        for _ in range(2):
            response = submitted[2].post(f"/api/v1/tablet/report-transfers/{transfer.pk}/revoke")
            assert response.status_code == 200
    elif source == "portal":
        browser, _, _ = browser_login(url)
        assert browser.post("/reports/logout/").status_code == 302
    else:
        assert issue(submitted, mail)[0].status_code == 201
    event = events("revoked").get()
    assert event.target_uuid == transfer.pk and event.metadata["source"] == source
    assert (event.actor_installation_uuid is not None) == (source != "portal")


def test_failed_login_audit_is_bounded_and_unknown_tokens_not_retained(submitted, mail):
    _, url = issue(submitted, mail)
    path = url.removeprefix("https://firedash.test")
    client = Client()
    path = open_link(client, path)
    ReportTransfer.objects.update(token_expires_at=timezone.now())
    for _ in range(5):
        assert client.post(path + "redeem/").status_code == 403
        assert client.post("/reports/access/" + "a" * 43 + "/redeem/").status_code == 403
    assert events("login_failed").filter(target_uuid__isnull=False).count() == 1
    unknown = events("login_failed").get(target_uuid__isnull=True)
    assert unknown.metadata == {"code": "unidentified_token"}
    assert unknown.actor_user_id is None and not unknown.user_agent and not unknown.source_ip
    assert events("login_succeeded").count() == 0


def test_failed_mail_and_replay_never_audit_success(submitted, mail):
    mail.send.side_effect = RuntimeError("untrusted provider data")
    request_id = uuid4()
    response, _ = issue(submitted, mail, request_id=request_id)
    assert response.json()["status"] == "UNKNOWN"
    issue(submitted, mail, request_id=request_id)
    event = events("link_issued").get()
    assert event.metadata == {"result": "UNKNOWN", "code": "delivery_indeterminate"}
    assert events("login_succeeded").count() == 0


@pytest.mark.django_db(transaction=True)
def test_unknown_token_audit_is_bounded_across_parallel_requests(monkeypatch):
    barrier = Barrier(3)

    def worker():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return Client().post("/reports/access/" + "a" * 43 + "/redeem/").status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(pool.map(lambda _: worker(), range(3))) == [403, 403, 403]
    assert events("login_failed").count() == 1
    future = timezone.now() + timedelta(seconds=61)
    monkeypatch.setattr("apps.report_transfer.transfers.timezone.now", lambda: future)
    assert Client().post("/reports/access/invalid/redeem/").status_code == 403
    assert events("login_failed").count() == 2


def test_submission_audit_only_on_first_acceptance_and_not_on_failure(submitted):
    row, tablet = submitted[3], submitted[2]
    envelope = json.loads(storage.payload_path(row.payload_key).read_bytes())
    assert post(tablet, envelope).status_code == 200
    assert post(tablet, {}).status_code == 400
    assert events("submission_accepted").count() == 1


def test_submission_audit_rolls_back_with_failed_acceptance(context, report_key, monkeypatch):
    from apps.report_transfer import services

    _, _, tablet, header = context
    record = services.record_event

    def interrupted_audit(**kwargs):
        record(**kwargs)
        raise OSError("interrupted transaction")

    monkeypatch.setattr(services, "record_event", interrupted_audit)
    assert post(tablet, encrypt(report_key, header, package(header))).status_code == 503
    assert events("submission_accepted").count() == 0
    assert not list(storage.root().glob("*.jwe"))


@pytest.mark.django_db(transaction=True)
def test_interrupted_and_failed_actions_have_no_success_audit(submitted, mail, monkeypatch):
    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    row = submitted[3]
    response = browser.get(submitted_photo_url(submitted))
    assert next(iter(response.streaming_content)).startswith(b"\xff\xd8")
    response.close()
    assert events("download_completed").count() == 0
    row.expires_at = timezone.now() - timedelta(seconds=1)
    row.save()
    real_remove = storage.remove_payload
    monkeypatch.setattr(storage, "remove_payload", Mock(side_effect=OSError("private failure")))
    assert cleanup()["failed"] == 1
    assert events("content_purged").count() == 0
    monkeypatch.setattr(storage, "remove_payload", real_remove)
    assert cleanup()["expired"] == 1
    assert events("content_purged").count() == 1


@pytest.mark.django_db(transaction=True)
def test_download_audit_recovery_is_exactly_once(submitted, mail, monkeypatch):
    from apps.report_transfer import deletion

    _, url = issue(submitted, mail)
    browser, _, _ = browser_login(url)
    real_record = deletion.record_download
    monkeypatch.setattr(deletion, "record_download", Mock(side_effect=OSError()))
    response = browser.get(submitted_photo_url(submitted))
    assert b"".join(response.streaming_content)
    response.close()
    receipt = next(storage.root().glob("*.receipt"))
    original = receipt.read_bytes()
    assert events("download_completed").count() == 0
    monkeypatch.setattr(deletion, "record_download", real_record)
    assert cleanup()["failed"] == 0
    assert events("download_completed").get().metadata["file_type"] == "jpeg"
    receipt.write_bytes(original)  # committed completion, interrupted receipt removal
    assert cleanup()["failed"] == 0
    assert events("download_completed").count() == 1


def test_generation_retention_is_measured_from_issue_time(submitted, mail):
    from django.test import override_settings

    from apps.report_transfer.deletion import cleanup_transfer_generations
    from apps.report_transfer.models import ReportPortalSession, ReportSubmission

    request_id = uuid4()
    _, url = issue(submitted, mail, request_id=request_id)
    browser, _, response = browser_login(url)
    assert response.status_code == 302
    generation = ReportTransfer.objects.get()
    horizon = generation.issued_at + timedelta(hours=96)
    assert cleanup_transfer_generations(horizon - timedelta(microseconds=1)) == 0
    ReportTransfer.objects.update(
        issued_at=timezone.now() - timedelta(hours=96),
        token_expires_at=timezone.now() + timedelta(minutes=10),
    )
    assert browser.get("/reports/").status_code == 403
    assert ReportPortalSession.objects.filter(transfer=generation).exists()
    assert cleanup_transfer_generations(timezone.now()) == 1
    assert not ReportPortalSession.objects.filter(transfer=generation).exists()
    assert ReportSubmission.objects.filter(pk=submitted[3].pk, state="READY").exists()
    with override_settings(REPORT_TRANSFER_MAILS_PER_MINUTE=1):
        fresh, _ = issue(submitted, mail, request_id=request_id)
    assert fresh.status_code == 201
    assert fresh.json()["transfer_id"] != str(generation.pk)
    assert mail.send.call_count == 2


def test_recovery_revokes_access_and_keeps_report_replay_without_receipts(submitted, mail):
    from django.contrib.sessions.models import Session

    from apps.privacy.management.commands.prepare_firedash_recovery import (
        invalidate_restored_credentials,
    )
    from apps.report_transfer.models import ReportPortalSession
    from apps.report_transfer.services import _submission_replay, result

    installation, person, _, row, _ = submitted
    request_id = uuid4()
    _, url = issue(submitted, mail, request_id=request_id)
    browser, _, _ = browser_login(url)
    mock_delivery = ReportTransfer.objects.get()
    ReportTransfer.objects.filter(pk=mock_delivery.pk).update(mail_state="PROCESSING")
    for _ in range(2):
        invalidate_restored_credentials()
        row.refresh_from_db()
        mock_delivery.refresh_from_db()
        assert row.state == "EXPIRED" and row.payload_key == "" and row.deletion_reason == ""
        assert mock_delivery.revoked_at is not None
        assert mock_delivery.mail_state == "UNKNOWN"
        assert not ReportPortalSession.objects.exists() and not Session.objects.exists()
    assert browser.get("/reports/").status_code == 403
    replay = _submission_replay(
        installation,
        {"submission_id": str(row.submission_id), "report_id": str(row.report_id)},
        row.payload_digest,
    )
    assert result(replay)["state"] == "EXPIRED"
    same, _ = issue(submitted, mail, request_id=request_id, recipient_id=person.pk)
    assert same.status_code == 200 and same.json()["status"] == "REVOKED"
    assert mail.send.call_count == 1
    assert not events("content_purged").exists()
    assert not events("download_completed").exists()


def test_report_expiry_releases_minimal_removed_personnel(context):
    from apps.personnel.models import Person

    installation, _, _, _ = context
    person = Person.objects.create(
        department=installation.tablet.department,
        lifecycle_status=Person.LifecycleStatus.REMOVED,
        active=False,
    )
    now = timezone.now()
    ReportTransfer.objects.create(
        installation=installation,
        recipient=person,
        transfer_request_id=uuid4(),
        request_digest="a" * 64,
        recipient_email_digest="b" * 64,
        token_digest="c" * 64,
        issued_at=now - timedelta(hours=96),
        token_expires_at=now - timedelta(hours=95),
    )
    assert cleanup() == {
        "expired": 0,
        "orphans": 0,
        "failed": 0,
        "transfers": 1,
        "removed_personnel": 1,
    }
    assert not Person.objects.filter(pk=person.pk).exists()
