# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


import re
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.db import DatabaseError, connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.health import administration, services, tokens
from apps.organizations.models import Department, Station

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def admin():
    user = User.objects.create_user("monitoring-admin@example.test", "Operator", "synthetic")
    SystemRole.objects.create(user=user)
    return user


@pytest.fixture
def state_dir(tmp_path, settings):
    directory = tmp_path / "monitoring"
    directory.mkdir(mode=0o700)
    settings.MONITORING_STATE_DIR = directory
    return directory


def _session(client, user):
    client.force_login(user)
    session = client.session
    session["recent_reauthentication_at"] = timezone.now().timestamp()
    session.save()


def _post(client, action="generate", generation="initial", **fields):
    return client.post(
        reverse("portal-system-settings"),
        {"action": f"monitoring-{action}", "generation": generation, **fields},
    )


def _feedback(response):
    return [str(message) for message in get_messages(response.wsgi_request)]


def _issued(response):
    assert response.status_code == 200
    matches = re.findall(rb"fdm_[A-Za-z0-9_-]{43}", response.content)
    assert len(matches) == 1
    assert response["Cache-Control"] == "private, no-store"
    assert response["X-Robots-Tag"] == "noindex, nofollow, noarchive"
    assert b'hx-history="false"' in response.content
    assert response["Referrer-Policy"] == "no-referrer"
    return matches[0].decode()


def _assert_done_get_preserves_credential(client, token):
    url = reverse("portal-system-settings")
    state = tokens.read_state()
    events = AuditEvent.objects.filter(action__startswith="monitoring.")
    event_count = events.count()
    assert tokens.authorized(state, f"Bearer {token}")

    done = client.get(url, {"monitoring_done": "1"})
    assert done.status_code == 200
    assert "portal/system_settings.html" in [template.name for template in done.templates]
    assert done.context["monitoring"]["status"] == "enabled"
    assert done.context["monitoring"]["generation"] == state.generation
    assert token.encode() not in done.content
    assert state.digest is not None and state.digest.encode() not in done.content

    current = tokens.read_state()
    assert current == state
    assert tokens.authorized(current, f"Bearer {token}")
    assert events.count() == event_count


def test_settings_token_lifecycle_replay_and_audit(client, admin, state_dir, settings):
    _session(client, admin)
    url = reverse("portal-system-settings")
    with patch.object(services, "evaluate_health") as evaluate:
        initial = client.get(url)
        assert initial.context["monitoring"] == {
            "status": "disabled",
            "generation": "initial",
            "endpoint": settings.FIREDASH_PUBLIC_ORIGIN + "/health/application",
        }
        assert not list(state_dir.iterdir())
        ignored_action = client.get(
            url,
            {"monitoring_done": "1", "action": "monitoring-generate", "generation": "initial"},
        )
        assert ignored_action.status_code == 200
        assert not list(state_dir.iterdir())
        old = _issued(_post(client))
        _assert_done_get_preserves_credential(client, old)
        active = client.get(url)
        assert old.encode() not in active.content
        digest = tokens.read_state().digest
        assert digest is not None and digest.encode() not in active.content
        assert old not in str(client.session.items())
        assert active.context["monitoring"]["status"] == "enabled"
        generation = active.context["monitoring"]["generation"]
    evaluate.assert_not_called()
    assert _post(client).status_code == 302
    assert _post(client, "renew", generation).status_code == 302
    assert tokens.authorized(tokens.read_state(), f"Bearer {old}")

    confirmation = client.get(url, {"confirm_monitoring": "renew"})
    assert confirmation.context["monitoring"]["generation"] == generation
    new = _issued(_post(client, "renew", generation, confirm="yes"))
    assert new != old
    _assert_done_get_preserves_credential(client, new)
    assert client.get("/health/application", HTTP_AUTHORIZATION=f"Bearer {old}").status_code == 401
    assert _post(client, "revoke", generation, confirm="yes").status_code == 302
    assert _post(client, "renew", generation, confirm="yes").status_code == 302
    assert tokens.authorized(tokens.read_state(), f"Bearer {new}")

    confirmation = client.get(url, {"confirm_monitoring": "revoke"})
    generation = confirmation.context["monitoring"]["generation"]
    state = tokens.read_state()
    for action in ("renew", "revoke"):
        ignored_action = client.get(
            url,
            {
                "monitoring_done": "1",
                "action": f"monitoring-{action}",
                "generation": generation,
                "confirm": "yes",
            },
        )
        assert ignored_action.status_code == 200
        assert tokens.read_state() == state
    assert _post(client, "revoke", generation, confirm="yes").status_code == 302
    assert client.get("/health/application", HTTP_AUTHORIZATION=f"Bearer {new}").status_code == 404
    assert _post(client).status_code == 302
    assert tokens.read_state().digest is None
    events = list(AuditEvent.objects.filter(action__startswith="monitoring.").order_by("timestamp"))
    assert [event.action for event in events] == [
        f"monitoring.token.{action}.{outcome}"
        for action in ("generate", "renew", "revoke")
        for outcome in ("attempted", "succeeded")
    ]
    assert all(event.actor_user_id == admin.id for event in events)
    for attempt, outcome in zip(events[::2], events[1::2], strict=True):
        assert outcome.metadata == {"attempt_id": str(attempt.id)}
    assert old not in str(client.session.items()) and new not in str(client.session.items())


