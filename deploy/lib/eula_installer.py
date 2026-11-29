# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Legal preflight invoked by stage 1 while it owns the installer lock."""

import os
import subprocess  # nosec B404
import sys
from contextlib import ExitStack
from pathlib import Path

from deploy.lib.eula import (
    MINISIGN,
    EULAError,
    assemble_agreement_set,
    require,
    verify_document_set,
)
from deploy.lib.eula_acceptance import (
    AcceptanceOutcome,
    Terminal,
    interrupt_on_termination,
    production_terminal,
    run_interactive_acceptance,
    select_presentation_language,
    validate_identity,
)
from deploy.lib.eula_evidence import EvidenceStore, SoftwareRelease
from deploy.lib.eula_modes import (
    AGPLOnlyOutcome,
    LegalMode,
    LegalModeRequest,
    parse_legal_mode,
    run_legal_mode,
)

PROMPTS = {
    "de": (
        "Die ergänzende Zustimmung ist freiwillig. Der AGPL-Weg bietet dieselbe Funktionalität. "
        "Die ergänzende Vereinbarung dokumentiert organisatorische Verantwortlichkeiten. "
        "Eine Zustimmung ist keine betriebliche Einsatzfreigabe.\n"
        "1. Ergänzende Endnutzervereinbarung prüfen und annehmen (dringend empfohlen)\n"
        "2. Nur unter AGPL-3.0 und den anwendbaren ergänzenden Lizenzbestimmungen "
        "gemäß Ziffer 7 fortfahren\n"
        "3. Installation abbrechen\n"
        "Bitte ausdrücklich 1, 2 oder 3 wählen."
    ),
    "en": (
        "Supplementary acceptance is voluntary. "
        "The AGPL-only route provides identical functionality. "
        "The supplementary agreement documents organizational responsibilities. "
        "Acceptance does not constitute operational safety approval.\n"
        "1. Review and accept the supplementary End User Agreement (strongly recommended)\n"
        "2. Continue under AGPL-3.0 and applicable Section 7 additional license terms only\n"
        "3. Cancel installation\n"
        "Explicitly select 1, 2 or 3."
    ),
}


def _ensure_minisign() -> None:
    if os.access(MINISIGN, os.X_OK):
        return
    print("firedash: obtaining Debian-packaged Minisign for EULA verification", file=sys.stderr)
    for command in (
        ("/usr/bin/apt-get", "-q", "update"),
        ("/usr/bin/apt-get", "-q", "install", "-y", "--no-install-recommends", "minisign"),
    ):
        result = subprocess.run(  # nosec B603
            command,
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"},
        )
        if result.returncode:
            raise EULAError("Cannot install Debian-packaged Minisign")
    require(os.access(MINISIGN, os.X_OK), "Debian-packaged Minisign is unavailable")


def _safety_notices(legal_dir: Path) -> tuple[str, str]:
    notices = run_legal_mode(LegalModeRequest(LegalMode.AGPL_ONLY), legal_dir)
    if not isinstance(notices, AGPLOnlyOutcome):
        raise EULAError("Local operational safety notices are unavailable")
    return (
        notices.german_safety_notice.decode("utf-8").rstrip("\n"),
        notices.english_safety_notice.decode("utf-8").rstrip("\n"),
    )


def _choice(terminal: Terminal, prompt: str, choices: tuple[str, ...]) -> str:
    while True:
        try:
            choice = terminal.ask(prompt).strip()
        except EULAError:
            continue  # Terminal.ask rejects unsafe input without echoing it here.
        if choice in choices:
            return choice


def _selection(terminal: Terminal, language: str) -> LegalMode:
    choice = _choice(terminal, PROMPTS[language], ("1", "2", "3"))
    if choice == "3":
        raise EULAError("Installation abgebrochen / Installation cancelled")
    return LegalMode.INTERACTIVE if choice == "1" else LegalMode.AGPL_ONLY


