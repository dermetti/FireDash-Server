# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import copy
import hashlib
import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from apps.report_transfer import storage
from apps.report_transfer.apps import report_limits
from apps.report_transfer.contract import TransferError, canonical, decode
from apps.report_transfer.deletion import cleanup
from apps.report_transfer.documents import document_digest, validate_document
from apps.report_transfer.exports import load_verified_payload
from apps.report_transfer.models import ReportSubmission
from apps.report_transfer.tests.test_submissions import (
    URL,
    content,
    context,  # noqa: F401
    encrypt,
    example_document,
    package,
    post,
    report_key,  # noqa: F401
    request_context,  # noqa: F401
)
from apps.tablets.models import AppInstallation


def value(kind, value):
    return {"type": kind, "value": value}


def complete_document():
    ids = [str(uuid4()), str(uuid4())]
    document = example_document(str(uuid4()), ids)
    document["report_type"] = "a-new-report-type-with-no-server-code"
    document["title"] = "Einsatzbericht für Müller & Söhne"
    document["sections"][0]["blocks"].extend(
        [
            {
                "key": "facts",
                "kind": "fields",
                "fields": [
                    {"key": kind, "label": kind, "value": value(kind, v)}
                    for kind, v in [
                        ("text", "plain & literal"),
                        ("integer", 42),
                        ("decimal", "1.25"),
                        ("boolean", True),
                        ("date", "2026-10-28"),
                        ("datetime", "2026-10-28T12:00:00Z"),
                    ]
                ],
            },
            {
                "key": "measurements",
                "kind": "table",
                "columns": [
                    {"key": "name", "label": "Measurement"},
                    {"key": "reading", "label": "Reading"},
                ],
                "rows": [[value("text", "Length"), value("decimal", "12.50")]],
            },
            {"key": "photos", "kind": "attachment_refs", "attachment_ids": ids},
        ]
    )
    document["finalization"]["signature_attachment_id"] = ids[1]
    return document, dict.fromkeys(ids, "a" * 64)


