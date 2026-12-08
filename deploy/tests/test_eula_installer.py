# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Installer legal preflight in a synthetic release without provider traffic."""

import base64
import io
import json
import os
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from stat import S_IMODE

import pytest

from deploy.lib import eula, eula_acceptance, eula_evidence, eula_status
from deploy.lib import eula_installer as installer
from deploy.lib.eula_modes import parse_legal_mode
from deploy.lib.safety_notice import read_licensing_information, read_safety_notices
from deploy.tests import test_eula_evidence
from deploy.tests.test_eula_acceptance import affirmative

ORGANIZATION = test_eula_evidence.ORGANIZATION
etc_base = test_eula_evidence.etc_base
offline_release = test_eula_evidence.offline_release
release_case = test_eula_evidence.release_case
store = test_eula_evidence.store

SOFTWARE = eula_evidence.SoftwareRelease("4" * 40, "release/synthetic")
INTERACTIVE = ["--eula-interactive"]
REAL_VERIFIER = eula._run


def unexpected(*args, **kwargs):
    pytest.fail("Unexpected network, dependency or terminal call")


@pytest.fixture
def preflight_state(release_case, monkeypatch, etc_base, store):
    for language in ("de", "en"):
        (release_case.legal / f"SAFETY-NOTICE.{language}.md").write_text(
            f"Synthetic safety notice {language}\n\n**Revision:** 1\n", encoding="utf-8"
        )
    (release_case.legal.parent / "LICENSE").write_bytes(b"Synthetic AGPL document\n")
    for language in ("de", "en"):
        (release_case.legal / f"AGPL-ADDITIONAL-TERMS.{language}.md").write_bytes(
            f"Synthetic Section 7 terms ({language})\n\n**Revision:** 1\n".encode()
        )
    monkeypatch.setattr(installer, "_ensure_minisign", unexpected)
    monkeypatch.setattr(installer, "production_terminal", unexpected)

    state_holder = [eula_status.InfrastructureProjection(None)]
    monkeypatch.setattr(installer, "read_projection", lambda: state_holder[0])

    def run(args, state="PRISTINE", software=SOFTWARE, *, prepare=False):
        pending = installer.preflight(
            parse_legal_mode(args),
            state,
            release_case.legal,
            etc_base,
            software,
            prepare_safety=prepare,
        )
        if pending is not None:
            state_holder[0] = pending
        return pending

    return run, state_holder


@pytest.fixture
def fresh_legal(preflight_state):
    return preflight_state[0]


@pytest.fixture
def legal(preflight_state, release_case, monkeypatch):
    # Other evidence lifecycle scenarios begin with the current factual information.
    recorded_at = "2026-01-01T00:00:00.000000Z"
    licensing = eula_status.DocumentAcknowledgment(
        read_licensing_information(release_case.legal)[1], recorded_at
    )
    run, state_holder = preflight_state
    state_holder[0] = replace(state_holder[0], licensing=licensing)
    monkeypatch.setattr(installer, "installer_acknowledgment", lambda *args: recorded_at)
    return run


@pytest.mark.parametrize("args", [[], ["--eula-agpl-only"], INTERACTIVE])
@pytest.mark.parametrize("state", ["PRISTINE", "BOOTSTRAP_INCOMPLETE"])
def test_fresh_install_requires_acknowledgment_in_each_mode(
    fresh_legal, etc_base, store, monkeypatch, args, state
):
    monkeypatch.setattr(installer, "production_terminal", no_terminal)
    with pytest.raises(eula.EULAError, match="--prepare-safety-acknowledgment"):
        fresh_legal(args, state=state)
    terminal(monkeypatch, ["en", "yes", "2", "0"])
    with pytest.raises(eula.EULAError, match="cancelled before safety acknowledgment"):
        fresh_legal(args, state=state)
    assert not (etc_base / "safety").exists()
    assert not (etc_base / "eula").exists()


def test_preparation_is_local_protected_and_reusable_for_the_same_notice(
    fresh_legal, release_case, etc_base, store, monkeypatch
):
    display = terminal(monkeypatch, ["en", "D", "ACKNOWLEDGE"])
    assert fresh_legal([], prepare=True) is None
    transcript = display.getvalue()
    assert "Synthetic safety notice de" in transcript and "Synthetic safety notice en" in transcript
    assert "GNU AGPLv3" not in transcript
    safety = etc_base / "safety"
    (evidence,) = safety.iterdir()
    assert S_IMODE(safety.stat().st_mode) == 0o700
    assert S_IMODE(evidence.stat().st_mode) == 0o600
    stored = json.loads(evidence.read_bytes())
    assert datetime.fromisoformat(stored.pop("acknowledged_at")).tzinfo is UTC
    assert stored == read_safety_notices(release_case.legal)[1]
    monkeypatch.setattr(installer, "production_terminal", no_terminal)
    projection = fresh_legal(["--eula-agpl-only"])
    assert projection.safety and projection.decision.mode == "agpl_only"
    assert projection.licensing is None
    assert not (etc_base / "eula").exists()
    notice = release_case.legal / "SAFETY-NOTICE.en.md"
    notice.write_bytes(notice.read_bytes() + b"\nChanged content.\n")
    with pytest.raises(eula.EULAError, match="--prepare-safety-acknowledgment"):
        fresh_legal(["--eula-agpl-only"])
    assert evidence.is_file()
    assert fresh_legal(["--eula-agpl-only"], state="ESTABLISHED") is None
    assert fresh_legal([], state="ESTABLISHED") is None


def manual_lines(language="de"):
    lines = affirmative(language)
    return [lines[0], "1", *lines[1:]]


def terminal(monkeypatch, lines):
    output = io.StringIO()
    tty = eula_acceptance.Terminal(io.StringIO("".join(line + "\n" for line in lines)), output)
    monkeypatch.setattr(installer, "production_terminal", lambda: nullcontext(tty))
    return output


@contextmanager
def no_terminal():
    raise eula.EULAError("Synthetic absent controlling terminal")
    yield


@pytest.mark.parametrize(("lang", "model_choice"), [("", "1"), ("en", "2")])
def test_selection_requires_explicit_choice_and_displays_safety_first(
    fresh_legal, monkeypatch, etc_base, lang, model_choice, release_case
):
    language = lang or "de"
    confirm = "BESTÄTIGEN" if language == "de" else "ACKNOWLEDGE"
    wrong = "ACKNOWLEDGE" if language == "de" else "BESTÄTIGEN"
    output = terminal(
        monkeypatch,
        [
            lang,
            wrong,
            confirm,
            "L",
            "D",
            "E",
            wrong,
            confirm,
            "L",
            "D",
            "E",
            "2",
            "yes",
            model_choice,
        ],
    )
    result = fresh_legal([])
    assert result.acceptance is None
    assert result.operating_model is (
        eula_status.OperatingModel.SELF_HOSTED
        if model_choice == "1"
        else eula_status.OperatingModel.HOSTED
    )
    display = output.getvalue()
    assert display.count(f"Synthetic safety notice {language}") == 1
    assert display.count(installer.PROMPTS[language]) == 1
    assert display.count(eula_acceptance.invalid_selection(language)) == 6
    for document in read_licensing_information(release_case.legal)[0].values():
        assert display.count(document.decode()) == 1
    # Document options remain in factual licensing, with only decisions in legal mode.
    import re

    menus = [re.findall(r"^  (\S+) +\S.*$", piece, flags=re.M) for piece in display.split("-" * 60)]
    assert ["D", "E", confirm, "0"] in menus
    assert ["L", "D", "E", confirm, "0"] in menus
    _, selection = display.split(installer.PROMPTS[language], 1)
    selection = selection.split("FireDash Server —", 1)[0]
    decision_menus = [
        re.findall(r"^  (\S+) +\S.*$", piece, flags=re.M) for piece in selection.split("-" * 60)[1:]
    ]
    assert decision_menus == [["1", "2", "0"]] * 4
    assert "records no acceptance" not in selection and "erfasst keine Zustimmung" not in selection
    assert not (etc_base / "eula").exists()


