# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Installer legal preflight in a synthetic release without provider traffic."""

import io
import json
import os
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path

import pytest

from deploy.lib import eula, eula_acceptance, eula_evidence
from deploy.lib import eula_installer as installer
from deploy.lib.eula_modes import parse_legal_mode
from deploy.tests import test_eula_evidence
from deploy.tests.test_eula_acceptance import affirmative

ORGANIZATION = test_eula_evidence.ORGANIZATION
etc_base = test_eula_evidence.etc_base
offline_release = test_eula_evidence.offline_release
release_case = test_eula_evidence.release_case
store = test_eula_evidence.store

SOFTWARE = eula_evidence.SoftwareRelease("4" * 40, "release/synthetic")
INTERACTIVE = ["--eula-interactive"]


def unexpected(*args, **kwargs):
    pytest.fail("Unexpected network, dependency or terminal call")


@pytest.fixture
def legal(release_case, monkeypatch, etc_base):
    for language in ("de", "en"):
        (release_case.legal / f"SAFETY-NOTICE.{language}.md").write_text(
            f"Synthetic safety notice {language}\n", encoding="utf-8"
        )
    monkeypatch.setattr(installer, "_ensure_minisign", unexpected)
    monkeypatch.setattr(installer, "production_terminal", unexpected)

    def run(args, state="PRISTINE", software=SOFTWARE):
        installer.preflight(parse_legal_mode(args), state, release_case.legal, etc_base, software)

    return run


def terminal(monkeypatch, lines):
    output = io.StringIO()
    tty = eula_acceptance.Terminal(io.StringIO("".join(line + "\n" for line in lines)), output)
    monkeypatch.setattr(installer, "production_terminal", lambda: nullcontext(tty))
    return output


@contextmanager
def no_terminal():
    raise eula.EULAError("Synthetic absent controlling terminal")
    yield


@pytest.mark.parametrize("lang", ["", "en"])
def test_selection_requires_explicit_choice_and_displays_safety_first(
    legal, monkeypatch, capsys, lang
):
    output = terminal(monkeypatch, [lang, "", "agree", "2"])
    legal([])
    display = output.getvalue()
    language = lang or "de"
    assert display.index(f"Synthetic safety notice {language}") < display.index(
        installer.PROMPTS[language]
    )
    assert display.count(installer.PROMPTS[language]) == 3
    assert "AGPL-only selected" in capsys.readouterr().out


def test_explicit_agpl_only_and_established_maintenance_need_no_verification(
    legal, monkeypatch, etc_base, capsys
):
    monkeypatch.setattr(installer, "verify_document_set", unexpected)
    legal(["--eula-agpl-only"])
    output = capsys.readouterr()
    assert "Synthetic safety notice de" in output.out and "Synthetic safety notice en" in output.out
    monkeypatch.setattr(installer, "production_terminal", no_terminal)
    legal([], state="ESTABLISHED")
    assert "without established current supplementary EULA acceptance" in capsys.readouterr().err
    assert not (etc_base / "eula").exists()


@pytest.mark.parametrize("state", ["PRISTINE", "BOOTSTRAP_INCOMPLETE"])
def test_unattended_incomplete_or_fresh_install_requires_legal_mode(legal, monkeypatch, state):
    monkeypatch.setattr(installer, "production_terminal", no_terminal)
    with pytest.raises(eula.EULAError, match="--eula-agpl-only"):
        legal([], state=state)
    with pytest.raises(eula.EULAError, match="controlling terminal"):
        legal(INTERACTIVE, state=state)


