# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Isolated legal modes with synthetic providers and an offline verifier fixture."""

import hashlib
import io
import json
import os
import signal
import stat
from contextlib import nullcontext
from pathlib import Path

import pytest

from deploy.lib import eula as e
from deploy.lib import eula_acceptance as a
from deploy.lib import eula_modes as modes
from deploy.tests import test_eula
from deploy.tests.test_eula_acceptance import affirmative
from deploy.tests.test_eula_assembly import GOLDENS, PROVIDERS, TEMPLATES

LEGAL = Path(__file__).resolve().parents[2] / "legal"
NATIVE_EXPORT = pytest.mark.skipif(os.name != "posix", reason="Requires Unix export protections")
offline_release = test_eula.release


def unexpected(*args, **kwargs):
    pytest.fail("Unexpected operation for this legal mode")


@pytest.mark.parametrize(
    "args, mode, directory",
    [
        ([], modes.LegalMode.UNSPECIFIED, None),
        (["--eula-interactive"], modes.LegalMode.INTERACTIVE, None),
        (["--eula-agpl-only"], modes.LegalMode.AGPL_ONLY, None),
        (
            ["--eula-preview", str(Path.cwd() / "synthetic preview")],
            modes.LegalMode.PREVIEW,
            str(Path.cwd() / "synthetic preview"),
        ),
    ],
)
def test_parse_legal_mode(args, mode, directory):
    assert modes.parse_legal_mode(args) == modes.LegalModeRequest(mode, directory)


@pytest.mark.parametrize(
    "args",
    [
        ["--eula-preview"],
        ["--eula-preview", ""],
        ["--eula-preview", "relative"],
        ["--eula-preview", "--eula-interactive"],
        ["--eula-preview", "/tmp/export", "--eula-preview", "/tmp/other"],
        ["--eula-preview", "/tmp/export", "--eula-agpl-only"],
        ["--eula-interactive", "--eula-interactive"],
        ["--eula-agpl-only", "--eula-agpl-only"],
        ["--eula-agpl-only", "--eula-interactive"],
        ["--eula-interactive", "extra"],
        ["--eula-accept-sha256", "a" * 64],
        ["--eula-authorization-file", "/tmp/example"],
        ["--eula-interactive", "--yes"],
        ["--yes"],
    ],
)
def test_reject_conflicting_duplicate_incomplete_and_unsupported_arguments(args):
    with pytest.raises(e.EULAError):
        modes.parse_legal_mode(args)


@pytest.mark.parametrize(
    "mode,destination",
    [
        ("preview", "/tmp/export"),
        (modes.LegalMode.PREVIEW, None),
        (modes.LegalMode.UNSPECIFIED, "/tmp/export"),
        (modes.LegalMode.INTERACTIVE, "/tmp/export"),
        (modes.LegalMode.AGPL_ONLY, "/tmp/export"),
    ],
)
def test_request_validates_direct_construction(mode, destination):
    with pytest.raises(e.EULAError):
        modes.LegalModeRequest(mode, destination)


@pytest.fixture
def agreement_release(offline_release, monkeypatch):
    monkeypatch.setattr(
        e, "CurlTransport", lambda *, request_context=False: offline_release.transport
    )
    for language, record in offline_release.manifest["languages"].items():
        template, provider = TEMPLATES[language], PROVIDERS[language]
        (offline_release.legal / record["template"]).write_bytes(template)
        record["template_sha256"] = e.sha256(template)
        record["provider_sha256"] = e.sha256(provider)
        signature = offline_release.transport.payloads[record["signature_url"]]
        offline_release.transport.payloads[record["provider_url"]] = provider
        offline_release.authentic.add((provider, signature, offline_release.key))
    offline_release.save()
    return offline_release


@pytest.fixture
def export_path(tmp_path, monkeypatch):
    # The test scratch directory is inside the checkout. Keep the guard enabled
    # while substituting a source root elsewhere for these filesystem tests.
    monkeypatch.setattr(a, "__file__", "/synthetic/source/deploy/lib/eula_acceptance.py")
    return tmp_path / "preview"