def test_settings_post_requires_role_csrf_and_recent_reauthentication(admin, state_dir):
    url = reverse("portal-system-settings")
    client = Client(enforce_csrf_checks=True)
    assert client.get(url).status_code == 302
    client.force_login(admin)
    assert _post(client).status_code == 403
    client.get(url)
    csrf = client.cookies["csrftoken"].value
    response = _post(client, csrfmiddlewaretoken=csrf)
    assert response.status_code == 302
    assert reverse("accounts-reauthenticate") in response["Location"]
    pending = client.session["pending_reauth"]
    assert pending["return_url"] == url and pending["method"] == "POST"
    assert "generation" not in pending and "action" not in pending
    assert not list(state_dir.iterdir())

    department = Department.objects.create(name="Synthetic", short_code="SYN", created_by=admin)
    station = Station.objects.create(
        department=department, name="Synthetic Station", short_code="SYS"
    )
    department_admin = User.objects.create_user("monitoring-department@example.test", "Department")
    station_admin = User.objects.create_user("monitoring-station@example.test", "Station")
    DepartmentMembership.objects.create(
        user=department_admin, department=department, created_by=admin
    )
    StationAdminAssignment.objects.create(user=station_admin, station=station, created_by=admin)
    for user in (department_admin, station_admin):
        role_client = Client()
        _session(role_client, user)
        assert _post(role_client).status_code == 403
        assert role_client.get(url).status_code == 403
    assert not AuditEvent.objects.filter(action__startswith="monitoring.").exists()
    assert not list(state_dir.iterdir())


def test_unavailable_state_does_not_break_other_settings(client, admin, state_dir):
    _session(client, admin)
    url = reverse("portal-system-settings")
    (state_dir / "token.json").write_text("private malformed data")
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["monitoring"]["status"] == "unavailable"
    assert b"private malformed data" not in response.content
    assert _post(client).status_code == 302
    assert (state_dir / "token.json").read_text() == "private malformed data"
    response = client.post(
        url, {"action": "locale-time", "locale": "en-GB", "timezone": "Europe/London"}
    )
    assert response.status_code == 302


def test_audit_prerequisite_failure_prevents_mutation(client, admin, state_dir):
    _session(client, admin)
    with patch.object(administration, "record_event", side_effect=DatabaseError("private detail")):
        response = _post(client)
    assert response.status_code == 302
    assert _feedback(response) == ["Audit recording is unavailable. The token was not changed."]
    assert tokens.read_state().digest is None
    assert not (state_dir / "token.json").exists()


def test_file_failure_records_failed_outcome_after_committed_attempt(client, admin, state_dir):
    _session(client, admin)

    def fail_write(*args, **kwargs):
        assert not connection.in_atomic_block
        assert (
            AuditEvent.objects.get(action="monitoring.token.generate.attempted").actor_user_id
            == admin.id
        )
        raise OSError("private file error")

    with patch.object(tokens, "replace_token", side_effect=fail_write):
        response = _post(client)
    assert response.status_code == 302
    assert any("could not be saved" in message for message in _feedback(response))
    assert AuditEvent.objects.filter(action="monitoring.token.generate.failed").exists()
    assert tokens.read_state().digest is None


def test_audit_outcome_failure_still_displays_the_active_token(client, admin, state_dir):
    _session(client, admin)
    record = administration.record_event

    def audit(**kwargs):
        if kwargs["action"].endswith(".attempted"):
            return record(**kwargs)
        raise DatabaseError("private outcome error")

    with patch.object(administration, "record_event", side_effect=audit):
        response = _post(client)
    token = _issued(response)
    assert tokens.authorized(tokens.read_state(), f"Bearer {token}")
    assert b"private outcome error" not in response.content
    assert b"audit outcome could not be recorded" in response.content
    event = AuditEvent.objects.get(action__startswith="monitoring.")
    assert event.action == "monitoring.token.generate.attempted"


def test_failed_one_time_render_never_discloses_the_active_token(client, admin, state_dir, caplog):
    _session(client, admin)
    generated = []

    def fail_render(request, template, context):
        generated.append(context["monitoring_token"])
        raise ValueError(f"{generated[0]} {tokens.read_state().digest}")

    with patch.object(administration, "render", side_effect=fail_render):
        response = _post(client)
    assert response.status_code == 302
    secret = generated[0]
    assert tokens.authorized(tokens.read_state(), f"Bearer {secret}")
    assert secret not in response["Location"] and secret not in caplog.text
    assert tokens.read_state().digest not in caplog.text
    assert any("could not be displayed" in message for message in _feedback(response))
    current = client.get(reverse("portal-system-settings"))
    assert secret.encode() not in current.content
    assert secret not in str(client.session.items())
