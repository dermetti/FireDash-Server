# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Synthetic Alpha feedback over the adopted tablet connection."""

import json
import unicodedata
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from tools.fake_ipad.errors import ClientError, fail
from tools.fake_ipad.reports import ROOT, canonical, encrypt_package, identity, synthetic_jpeg
from tools.fake_ipad.state import secure_write_json

PATH = ROOT + "/feedback-submissions"


def feedback_envelope(config, subject, description, images, submission_id, submitted_at):
    public = config.get("feedback")
    if not isinstance(public, dict):
        fail("Feedback is unavailable")
    for field in ("max_subject", "max_description"):
        if type(public.get(field)) is not int or public[field] <= 0:
            fail("Invalid feedback limits")
    subject, description = subject.strip(), description.strip()
    if not 1 <= len(subject) <= min(150, public["max_subject"]):
        fail("Invalid feedback subject length")
    if not 1 <= len(description) <= min(5000, public["max_description"]):
        fail("Invalid feedback description length")
    if any(
        c in "<>" or (c not in "\n\t" and unicodedata.category(c).startswith("C"))
        for c in subject + description
    ):
        fail("Feedback must be plain text without markup or control characters")
    if images not in range(4):
        fail("Expected 0 to 3 images")
    photos = [(str(uuid4()), synthetic_jpeg("FEEDBACK", n)) for n in range(1, images + 1)]
    blocks = [{"key": "description", "kind": "text", "text": description}]
    if photos:
        blocks.append(
            dict(key="images", kind="attachment_refs", attachment_ids=[i for i, _ in photos])
        )
    document = {
        "report_id": str(uuid4()),
        "schema_version": 1,
        "report_type": "feedback",
        "title": subject,
        "header": [],
        "sections": [{"key": "feedback", "title": "Feedback", "blocks": blocks}],
        "attachments": [
            {"id": photo_id, "title": f"Bild {n}", "caption": ""}
            for n, (photo_id, _) in enumerate(photos, 1)
        ],
        "finalization": {
            "author": {"id": "firedash-tablet", "display_name": "FireDash iPad"},
            "finalized_at": submitted_at,
        },
    }
    return encrypt_package(
        config,
        {**public, "max_json_bytes": 1 << 20},
        document,
        photos,
        submission_id,
        {"typ": "firedash-feedback+jwe", "submitted_at": submitted_at},
    )


class FeedbackTest:
    def __init__(self, client):
        self.client = client
        self.root = client.state.state_dir
        # Flat files are also removed by the device's existing local reset.
        for path in self.root.glob("feedback-*.json"):
            try:
                if datetime.fromisoformat(
                    json.loads(path.read_bytes())["submitted_at"]
                ) <= datetime.now(UTC) - timedelta(hours=24):
                    path.unlink(missing_ok=True)
            except (OSError, ValueError, TypeError, KeyError):
                fail("Cannot verify private feedback replay state")

    def send(self, subject, description, images):
        config = self.client.get_configuration()
        submission_id = str(uuid4())
        submitted_at = datetime.now(UTC).isoformat()
        envelope = feedback_envelope(
            config, subject, description, images, submission_id, submitted_at
        )
        # Keep the canonical wire order even across sorted state serialization.
        try:
            secure_write_json(
                self.root / f"feedback-{submission_id}.json",
                {
                    "server": self.client.api.server_url,
                    "installation_id": config["installation_id"],
                    "submission_id": submission_id,
                    "submitted_at": submitted_at,
                    "body": canonical(envelope).decode("ascii"),
                },
            )
        except OSError:
            fail("Cannot save encrypted feedback for replay")
        return self.retry(submission_id)

    def retry(self, submission_id):
        submission_id = identity(submission_id)
        try:
            record = json.loads((self.root / f"feedback-{submission_id}.json").read_bytes())
            if (
                record["server"] != self.client.api.server_url
                or record["installation_id"] != self.client.state.installation_id
                or record["submission_id"] != submission_id
            ):
                fail("Feedback replay scope differs")
            age = datetime.now(UTC) - datetime.fromisoformat(record["submitted_at"])
            if not timedelta(0) <= age < timedelta(hours=24):
                fail("Feedback outside 24-hour replay window")
            body = json.loads(record["body"])
            if not isinstance(body, dict) or canonical(body).decode("ascii") != record["body"]:
                fail("Invalid encrypted feedback")
        except (OSError, ValueError, TypeError, KeyError):
            fail("No readable encrypted feedback within the 24-hour replay window")
        return self.request(submission_id, body)

    def status(self, submission_id):
        return self.request(identity(submission_id))

    def request(self, submission_id, body=None):
        path = PATH if body else f"{PATH}/{submission_id}/status"
        credential = self.client.state.credential
        try:
            response = self.client.api.call(
                "POST" if body else "GET", path, json_body=body, bearer=credential
            )
        except (ClientError, OSError):
            fail(f"Feedback transport failure submission_id={submission_id}")
        summary = f"HTTP {response.status} submission_id={submission_id}"
        if response.status not in ((200, 201) if body else (200,)):
            fail(summary)
        try:
            data = response.json()
            if data.get("status") != "accepted":
                fail("Invalid acknowledgement")
            result = {
                "http_status": response.status,
                "submission_id": submission_id,
                "status": "accepted",
            }
            if "ticket_id" in data:
                result["ticket_id"] = identity(data["ticket_id"])
        except ClientError:
            fail(f"Invalid feedback receipt {summary}")
        return result
