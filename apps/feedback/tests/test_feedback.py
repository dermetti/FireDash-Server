# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import json
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import Client
from django.utils import timezone

from apps.application_secrets.crypto import generate_application_secret_keyring
from apps.authorization.models import DepartmentMembership, SystemRole
from apps.feedback import maintenance, worker
from apps.feedback.models import (
    FeedbackNotification,
    FeedbackPolicy,
    FeedbackReplay,
    FeedbackTicket,
)
from apps.feedback.services import read
from apps.report_transfer.tests.fixtures import request_context  # noqa: F401
from apps.report_transfer.tests.test_submissions import (  # noqa: F401
    content,
    context,
    encrypt,
    package,
    report_key,
    write_public_credential,
)


def setup_client(context, settings, tmp_path, count):  # noqa: F811
    installation, _, client, h = context
    dep = installation.tablet.department
    user = dep.created_by
    DepartmentMembership.objects.create(user=user, department=dep, created_by=user)
    settings.FEEDBACK_KEYRING_PATH = settings.REPORT_TRANSFER_KEYRING_PATH
    settings.FEEDBACK_PUBLIC_KEY_PATH = settings.REPORT_TRANSFER_PUBLIC_KEY_PATH
    settings.REPORT_TRANSFER_PUBLIC_KEY_PATH = tmp_path / "other"
    other = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    write_public_credential(settings.REPORT_TRANSFER_PUBLIC_KEY_PATH, h["kid"], other)
    settings.FEEDBACK_ACTIVE_KEY = h["kid"]
    settings.APPLICATION_SECRET_KEK_VERSION = "1"
    settings.APPLICATION_SECRET_KEK_CREDENTIAL_PATH = tmp_path / "ring"
    settings.APPLICATION_SECRET_KEK_CREDENTIAL_PATH.write_bytes(
        generate_application_secret_keyring()
    )
    h.pop("recipient_personnel_id")
    h.update(typ="firedash-feedback+jwe", submitted_at=timezone.now().isoformat())
    doc = json.loads(Path(__file__).parent.parent.joinpath("document.json").read_bytes())
    doc["report_id"] = h["report_id"]
    images = [package(h)["attachments"][0] for _ in range(count)]
    ids = [x["id"] for x in images]
    if count:
        doc["attachments"] = [
            dict(id=i, title=f"Bild {n}", caption="") for n, i in enumerate(ids, 1)
        ]
        doc["sections"][0]["blocks"].append(
            dict(key="images", kind="attachment_refs", attachment_ids=ids)
        )
    body = dict(
        report=dict(**content(json.dumps(doc).encode()), attachment_ids=ids), attachments=images
    )
    url = "/api/v1/tablet/feedback-submissions"

    def send(data):
        return client.post(url, json.dumps(data), content_type="application/json")

    return client, h, dep, user, body, ids, url, send, other