def test_all_content_kinds_and_arbitrary_type():
    document, hashes = complete_document()
    assert (
        validate_document(document, report_id=document["report_id"], attachment_hashes=hashes)
        is document
    )


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "extra",
        "version_bool",
        "version_unknown",
        "type_too_long",
        "title_markup",
        "control",
        "surrogate",
        "bidi",
        "sections_limit",
        "duplicate_section",
        "duplicate_block",
        "unknown_block",
        "unknown_value",
        "integer_bool",
        "integer_large",
        "decimal_float",
        "decimal_exponent",
        "date_invalid",
        "timestamp_naive",
        "timestamp_invalid",
        "author_missing",
        "duplicate_header",
        "duplicate_column",
        "rows_width",
        "too_many_columns",
        "text_limit",
        "attachment_duplicate",
        "attachment_missing",
        "attachment_extra",
        "reference_unknown",
        "reference_duplicate",
        "signature_unknown",
        "wrong_report_id",
        "table_cell_limit",
    ],
)
def test_invalid_documents(fault):
    document, hashes = complete_document()
    blocks = document["sections"][0]["blocks"]
    field = blocks[1]["fields"][0]
    table = blocks[2]
    if fault == "missing":
        del document["finalization"]
    elif fault == "extra":
        document["html"] = "not supported"
    elif fault == "version_bool":
        document["schema_version"] = True
    elif fault == "version_unknown":
        document["schema_version"] = 2
    elif fault == "type_too_long":
        document["report_type"] = "x" * 81
    elif fault == "title_markup":
        document["title"] = '<img src="https://example.test/private"/>'
    elif fault in {"control", "surrogate", "bidi"}:
        document["title"] = {"control": "\x00", "surrogate": "\ud800", "bidi": "\u202e"}[fault]
    elif fault == "sections_limit":
        document["sections"] *= 51
    elif fault == "duplicate_section":
        document["sections"].append(copy.deepcopy(document["sections"][0]))
    elif fault == "duplicate_block":
        blocks[0]["key"] = "summary"
    elif fault == "unknown_block":
        blocks[0]["kind"] = "html"
    elif fault == "unknown_value":
        field["value"] = value("object", {})
    elif fault == "integer_bool":
        field["value"] = value("integer", True)
    elif fault == "integer_large":
        field["value"] = value("integer", 2**53)
    elif fault == "decimal_float":
        field["value"] = value("decimal", 1.25)
    elif fault == "decimal_exponent":
        field["value"] = value("decimal", "1e9")
    elif fault == "date_invalid":
        field["value"] = value("date", "2026-02-30")
    elif fault.startswith("timestamp"):
        document["finalization"]["finalized_at"] = (
            "2026-10-28T12:00:00" if fault.endswith("naive") else "2026-13-01T12:00:00Z"
        )
    elif fault == "author_missing":
        del document["finalization"]["author"]["id"]
    elif fault == "duplicate_header":
        document["header"] *= 2
    elif fault == "duplicate_column":
        table["columns"] *= 2
    elif fault == "rows_width":
        table["rows"][0].pop()
    elif fault == "too_many_columns":
        table["columns"] *= 5
    elif fault == "text_limit":
        blocks[0]["text"] = "x" * 20001
    elif fault == "attachment_duplicate":
        document["attachments"].append(document["attachments"][0])
    elif fault == "attachment_missing":
        document["attachments"].pop()
    elif fault == "attachment_extra":
        document["attachments"].append({"id": str(uuid4()), "title": "Extra", "caption": ""})
    elif fault == "reference_unknown":
        blocks[3]["attachment_ids"] = [str(uuid4())]
    elif fault == "reference_duplicate":
        blocks[3]["attachment_ids"] *= 2
    elif fault == "signature_unknown":
        document["finalization"]["signature_attachment_id"] = str(uuid4())
    elif fault == "wrong_report_id":
        document["report_id"] = "invalid"
    elif fault == "table_cell_limit":
        table["rows"] *= 500
        for i in range(5):
            another = copy.deepcopy(table)
            another["key"] = f"table-{i}"
            blocks.append(another)
    with pytest.raises(TransferError):
        validate_document(document, report_id=document["report_id"], attachment_hashes=hashes)


def test_deterministic_document_integrity():
    document, hashes = complete_document()
    first = document_digest(document, hashes)
    reordered = json.loads(json.dumps(document, sort_keys=True))
    assert document_digest(reordered, dict(reversed(list(hashes.items())))) == first
    expected = {
        "profile": "firedash-report-document-sha256-v1",
        "document": document,
        "attachments": [{"id": i, "sha256": hashes[i]} for i in sorted(hashes)],
    }
    assert first == hashlib.sha256(canonical(expected)).hexdigest()
    changed = copy.deepcopy(document)
    changed["title"] += " revision"
    assert document_digest(changed, hashes) != first
    changed = copy.deepcopy(document)
    changed["sections"][0]["blocks"].reverse()
    assert document_digest(changed, hashes) != first
    changed_hashes = {**hashes, next(iter(hashes)): "b" * 64}
    assert document_digest(document, changed_hashes) != first


@pytest.mark.django_db
def test_integrated_integrity_and_fixed_retention(context, report_key):  # noqa: F811
    _, _, client, header = context
    body = package(header)
    envelope = encrypt(report_key, header, body)
    assert post(client, envelope).status_code == 201
    row = ReportSubmission.objects.get()
    assert row.document_digest and row.document_digest != row.payload_digest
    assert row.document_schema_version == 1
    assert row.expires_at == row.created_at + timedelta(hours=48)
    _, document, attachments = load_verified_payload(row)
    assert document["report_id"] == str(row.report_id)
    assert attachments == body["attachments"]
    assert len(list(storage.root().iterdir())) == 1
    assert post(client, envelope).status_code == 200
    row.document_digest = "f" * 64
    with pytest.raises(TransferError, match="report_integrity_failure"):
        load_verified_payload(row)


