# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# ruff: noqa: F811
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from apps.feedback.models import FeedbackTicket
from apps.feedback.tests.test_feedback import setup_client
from apps.report_transfer.contract import inspect_envelope, open_jwe
from apps.report_transfer.tests.fixtures import request_context  # noqa: F401
from apps.report_transfer.tests.test_submissions import context, report_key  # noqa: F401
from tools.fake_ipad.cli import main
from tools.fake_ipad.errors import ClientError
from tools.fake_ipad.feedback import PATH, feedback_envelope
from tools.fake_ipad.state import DeviceState


@pytest.fixture
def adopted(context, settings, tmp_path, monkeypatch):
    tablet, *_ = setup_client(context, settings, tmp_path, 0)
    state = DeviceState(tmp_path / "ipad")
    state.state = dict(
        server_url="https://alpha.test",
        installation_id=str(context[0].pk),
        tablet_id=str(context[0].tablet_id),
        credential=tablet.defaults["HTTP_AUTHORIZATION"].removeprefix("Bearer "),
    )
    state.save()
    uploads = []

    @contextmanager
    def open_request(req, timeout):
        assert req.get_header("Accept") == "application/json"
        assert req.get_header("Authorization") == tablet.defaults["HTTP_AUTHORIZATION"]
        assert req.selector == "/api/v1/tablet/configuration" or req.selector.startswith(PATH)
        if req.data:
            uploads.append(req.data)
        response = tablet.generic(
            req.method,
            req.selector,
            data=req.data or b"",
            content_type="application/json",
            HTTP_ACCEPT=req.get_header("Accept"),
        )
        if req.data and len(uploads) == 1 and getattr(opener, "lose_response", False):
            raise TimeoutError
        yield Mock(
            status=response.status_code, headers=response.headers, read=lambda: response.content
        )

    opener = Mock(open=open_request, lose_response=False)
    monkeypatch.setattr("tools.fake_ipad.transport.request.build_opener", lambda *args: opener)
    return state, uploads, opener


@pytest.mark.parametrize("images", [0, 3])
def test_feedback_cli(adopted, capsys, images):
    state, uploads, opener = adopted

    def invoke(command, *args, exit_code=0):
        assert (
            main(
                [
                    "feedback-test",
                    command,
                    "--state-dir",
                    str(state.state_dir),
                    "--verbose",
                    "--json",
                    *args,
                ]
            )
            == exit_code
        )
        captured = capsys.readouterr()
        for value in (state.credential, "SyntheticTitle", "SyntheticDescription"):
            assert value not in captured.out + captured.err
        return json.loads(captured.out)

    opener.lose_response = bool(images)
    result = invoke(
        "send",
        "--subject",
        " SyntheticTitle ",
        "--description",
        "SyntheticDescription",
        "--images",
        str(images),
        exit_code=int(bool(images)),
    )
    ticket = FeedbackTicket.objects.get()
    assert ticket.count == images
    sid = inspect_envelope(json.loads(uploads[0]), feedback=True)["submission_id"]
    if images:
        assert sid in result["error"]
    else:
        assert result["http_status"] == 201 and result["ticket_id"] == str(ticket.pk)
    path = state.state_dir / f"feedback-{sid}.json"
    assert path.stat().st_mode & 0o777 == 0o600
    raw = path.read_text()
    assert "Synthetic" not in raw and state.credential not in raw
    record = json.loads(raw)
    assert record["body"].encode() == uploads[0]
    for command in ("status", "retry"):
        result = invoke(command, "--submission-id", sid)
        assert result["http_status"] == 200 and result["submission_id"] == sid
        assert result["ticket_id"] == str(ticket.pk)
    assert uploads == [uploads[0]] * 2 and FeedbackTicket.objects.count() == 1
    for flags in (["--server", "https://other.test"], ["--insecure"], ["--save-plaintext"]):
        invoke("retry", "--submission-id", sid, *flags, exit_code=1)
    path.write_text(json.dumps({**record, "installation_id": str(uuid4())}))
    invoke("retry", "--submission-id", sid, exit_code=1)
    assert len(uploads) == 2
    record["submitted_at"] = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    path.write_text(json.dumps(record))
    invoke("retry", "--submission-id", sid, exit_code=1)
    assert not path.exists() and len(uploads) == 2


def test_feedback_vector(adopted, context, report_key, monkeypatch):
    config = context[2].get("/api/v1/tablet/configuration").json()
    vector = json.loads(Path("apps/feedback/vector.json").read_bytes())
    monkeypatch.setattr(
        "tools.fake_ipad.feedback.uuid4", lambda: "00000000-0000-4000-8000-000000000001"
    )

    def build():
        return feedback_envelope(
            config, "Plan", "Plan fehlt.", 0, str(uuid4()), "2026-12-17T10:00:00Z"
        )

    assert json.loads(open_jwe(build(), report_key)) == vector["package"]
    for field in ("max_subject", "max_description", "max_request_bytes"):
        with monkeypatch.context() as patch:
            patch.setitem(config["feedback"], field, 1)
            with pytest.raises(ClientError):
                build()
    for subject, description, images in ((" ", "ok", 0), ("ok", "<b>", 0), ("ok", "ok", 4)):
        with pytest.raises(ClientError):
            feedback_envelope(
                config, subject, description, images, str(uuid4()), "2026-12-17T10:00:00Z"
            )
    del config["feedback"]
    with pytest.raises(ClientError):
        build()
