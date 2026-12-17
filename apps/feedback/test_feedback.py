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
from apps.report_transfer.tests.fixtures import request_context  # noqa: F401
from apps.report_transfer.tests.test_submissions import (  # noqa: F401
    content,
    context,
    encrypt,
    package,
    report_key,
    write_public_credential,
)

from . import maintenance, worker
from .models import FeedbackNotification, FeedbackPolicy, FeedbackReplay, FeedbackTicket
from .services import read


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
    doc = json.loads(Path(__file__).with_name("document.json").read_bytes())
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

    raw = Path(__file__).with_name("document.json").read_bytes()
    vector = json.loads(Path(__file__).with_name("vector.json").read_bytes())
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
        from .services import seal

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
def test_mail(context, report_key, settings, tmp_path, monkeypatch, transient):  # noqa: F811
    from types import SimpleNamespace

    from apps.outbound_mail.addresses import recipient_to_mail_address

    _, h, _, _, body, _, _, send, _ = setup_client(context, settings, tmp_path, 0)
    assert send(encrypt(report_key, h, body)).status_code == 201
    calls = []

    def deliver(message):
        calls.append(message)
        if transient:
            raise worker.TransientRejectionError()
        raise TimeoutError()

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
    assert len(calls) == (3 if transient else 1)
    assert all(
        "Plan" not in msg.body and msg.subject == "Neues Feedback in FireDash" for msg in calls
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
    client.force_login(station_user)
    assert client.get(f"/departments/{dep.pk}/feedback/").status_code == 403
    client.force_login(other)
    detail = f"/departments/{dep.pk}/feedback/{t.pk}/"
    assert client.get(detail).status_code == 403
    assert client.get(detail + ids[0] + "/").status_code == 403
    assert client.post(detail, dict(action="claim", version=1)).status_code == 403
    assert client.get(f"/departments/{foreign.pk}/feedback/{t.pk}/").status_code == 404
    other.is_superuser = True
    other.save()
    assert client.get(f"/departments/{foreign.pk}/feedback/").status_code == 404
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