@pytest.mark.django_db
def test_twelve_jpegs_with_full_arbitrary_document(context, report_key):  # noqa: F811
    _, _, client, header = context
    body = package(header)
    image = body["attachments"][0]
    body["attachments"] = [{**image, "id": str(uuid4())} for _ in range(12)]
    ids = [a["id"] for a in body["attachments"]]
    document, _ = complete_document()
    document["report_id"] = header["report_id"]
    document["attachments"] = [
        {"id": i, "title": f"Scene {n}", "caption": ""} for n, i in enumerate(ids, 1)
    ]
    document["sections"][0]["blocks"][3]["attachment_ids"] = ids
    document["finalization"]["signature_attachment_id"] = ids[-1]
    body["report"] = {**content(json.dumps(document).encode()), "attachment_ids": ids}
    envelope = encrypt(report_key, header, body)
    assert post(client, envelope).status_code == 201
    assert post(client, envelope).status_code == 200
    _, loaded, attachments = load_verified_payload(ReportSubmission.objects.get())
    assert loaded == document
    assert [attachment["id"] for attachment in attachments] == ids


@pytest.mark.django_db
@pytest.mark.parametrize("fault", ["legacy", "attachment_mismatch", "wrong_report_id", "html"])
def test_invalid_document_upload(context, report_key, fault):  # noqa: F811
    _, _, client, header = context
    body = package(header)
    document = json.loads(decode(body["report"]["data"]))
    if fault == "legacy":
        document = {"opaque": "old development report"}
    elif fault == "attachment_mismatch":
        document["attachments"] = []
    elif fault == "wrong_report_id":
        document["report_id"] = str(uuid4())
    else:
        document["sections"][0]["blocks"][0]["text"] = "<script>alert(1)</script>"
    body["report"].update(content(json.dumps(document).encode()))
    assert post(client, encrypt(report_key, header, body)).status_code == 400
    assert not ReportSubmission.objects.exists()


@pytest.mark.django_db
def test_legacy_exact_replay_is_preserved_without_invented_metadata(context, report_key):  # noqa: F811
    installation, person, client, header = context
    body = package(header)
    body["report"].update(content(b'{"legacy":"opaque"}'))
    envelope = encrypt(report_key, header, body)
    raw = canonical(envelope)
    row = ReportSubmission.objects.create(
        installation=installation,
        recipient=person,
        department_id=header["department_id"],
        station_id=header["station_id"],
        submission_id=header["submission_id"],
        report_id=header["report_id"],
        payload_digest=hashlib.sha256(raw).hexdigest(),
        payload_key=storage.write_payload(raw),
        key_version="test-1",
        expires_at=timezone.now() + timedelta(hours=72),
    )
    assert post(client, envelope).status_code == 200
    assert client.get(f"{URL}/{row.submission_id}/status").status_code == 200
    with pytest.raises(TransferError, match="legacy_report_document"):
        load_verified_payload(row)
    assert row.document_digest == "" and row.document_schema_version is None


@pytest.mark.django_db
def test_expiry_ceiling_enforced_even_for_long_legacy_deadline(context, report_key):  # noqa: F811
    _, _, client, header = context
    assert post(client, encrypt(report_key, header, package(header))).status_code == 201
    row = ReportSubmission.objects.get()
    ReportSubmission.objects.filter(pk=row.pk).update(
        expires_at=row.created_at + timedelta(days=90)
    )
    now = row.created_at + timedelta(hours=48)
    AppInstallation.objects.filter(pk=row.installation_id).update(
        authorization_valid_until=now + timedelta(days=1)
    )
    with patch("apps.report_transfer.services.timezone.now", return_value=now):
        assert client.get(f"{URL}/{row.submission_id}/status").json()["state"] == "EXPIRED"
    assert cleanup(now=now)["expired"] == 1


@pytest.mark.parametrize(
    "name,value",
    [
        ("MAX_ATTACHMENTS", 33),
        ("MAX_REQUEST_BYTES", 129 * 1024 * 1024),
    ],
)
def test_configuration_upper_bounds(settings, name, value):
    setattr(settings, f"REPORT_TRANSFER_{name}", value)
    assert "report_transfer.E002" in [e.id for e in report_limits(None)]
