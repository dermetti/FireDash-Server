# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import hashlib
import socket
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings

from apps.reference_data.pdf_sandbox import (
    PdfSanitizerContentError,
    PdfSanitizerError,
    PdfSanitizerTimeout,
    sanitize,
)

PDF = b"%PDF-1.4 fixture"
SUCCESS = f"OK {len(PDF)} 1 {hashlib.sha256(PDF).hexdigest()}\n".encode("ascii")


@pytest.fixture(autouse=True)
def output_job(tmp_path):
    job = tmp_path / _job_id()
    job.mkdir()
    (job / "sanitized.pdf").write_bytes(PDF)


def _job_id() -> str:
    return "123e4567-e89b-12d3-a456-426614174000"


def _mock_client(reply: bytes) -> MagicMock:
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.recv.side_effect = [reply, b""]
    return client


def test_pdf_sandbox_does_not_use_sudo_or_subprocess() -> None:
    import apps.reference_data.pdf_sandbox as module

    source = Path(module.__file__).read_text()
    assert "sudo" not in source
    assert "subprocess" not in source


def test_sanitizer_requires_linux(tmp_path: Path) -> None:
    with patch("apps.reference_data.pdf_sandbox.sys.platform", "win32"):
        with pytest.raises(PdfSanitizerError):
            sanitize(
                quarantined_input=tmp_path / _job_id() / "input.pdf",
                sanitized_output=tmp_path / "output.pdf",
            )


@override_settings(PDF_SANITIZER_BROKER_SOCKET="/run/fire-pdf-sanitizer-broker/broker.sock")
def test_sanitizer_sends_only_job_uuid_over_broker_socket(tmp_path: Path) -> None:
    job = _job_id()
    client = _mock_client(SUCCESS)
    sent: list[bytes] = []
    client.sendall.side_effect = sent.append

    with (
        patch("apps.reference_data.pdf_sandbox.sys.platform", "linux"),
        patch("apps.reference_data.pdf_sandbox.Path.exists", return_value=True),
        patch("apps.reference_data.pdf_sandbox.Path.is_file", return_value=True),
        patch("apps.reference_data.pdf_sandbox.Path.chmod") as chmod,
        patch("apps.reference_data.pdf_sandbox.socket.socket", return_value=client) as socket_cls,
    ):
        sanitize(
            quarantined_input=tmp_path / job / "input.pdf",
            sanitized_output=tmp_path / job / "sanitized.pdf",
        )

    assert sent == [job.encode("ascii") + b"\n"]
    chmod.assert_called_once_with(0o644)
    socket_cls.assert_called_once_with(getattr(socket, "AF_UNIX", 1), socket.SOCK_STREAM)
    client.connect.assert_called_once_with("/run/fire-pdf-sanitizer-broker/broker.sock")
    client.shutdown.assert_called_once_with(socket.SHUT_WR)


def test_sanitizer_timeout_is_categorized(tmp_path: Path) -> None:
    client = _mock_client(b"")
    client.recv.side_effect = TimeoutError("timed out")

    with (
        patch("apps.reference_data.pdf_sandbox.sys.platform", "linux"),
        patch("apps.reference_data.pdf_sandbox.Path.exists", return_value=True),
        patch("apps.reference_data.pdf_sandbox.Path.is_file", return_value=True),
        patch("apps.reference_data.pdf_sandbox.socket.socket", return_value=client),
    ):
        with pytest.raises(PdfSanitizerTimeout):
            sanitize(
                quarantined_input=tmp_path / _job_id() / "input.pdf",
                sanitized_output=tmp_path / _job_id() / "sanitized.pdf",
            )


def test_sanitizer_broker_failure_is_categorized(tmp_path: Path) -> None:
    client = _mock_client(b"ERR content malformed_pdf\n")

    with (
        patch("apps.reference_data.pdf_sandbox.sys.platform", "linux"),
        patch("apps.reference_data.pdf_sandbox.Path.exists", return_value=True),
        patch("apps.reference_data.pdf_sandbox.Path.is_file", return_value=True),
        patch("apps.reference_data.pdf_sandbox.socket.socket", return_value=client),
    ):
        with pytest.raises(PdfSanitizerContentError):
            sanitize(
                quarantined_input=tmp_path / _job_id() / "input.pdf",
                sanitized_output=tmp_path / _job_id() / "sanitized.pdf",
            )