@pytest.fixture
def no_acceptance(monkeypatch):
    monkeypatch.setattr(modes, "run_interactive_acceptance", unexpected)
    monkeypatch.setattr(a, "production_terminal", unexpected)
    monkeypatch.setattr(a, "AcceptanceRecord", unexpected)


@NATIVE_EXPORT
@pytest.mark.usefixtures("no_acceptance")
@pytest.mark.parametrize(
    "status,date",
    [("approved", "2020-01-01"), ("draft", "2020-01-01"), ("approved", "2099-01-01")],
)
def test_preview_exports_exact_verified_agreements_and_summary(
    agreement_release, export_path, status, date
):
    case = agreement_release
    case.manifest.update(status=status, effective_date=date)
    case.save()
    before = set(export_path.parent.iterdir())
    outcome = modes.run_legal_mode(
        modes.parse_legal_mode(["--eula-preview", str(export_path)]), case.legal
    )
    assert outcome == modes.PreviewOutcome(export_path)
    assert len(case.verified) == 2 and len(case.transport.calls) == 4
    assert set(export_path.parent.iterdir()) == before | {export_path}
    assert stat.S_IMODE(export_path.stat().st_mode) == 0o700
    assert {p.name for p in export_path.iterdir()} == {
        "EULA.de.md",
        "EULA.en.md",
        "EULA-digests.json",
    }
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in export_path.iterdir())
    for language, content in GOLDENS.items():
        assert (export_path / f"EULA.{language}.md").read_bytes() == content
    identity = {
        "schema_version": 1,
        "agreement_version": "1.0-beta",
        "agreement_revision": 3,
        "provider_revision": 1,
        "assembled_sha256": {
            lang: hashlib.sha256(content).hexdigest() for lang, content in GOLDENS.items()
        },
    }
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    assert json.loads((export_path / "EULA-digests.json").read_bytes()) == {
        **identity,
        "effective_date": date,
        "status": status,
        "authoritative_language": "de",
        "agreement_set_sha256": hashlib.sha256(canonical).hexdigest(),
    }