@pytest.mark.skipif(sys.platform != "linux", reason="Requires a Linux controlling pseudo-terminal")
def test_installer_selection_uses_controlling_terminal_instead_of_piped_stdin(legal, release_case):
    root = Path(__file__).resolve().parents[2]
    script = """
import fcntl
import os
import sys
import termios
from pathlib import Path

tty, root, legal = sys.argv[1:]
fcntl.ioctl(int(tty), termios.TIOCSCTTY, 0)
os.close(int(tty))
sys.path.insert(0, root)
from deploy.lib import eula_installer as installer
from deploy.lib.eula_modes import parse_legal_mode

def unexpected():
    raise RuntimeError("AGPL-only invoked a verification dependency")

installer._ensure_minisign = unexpected
installer.preflight(
    parse_legal_mode([]), "PRISTINE", Path(legal),
    Path("/unused"), installer.SoftwareRelease("0" * 40),
)
"""
    master, slave = os.openpty()
    try:
        os.write(master, b"en\n2\n")
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-S",
                "-c",
                script,
                str(slave),
                str(root),
                str(release_case.legal),
            ],
            pass_fds=(slave,),
            start_new_session=True,
            input=b"de\n3\n",
            capture_output=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert b"AGPL-only selected" in result.stdout
        os.set_blocking(master, False)
        blocks = []
        while True:
            try:
                blocks.append(os.read(master, 4096))
            except BlockingIOError:
                break
        assert b"Synthetic safety notice en" in b"".join(blocks)
        assert b"Cancel installation" in b"".join(blocks)
    finally:
        os.close(slave)
        os.close(master)


def test_preview_exports_without_terminal_or_evidence(legal, release_case, etc_base, monkeypatch):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    target = etc_base.parent / "preview directory"
    legal(["--eula-preview", str(target)], state="preview")
    assembled = eula.assemble_agreement_set(
        eula.verify_document_set(release_case.legal, transport=release_case.transport)
    )
    assert (target / "EULA.de.md").read_bytes() == assembled.german.content
    assert (target / "EULA.en.md").read_bytes() == assembled.english.content
    summary = json.loads((target / "EULA-digests.json").read_bytes())
    assert summary["agreement_set_sha256"] == assembled.agreement_set_sha256
    assert not (etc_base / "eula").exists()


def test_preview_cannot_create_an_evidence_store_as_its_destination(legal, etc_base):
    with pytest.raises(eula.EULAError, match="outside the installation and evidence state"):
        legal(["--eula-preview", str(etc_base / "eula")], state="preview")
    assert not (etc_base / "eula").exists()


@pytest.mark.parametrize(
    ("choices", "reason"),
    [
        (["de", "3"], "Installation cancelled"),
        (["de", "0"], "EULA cancelled"),
        (["en", "5"], "EULA declined"),
    ],
)
def test_cancel_or_explicit_decline_stops(legal, etc_base, monkeypatch, choices, reason):
    terminal(monkeypatch, choices)
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    with pytest.raises(eula.EULAError, match=reason):
        legal([] if choices[1] == "3" else INTERACTIVE)
    assert not (etc_base / "eula").exists()


def test_decline_from_menu_requires_separate_explicit_agpl_choice(
    legal, etc_base, monkeypatch, capsys
):
    terminal(monkeypatch, ["en", "1", "5", "", "2"])
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    legal([])
    assert "AGPL-only selected" in capsys.readouterr().out
    assert not (etc_base / "eula").exists()


def test_verification_failure_does_not_fall_back(legal, etc_base, monkeypatch, capsys):
    terminal(monkeypatch, ["en", "1"])
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)

    def fail(_directory):
        raise eula.EULAError("Synthetic document verification failure")

    monkeypatch.setattr(installer, "verify_document_set", fail)
    with pytest.raises(eula.EULAError, match="verification failure"):
        legal([])
    assert "AGPL-only selected" not in capsys.readouterr().out
    assert not (etc_base / "eula").exists()


def test_terminal_disconnection_before_the_workflow_closes_prevents_persistence(
    legal, etc_base, monkeypatch
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)

    @contextmanager
    def disconnect_on_close():
        yield eula_acceptance.Terminal(io.StringIO("\n".join(affirmative()) + "\n"), io.StringIO())
        raise OSError("Synthetic terminal disconnection")

    monkeypatch.setattr(installer, "production_terminal", disconnect_on_close)
    with pytest.raises(OSError, match="terminal disconnection"):
        legal(INTERACTIVE)
    assert not (etc_base / "eula").exists()