@pytest.mark.parametrize("count", [0, 3])
def test_feedback(context, report_key, settings, tmp_path, count):  # noqa: F811
    client, h, dep, user, body, ids, url, send, other = setup_client(
        context, settings, tmp_path, count
    )
    envelope = encrypt(report_key, h, body)
    assert Client().post(
        url, json.dumps(envelope), content_type="application/json"
    ).status_code in (401, 403)
    assert send(encrypt(other, h, body)).status_code == 400
    assert send(encrypt(report_key, {**h, "typ": "firedash-report+jwe"}, body)).status_code == 400
    assert send(encrypt(report_key, {**h, "station_id": str(uuid4())}, body)).status_code == 403
    assert (
        send(encrypt(report_key, {**h, "submitted_at": "2020-01-01T00:00:00Z"}, body)).status_code
        == 400
    )
    assert send(envelope).status_code == 201
    maintenance.verify()
    path = settings.APPLICATION_SECRET_KEK_CREDENTIAL_PATH
    ring = json.loads(path.read_bytes())
    ring["keys"].update(
        json.loads(generate_application_secret_keyring(initial_version="2"))["keys"]
    )
    path.write_text(json.dumps(ring))
    settings.APPLICATION_SECRET_KEK_VERSION = "2"
    assert maintenance.rotate() == 2
    maintenance.verify()
    policy = FeedbackPolicy.objects.get()
    FeedbackPolicy.objects.update(used=2**30)
    assert send(envelope).status_code == 200
    assert send(encrypt(report_key, {**h, "submission_id": str(uuid4())}, body)).status_code == 409
    policy.save()
    t = FeedbackTicket.objects.get()
    assert read(t, "subject") == b"Plan"
    assert send(envelope).status_code == 200
    assert send(encrypt(report_key, h, body)).status_code == 409
    assert FeedbackNotification.objects.count() == 1
    status = url + "/" + h["submission_id"] + "/status"
    assert client.get(status).json()["ticket_id"] == str(t.pk)
    client.force_login(user)
    detail = f"/departments/{dep.pk}/feedback/{t.pk}/"
    assert client.get(detail).status_code == 200
    assert client.post(detail, dict(action="claim", version=1)).status_code == 302
    assert client.post(detail, dict(action="claim", version=1)).status_code == 409
    if ids:
        assert client.get(detail + ids[0] + "/").status_code == 200
    role = SystemRole.objects.create(user=user, created_by=user)
    t.refresh_from_db()
    assert t.status == "OPEN" and t.version == 3
    assert FeedbackNotification.objects.get().state == "suppressed"
    assert client.get(detail).status_code in (403, 404)
    if ids:
        assert client.get(detail + ids[0] + "/").status_code in (403, 404)
    role.delete()
    assert client.post(detail, dict(action="close", version=3, note="intern")).status_code == 302
    assert client.post(detail, dict(action="reopen", version=4)).status_code == 302
    t.refresh_from_db()
    assert not t.note and not t.closed
    if count:
        assert client.post(detail, dict(action="close", version=5)).status_code == 302
        FeedbackTicket.objects.update(closed=timezone.now() - timedelta(days=2))
        page = f"/departments/{dep.pk}/feedback/"
        assert client.post(page, dict(days=1)).status_code == 405
        page = f"/departments/{dep.pk}/settings/feedback/"
        preview = client.post(page, dict(days=1))
        assert preview.status_code == 200 and preview.context["due"] == 1
        assert client.post(page, dict(days=1, confirm=preview.context["token"])).status_code == 302
        worker.cleanup()
    else:
        FeedbackNotification.objects.update(state="running")
        worker.takeover()
        assert FeedbackNotification.objects.get().state == "retired"
        assert (
            client.post(detail, dict(action="delete", version=5, confirm=t.pk)).status_code == 302
        )
    assert not FeedbackTicket.objects.exists()
    assert FeedbackPolicy.objects.get().used == 0
    assert send(envelope).json() == {"status": "accepted"}
    FeedbackReplay.objects.update(expires=timezone.now())
    worker.cleanup()
    assert client.get(status).status_code == 404
    SystemRole.objects.create(user=user, created_by=user)
    assert client.get(f"/departments/{dep.pk}/feedback/").status_code in (403, 404)