def _reuse(terminal: Terminal, language: str, store: EvidenceStore, legal_dir: Path) -> bool:
    german = language == "de"
    candidate = terminal.ask(
        "Zur Wiederverwendung oder Reparatur den exakten Namen der tatsächlichen "
        "Betreiberorganisation eingeben. Enter öffnet die erneute Vertragsprüfung."
        if german
        else "To reuse or repair acceptance, enter the exact legal name of the actual "
        "Operating Organization. Press Enter to review the agreement again."
    )
    if not candidate.strip():
        return False
    organization = validate_identity(candidate)
    confirmation = terminal.ask(
        "Betreibt diese Organisation FireDash hier weiterhin tatsächlich? JA zum Bestätigen."
        if german
        else "Does this organization still actually operate FireDash here? Type YES to confirm."
    )
    if confirmation != ("JA" if german else "YES"):
        raise EULAError("Actual operating organization was not confirmed")
    acceptance_id = terminal.ask(
        "Annahme-UUID für gezielte Wiederherstellung eingeben. Enter prüft den aktuellen Verweis."
        if german
        else "Enter an acceptance UUID for explicit recovery, "
        "or press Enter to check the current reference."
    ).strip()
    _ensure_minisign()
    if acceptance_id:
        # Explicit selection avoids searching other organizations' evidence or
        # collecting new consent while an earlier publication is unresolved.
        store.repair_current(legal_dir, organization, acceptance_id)
        print(f"firedash: supplementary EULA evidence reconciled ({acceptance_id})")
        return True
    try:
        stored = store.find_applicable(legal_dir, organization)
    except (OSError, EULAError):
        raise EULAError(
            "Current supplementary acceptance could not be validated. "
            "Check the evidence or select AGPL-only in a separate installer run"
        ) from None
    if stored is not None:
        print(f"firedash: applicable supplementary EULA evidence verified ({stored.acceptance_id})")
        return True
    terminal.show(
        "Für diese Betreiberorganisation und diese Vertragsfassung wurde keine anwendbare "
        "Annahme bestätigt. Für diese Fassung ist eine ausdrückliche "
        "manuelle Zustimmung erforderlich."
        if german
        else "No applicable acceptance was established for this operator and agreement. "
        "Explicit manual acceptance is required for this agreement."
    )
    return False


def _record_acceptance(
    store: EvidenceStore, legal_dir: Path, outcome: AcceptanceOutcome, software: SoftwareRelease
) -> None:
    record = outcome.acceptance
    if record is None:
        raise EULAError("Manual acceptance returned no evidence")
    acceptance_id = record.acceptance_id
    try:
        result = store.persist(outcome, software)
        if result.bundle_synced and result.reference_updated and result.audit_written:
            print(f"firedash: supplementary EULA acceptance recorded ({acceptance_id})")
            return
    except (OSError, EULAError, KeyboardInterrupt):
        # The publication rename may already have succeeded, even if exiting
        # the store context raised. Retain the original UUID for reconciliation.
        pass
    print(
        f"firedash warning: checking uncertain EULA persistence by acceptance UUID {acceptance_id}",
        file=sys.stderr,
    )
    try:
        historical = store.read_historical(acceptance_id)
        require(
            historical.acceptance == record and historical.software == software,
            "Published EULA evidence does not match the manual outcome",
        )
        store.repair_current(legal_dir, record.organization_legal_name, acceptance_id)
    except (OSError, EULAError, KeyboardInterrupt):
        raise EULAError(
            f"Could not reconcile EULA evidence or confirm durability ({acceptance_id}). "
            "Check that UUID before collecting another acceptance"
        ) from None
    print(f"firedash: supplementary EULA evidence reconciled ({acceptance_id})")


def _manual_outcome(terminal: Terminal, language: str, legal_dir: Path) -> AcceptanceOutcome:
    _ensure_minisign()
    agreements = assemble_agreement_set(verify_document_set(legal_dir))
    return run_interactive_acceptance(agreements, terminal=terminal, language=language)