@NATIVE_EXPORT
@pytest.mark.usefixtures("no_acceptance")
@pytest.mark.parametrize("failure", ["exists", "link", "ancestor", "summary-write", "termination"])
def test_preview_rejects_unsafe_destinations_and_removes_partial_exports(
    agreement_release, export_path, monkeypatch, failure
):
    untouched = export_path.parent / "untouched"
    untouched.mkdir()
    sentinel = untouched / "EULA.de.md"
    sentinel.write_bytes(b"leave intact")
    if failure == "exists":
        export_path = untouched
    elif failure in ("link", "ancestor"):
        export_path.symlink_to(untouched, target_is_directory=True)
        if failure == "ancestor":
            export_path /= "child"
    else:
        original = os.fsync
        synced = []

        def fail_summary(fd):
            synced.append(fd)
            if len(synced) == 3:
                if failure == "termination":
                    signal.raise_signal(signal.SIGTERM)
                raise OSError("Synthetic export error")
            original(fd)

        monkeypatch.setattr(os, "fsync", fail_summary)

    previous = signal.getsignal(signal.SIGTERM)
    with pytest.raises(
        e.EULAError, match="interrupted" if failure == "termination" else "Export failed"
    ):
        modes.run_legal_mode(
            modes.parse_legal_mode(["--eula-preview", str(export_path)]), agreement_release.legal
        )
    assert signal.getsignal(signal.SIGTERM) == previous
    assert list(untouched.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"leave intact"
    if failure in ("summary-write", "termination", "ancestor"):
        assert not export_path.exists()
    if failure == "link":
        assert export_path.is_symlink()


@pytest.mark.usefixtures("no_acceptance")
@pytest.mark.parametrize("failure", ["signature", "assembly"])
def test_invalid_draft_cannot_be_exported(agreement_release, export_path, failure):
    case = agreement_release
    case.manifest["status"] = "draft"
    if failure == "signature":
        case.authentic.clear()
    else:
        record = case.manifest["languages"]["en"]
        invalid_template = b"Missing the required assembly structure.\n"
        (case.legal / record["template"]).write_bytes(invalid_template)
        record["template_sha256"] = e.sha256(invalid_template)
    case.save()
    with pytest.raises(
        e.EULAError, match="Invalid signature" if failure == "signature" else "assembly"
    ):
        modes.run_legal_mode(
            modes.parse_legal_mode(["--eula-preview", str(export_path)]), case.legal
        )
    assert not export_path.exists()


@pytest.mark.parametrize(
    "status,date,error",
    [("draft", "2020-01-01", "not approved"), ("approved", "2099-01-01", "future-effective")],
)
def test_ineligible_verified_agreements_fail_before_tty(
    agreement_release, monkeypatch, status, date, error
):
    case = agreement_release
    case.manifest.update(status=status, effective_date=date)
    case.save()
    monkeypatch.setattr(a, "production_terminal", unexpected)
    with pytest.raises(e.EULAError, match=error):
        modes.run_legal_mode(modes.parse_legal_mode(["--eula-interactive"]), case.legal)
    assert len(case.verified) == 2


def test_interactive_failure_propagates_without_agpl_fallback(agreement_release, monkeypatch):
    case = agreement_release
    case.authentic.clear()
    monkeypatch.setattr(a, "production_terminal", unexpected)
    monkeypatch.setattr(modes, "read_release_file", unexpected)
    with pytest.raises(e.EULAError, match="Invalid signature"):
        modes.run_legal_mode(modes.parse_legal_mode(["--eula-interactive"]), case.legal)


@pytest.mark.parametrize("choice,status", [("4", "declined"), ("0", "cancelled")])
def test_each_agreement_identity_requires_fresh_manual_acceptance(
    agreement_release, monkeypatch, choice, status
):
    case = agreement_release
    for record in case.manifest["languages"].values():
        template = (LEGAL / record["template"]).read_bytes()
        (case.legal / record["template"]).write_bytes(template)
        record["template_sha256"] = e.sha256(template)
    case.manifest["effective_date"] = "2020-01-01"
    case.save()
    request = modes.parse_legal_mode(["--eula-interactive"])
    monkeypatch.setattr(modes, "read_release_file", unexpected)
    before = set(case.legal.parent.rglob("*"))

    def interact(lines):
        transcript = io.StringIO()
        terminal = a.Terminal(io.StringIO("\n".join(lines) + "\n"), transcript)
        monkeypatch.setattr(a, "production_terminal", lambda: nullcontext(terminal))
        outcome = modes.run_legal_mode(request, case.legal)
        assert isinstance(outcome, a.AcceptanceOutcome)
        return outcome, transcript.getvalue()

    lines = affirmative("en")
    first, transcript = interact([lines[0], "1", "2", *lines[1:]])
    assert first.status == "accepted" and first.acceptance is not None
    assert first.acceptance.authority_confirmed and first.acceptance.annex_a_confirmed
    assert first.acceptance.agreements.german.content.decode() in transcript
    assert first.acceptance.agreements.english.content.decode() in transcript
    case.manifest["agreement_revision"] += 1
    case.save()
    nonacceptance, _ = interact(["en", choice])
    assert nonacceptance == a.AcceptanceOutcome(status)
    second, _ = interact(lines)
    assert second.status == "accepted" and second.acceptance is not None
    assert first.acceptance.agreement_set_sha256 != second.acceptance.agreement_set_sha256
    assert set(case.legal.parent.rglob("*")) == before


@pytest.mark.usefixtures("no_acceptance")
def test_agpl_only_and_unspecified_need_no_provider_dependencies(tmp_path, monkeypatch):
    monkeypatch.setattr(modes, "verify_document_set", unexpected)
    monkeypatch.setattr(e, "CurlTransport", unexpected)
    monkeypatch.setattr(e, "_run", unexpected)
    notices = [(LEGAL / f"SAFETY-NOTICE.{language}.md").read_bytes() for language in ("de", "en")]
    for language, content in zip(("de", "en"), notices, strict=True):
        (tmp_path / f"SAFETY-NOTICE.{language}.md").write_bytes(content)
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    assert modes.run_legal_mode(modes.parse_legal_mode([]), tmp_path / "absent") is None
    outcome = modes.run_legal_mode(modes.parse_legal_mode(["--eula-agpl-only"]), tmp_path)
    assert outcome == modes.AGPLOnlyOutcome(*notices)
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before