@pytest.mark.parametrize("interrupt_after_publication", [False, True])
def test_manual_persistence_and_reconciliation_by_original_uuid(
    legal, store, etc_base, monkeypatch, capsys, interrupt_after_publication
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    language = "en" if interrupt_after_publication else "de"
    transcript = terminal(monkeypatch, affirmative(language))
    etc_base.rmdir()  # Real persistence establishes the protected state base.
    if interrupt_after_publication:
        original_open = eula_evidence._Files.open

        @contextmanager
        def fail_on_close(directory, *, create=False):
            with original_open(directory, create=create) as files:
                yield files
            if create:
                raise KeyboardInterrupt

        monkeypatch.setattr(eula_evidence._Files, "open", fail_on_close)
    legal(INTERACTIVE)
    output = capsys.readouterr()
    records = list((etc_base / "eula" / "acceptances").iterdir())
    assert len(records) == 1
    acceptance_id = records[0].name
    assert acceptance_id in output.out
    assert ("reconciled" in output.out) == interrupt_after_publication
    assert (acceptance_id in output.err) == interrupt_after_publication
    stored = store.read_historical(acceptance_id)
    assert stored.software == SOFTWARE
    assert stored.acceptance.presentation_language == language
    assert stored.acceptance.accepted_at.utcoffset().total_seconds() == 0
    assert stored.acceptance.organization_legal_name == ORGANIZATION
    assert os.stat(etc_base).st_mode & 0o777 == 0o750
    assert "Alex Example" in transcript.getvalue()
    for private in (ORGANIZATION, "Alex Example", "Duty Chief"):
        assert private not in output.out + output.err


def test_reuse_and_explicit_uuid_repair_offline_across_software_commits(
    legal, store, etc_base, monkeypatch, capsys
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, affirmative("en"))
    legal(INTERACTIVE)
    reference = etc_base / "eula" / "current-acceptance.json"
    acceptance_id = json.loads(reference.read_bytes())["acceptance_id"]
    monkeypatch.setattr(installer, "verify_document_set", unexpected)
    monkeypatch.setattr(installer, "run_interactive_acceptance", unexpected)
    another_release = eula_evidence.SoftwareRelease("5" * 40)
    terminal(monkeypatch, ["en", ORGANIZATION, "YES", ""])
    legal(INTERACTIVE, state="ESTABLISHED", software=another_release)
    assert "applicable supplementary EULA evidence verified" in capsys.readouterr().out
    reference.unlink()
    terminal(monkeypatch, ["en", ORGANIZATION, "YES", acceptance_id])
    legal(INTERACTIVE)
    assert "evidence reconciled" in capsys.readouterr().out
    assert store.read_historical(acceptance_id).software == SOFTWARE
    assert list((etc_base / "eula" / "acceptances").iterdir())[0].name == acceptance_id


@pytest.mark.parametrize("change", ["organization", "revision"])
def test_mismatch_requires_fresh_manual_acceptance(
    legal, store, release_case, etc_base, monkeypatch, change
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, affirmative("en"))
    legal(INTERACTIVE)
    organization = ORGANIZATION
    if change == "revision":
        release_case.manifest["agreement_revision"] += 1
        release_case.save()
    else:
        organization = "Another Synthetic Organization"
    opts = affirmative("en")[1:]
    opts[1] = organization
    tty = terminal(monkeypatch, ["en", organization, "YES", "", *opts])
    legal(INTERACTIVE, state="ESTABLISHED")
    assert "Explicit manual acceptance is required" in tty.getvalue()
    records = list((etc_base / "eula" / "acceptances").iterdir())
    assert len(records) == 2
    current = json.loads((etc_base / "eula" / "current-acceptance.json").read_bytes())
    record = store.read_historical(current["acceptance_id"]).acceptance
    assert record.organization_legal_name == organization
    assert record.agreements.agreement_revision == release_case.manifest["agreement_revision"]