def test_explicit_agpl_only_and_established_maintenance_need_no_verification(
    fresh_legal, monkeypatch, etc_base
):
    monkeypatch.setattr(installer, "verify_document_set", unexpected)
    output = terminal(monkeypatch, ["en", "ACKNOWLEDGE", "ACKNOWLEDGE"])
    projection = fresh_legal(["--eula-agpl-only"])
    assert "Synthetic safety notice en" in output.getvalue()
    assert projection.decision.mode == "agpl_only"
    assert projection.safety and projection.licensing
    monkeypatch.setattr(installer, "production_terminal", no_terminal)
    assert fresh_legal([], state="ESTABLISHED") is None
    assert not (etc_base / "eula").exists()


@pytest.mark.parametrize("state", ["PRISTINE", "BOOTSTRAP_INCOMPLETE"])
def test_unattended_incomplete_or_fresh_install_requires_legal_mode(legal, monkeypatch, state):
    monkeypatch.setattr(installer, "production_terminal", no_terminal)
    with pytest.raises(eula.EULAError, match="--eula-agpl-only"):
        legal([], state=state)
    with pytest.raises(eula.EULAError, match="controlling terminal"):
        legal(INTERACTIVE, state=state)


@pytest.mark.skipif(sys.platform != "linux", reason="Requires a Linux controlling pseudo-terminal")
@pytest.mark.parametrize("fresh", [True, False])
def test_installer_selection_uses_controlling_terminal_instead_of_piped_stdin(
    fresh_legal, release_case, etc_base, fresh
):
    root = Path(__file__).resolve().parents[2]
    script = """
import fcntl
import os
import sys
import termios
from pathlib import Path

tty, root, legal, etc, state = sys.argv[1:]
fcntl.ioctl(int(tty), termios.TIOCSCTTY, 0)
os.close(int(tty))
sys.path.insert(0, root)
from deploy.lib import eula_evidence_fs, eula_installer as installer
from deploy.lib.eula_modes import parse_legal_mode

def unexpected():
    raise RuntimeError("AGPL-only invoked a verification dependency")

eula_evidence_fs._store_owner = lambda: eula_evidence_fs._Owner(
    os.geteuid(), os.getegid(), frozenset({os.geteuid(), os.stat("/").st_uid})
)
installer._ensure_minisign = unexpected
installer.read_projection = lambda: installer.InfrastructureProjection(None)
installer.preflight(
    parse_legal_mode(["--eula-agpl-only"] if state == "PRISTINE" else []),
    state, Path(legal), Path(etc), installer.SoftwareRelease("0" * 40),
)
"""
    master, slave = os.openpty()
    try:
        os.write(
            master,
            b"en\nACKNOWLEDGE\nACKNOWLEDGE\n" if fresh else b"en\nACKNOWLEDGE\nACKNOWLEDGE\n2\n1\n",
        )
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
                str(etc_base),
                "PRISTINE" if fresh else "ESTABLISHED",
            ],
            pass_fds=(slave,),
            start_new_session=True,
            input=b"de\n3\n",
            capture_output=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert b"without the supplementary EULA selected" in result.stdout
        os.set_blocking(master, False)
        blocks = []
        while True:
            try:
                blocks.append(os.read(master, 4096))
            except BlockingIOError:
                break
        assert b"Synthetic safety notice en" in b"".join(blocks)
        expected = b"Licensing acknowledgment recorded" if fresh else b"Supplementary agreement"
        assert expected in b"".join(blocks)
        assert (etc_base / "safety").is_dir()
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
        (["en", "0"], "Installation cancelled"),
        (["de", "1", "0"], "Vereinbarung abgebrochen"),
        (["en", "1", "4"], "EULA declined"),
    ],
)
def test_cancel_or_explicit_decline_stops(legal, etc_base, monkeypatch, choices, reason):
    terminal(monkeypatch, choices)
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    with pytest.raises(eula.EULAError, match=reason):
        legal([] if choices[1] == "0" else INTERACTIVE)
    assert not (etc_base / "eula").exists()


@pytest.mark.parametrize("language", ["en", "de"])
def test_decline_from_menu_requires_separate_explicit_agpl_choice(
    legal, etc_base, monkeypatch, language
):
    transcript = terminal(monkeypatch, [language, "1", "2", "4", "", "2"])
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    result = legal([])
    assert result.decision.mode == "agpl_only"
    assert result.licensing
    assert eula_acceptance.invalid_selection(language) in transcript.getvalue()
    assert not (etc_base / "eula").exists()


def test_verification_failure_does_not_fall_back(legal, etc_base, monkeypatch, capsys):
    terminal(monkeypatch, ["en", "1", "2"])
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)

    def fail(_directory):
        raise eula.EULAError("Synthetic document verification failure")

    monkeypatch.setattr(installer, "verify_document_set", fail)
    with pytest.raises(eula.EULAError, match="verification failure"):
        legal([])
    assert "without the supplementary EULA selected" not in capsys.readouterr().out
    assert not (etc_base / "eula").exists()


def test_terminal_disconnection_before_the_workflow_closes_prevents_persistence(
    legal, etc_base, monkeypatch
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)

    @contextmanager
    def disconnect_on_close():
        yield eula_acceptance.Terminal(io.StringIO("\n".join(manual_lines()) + "\n"), io.StringIO())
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
    transcript = terminal(monkeypatch, manual_lines(language))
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


@pytest.mark.parametrize("language", ["en", "de"])
def test_reuse_and_explicit_uuid_repair_offline_across_software_commits(
    legal, store, etc_base, monkeypatch, language
):
    confirm = "JA" if language == "de" else "YES"
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    legal(INTERACTIVE)
    reference = etc_base / "eula" / "current-acceptance.json"
    acceptance_id = json.loads(reference.read_bytes())["acceptance_id"]
    monkeypatch.setattr(installer, "verify_document_set", unexpected)
    monkeypatch.setattr(installer, "run_interactive_acceptance", unexpected)
    another_release = eula_evidence.SoftwareRelease("5" * 40)
    output = terminal(monkeypatch, [language, ORGANIZATION, confirm, ""])
    legal(INTERACTIVE, state="ESTABLISHED", software=another_release)
    assert (
        "Bestehende Zustimmung erfolgreich geprüft"
        if language == "de"
        else "Existing acceptance successfully verified"
    ) in output.getvalue()
    reference.unlink()
    output = terminal(monkeypatch, [language, ORGANIZATION, confirm, "invalid-id", acceptance_id])
    legal(INTERACTIVE)
    assert (
        "Zustimmungsnachweis wiederhergestellt"
        if language == "de"
        else "Acceptance record recovered"
    ) in output.getvalue()
    assert eula_acceptance.invalid_selection(language) in output.getvalue()
    assert json.loads(reference.read_bytes())["acceptance_id"] == acceptance_id
    assert store.read_historical(acceptance_id).software == SOFTWARE
    assert list((etc_base / "eula" / "acceptances").iterdir())[0].name == acceptance_id