def test_vector():
    from apps.report_transfer.contract import canonical, validate_package

    raw = Path(__file__).parent.parent.joinpath("document.json").read_bytes()
    vector = json.loads(Path(__file__).parent.parent.joinpath("vector.json").read_bytes())
    doc, _, digest = validate_package(canonical(vector["package"]), json.loads(raw), feedback=True)
    assert canonical(doc) == raw and digest == vector["document_digest"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("conflict", ["conflict", "quota", ""])
def test_concurrent(context, report_key, settings, tmp_path, conflict):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    client, h, dep, _, body, _, url, _, _ = setup_client(context, settings, tmp_path, 0)
    envelope = encrypt(report_key, h, body)
    if conflict == "quota":
        from apps.feedback.services import seal

        probe = FeedbackTicket(department=dep)
        size = len(seal(probe, "subject", "Plan")) + len(seal(probe, "payload", json.dumps(body)))
        FeedbackPolicy.objects.create(department=dep, used=2**30 - size)
        h["submission_id"] = str(uuid4())
    barrier = Barrier(2)

    def run(data):
        try:
            barrier.wait(timeout=10)
            return (
                Client(**client.defaults)
                .post(url, json.dumps(data), content_type="application/json")
                .status_code
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = pool.map(run, [envelope, encrypt(report_key, h, body) if conflict else envelope])
        assert sorted(codes) == ([201, 409] if conflict else [200, 201])
    assert FeedbackTicket.objects.count() == FeedbackNotification.objects.count() == 1


@pytest.mark.parametrize("transient", [True, False])
def test_mail(context, report_key, settings, tmp_path, monkeypatch, transient, caplog):  # noqa: F811
    from types import SimpleNamespace

    from apps.outbound_mail.addresses import recipient_to_mail_address
    from apps.outbound_mail.models import DepartmentRecipientDomain, DepartmentRecipientPolicy

    _, h, _, _, body, _, _, send, _ = setup_client(context, settings, tmp_path, 0)
    assert send(encrypt(report_key, h, body)).status_code == 201
    policy = DepartmentRecipientPolicy.objects.create(
        department=context[0].tablet.department, restriction_enabled=True
    )
    DepartmentRecipientDomain.objects.create(policy=policy, domain="unrelated.test")
    calls = []

    def deliver(message):
        calls.append(message)
        if transient:
            raise worker.TransientRejectionError()
        raise TimeoutError("sensitive details")

    provider = SimpleNamespace(
        sender_identity=recipient_to_mail_address("sender@example.test"), send=deliver
    )
    monkeypatch.setattr(
        worker,
        "resolve_department_mail_provider",
        lambda **kw: SimpleNamespace(is_usable=True, provider=provider),
    )
    for _ in range(4):
        FeedbackNotification.objects.update(due=timezone.now())
        worker.deliver()
    if not transient:
        assert "Unexpected feedback" in caplog.text and "sensitive details" not in caplog.text
    assert len(calls) == (3 if transient else 1)
    assert all(
        "Plan" not in msg.body
        and msg.body in msg.html_body
        and "<a " not in msg.html_body
        and msg.sender == provider.sender_identity
        and msg.subject == "FireDash – Feedback – Neue Rückmeldung"
        for msg in calls
    )
    assert FeedbackNotification.objects.get().state == ("failed" if transient else "uncertain")


def test_metadata_roles_and_scope(context, report_key, settings, tmp_path, caplog):  # noqa: F811
    from apps.accounts.models import User
    from apps.audit.models import AuditEvent
    from apps.organizations.models import Department
    from apps.report_transfer.contract import decode
    from apps.tablets.models import Tablet

    client, h, dep, user, body, ids, url, send, _ = setup_client(context, settings, tmp_path, 1)
    image = body["attachments"][0]
    raw = decode(image["data"])
    image.update(content(raw[:2] + b"\xff\xfe\x00\x08hidden" + raw[2:]))
    assert send(encrypt(report_key, h, body)).status_code == 400
    image.update(content(raw))
    assert send({"protected": "bad"}).status_code == 400
    assert send(encrypt(report_key, h, body)).status_code == 201
    t = FeedbackTicket.objects.get()
    assert "Plan fehlt" not in caplog.text
    assert "Plan" not in str(
        list(AuditEvent.objects.filter(action__startswith="feedback.").values("metadata"))
    )
    other = User.objects.create_user(email="outside@example.test", display_name="Outside")
    foreign = Department.objects.create(name="Outside", short_code="OUT", created_by=other)
    DepartmentMembership.objects.create(user=other, department=foreign, created_by=other)
    from apps.authorization.models import StationAdminAssignment

    station_user = User.objects.create_user(email="station@example.test", display_name="Station")
    StationAdminAssignment.objects.create(
        user=station_user, station_id=t.station_id, created_by=user
    )
    settings_url = f"/departments/{dep.pk}/settings/feedback/"
    for outsider in (station_user, other):
        client.force_login(outsider)
        assert client.get(settings_url).status_code == 403
        assert client.post(settings_url, {"days": 60}).status_code == 403
    client.force_login(station_user)
    assert client.get(f"/departments/{dep.pk}/feedback/").status_code == 403
    client.force_login(other)
    detail = f"/departments/{dep.pk}/feedback/{t.pk}/"
    assert client.get(detail).status_code == 403
    assert client.get(detail + ids[0] + "/").status_code == 403
    assert client.post(detail, dict(action="claim", version=1)).status_code == 403
    assert client.get(f"/departments/{foreign.pk}/feedback/{t.pk}/").status_code == 404
    role = SystemRole.objects.create(user=other)
    foreign_settings = f"/departments/{foreign.pk}/settings/feedback/"
    assert client.get(foreign_settings).status_code == 404
    assert client.post(foreign_settings, {"days": 60}).status_code == 404
    role.active = False
    role.save()
    other.is_superuser = True
    other.save()
    assert client.get(f"/departments/{foreign.pk}/feedback/").status_code == 404
    assert (
        client.post(f"/departments/{foreign.pk}/settings/feedback/", {"days": 60}).status_code
        == 404
    )
    client.force_login(user)
    assert client.post(detail, dict(action="assign", version=1, user=other.pk)).status_code == 404
    assert client.post(detail, dict(action="delete", version=1)).status_code == 400
    membership = DepartmentMembership.objects.get(user=user)
    membership.status = "SUSPENDED"
    membership.save()
    assert client.get(detail).status_code == 403
    assert FeedbackNotification.objects.get().state == "suppressed"
    Tablet.objects.filter(pk=context[0].tablet_id).update(status="INACTIVE")
    assert client.get(url + "/" + h["submission_id"] + "/status").status_code == 403


def test_accounting(context, report_key, settings, tmp_path):  # noqa: F811
    _, h, _, _, body, _, _, send, _ = setup_client(context, settings, tmp_path, 0)
    assert send(encrypt(report_key, h, body)).status_code == 201
    FeedbackPolicy.objects.update(used=0)
    with pytest.raises(maintenance.s.c.TransferError):
        maintenance.verify()
    assert FeedbackPolicy.objects.get().used == 0
    FeedbackPolicy.objects.all().delete()
    with pytest.raises(maintenance.s.c.TransferError):
        maintenance.verify()
    assert not FeedbackPolicy.objects.exists()
    with pytest.raises(worker.CommandError):
        worker.takeover()


def test_large_rotation(context, report_key, settings, tmp_path):  # noqa: F811
    import io
    from random import Random

    from PIL import Image

    _, h, _, _, body, _, _, send, _ = setup_client(context, settings, tmp_path, 1)
    stream = io.BytesIO()
    image = Image.frombytes("RGB", (1280, 1280), Random(1).randbytes(1280 * 1280 * 3))
    image.save(stream, format="JPEG", quality=90)
    assert 2**20 < stream.tell() < 2**21
    body["attachments"][0].update(content(stream.getvalue()))
    for _ in range(2):
        h["submission_id"] = str(uuid4())
        assert send(encrypt(report_key, h, body)).status_code == 201
    assert list(maintenance.versions()) == ["1"] * 4
    path = settings.APPLICATION_SECRET_KEK_CREDENTIAL_PATH
    ring = json.loads(path.read_bytes())
    ring["keys"].update(
        json.loads(generate_application_secret_keyring(initial_version="2"))["keys"]
    )
    path.write_text(json.dumps(ring))
    settings.APPLICATION_SECRET_KEK_VERSION = "2"
    assert maintenance.rotate() == 4
    assert list(maintenance.versions()) == ["2"] * 4
    maintenance.verify()


@pytest.mark.django_db(transaction=True)
def test_interrupted_claim(context, report_key, settings, tmp_path, monkeypatch, caplog):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor

    from django.core.management import call_command
    from django.db import connections

    _, h, _, _, body, _, _, send, _ = setup_client(context, settings, tmp_path, 0)
    assert send(encrypt(report_key, h, body)).status_code == 201

    def competitor():
        try:
            return worker.deliver()
        finally:
            connections.close_all()

    def interrupt(**kwargs):
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(competitor).result(timeout=5) is False
        raise KeyboardInterrupt

    monkeypatch.setattr(worker, "resolve_department_mail_provider", interrupt)
    with pytest.raises(KeyboardInterrupt):
        worker.deliver()
    assert FeedbackNotification.objects.get().state == "running"
    call_command("process_feedback")
    job = FeedbackNotification.objects.get()
    assert (job.state, job.error, job.attempts) == ("uncertain", "interrupted", 1)
    assert "Interrupted feedback" in caplog.text


def test_cleanup_fairness_and_failure(context, monkeypatch, caplog):  # noqa: F811
    from apps.organizations.models import Department

    dep = context[0].tablet.department
    other = Department.objects.create(name="Other", short_code="OTH", created_by=dep.created_by)
    for department, days in [(dep, 50), (dep, 49), (other, 31)]:
        FeedbackTicket.objects.create(
            department=department,
            station_id=uuid4(),
            installation_id=uuid4(),
            status="CLOSED",
            closed=timezone.now() - timedelta(days=days),
            size=1,
            count=0,
            subject="example",
        )
    FeedbackPolicy.objects.create(department=dep, used=2)
    FeedbackPolicy.objects.create(department=other, used=1)
    oldest = FeedbackTicket.objects.earliest("closed")
    remove = worker.s.remove

    def fail_one(policy, ticket, event):
        broken = ticket.pk == oldest.pk
        remove(policy, ticket, event)
        if broken:
            raise ValueError("sensitive details")

    monkeypatch.setattr(worker.s, "remove", fail_one)
    # First round must reach both departments even with older rows in one.
    with pytest.raises(worker.CommandError):
        worker.cleanup(limit=2, recovery=True)
    assert not FeedbackTicket.objects.filter(department=other).exists()
    assert FeedbackPolicy.objects.get(pk=dep.pk).used == 2
    with pytest.raises(worker.CommandError):
        worker.takeover()
    assert FeedbackTicket.objects.get().pk == oldest.pk
    assert "retention failed" in caplog.text and "sensitive details" not in caplog.text
    monkeypatch.setattr(worker.s, "remove", remove)
    with monkeypatch.context() as stalled:
        stalled.setattr(worker, "_expire", lambda *args: False)
        with pytest.raises(worker.CommandError):
            worker.takeover()
    worker.takeover()
    assert not FeedbackTicket.objects.exists()


def test_cleanup_rotates_past_failed_batch(context, monkeypatch):  # noqa: F811
    dep = context[0].tablet.department
    FeedbackPolicy.objects.create(department=dep, used=3)
    now = timezone.now()
    # Select the second of two remaining slots on this timer tick.
    if int(now.timestamp() // 300) % 2 == 0:
        now += timedelta(minutes=5)
    monkeypatch.setattr(timezone, "now", lambda: now)
    for days in (50, 49, 48):
        FeedbackTicket.objects.create(
            department=dep,
            station_id=uuid4(),
            installation_id=uuid4(),
            status="CLOSED",
            closed=now - timedelta(days=days),
            count=0,
            size=1,
            subject="example",
        )
    newest = FeedbackTicket.objects.latest("closed")
    remove = worker.s.remove

    def fail_first_two(policy, ticket, event):
        if ticket.pk != newest.pk:
            raise ValueError
        remove(policy, ticket, event)

    monkeypatch.setattr(worker.s, "remove", fail_first_two)
    with pytest.raises(worker.CommandError):
        worker.cleanup(limit=2)
    assert not FeedbackTicket.objects.filter(pk=newest.pk).exists()
    assert FeedbackPolicy.objects.get().used == 2


def test_ticket_pages(context, report_key, settings, tmp_path):  # noqa: F811
    client, h, dep, user, body, ids, _, send, _ = setup_client(context, settings, tmp_path, 3)
    client.force_login(user)
    url = f"/departments/{dep.pk}/feedback/"
    empty = client.get(url).content.decode()
    assert '<h1 class="mb-1">Feedback / Tickets</h1>' in empty
    assert "Noch keine Rückmeldungen vorhanden." in empty and "<table" not in empty
    assert 'hx-history="false"' in empty and "document.css" not in empty
    settings_url = f"/departments/{dep.pk}/settings/feedback/"
    assert settings_url in empty and 'name="days"' not in empty
    assert empty.index("nach 30 Tagen") < empty.index("ticket-filter")
    form = client.get(settings_url).content.decode()
    assert 'min="1" max="365"' in form and 'value="30"' in form
    assert send(encrypt(report_key, h, body)).status_code == 201
    ticket = FeedbackTicket.objects.get()
    detail = f"{url}{ticket.pk}/"
    FeedbackTicket.objects.update(received=timezone.now() - timedelta(days=91))
    policy = FeedbackPolicy.objects.get()
    FeedbackPolicy.objects.update(used=2**30)
    overview = client.get(url).content.decode()
    assert "Bitte prüfen" in overview and "Speicher voll" in overview
    assert 'aria-valuenow="100"' in overview and "1,0 GiB von 1 GiB" in overview
    policy.save()
    filtered = client.get(url, {"status": "CLOSED"}).content.decode()
    assert "Keine Tickets mit diesem Status gefunden." in filtered and "<table" not in filtered
    assert 'value="CLOSED" selected' in filtered
    page = client.get(detail).content.decode()
    assert f'href="{url}"' in page and '<h1 class="mb-1">Plan</h1>' in page
    assert 'text-bg-warning">Offen' in page and "Plan fehlt." in page
    assert "Bitte prüfen" in page
    assert "Übernehmen" in page and "Zuweisen" in page and "Freigeben" not in page
    assert 'value="reopen"' not in page and 'value="close"' in page
    assert f'id="confirm" value="{ticket.pk}" required' in page
    for image in ids:
        assert f"{detail}{image}/?download=1" in page
    for action, error in (("delete", "bestätigen"), ("assign", "auswählen"), ("close", "2.000")):
        invalid = client.post(detail, dict(action=action, version=1, note="x" * 2001))
        assert invalid.status_code == 400 and error in invalid.content.decode()
    claimed = client.post(detail, dict(action="claim", version=1), follow=True).content.decode()
    assert "Ticket aktualisiert." in claimed and "Freigeben" in claimed
    assert "Bearbeiter ändern" in claimed and f'value="{user.pk}" selected' in claimed
    assert 'value="claim"' not in claimed and "In Bearbeitung" in claimed
    conflict = client.post(detail, dict(action="close", version=1))
    assert conflict.status_code == 409 and "inzwischen geändert" in conflict.content.decode()
    closed = client.post(detail, dict(action="close", version=2, note="Erledigt"), follow=True)
    page = closed.content.decode()
    assert 'text-bg-success">Geschlossen' in page and "Erledigt" in page
    assert "Wiedereröffnen" in page and 'value="assign"' not in page and 'value="close"' not in page
    url = settings_url
    assert client.post(url, dict(days=366)).status_code == 400
    assert client.post(url, dict(days=5, confirm="invalid")).status_code == 200
    preview = client.post(url, dict(days=5)).content.decode()
    assert "Verkürzung bestätigen" in preview and "Abbrechen" in preview
    assert FeedbackPolicy.objects.get().days == 30
    assert client.post(settings_url, {"days": 42}).status_code == 302
    assert b"nach 42 Tagen" in client.get(f"/departments/{dep.pk}/feedback/").content
    assert client.post(f"/departments/{dep.pk}/feedback/", {"days": 60}).status_code == 405
    assert FeedbackPolicy.objects.get().days == 42


def test_ticket_list_queries(context, report_key, settings, tmp_path):  # noqa: F811
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.feedback.services import seal

    client, h, dep, user, body, _, _, send, _ = setup_client(context, settings, tmp_path, 0)
    assert send(encrypt(report_key, h, body)).status_code == 201
    client.force_login(user)
    url = f"/departments/{dep.pk}/feedback/"
    ticket = FeedbackTicket.objects.get()
    FeedbackNotification.objects.all().delete()
    with CaptureQueriesContext(connection) as single:
        assert client.get(url).status_code == 200
    for i in range(26):
        row = FeedbackTicket(
            department=dep,
            station_id=ticket.station_id,
            installation_id=ticket.installation_id,
            count=0,
            size=0,
            status="IN_PROGRESS",
            assignee=user,
        )
        row.subject = seal(row, "subject", f"Test {i}")
        row.save()
    with CaptureQueriesContext(connection) as many:
        response = client.get(url, {"status": "IN_PROGRESS"})
    assert len(many) <= len(single) + 1
    assert not any("feedback_feedbackpayload" in query["sql"] for query in many)
    page = response.content.decode()
    assert "1–25 von 26 Tickets" in page and "Plan</a>" not in page
    assert 'href="?page=2&amp;status=IN_PROGRESS"' in page
    assert 'hx-trigger="change"' in page and 'hx-push-url="true"' in page
    assert page.count('text-bg-info text-wrap">In Bearbeitung') == 25
    second = url + "?page=2&status=IN_PROGRESS"
    fragment = client.get(second, HTTP_HX_REQUEST="true").content.decode()
    assert "26–26 von 26 Tickets" in fragment and "Test 0</a>" in fragment
    assert "<h1" not in fragment and 'id="ticket-results"' in fragment
    restored = client.get(second, HTTP_HX_REQUEST="true", HTTP_HX_HISTORY_RESTORE_REQUEST="true")
    assert b"<h1" in restored.content and b"Test 0</a>" in restored.content