def test_sanitizer_output_failure_is_infrastructure_fatal(tmp_path: Path) -> None:
    client = _mock_client(b"ERR output\n")

    with (
        patch("apps.reference_data.pdf_sandbox.sys.platform", "linux"),
        patch("apps.reference_data.pdf_sandbox.Path.exists", return_value=True),
        patch("apps.reference_data.pdf_sandbox.Path.is_file", return_value=True),
        patch("apps.reference_data.pdf_sandbox.socket.socket", return_value=client),
    ):
        with pytest.raises(PdfSanitizerError):
            sanitize(
                quarantined_input=tmp_path / _job_id() / "input.pdf",
                sanitized_output=tmp_path / _job_id() / "sanitized.pdf",
            )


def test_sanitizer_broker_timeout_status_is_categorized(tmp_path: Path) -> None:
    client = _mock_client(b"ERR timeout\n")

    with (
        patch("apps.reference_data.pdf_sandbox.sys.platform", "linux"),
        patch("apps.reference_data.pdf_sandbox.Path.exists", return_value=True),
        patch("apps.reference_data.pdf_sandbox.Path.is_file", return_value=True),
        patch("apps.reference_data.pdf_sandbox.socket.socket", return_value=client),
    ):
        with pytest.raises(PdfSanitizerTimeout):
            sanitize(
                quarantined_input=tmp_path / _job_id() / "input.pdf",
                sanitized_output=tmp_path / _job_id() / "sanitized.pdf",
            )


def test_sanitizer_rejects_non_uuid_job(tmp_path: Path) -> None:
    with patch("apps.reference_data.pdf_sandbox.sys.platform", "linux"):
        with pytest.raises(PdfSanitizerError):
            sanitize(
                quarantined_input=tmp_path / "not-a-uuid" / "input.pdf",
                sanitized_output=tmp_path / "output.pdf",
            )


def test_sanitizer_errors_when_broker_socket_missing(tmp_path: Path) -> None:
    with (
        patch("apps.reference_data.pdf_sandbox.sys.platform", "linux"),
        patch("apps.reference_data.pdf_sandbox.Path.exists", return_value=False),
    ):
        with pytest.raises(PdfSanitizerError):
            sanitize(
                quarantined_input=tmp_path / _job_id() / "input.pdf",
                sanitized_output=tmp_path / _job_id() / "sanitized.pdf",
            )


def test_sanitizer_errors_when_output_missing(tmp_path: Path) -> None:
    client = _mock_client(SUCCESS)

    with (
        patch("apps.reference_data.pdf_sandbox.sys.platform", "linux"),
        patch("apps.reference_data.pdf_sandbox.Path.exists", return_value=True),
        patch("apps.reference_data.pdf_sandbox.Path.is_file", return_value=False),
        patch("apps.reference_data.pdf_sandbox.socket.socket", return_value=client),
    ):
        with pytest.raises(PdfSanitizerError, match="did not produce"):
            sanitize(
                quarantined_input=tmp_path / _job_id() / "input.pdf",
                sanitized_output=tmp_path / _job_id() / "sanitized.pdf",
            )


@pytest.mark.parametrize(
    "reply",
    [
        b"OK\n",
        b"ERR failed\n",
        b"ERR content unknown\n",
        b"ERR content prohibited_pdf_content private\n",
        SUCCESS[:-1] + b" cleaned extra\n",
        b"ERR content malformed_pdf\nextra\n",
        b"OK -1 1 " + b"a" * 64 + b"\n",
        b"OK 10 true " + b"a" * 64 + b"\n",
        b"OK 999999999 1 " + b"a" * 64 + b"\n",
        b"x" * 129 + b"\n",
        b"\xff\n",
        b"",
    ],
)
def test_malformed_or_missing_results_are_infrastructure_failures(tmp_path, reply):
    client = _mock_client(reply)
    with (
        patch("apps.reference_data.pdf_sandbox.sys.platform", "linux"),
        patch("apps.reference_data.pdf_sandbox.Path.exists", return_value=True),
        patch("apps.reference_data.pdf_sandbox.socket.socket", return_value=client),
        pytest.raises(PdfSanitizerError) as rejected,
    ):
        sanitize(
            quarantined_input=tmp_path / _job_id() / "input.pdf",
            sanitized_output=tmp_path / _job_id() / "sanitized.pdf",
        )
    assert not isinstance(rejected.value, PdfSanitizerContentError)