@pytest.mark.parametrize("change", ["organization", "revision"])
def test_mismatch_requires_fresh_manual_acceptance(
    legal, store, release_case, etc_base, monkeypatch, change, retained_projection
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    installer.publish_projection(legal(INTERACTIVE))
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
    assert (
        "The saved acceptance belongs to a different operating organization"
        if change == "organization"
        else "The saved acceptance does not apply to the current agreement"
    ) in tty.getvalue()
    assert "you must review it and give explicit consent" in tty.getvalue()
    records = list((etc_base / "eula" / "acceptances").iterdir())
    assert len(records) == 2
    current = json.loads((etc_base / "eula" / "current-acceptance.json").read_bytes())
    record = store.read_historical(current["acceptance_id"]).acceptance
    assert record.organization_legal_name == organization
    assert record.agreements.agreement_revision == release_case.manifest["agreement_revision"]


def test_cancel_at_operating_model_and_optional_existing_declaration(legal, etc_base, monkeypatch):
    terminal(monkeypatch, ["de", "2", "0"])
    with pytest.raises(eula.EULAError, match="Installation abgebrochen"):
        legal([])
    assert not (etc_base / "eula").exists()

    terminal(monkeypatch, ["en", "2", "0"])
    postponed = legal([], state="ESTABLISHED")
    assert postponed.operating_model is None and postponed.decision.mode == "agpl_only"
    tty = terminal(monkeypatch, [])
    assert legal([], state="ESTABLISHED") is None
    assert not tty.getvalue()


@pytest.fixture
def status_directory(tmp_path, monkeypatch):
    uid = os.getuid()
    root_uid = os.stat("/").st_uid
    monkeypatch.setattr(
        eula_status,
        "_trusted_ancestor",
        lambda info: info.st_uid in {root_uid, uid} and not info.st_mode & 0o022,
    )
    return tmp_path / "legal-status"


@pytest.fixture
def projection_directory(status_directory, monkeypatch):
    uid, gid = os.getuid(), os.getgid()
    monkeypatch.setattr(eula_status, "_owner", lambda: (uid, gid))
    return status_directory


@pytest.mark.parametrize("language", ["en", "de"])
@pytest.mark.parametrize("state", ["PRISTINE", "BOOTSTRAP_INCOMPLETE"])
def test_incomplete_install_explains_reuse_without_requesting_consent(
    fresh_legal, status_directory, monkeypatch, store, language, state
):
    german = language == "de"
    acknowledgment = "BESTÄTIGEN" if german else "ACKNOWLEDGE"
    confirm_operator = "JA" if german else "YES"
    monkeypatch.setattr(
        installer, "read_projection", lambda: eula_status.read_projection(status_directory)
    )
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    initial = terminal(
        monkeypatch, [language, acknowledgment, acknowledgment, "1", *manual_lines(language)[1:]]
    )
    first = fresh_legal([])
    assert ("Erstinstallation." if german else "First installation.") in initial.getvalue()
    acceptance_id = first.acceptance.acceptance_id
    before = store.read_historical(acceptance_id)

    monkeypatch.setattr(installer, "_manual_outcome", unexpected)
    tty = terminal(monkeypatch, [language, "1", "1", ORGANIZATION, confirm_operator, ""])
    resumed = fresh_legal([], state=state)
    assert resumed.safety == first.safety
    assert resumed.licensing == first.licensing
    assert resumed.acceptance.acceptance_id == acceptance_id
    assert resumed.acceptance.accepted_at == first.acceptance.accepted_at
    assert store.read_historical(acceptance_id) == before
    assert not status_directory.exists()
    messages = (
        (
            "Die Einrichtung der Infrastruktur wurde noch nicht vollständig abgeschlossen",
            "Kenntnisnahme der aktuellen Sicherheitshinweise ist bereits gespeichert",
            "Kenntnisnahme der aktuellen Lizenzinformationen ist bereits gespeichert",
            "Bei erfolgreicher Prüfung ist keine erneute Vertragsannahme erforderlich",
            "Bestehende Zustimmung prüfen und Installation fortsetzen",
            "Vereinbarung erneut prüfen",
            "Ohne ergänzende Vereinbarung fortfahren",
            "Installation abbrechen",
            "Diese Auswahl stellt keine erneute Vertragsannahme dar",
            "exakten rechtlichen Namen der tatsächlichen Betreiberorganisation",
            "Bestätigen Sie, dass die angegebene Organisation",
            "falls sie Ihnen nach einem früheren Fehler angezeigt wurde",
            "Enter für die normale Prüfung",
            "Bestehende Zustimmung erfolgreich geprüft",
            "Die technische Installation wird fortgesetzt",
        )
        if german
        else (
            "Infrastructure setup is still incomplete",
            "acknowledgment of the current safety notices is already saved",
            "acknowledgment of the current licensing information is already saved",
            "If verification succeeds, no renewed contractual acceptance is required",
            "Verify existing acceptance and continue installation",
            "Review the agreement again",
            "Continue without the supplementary agreement",
            "Cancel installation",
            "This choice does not accept the agreement again",
            "exact legal name of the actual operating organization",
            "Confirm that the organization you entered operates",
            "If a previous error displayed a record ID (UUID)",
            "Press Enter for normal verification",
            "Existing acceptance successfully verified",
            "Technical installation will continue",
        )
    )
    transcript = tty.getvalue()
    positions = [transcript.index(message) for message in messages]
    assert positions == sorted(positions)
    assert "Synthetic safety notice en" not in transcript

    terminal(monkeypatch, [language, "1", "1", ORGANIZATION, "0"])
    with pytest.raises(eula.EULAError, match="wurde nicht bestätigt|was not confirmed"):
        fresh_legal([], state=state)

    terminal(monkeypatch, [language, "2", "1"])
    agpl = fresh_legal([], state="BOOTSTRAP_INCOMPLETE")
    assert agpl.decision.mode == "agpl_only" and agpl.acceptance is None
    assert store.read_historical(acceptance_id) == before


@pytest.mark.parametrize("problem", ["missing-reference", "invalid-reference"])
@pytest.mark.parametrize("choice", ["1", "3"])
def test_recovery_does_not_replace_unresolved_reference(
    fresh_legal, preflight_state, etc_base, store, monkeypatch, problem, choice
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, ["en", "ACKNOWLEDGE", "ACKNOWLEDGE", *manual_lines("en")[1:]])
    first = fresh_legal(INTERACTIVE)
    preflight_state[1][0] = eula_status.InfrastructureProjection(None)
    before = store.read_historical(first.acceptance.acceptance_id)
    reference = etc_base / "eula/current-acceptance.json"
    if problem == "missing-reference":
        reference.unlink()
    else:
        reference.write_bytes(b"synthetic invalid reference")
    monkeypatch.setattr(installer, "_manual_outcome", unexpected)
    verify = [ORGANIZATION, "YES", ""] if choice == "1" else []
    terminal(monkeypatch, ["en", choice, "1", *verify])
    message = (
        "cannot identify a record for normal verification"
        if problem == "missing-reference"
        else "The current acceptance record could not be verified"
    )
    with pytest.raises(eula.EULAError, match=message):
        fresh_legal([], state="BOOTSTRAP_INCOMPLETE")
    assert store.read_historical(first.acceptance.acceptance_id) == before
    if problem == "missing-reference":
        assert not reference.exists()
    else:
        assert reference.read_bytes() == b"synthetic invalid reference"


def test_recovery_can_choose_new_review_and_decline(
    fresh_legal, preflight_state, monkeypatch, store
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, ["en", "ACKNOWLEDGE", "ACKNOWLEDGE", *manual_lines("en")[1:]])
    first = fresh_legal(INTERACTIVE)
    preflight_state[1][0] = eula_status.InfrastructureProjection(None)
    before = store.read_historical(first.acceptance.acceptance_id)
    tty = terminal(monkeypatch, ["en", "3", "1", "4", "2"])
    result = fresh_legal([], state="BOOTSTRAP_INCOMPLETE")
    assert result.decision.mode == "agpl_only" and result.acceptance is None
    assert "Supplementary agreement declined" in tty.getvalue()
    assert "Enter the exact legal name of the actual operating organization" not in tty.getvalue()
    assert store.read_historical(first.acceptance.acceptance_id) == before


def test_failure_notice_reports_only_still_saved_records(
    fresh_legal, tmp_path, etc_base, monkeypatch, capsys
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, ["en", "ACKNOWLEDGE", "ACKNOWLEDGE", *manual_lines("en")[1:]])
    first = fresh_legal(INTERACTIVE)
    staged = tmp_path / "status"
    staged.write_bytes(first.encode())
    installer.main(["explain-retry", str(staged), str(etc_base)])
    output = capsys.readouterr()
    assert "safety notices is still saved" in output.err
    assert "licensing information is still saved" in output.err
    assert "supplementary acceptance record is still saved" in output.err
    assert first.acceptance.acceptance_id not in output.err
    (licensing,) = (etc_base / "licensing").iterdir()
    licensing.unlink()
    bundle = etc_base / "eula" / "acceptances" / first.acceptance.acceptance_id
    (bundle / "acceptance.json").unlink()
    installer.main(["explain-retry", str(staged), str(etc_base)])
    output = capsys.readouterr()
    assert "safety notices is still saved" in output.err
    assert "licensing information is still saved" not in output.err
    assert "supplementary acceptance record is still saved" not in output.err


def missing_service_group(*args):
    raise KeyError("fire_backend")


@pytest.mark.parametrize("state", ["PRISTINE", "BOOTSTRAP_INCOMPLETE"])
@pytest.mark.parametrize(
    ("args", "mode"), [(["--eula-agpl-only"], "agpl_only"), (INTERACTIVE, "supplementary")]
)
def test_preflight_before_service_group_exists(
    fresh_legal, status_directory, release_case, etc_base, monkeypatch, state, args, mode
):
    directory = status_directory.parent / "fire-backend" / status_directory.name
    monkeypatch.setattr(
        installer, "read_projection", lambda: eula_status.read_projection(directory)
    )
    monkeypatch.setattr(eula_status.grp, "getgrnam", missing_service_group)
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    confirmations = ["ACKNOWLEDGE", "ACKNOWLEDGE"]
    safety_identity = read_safety_notices(release_case.legal)[1]
    licensing_identity = read_licensing_information(release_case.legal)[1]
    if state == "BOOTSTRAP_INCOMPLETE":
        directory.parent.mkdir()
        terminal(monkeypatch, ["en", *confirmations, "0"])
        with pytest.raises(eula.EULAError, match="Installation cancelled"):
            fresh_legal([])
        safety_at = installer.installer_acknowledgment(etc_base, safety_identity)
        licensing_at = installer.installer_licensing_acknowledgment(etc_base, licensing_identity)
        assert safety_at and licensing_at
        confirmations = []

    choices = manual_lines("en")[1:] if mode == "supplementary" else []
    terminal(monkeypatch, ["en", *confirmations, *choices])
    projection = fresh_legal(args, state=state)

    assert projection.decision.mode == mode
    assert (projection.acceptance is not None) == (mode == "supplementary")
    assert projection.safety.identity == safety_identity
    assert projection.licensing.identity == licensing_identity
    if state == "BOOTSTRAP_INCOMPLETE":
        assert projection.safety.acknowledged_at == safety_at
        assert projection.licensing.acknowledged_at == licensing_at
    assert not directory.exists()


@pytest.mark.parametrize(
    "problem",
    [
        "missing-group",
        "unsafe-mode",
        "unsafe-parent",
        "unreadable",
        "dangling-symlink",
        "malformed",
    ],
)
@pytest.mark.parametrize("args", [["--eula-agpl-only"], INTERACTIVE])
def test_fresh_preflight_rejects_existing_invalid_status(
    fresh_legal, projection_directory, etc_base, monkeypatch, problem, args
):
    directory = projection_directory
    if problem == "unsafe-parent":
        parent = directory.with_name("unsafe-parent")
        parent.mkdir()
        parent.chmod(0o770)
        directory = parent / directory.name
    elif problem == "dangling-symlink":
        directory.symlink_to(directory.with_name("missing"), target_is_directory=True)
    else:
        eula_status.publish_projection(eula_status.InfrastructureProjection(None), directory)
    if problem == "missing-group":
        monkeypatch.setattr(eula_status, "_owner", missing_service_group)
    elif problem == "unsafe-mode":
        directory.chmod(0o770)
    elif problem == "unreadable":
        open_fd = eula_status._fd

        def deny_status_open(name, *args, **kwargs):
            if name == directory.name:
                raise PermissionError("Synthetic denial opening the status directory")
            return open_fd(name, *args, **kwargs)

        monkeypatch.setattr(eula_status, "_fd", deny_status_open)
    elif problem == "malformed":
        (directory / eula_status.STATUS_FILE).write_bytes(b"invalid JSON")
    monkeypatch.setattr(
        installer, "read_projection", lambda: eula_status.read_projection(directory)
    )
    terminal(monkeypatch, ["en", "ACKNOWLEDGE", "ACKNOWLEDGE"])
    with pytest.raises(eula.EULAError, match="Could not inspect the protected infrastructure"):
        fresh_legal(args)
    assert not (etc_base / "eula").exists()
    if args == ["--eula-agpl-only"]:
        monkeypatch.setattr(installer, "production_terminal", no_terminal)
        with pytest.raises(eula.EULAError, match="Could not inspect the protected infrastructure"):
            fresh_legal(args)


@pytest.fixture
def retained_projection(legal, preflight_state, projection_directory, monkeypatch):
    def read():
        try:
            return eula_status.read_projection(projection_directory)
        except FileNotFoundError:
            return preflight_state[1][0]

    monkeypatch.setattr(installer, "read_projection", read)
    monkeypatch.setattr(
        installer,
        "publish_projection",
        lambda projection: eula_status.publish_projection(projection, projection_directory),
    )
    monkeypatch.setattr(
        installer,
        "read_accepted_documents",
        lambda acceptance: eula_status.read_accepted_documents(acceptance, projection_directory),
    )
    monkeypatch.setattr(
        installer,
        "read_acceptance_identity",
        lambda acceptance: eula_status.read_acceptance_identity(acceptance, projection_directory),
    )
    monkeypatch.setattr(
        installer,
        "publish_accepted_evidence",
        lambda acceptance, etc, legal_dir, **components: eula_status.publish_accepted_evidence(
            acceptance, etc, legal_dir, projection_directory, **components
        ),
    )
    return projection_directory


@pytest.fixture
def disposable_signatures(release_case, tmp_path, monkeypatch):
    minisign = eula.MINISIGN
    if not os.access(minisign, os.X_OK):
        pytest.skip("Minisign is required for signed projection lifecycle fixtures")
    public = release_case.legal / "provider-signing.pub"
    public.unlink()
    secret = tmp_path / "disposable-lifecycle.key"

    def sign(*args):
        subprocess.run(
            [minisign, *args], check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=20
        )

    try:
        sign("-G", "-W", "-p", str(public), "-s", str(secret))
        key = base64.b64decode(public.read_bytes().splitlines()[1])
        release_case.manifest["key_id"] = key[2:10][::-1].hex().upper()
        for language, entry in release_case.manifest["languages"].items():
            provider = tmp_path / f"synthetic-provider-{language}.md"
            signature = provider.with_suffix(".minisig")
            provider.write_bytes(release_case.transport.payloads[entry["provider_url"]])
            sign("-S", "-s", str(secret), "-m", str(provider), "-x", str(signature))
            release_case.transport.payloads[entry["signature_url"]] = signature.read_bytes()
        release_case.save()
    finally:
        secret.unlink(missing_ok=True)
    monkeypatch.setattr(eula, "_run", REAL_VERIFIER)


@pytest.mark.parametrize("stage", ["interrupted-deployment", "no-stage", "failed-write"])
def test_superseded_scope_stays_retired_without_activation(
    stage,
    retained_projection,
    legal,
    disposable_signatures,
    release_case,
    store,
    etc_base,
    tmp_path,
    monkeypatch,
    capsys,
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    earlier = legal(INTERACTIVE)
    assert earlier.acceptance is not None
    installer.publish_projection(earlier)
    first_id = earlier.acceptance.acceptance_id
    first = store.read_historical(first_id)
    first_bytes = (etc_base / "eula" / "acceptances" / first_id / "acceptance.json").read_bytes()

    def current_id():
        return eula_status.infrastructure_status(
            release_case.legal, directory=retained_projection
        ).applicable_acceptance_id

    assert str(current_id()) == first_id
    original_persist = store.persist

    def persist(self, outcome, software):
        assert current_id() is None
        return original_persist(outcome, software)

    monkeypatch.setattr(installer.EvidenceStore, "persist", persist)
    monkeypatch.setattr(
        installer, "__file__", str(release_case.legal.parent / "deploy/lib/eula_installer.py")
    )
    terminal(monkeypatch, ["en", "", *affirmative("en")[1:]])
    staged = tmp_path / "staged-status"
    if stage == "failed-write":
        original_open = Path.open

        def open_file(path, *args, **kwargs):
            if path == staged:
                # Inject a write failure after exclusive creation.
                class Unwritable(io.BytesIO):
                    def write(self, data):
                        raise OSError("synthetic staging write failure")

                path.touch()
                return Unwritable()
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", open_file)
    assert (
        installer.main(
            [
                "ESTABLISHED",
                str(etc_base),
                SOFTWARE.resolved_commit_sha,
                "0",
                "",
                "" if stage == "no-stage" else str(staged),
                *INTERACTIVE,
            ]
        )
        == 0
    )
    if stage == "interrupted-deployment":
        assert staged.is_file()
        # The installer exits before activation and discards its private stage.
        staged.unlink()
    else:
        assert not staged.exists()
    assert ("could not stage" in capsys.readouterr().err) == (stage == "failed-write")
    assert current_id() is None
    assert installer.read_projection() == replace(earlier, acceptance=None, decision=None)
    second = store.find_applicable(release_case.legal, ORGANIZATION)
    assert second is not None and second.acceptance_id != first_id
    assert second.acceptance.agreement_set_sha256 == first.acceptance.agreement_set_sha256
    assert store.read_historical(first_id) == first
    assert (
        etc_base / "eula" / "acceptances" / first_id / "acceptance.json"
    ).read_bytes() == first_bytes

    monkeypatch.setattr(installer, "production_terminal", no_terminal)
    monkeypatch.setattr(installer, "_ensure_minisign", unexpected)
    assert legal([], state="ESTABLISHED") is None
    assert legal(["--eula-agpl-only"], state="ESTABLISHED").acceptance is None
    assert current_id() is None


def test_verified_projection_is_private_offline_and_release_bound(
    legal, monkeypatch, store, release_case, projection_directory
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    projection = legal(INTERACTIVE)
    assert projection.acceptance is not None
    record = store.read_historical(projection.acceptance.acceptance_id).acceptance
    assert projection.acceptance.agreement_set_sha256 == record.agreement_set_sha256
    raw = projection.encode()
    for private in (ORGANIZATION, "Alex Example", "Duty Chief"):
        assert private.encode() not in raw
    assert record.agreements.german.content not in raw
    assert set(json.loads(raw)["acceptance"]) == {
        "acceptance_id",
        "agreement_version",
        "agreement_revision",
        "provider_revision",
        "agreement_set_sha256",
        "manifest_sha256",
        "public_key_sha256",
        "accepted_at",
        "verified_at",
    }

    eula_status.publish_projection(projection, projection_directory)
    status_file = projection_directory / eula_status.STATUS_FILE
    assert S_IMODE(projection_directory.stat().st_mode) == 0o750
    assert S_IMODE(status_file.stat().st_mode) == 0o640
    assert status_file.read_bytes() == raw

    monkeypatch.setattr(eula, "CurlTransport", unexpected)
    monkeypatch.setattr(eula_evidence, "verify_retained_signatures", unexpected)

    def state():
        return eula_status.infrastructure_status(
            release_case.legal, directory=projection_directory
        ).state

    assert state() is eula_status.InfrastructureState.ACCEPTED
    template = release_case.legal / "EULA.public.de.md"
    exact = template.read_bytes()
    template.write_bytes(exact + b"\n")
    assert state() is eula_status.InfrastructureState.UNAVAILABLE
    template.write_bytes(exact)
    manifest = release_case.legal / "provider-manifest.json"
    manifest.write_bytes(manifest.read_bytes() + b"\n")
    assert state() is eula_status.InfrastructureState.UNAVAILABLE
    release_case.manifest["agreement_revision"] += 1
    release_case.save()
    assert state() is eula_status.InfrastructureState.NEW_REVISION
    status_file.write_bytes(b'{"schema_version": 1, "schema_version": 1}')
    assert state() is eula_status.InfrastructureState.UNAVAILABLE
    status_file.unlink()
    assert state() is eula_status.InfrastructureState.UNAVAILABLE


def test_failed_scope_replacement_cannot_keep_earlier_acceptance_current(
    legal, monkeypatch, store, release_case, projection_directory
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    earlier = legal(INTERACTIVE)
    eula_status.publish_projection(earlier, projection_directory)

    def failed_write(_fd, _content):
        raise OSError("synthetic disk write failure")

    monkeypatch.setattr(eula_status, "_write_all", failed_write)
    with pytest.raises(OSError):
        eula_status.publish_projection(
            eula_status.InfrastructureProjection(earlier.operating_model), projection_directory
        )
    status = eula_status.infrastructure_status(release_case.legal, directory=projection_directory)
    assert status.state is eula_status.InfrastructureState.UNAVAILABLE
    assert earlier.acceptance is not None
    assert store.read_historical(earlier.acceptance.acceptance_id)


def test_projection_rejects_unsafe_paths_and_application_publication(
    release_case, projection_directory, monkeypatch
):
    projection = eula_status.InfrastructureProjection(eula_status.OperatingModel.HOSTED)
    eula_status.publish_projection(projection, projection_directory)
    file = projection_directory / eula_status.STATUS_FILE
    file.chmod(0o660)
    assert (
        eula_status.infrastructure_status(release_case.legal, directory=projection_directory).state
        is eula_status.InfrastructureState.UNAVAILABLE
    )
    assert not eula_status._trusted_ancestor(
        type(
            "Info",
            (),
            {
                "st_uid": -1,
                "st_mode": 0o777,
            },
        )()
    )
    alias = projection_directory.with_name("alias")
    alias.symlink_to(projection_directory, target_is_directory=True)
    with pytest.raises(OSError):
        eula_status.publish_projection(projection, alias)
    monkeypatch.setattr(os, "geteuid", lambda: -1)
    with pytest.raises(eula.EULAError, match="requires root"):
        eula_status.publish_projection(projection, projection_directory)


@pytest.mark.parametrize("explicit", [False, True], ids=["changed-revision", "explicit"])
def test_confirmed_operator_change_does_not_carry_acceptance_to_agpl_maintenance(
    legal, etc_base, monkeypatch, store, retained_projection, release_case, explicit
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    previous = legal(INTERACTIVE)
    installer.publish_projection(previous)
    assert previous.acceptance is not None
    acceptance_id = previous.acceptance.acceptance_id
    historical = store.read_historical(acceptance_id)
    original_revision = release_case.manifest["agreement_revision"]
    decline = ["Different Synthetic Organization", "YES", "", "4"]
    result = None
    if explicit:
        terminal(monkeypatch, ["en", *decline])
        with pytest.raises(eula.EULAError, match="EULA declined"):
            legal(INTERACTIVE, state="ESTABLISHED")
    else:
        terminal(monkeypatch, [])
        assert legal([], state="ESTABLISHED") is None
        release_case.manifest["agreement_revision"] += 1
        release_case.save()
        terminal(monkeypatch, ["en", "1", *decline, "2"])
        result = legal([], state="ESTABLISHED")
        assert result.acceptance is None and result.decision.mode == "agpl_only"
    assert installer.read_projection() == replace(previous, acceptance=None, decision=None)
    if result is not None:
        installer.publish_projection(result)

    # The original agreement can be current again while its retired scope remains absent.
    release_case.manifest["agreement_revision"] = original_revision
    release_case.save()
    monkeypatch.setattr(installer, "production_terminal", no_terminal)
    maintenance = legal(["--eula-agpl-only"], state="ESTABLISHED")
    assert maintenance.acceptance is None and maintenance.decision.mode == "agpl_only"
    installer.publish_projection(maintenance)
    assert (
        eula_status.infrastructure_status(
            release_case.legal, directory=retained_projection
        ).applicable_acceptance_id
        is None
    )
    assert store.read_historical(acceptance_id) == historical
    assert {path.name for path in (etc_base / "eula" / "acceptances").iterdir()} == {acceptance_id}


def test_ordinary_maintenance_preserves_applicable_scope(
    legal, retained_projection, monkeypatch, store
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    previous = legal(INTERACTIVE)
    installer.publish_projection(previous)
    tty = terminal(monkeypatch, [])
    assert legal([], state="ESTABLISHED") is None
    assert not tty.getvalue()
    terminal(monkeypatch, ["en", ORGANIZATION, "YES", ""])
    reused = legal(INTERACTIVE, state="ESTABLISHED")
    assert reused.acceptance.acceptance_id == previous.acceptance.acceptance_id
    assert installer.read_projection() == previous
    monkeypatch.setattr(installer, "production_terminal", no_terminal)
    assert legal([], state="ESTABLISHED") is None
    alternative = legal(["--eula-agpl-only"], state="ESTABLISHED")
    assert alternative.acceptance == previous.acceptance
    assert alternative.decision.mode == "agpl_only"
    assert installer.read_projection() == previous


def test_explicit_repair_retires_previous_scope_before_reference_update(
    legal, retained_projection, monkeypatch, store, release_case
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    previous = legal(INTERACTIVE)
    installer.publish_projection(previous)
    second = store.persist(test_eula_evidence._manual(release_case), SOFTWARE)
    assert previous.acceptance is not None
    store.repair_current(release_case.legal, ORGANIZATION, previous.acceptance.acceptance_id)

    def fail_update(_files, _reference):
        assert installer.read_projection().acceptance is None
        raise OSError("synthetic reference write failure")

    monkeypatch.setattr(eula_evidence._Files, "update_reference", fail_update)
    terminal(monkeypatch, ["en", ORGANIZATION, "YES", second.acceptance_id])
    with pytest.raises(eula.EULAError, match="evidence storage is unsafe, missing or inaccessible"):
        legal(INTERACTIVE, state="ESTABLISHED")
    assert installer.read_projection().acceptance is None
    assert store.read_historical(second.acceptance_id)


def test_failed_retirement_stops_new_acceptance_and_reports_recovery(
    legal, retained_projection, store, etc_base, monkeypatch
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    previous = legal(INTERACTIVE)
    installer.publish_projection(previous)
    assert previous.acceptance is not None
    unlink = os.unlink

    def denied(path, *args, **kwargs):
        if path == eula_status.STATUS_FILE:
            raise PermissionError("synthetic read-only status filesystem")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", denied)
    terminal(monkeypatch, ["en", "", *affirmative("en")[1:]])
    with pytest.raises(
        eula.EULAError, match="Could not confirm durable retirement.*Recovery under AGPLv3"
    ):
        legal(INTERACTIVE, state="ESTABLISHED")
    assert installer.read_projection() == previous
    assert store.read_historical(previous.acceptance.acceptance_id)
    assert len(list((etc_base / "eula" / "acceptances").iterdir())) == 1
    monkeypatch.setattr(installer, "production_terminal", no_terminal)
    assert legal(["--eula-agpl-only"], state="ESTABLISHED").acceptance == previous.acceptance


@pytest.mark.parametrize("change", ["software", "safety", "licensing", "supplementary"])
def test_declined_identity_triggers_only_the_changed_step(
    fresh_legal, release_case, monkeypatch, change
):
    established = terminal(monkeypatch, ["en", "ACKNOWLEDGE", "ACKNOWLEDGE", "2", "1"])
    first = fresh_legal([], state="ESTABLISHED")
    assert first.safety and first.licensing and first.decision.mode == "agpl_only"
    assert "0  Decide later" in established.getvalue()
    if change == "software":
        replies = []
    elif change == "safety":
        path = release_case.legal / "SAFETY-NOTICE.en.md"
        path.write_bytes(path.read_bytes() + b"\nChanged notice\n")
        replies = ["en", "ACKNOWLEDGE"]
    elif change == "licensing":
        path = release_case.legal / "AGPL-ADDITIONAL-TERMS.en.md"
        path.write_bytes(path.read_bytes() + b"\nChanged terms\n")
        replies = ["en", "ACKNOWLEDGE"]
    else:
        release_case.manifest["agreement_revision"] += 1
        release_case.save()
        replies = ["en", "2"]
    output = terminal(monkeypatch, replies)
    result = fresh_legal([], state="ESTABLISHED", software=eula_evidence.SoftwareRelease("8" * 40))
    transcript = output.getvalue()
    if change == "software":
        assert result is None and not transcript
        return
    assert ("Synthetic safety notice en" in transcript) == (change == "safety")
    assert ("Licensing information" in transcript) == (change == "licensing")
    assert (installer.PROMPTS["en"] in transcript) == (change == "supplementary")
    assert "Infrastructure operating model" not in transcript
    assert (result.safety.identity != first.safety.identity) == (change == "safety")
    assert (result.licensing.identity != first.licensing.identity) == (change == "licensing")
    assert (result.decision.agreement_identity != first.decision.agreement_identity) == (
        change == "supplementary"
    )


def test_declining_explicit_supplementary_review_preserves_factual_evidence(
    fresh_legal, etc_base, monkeypatch
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, ["en", "ACKNOWLEDGE", "ACKNOWLEDGE", "1", "4"])
    with pytest.raises(eula.EULAError, match="EULA declined"):
        fresh_legal(INTERACTIVE)
    assert len(list((etc_base / "safety").iterdir())) == 1
    assert len(list((etc_base / "licensing").iterdir())) == 1
    assert not (etc_base / "eula").exists()


def test_previous_status_schema_keeps_existing_operating_model_and_no_invented_acknowledgment():
    legacy = b'{"schema_version":1,"operating_model":"hosted","acceptance":null}'
    projection = eula_status.decode_projection(legacy)
    assert projection.operating_model is eula_status.OperatingModel.HOSTED
    assert projection.safety is None and projection.licensing is None
    assert projection.decision is None
    assert eula_status.decode_projection(projection.encode()) == projection


@pytest.mark.parametrize("known_acknowledgment", [False, True])
def test_legacy_applicable_acceptance_keeps_its_date_without_review_on_update(
    legal, retained_projection, etc_base, monkeypatch, known_acknowledgment
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    previous = legal(INTERACTIVE)
    installer.publish_projection(replace(previous, decision=None, licensing=None))
    if not known_acknowledgment:
        (evidence,) = (etc_base / "licensing").iterdir()
        evidence.unlink()
    monkeypatch.setattr(installer, "_ensure_minisign", unexpected)
    monkeypatch.setattr(installer, "verify_document_set", unexpected)
    output = terminal(monkeypatch, [] if known_acknowledgment else ["en", "ACKNOWLEDGE"])
    updated = legal([], state="ESTABLISHED")
    assert updated.acceptance == previous.acceptance
    assert updated.decision.mode == "supplementary"
    assert updated.decision.decided_at == previous.acceptance.accepted_at
    assert updated.licensing is not None
    assert (updated.licensing == previous.licensing) == known_acknowledgment
    assert ("Licensing information" in output.getvalue()) != known_acknowledgment
    assert installer.PROMPTS["en"] not in output.getvalue()


@pytest.mark.parametrize("language", ["de", "en"])
def test_document_views_and_invalid_input_cannot_acknowledge_licensing(
    fresh_legal, release_case, monkeypatch, etc_base, language
):
    keyword = "BESTÄTIGEN" if language == "de" else "ACKNOWLEDGE"
    transcript = terminal(monkeypatch, [language, keyword, "L", "D", "E", "yes", "0"])
    with pytest.raises(eula.EULAError):
        fresh_legal([])
    assert not (etc_base / "licensing").exists()
    assert not (etc_base / "eula").exists()
    assert eula_acceptance.invalid_selection(language) in transcript.getvalue()


@pytest.mark.parametrize("language", ["en", "de"])
@pytest.mark.parametrize("cancel", [True, False])
def test_licensing_survives_cancel_or_unactivated_deployment(
    preflight_state, release_case, etc_base, monkeypatch, cancel, language
):
    run, projected = preflight_state
    keyword = "ACKNOWLEDGE" if language == "en" else "BESTÄTIGEN"
    answers = [language, keyword, keyword]
    if cancel:
        terminal(monkeypatch, [*answers, "0"])
        with pytest.raises(eula.EULAError, match="Installation (cancelled|abgebrochen)"):
            run([])
    else:
        terminal(monkeypatch, [*answers, "2", "1"])
        assert run([]).licensing
        projected[0] = eula_status.InfrastructureProjection(None)  # Activation never ran.
    assert projected[0].licensing is None
    directory = etc_base / "licensing"
    (path,) = directory.iterdir()
    assert S_IMODE(directory.stat().st_mode) == 0o700
    assert S_IMODE(path.stat().st_mode) == 0o600
    first = json.loads(path.read_bytes())
    original = first.pop("acknowledged_at")
    assert first == read_licensing_information(release_case.legal)[1]
    if cancel:
        output = terminal(monkeypatch, ["en", "2", "1"])
        assert run([]).licensing == eula_status.DocumentAcknowledgment(first, original)
        assert "Licensing information" not in output.getvalue()
    else:
        monkeypatch.setattr(installer, "production_terminal", no_terminal)
        pending = run([], state="ESTABLISHED")
        assert pending.licensing == eula_status.DocumentAcknowledgment(first, original)
        assert pending.acceptance is None and pending.decision is None
    assert not (etc_base / "eula").exists()
    path.chmod(0o640)
    with pytest.raises(eula.EULAError, match="permissions"):
        installer.installer_licensing_acknowledgment(etc_base, first)


def test_existing_projected_licensing_migrates_on_unattended_maintenance(
    legal, etc_base, release_case, monkeypatch
):
    identity = read_licensing_information(release_case.legal)[1]
    assert installer.installer_licensing_acknowledgment(etc_base, identity) is None
    monkeypatch.setattr(installer, "production_terminal", no_terminal)
    assert legal([], state="ESTABLISHED") is None
    assert (
        installer.installer_licensing_acknowledgment(etc_base, identity)
        == "2026-01-01T00:00:00.000000Z"
    )


def test_unattended_backfill_verifies_retained_documents_and_identity_and_keeps_scope(
    legal, retained_projection, etc_base, disposable_signatures, release_case, monkeypatch
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    projection = legal(INTERACTIVE)
    installer.publish_projection(projection)
    before = eula_status.read_projection(retained_projection)
    root = etc_base / "eula" / "acceptances"
    (bundle,) = root.iterdir()
    record = (bundle / "acceptance.json").read_bytes()
    fields = json.loads(record)
    signed = tuple((bundle / f"EULA.{lang}.md").read_bytes() for lang in ("de", "en"))
    monkeypatch.setattr(installer, "production_terminal", no_terminal)
    monkeypatch.setattr(installer, "verify_document_set", unexpected)
    monkeypatch.setattr(eula, "CurlTransport", unexpected)
    original_verify = eula_status.EvidenceStore.verify_historical
    verified = []

    def verify(store, acceptance_id, legal_dir):
        verified.append(acceptance_id)
        return original_verify(store, acceptance_id, legal_dir)

    monkeypatch.setattr(eula_status.EvidenceStore, "verify_historical", verify)
    assert legal([], state="ESTABLISHED") is None
    assert eula_status.read_projection(retained_projection) == before
    assert (bundle / "acceptance.json").read_bytes() == record and list(root.iterdir()) == [bundle]
    assert before.acceptance is not None
    assert eula_status.read_accepted_documents(before.acceptance, retained_projection) == signed
    path = retained_projection / eula_status.DOCUMENTS_FILE
    assert S_IMODE(path.stat().st_mode) == 0o640
    assert (path.stat().st_uid, path.stat().st_gid) == (os.getuid(), os.getgid())
    identity_path = retained_projection / eula_status.IDENTITY_FILE
    identity = eula_status.read_acceptance_identity(before.acceptance, retained_projection)
    assert identity == eula_status.ProjectedAcceptanceIdentity(
        fields["organization_legal_name"],
        fields["representative_full_name"],
        fields["representative_role"],
    )
    assert fields["accepted_at"] == before.acceptance.accepted_at
    assert fields["acceptance_id"] == before.acceptance.acceptance_id
    assert verified == [before.acceptance.acceptance_id]
    assert S_IMODE(identity_path.stat().st_mode) == 0o640
    assert (identity_path.stat().st_uid, identity_path.stat().st_gid) == (os.getuid(), os.getgid())

    # An H20 installation already has documents. Repair identity only.
    original_inode = path.stat().st_ino
    identity_path.unlink()
    assert legal([], state="ESTABLISHED") is None
    assert eula_status.read_acceptance_identity(before.acceptance, retained_projection) == identity
    assert path.stat().st_ino == original_inode
    assert verified == [before.acceptance.acceptance_id] * 2
    assert legal([], state="ESTABLISHED") is None
    assert len(verified) == 2


def test_established_maintenance_warns_if_retained_documents_cannot_be_repaired(
    legal, retained_projection, etc_base, monkeypatch, capsys
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    previous = legal(INTERACTIVE)
    installer.publish_projection(previous)
    path = etc_base / "eula" / "acceptances" / previous.acceptance.acceptance_id / "EULA.de.md"
    path.write_bytes(b"Invalid retained document")
    monkeypatch.setattr(installer, "production_terminal", no_terminal)
    monkeypatch.setattr(installer, "verify_document_set", unexpected)
    assert legal([], state="ESTABLISHED") is None
    assert installer.read_projection() == previous
    assert not (retained_projection / eula_status.DOCUMENTS_FILE).exists()
    assert "accepted agreement evidence could not be fully projected" in capsys.readouterr().err


@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "partial",
        "digest",
        "uuid",
        "mode",
        "hardlink",
        "symlink",
        "owner",
        "acl",
        "retired",
        "interrupted",
    ],
)
def test_accepted_document_projection_fails_closed(
    problem, legal, retained_projection, etc_base, release_case, monkeypatch
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    projection = legal(INTERACTIVE)
    acceptance = projection.acceptance
    installer.publish_projection(projection)
    installer.publish_accepted_evidence(acceptance, etc_base, release_case.legal)
    path = retained_projection / eula_status.DOCUMENTS_FILE
    if problem == "missing":
        path.unlink()
    elif problem == "partial":
        path.write_bytes(path.read_bytes()[:150])
    elif problem == "digest":
        path.write_bytes(path.read_bytes()[:-1] + b"X")
    elif problem == "uuid":
        import uuid

        acceptance = replace(acceptance, acceptance_id=str(uuid.uuid4()))
    elif problem == "mode":
        path.chmod(0o644)
    elif problem == "hardlink":
        os.link(path, path.with_name("linked"))
    elif problem == "symlink":
        target = path.rename(path.with_name("target"))
        path.symlink_to(target)
    elif problem == "owner":
        monkeypatch.setattr(eula_status, "_owner", lambda: (os.getuid() + 1, os.getgid()))
    elif problem == "acl":
        inode = path.stat().st_ino
        attrs = os.listxattr
        monkeypatch.setattr(
            os,
            "listxattr",
            lambda fd: (["system.posix_acl_access"] if os.fstat(fd).st_ino == inode else attrs(fd)),
        )
    elif problem == "retired":
        installer.publish_projection(replace(projection, acceptance=None))
    else:
        path.unlink()

        def fail(fd, data):
            os.write(fd, data[:10])
            raise OSError("Synthetic write interruption")

        monkeypatch.setattr(eula_status, "_write_all", fail)
        with pytest.raises(OSError, match="Synthetic write interruption"):
            installer.publish_accepted_evidence(acceptance, etc_base, release_case.legal)
        assert not list(retained_projection.glob(".infrastructure-*"))
    with pytest.raises((eula.EULAError, OSError)):
        installer.read_accepted_documents(acceptance)


@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "damaged",
        "schema",
        "control",
        "length",
        "oversize",
        "mode",
        "owner",
        "group",
        "hardlink",
        "symlink",
        "acl",
        "retired",
        "superseded",
        "interrupted",
    ],
)
def test_acceptance_identity_projection_fails_closed(
    problem, legal, retained_projection, etc_base, release_case, monkeypatch
):
    monkeypatch.setattr(installer, "_ensure_minisign", lambda: None)
    terminal(monkeypatch, manual_lines("en"))
    projection = legal(INTERACTIVE)
    acceptance = projection.acceptance
    installer.publish_accepted_evidence(acceptance, etc_base, release_case.legal)
    installer.publish_projection(projection)
    path = retained_projection / eula_status.IDENTITY_FILE
    if problem == "missing":
        path.unlink()
    elif problem == "damaged":
        fields = json.loads(path.read_bytes())
        fields["identity"]["representative_role"] = "Changed synthetic role"
        path.write_bytes(eula_status._json(fields))
    elif problem in {"schema", "control", "length"}:
        fields = json.loads(path.read_bytes())
        fields.pop("sha256")
        identity = fields["identity"]
        if problem == "schema":
            identity["extra"] = "Unexpected"
        else:
            identity["representative_role"] = (
                "Synthetic\u202eRole" if problem == "control" else "X" * 201
            )
        path.write_bytes(
            eula_status._json({**fields, "sha256": eula.sha256(eula_status._json(fields))})
        )
    elif problem == "oversize":
        path.write_bytes(b"X" * 8193)
    elif problem == "mode":
        path.chmod(0o660)
    elif problem in {"owner", "group"}:
        inode = path.stat().st_ino
        original_fstat = os.fstat

        def incorrect_owner(fd):
            info = original_fstat(fd)
            if info.st_ino != inode:
                return info
            fields = list(info)
            fields[4 if problem == "owner" else 5] += 1
            return os.stat_result(fields)

        monkeypatch.setattr(os, "fstat", incorrect_owner)
    elif problem == "hardlink":
        os.link(path, path.with_name("linked-identity"))
    elif problem == "symlink":
        target = path.rename(path.with_name("identity-target"))
        path.symlink_to(target)
    elif problem == "acl":
        inode = path.stat().st_ino
        attrs = os.listxattr
        monkeypatch.setattr(
            os,
            "listxattr",
            lambda fd: (["system.posix_acl_access"] if os.fstat(fd).st_ino == inode else attrs(fd)),
        )
    elif problem == "retired":
        installer.publish_projection(replace(projection, acceptance=None))
        assert not path.exists()
    elif problem == "superseded":
        import uuid

        new = replace(acceptance, acceptance_id=str(uuid.uuid4()))
        installer.publish_projection(replace(projection, acceptance=new))
        with pytest.raises(eula.EULAError, match="identity mismatch"):
            installer.read_acceptance_identity(new)
    else:
        path.unlink()

        def fail(fd, data):
            os.write(fd, data[:10])
            raise OSError("Synthetic write interruption")

        monkeypatch.setattr(eula_status, "_write_all", fail)
        with pytest.raises(OSError, match="Synthetic write interruption"):
            installer.publish_accepted_evidence(
                acceptance, etc_base, release_case.legal, documents=False
            )
        assert not list(retained_projection.glob(".infrastructure-*"))
    with pytest.raises((eula.EULAError, OSError)):
        installer.read_acceptance_identity(acceptance)