def _after_nonacceptance(
    terminal: Terminal, language: str, requested: LegalMode, outcome: AcceptanceOutcome
) -> None:
    # Decline from the selection menu permits a new, independent choice.
    # An explicit supplementary request always returns nonacceptance.
    if outcome.status != "declined" or requested is LegalMode.INTERACTIVE:
        raise EULAError(f"Supplementary EULA {outcome.status}; installation stopped")
    terminal.show(
        "Ergänzende Vereinbarung abgelehnt. AGPL-Weg wählen oder abbrechen (2/3)."
        if language == "de"
        else "Supplementary agreement declined. Choose AGPL-only or cancel (2/3)."
    )
    if _choice(terminal, "2 = AGPL-only, 3 = Abbrechen / Cancel", ("2", "3")) == "3":
        raise EULAError("Installation abgebrochen / Installation cancelled")


def preflight(
    request: LegalModeRequest, state: str, legal_dir: Path, etc: Path, software: SoftwareRelease
) -> None:
    if request.mode is LegalMode.PREVIEW:
        destination = request.preview_directory
        protected_roots = (
            etc,
            Path("/etc/fire-backend"),
            Path("/srv/firedash"),
            Path("/var/lib/fire-backend"),
        )
        if destination is None or any(
            Path(destination).is_relative_to(root) for root in protected_roots
        ):
            raise EULAError("Export the preview outside the installation and evidence state")
        _ensure_minisign()
        run_legal_mode(request, legal_dir)
        print("firedash: verified bilingual EULA preview exported")
        return
    require(
        state in ("PRISTINE", "BOOTSTRAP_INCOMPLETE", "ESTABLISHED"), "Unknown installation state"
    )
    notices = _safety_notices(legal_dir)
    if request.mode is LegalMode.AGPL_ONLY:
        print("\n\n".join(notices), flush=True)
        print(
            "firedash: AGPL-only selected; no supplementary EULA acceptance established by this run"
        )
        return
    outcome = None
    with ExitStack() as stack:
        try:
            terminal = stack.enter_context(production_terminal())
        except EULAError:
            if request.mode is LegalMode.INTERACTIVE:
                raise EULAError(
                    "Supplementary EULA selection requires a controlling terminal (/dev/tty)"
                ) from None
            if state != "ESTABLISHED":
                raise EULAError(
                    "Legal mode required without a controlling terminal. "
                    "For unattended installation, pass --eula-agpl-only"
                ) from None
            print("\n\n".join(notices), flush=True)
            print(
                "firedash warning: continuing maintenance without established "
                "current supplementary EULA acceptance",
                file=sys.stderr,
            )
            return
        language = select_presentation_language(terminal)
        terminal.show(notices[0 if language == "de" else 1])
        mode = (
            _selection(terminal, language)
            if request.mode is LegalMode.UNSPECIFIED
            else request.mode
        )
        if mode is LegalMode.INTERACTIVE:
            store = EvidenceStore(etc)
            if os.path.lexists(etc / "eula") and _reuse(terminal, language, store, legal_dir):
                return
            outcome = _manual_outcome(terminal, language, legal_dir)
            if outcome.status != "accepted":
                _after_nonacceptance(terminal, language, request.mode, outcome)
    if outcome is not None and outcome.status == "accepted":
        # Finishing terminal I/O is part of the manual workflow. Persistence
        # starts after a clean terminal close.
        _record_acceptance(store, legal_dir, outcome, software)
    else:
        print(
            "firedash: AGPL-only selected; no supplementary EULA acceptance established by this run"
        )


def main(args: list[str]) -> int:
    state, etc, sha, explicit, ref, *legal_args = args
    try:
        request = parse_legal_mode(legal_args)
        require(
            (state == "preview") == (request.mode is LegalMode.PREVIEW),
            "Invalid preview invocation",
        )
        require(explicit in ("0", "1"), "Invalid resolved software ref context")
        software = SoftwareRelease(sha, ref if explicit == "1" else None)
        with interrupt_on_termination():
            preflight(
                request, state, Path(__file__).resolve().parents[2] / "legal", Path(etc), software
            )
    except EULAError as error:
        print(f"firedash error: {error}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt, UnicodeError, OSError):
        print("firedash error: legal preflight cancelled or unavailable", file=sys.stderr)
        return 1
    return 0