@pytest.mark.parametrize("changed", [b"%PDF-tampered", b"not a PDF"])
def test_output_integrity_is_checked_without_native_parsing(tmp_path, changed):
    output = tmp_path / _job_id() / "sanitized.pdf"
    output.write_bytes(changed)
    client = _mock_client(SUCCESS)
    with (
        patch("apps.reference_data.pdf_sandbox.sys.platform", "linux"),
        patch("apps.reference_data.pdf_sandbox.Path.exists", return_value=True),
        patch("apps.reference_data.pdf_sandbox.socket.socket", return_value=client),
        patch(
            "apps.reference_data.pdf_validation._inspect_pdf",
            side_effect=AssertionError("web parser"),
        ),
        pytest.raises(PdfSanitizerError, match="integrity"),
    ):
        sanitize(quarantined_input=tmp_path / _job_id() / "input.pdf", sanitized_output=output)


def test_partial_socket_reads_and_positive_rejection_code(tmp_path):
    client = _mock_client(b"")
    client.recv.side_effect = [b"ERR con", b"tent encrypted_pdf\n", b""]
    with (
        patch("apps.reference_data.pdf_sandbox.sys.platform", "linux"),
        patch("apps.reference_data.pdf_sandbox.Path.exists", return_value=True),
        patch("apps.reference_data.pdf_sandbox.socket.socket", return_value=client),
        pytest.raises(PdfSanitizerContentError) as rejected,
    ):
        sanitize(
            quarantined_input=tmp_path / _job_id() / "input.pdf",
            sanitized_output=tmp_path / _job_id() / "sanitized.pdf",
        )
    assert rejected.value.code == "encrypted_pdf"


@pytest.mark.parametrize("suffix", ["", " cleaned"])
def test_cleanup_result_and_legacy_success(tmp_path, monkeypatch, suffix):
    job = tmp_path / _job_id()
    monkeypatch.setattr(Path, "exists", lambda self: True)
    monkeypatch.setattr(
        "apps.reference_data.pdf_sandbox._request_sanitization",
        lambda *args: SUCCESS.decode().strip() + suffix,
    )
    result = sanitize(quarantined_input=job / "input.pdf", sanitized_output=job / "sanitized.pdf")
    assert result.links_removed is bool(suffix)


def test_pdf_messages_use_effective_limits_and_bound_reasons(settings):
    from apps.reference_data.pdf_feedback import pdf_message

    settings.MAX_PDF_INPUT_BYTES = 400
    settings.MAX_PDF_OUTPUT_BYTES = 700
    settings.FILE_LIBRARY_MAX_FILE_BYTES = 500
    settings.MAX_PDF_PAGES = 37
    assert "400 Byte" in pdf_message("input_too_large", library=True)
    assert "500 Byte" in pdf_message("output_too_large", library=True)
    assert "700 Byte" in pdf_message("output_too_large")
    assert "37 Seiten" in pdf_message("page_limit_exceeded")
    assert "Dateianhänge" in pdf_message("prohibited_pdf_content", "attachments")
    assert "aktive Inhalte" in pdf_message("prohibited_pdf_content", "private")
    assert pdf_message("private") == pdf_message("sanitizer_failure")
    assert "Zeitlimit" in pdf_message("sanitizer_timeout")


def test_category_passes_through_storage_without_changing_code(tmp_path, monkeypatch):
    from apps.reference_data.pdf_feedback import pdf_error_message
    from apps.reference_data.pdf_validation import PdfValidationError
    from apps.reference_data.storage import process_pdf

    job = tmp_path / _job_id()
    source = job / "input.pdf"
    source.write_bytes(PDF)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    monkeypatch.setattr(
        "apps.reference_data.pdf_sandbox._request_sanitization",
        lambda *args: "ERR content prohibited_pdf_content attachments",
    )
    with pytest.raises(PdfValidationError) as rejected:
        process_pdf(source, job / "sanitized.pdf", original_filename="input.pdf")
    assert rejected.value.code == "prohibited_pdf_content"
    assert "Dateianhänge" in pdf_error_message(rejected.value)
