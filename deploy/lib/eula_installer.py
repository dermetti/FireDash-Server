# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Legal preflight invoked by stage 1 while it owns the installer lock."""

import os
import subprocess  # nosec B404
import sys
from collections.abc import Callable
from contextlib import ExitStack, suppress
from pathlib import Path

from deploy.lib.eula import (
    MINISIGN,
    EULAError,
    assemble_agreement_set,
    read_release_file,
    require,
    verify_document_set,
)
from deploy.lib.eula_acceptance import (
    AcceptanceOutcome,
    AcceptanceRecord,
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
from deploy.lib.eula_status import (
    STATUS_LIMIT,
    InfrastructureProjection,
    OperatingModel,
    ProjectedAcceptance,
    decode_projection,
    evaluate_projection,
    publish_projection,
    read_projection,
)
from deploy.lib.installer_safety import installer_acknowledgment
from deploy.lib.safety_notice import read_safety_notices

WITHOUT_EULA = "AGPLv3 with applicable Section 7 terms, without the supplementary EULA"
PREPARE_SAFETY = "--prepare-safety-acknowledgment"
DOCUMENT_OPTIONS = {
    "L": ("GNU AGPLv3", "../LICENSE"),
    "D": (
        "Section 7 / Ziffer 7 — Deutsch (maßgeblich / authoritative)",
        "AGPL-ADDITIONAL-TERMS.de.md",
    ),
    "E": ("Section 7 / Ziffer 7 — English", "AGPL-ADDITIONAL-TERMS.en.md"),
}
DOCUMENT_MENU = "L = AGPLv3 | D = Ziffer 7 Deutsch | E = Section 7 English"

OPERATING_MODEL_PROMPTS = {
    "de": (
        "Betriebsmodell der Infrastruktur\n\n"
        "Für welche Organisationen stellen Sie diese FireDash-Installation bereit?\n\n"
        "1. Ausschließlich für die eigene Feuerwehr beziehungsweise die eigene Abteilung "
        "(Eigenbetrieb).\n"
        "2. Für eine oder mehrere weitere, organisatorisch eigenständige Abteilungen "
        "(Hosting).\n\n"
        "Bitte ausdrücklich 1 oder 2 wählen."
    ),
    "en": (
        "Infrastructure operating model\n\n"
        "For whom do you provide this FireDash installation?\n\n"
        "1. Exclusively for your own fire department or department (self-hosted).\n"
        "2. For one or more additional, organizationally separate departments "
        "(hosted infrastructure).\n\n"
        "Explicitly select 1 or 2."
    ),
}

PROMPTS = {
    "de": (
        "FireDash Server steht stets unter AGPLv3 und den anwendbaren Zusatzbedingungen "
        "gemäß Ziffer 7. Die ergänzende Vereinbarung ist freiwillig. "
        "Beide Wege bieten dieselbe Funktionalität.\n"
        "1. AGPLv3 + anwendbare Zusatzbedingungen gemäß Ziffer 7 + ergänzende "
        "Endnutzervereinbarung (empfohlen; zur Prüfung und ausdrücklichen Zustimmung)\n"
        "2. AGPLv3 + anwendbare Zusatzbedingungen gemäß Ziffer 7 — ohne ergänzende "
        "Endnutzervereinbarung\n"
        "3. Installation abbrechen\n" + DOCUMENT_MENU
    ),
    "en": (
        "FireDash Server is always licensed under AGPLv3 with applicable Section 7 "
        "additional terms. The supplementary EULA is voluntary. "
        "Both choices provide identical functionality.\n"
        "1. AGPLv3 + applicable Section 7 terms + supplementary EULA "
        "(recommended; proceed to review and deliberate acceptance)\n"
        "2. AGPLv3 + applicable Section 7 terms — without supplementary EULA\n"
        "3. Cancel installation\n" + DOCUMENT_MENU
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
        notices.german_safety_notice.decode("utf-8").replace("\r\n", "\n").rstrip("\n"),
        notices.english_safety_notice.decode("utf-8").replace("\r\n", "\n").rstrip("\n"),
    )


def _choice(terminal: Terminal, prompt: str, choices: tuple[str, ...]) -> str:
    while True:
        try:
            choice = terminal.ask(prompt).strip()
        except EULAError:
            continue  # Terminal.ask rejects unsafe input without echoing it here.
        if choice in choices:
            return choice


def _choice_with_documents(
    terminal: Terminal, legal_dir: Path, prompt: str, choices: tuple[str, ...]
) -> str:
    while True:
        choice = _choice(terminal, prompt, (*choices, *DOCUMENT_OPTIONS))
        if choice not in DOCUMENT_OPTIONS:
            return choice
        title, path = DOCUMENT_OPTIONS[choice]
        terminal.show(title)
        terminal.show(
            read_release_file(legal_dir / path, 64 * 1024).decode("utf-8").replace("\r\n", "\n")
        )


def _acknowledge_safety(etc: Path, legal_dir: Path, *, prepare: bool) -> None:
    notices, identity = read_safety_notices(legal_dir)
    if installer_acknowledgment(etc, identity) and not prepare:
        return
    with ExitStack() as stack:
        try:
            terminal = stack.enter_context(production_terminal())
        except EULAError:
            raise EULAError(
                "Fresh installation requires explicit safety acknowledgment on a controlling "
                f"terminal. Run this installer interactively with {PREPARE_SAFETY} on this host "
                "for the same release before unattended installation."
            ) from None
        terminal.show(notices["de"].decode("utf-8").replace("\r\n", "\n"))
        terminal.show(notices["en"].decode("utf-8").replace("\r\n", "\n"))
        choice = _choice_with_documents(
            terminal,
            legal_dir,
            "Ich bestätige, dass mir die aktuellen Sicherheitshinweise für den Betrieb "
            "zugänglich gemacht wurden und dass ich ihren Inhalt zur Kenntnis genommen habe.\n"
            "I acknowledge that the current operational safety notice has been made available "
            "to me and that I have taken note of its contents.\n"
            "Type ACKNOWLEDGE to record this factual acknowledgment or 0 to cancel.\n"
            + DOCUMENT_MENU,
            ("ACKNOWLEDGE", "0"),
        )
        if choice == "0":
            raise EULAError("Installation cancelled before safety acknowledgment")
    installer_acknowledgment(etc, identity, record=True)
    print("firedash: operational safety acknowledgment recorded")


def _selection(terminal: Terminal, language: str, legal_dir: Path) -> LegalMode:
    choice = _choice_with_documents(terminal, legal_dir, PROMPTS[language], ("1", "2", "3"))
    if choice == "3":
        raise EULAError("Installation abgebrochen / Installation cancelled")
    return LegalMode.INTERACTIVE if choice == "1" else LegalMode.AGPL_ONLY


def _operating_model(terminal: Terminal, language: str, state: str) -> OperatingModel | None:
    prompt = OPERATING_MODEL_PROMPTS[language]
    choices: tuple[str, ...] = ("1", "2")
    if state == "ESTABLISHED":
        prompt += "\n0. Später festlegen." if language == "de" else "\n0. Decide later."
        choices += ("0",)
    return {"1": OperatingModel.SELF_HOSTED, "2": OperatingModel.HOSTED}.get(
        _choice(terminal, prompt, choices)
    )


def _reuse(
    terminal: Terminal,
    language: str,
    store: EvidenceStore,
    legal_dir: Path,
    previous_id: str | None,
    retire_previous: Callable[[str | None], None],
) -> AcceptanceRecord | None:
    german = language == "de"
    candidate = terminal.ask(
        "Zur Wiederverwendung oder Reparatur den exakten Namen der tatsächlichen "
        "Betreiberorganisation eingeben. Enter öffnet die erneute Vertragsprüfung."
        if german
        else "To reuse or repair acceptance, enter the exact legal name of the actual "
        "Operating Organization. Press Enter to review the agreement again."
    )
    if not candidate.strip():
        return None
    organization = validate_identity(candidate)
    confirmation = terminal.ask(
        "Betreibt diese Organisation FireDash hier weiterhin tatsächlich? JA zum Bestätigen."
        if german
        else "Does this organization still actually operate FireDash here? Type YES to confirm."
    )
    if confirmation != ("JA" if german else "YES"):
        raise EULAError("Actual operating organization was not confirmed")
    if previous_id is not None:
        try:
            earlier = store.read_historical(previous_id)
        except (OSError, EULAError):
            retire_previous(None)
        else:
            if earlier.acceptance.organization_legal_name != organization:
                retire_previous(None)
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
        store.repair_current(
            legal_dir, organization, acceptance_id, before_reference_update=retire_previous
        )
        print(f"firedash: supplementary EULA evidence reconciled ({acceptance_id})")
        return store.read_historical(acceptance_id).acceptance
    try:
        stored = store.find_applicable(legal_dir, organization)
    except (OSError, EULAError):
        raise EULAError(
            "Current supplementary acceptance could not be validated. "
            "Check the evidence or select the path without the supplementary EULA "
            "in a separate installer run"
        ) from None
    if stored is not None:
        retire_previous(stored.acceptance_id)
        print(f"firedash: applicable supplementary EULA evidence verified ({stored.acceptance_id})")
        return stored.acceptance
    terminal.show(
        "Für diese Betreiberorganisation und diese Vertragsfassung wurde keine anwendbare "
        "Annahme bestätigt. Für diese Fassung ist eine ausdrückliche "
        "manuelle Zustimmung erforderlich."
        if german
        else "No applicable acceptance was established for this operator and agreement. "
        "Explicit manual acceptance is required for this agreement."
    )
    return None


def _record_acceptance(
    store: EvidenceStore, legal_dir: Path, outcome: AcceptanceOutcome, software: SoftwareRelease
) -> AcceptanceRecord:
    record = outcome.acceptance
    if record is None:
        raise EULAError("Manual acceptance returned no evidence")
    acceptance_id = record.acceptance_id
    try:
        result = store.persist(outcome, software)
        if result.bundle_synced and result.reference_updated and result.audit_written:
            print(f"firedash: supplementary EULA acceptance recorded ({acceptance_id})")
            return record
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
    return record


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
        "Ergänzende Vereinbarung abgelehnt. Ohne ergänzende Vereinbarung fortfahren oder abbrechen."
        if language == "de"
        else "Supplementary agreement declined. Choose the option without supplementary EULA "
        "or cancel (2/3)."
    )
    if (
        _choice(
            terminal,
            "2 = AGPLv3 + applicable Section 7 terms without EULA, 3 = Abbrechen / Cancel",
            ("2", "3"),
        )
        == "3"
    ):
        raise EULAError("Installation abgebrochen / Installation cancelled")


def preflight(
    request: LegalModeRequest,
    state: str,
    legal_dir: Path,
    etc: Path,
    software: SoftwareRelease,
    *,
    prepare_safety: bool = False,
) -> InfrastructureProjection | None:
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
        return None
    if prepare_safety:
        _acknowledge_safety(etc, legal_dir, prepare=True)
        return None
    require(
        state in ("PRISTINE", "BOOTSTRAP_INCOMPLETE", "ESTABLISHED"), "Unknown installation state"
    )
    if state != "ESTABLISHED":
        _acknowledge_safety(etc, legal_dir, prepare=False)
    notices: tuple[str, ...]
    try:
        notices = _safety_notices(legal_dir)
    except (EULAError, UnicodeError):
        if state != "ESTABLISHED":
            raise
        notices = ()
        print("firedash warning: local operational safety notices unavailable", file=sys.stderr)
    if request.mode is LegalMode.AGPL_ONLY:
        print("\n\n".join(notices), flush=True)
        print(f"firedash: {WITHOUT_EULA} selected for this run")
        return None
    outcome = None
    verified = None
    previous = InfrastructureProjection(None)
    retired = False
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
            return None
        language = select_presentation_language(terminal)
        if notices:
            terminal.show(notices[0 if language == "de" else 1])
        status_read_failed = False
        try:
            with suppress(FileNotFoundError, EULAError, KeyError):
                previous = read_projection()
        except OSError:
            status_read_failed = True
        if previous.acceptance is not None:
            status = evaluate_projection(previous, legal_dir)
            if status.applicable_acceptance_id is None:
                terminal.show(
                    "Der Zielrelease enthält eine neue Vertragsfassung oder geänderte "
                    "Prüfdaten. Für diese Fassung ist eine neue manuelle Zustimmung erforderlich."
                    if language == "de"
                    else "The target release has a new agreement revision or changed trust inputs. "
                    "Establishing acceptance for this release requires fresh manual consent."
                )
        mode = (
            _selection(terminal, language, legal_dir)
            if request.mode is LegalMode.UNSPECIFIED
            else request.mode
        )
        if status_read_failed:
            if mode is LegalMode.INTERACTIVE:
                raise EULAError(
                    "Could not inspect the previous infrastructure legal status. "
                    "Check the protected status directory. Recovery under AGPLv3 with applicable "
                    "Section 7 terms remains available"
                )
            print(
                "firedash warning: could not inspect the previous infrastructure legal status",
                file=sys.stderr,
            )
            return None
        model = previous.operating_model
        if model is None:
            model = _operating_model(terminal, language, state)
            if state == "ESTABLISHED":
                terminal.show(
                    "Die eigene Abteilung kann ausdrücklich in der Systemverwaltung unter "
                    "Departments zugeordnet werden."
                    if language == "de"
                    else "To designate the provider's own department, use Departments in "
                    "system administration."
                )
        previous_id = previous.acceptance.acceptance_id if previous.acceptance else None

        def retire_previous(replacement_id: str | None) -> None:
            nonlocal retired
            if retired or previous_id is None or previous_id == replacement_id:
                return
            try:
                publish_projection(InfrastructureProjection(model))
            except (OSError, EULAError, KeyError, KeyboardInterrupt):
                raise EULAError(
                    "Could not confirm durable retirement of the previous infrastructure "
                    f"acceptance ({previous_id}). Check the protected status directory before "
                    "relying on the displayed status. Recovery under AGPLv3 with applicable "
                    "Section 7 terms remains available"
                ) from None
            retired = True

        if mode is LegalMode.INTERACTIVE:
            store = EvidenceStore(etc)
            if os.path.lexists(etc / "eula"):
                verified = _reuse(
                    terminal, language, store, legal_dir, previous_id, retire_previous
                )
            if verified is None:
                outcome = _manual_outcome(terminal, language, legal_dir)
                if outcome.status == "accepted" and outcome.acceptance is not None:
                    # Retire the old scope before the new evidence can commit.
                    retire_previous(outcome.acceptance.acceptance_id)
                else:
                    _after_nonacceptance(terminal, language, request.mode, outcome)
    if outcome is not None and outcome.status == "accepted":
        # Finish terminal I/O before persisting new evidence.
        verified = _record_acceptance(store, legal_dir, outcome, software)
    if verified is not None:
        return InfrastructureProjection(model, ProjectedAcceptance.from_verified(verified))
    print(f"firedash: {WITHOUT_EULA} selected for this run")
    if not retired and model != previous.operating_model:
        return InfrastructureProjection(model, previous.acceptance)
    return None


def _publish_staged(staged: Path) -> None:
    try:
        with staged.open("rb") as stream:
            projection = decode_projection(stream.read(STATUS_LIMIT + 1))
        publish_projection(projection)
    except (OSError, EULAError, KeyError):
        print("firedash warning: could not publish infrastructure legal status", file=sys.stderr)


def main(args: list[str]) -> int:
    if args[0] == "publish-status":
        _publish_staged(Path(args[1]))
        return 0
    state, etc, sha, explicit, ref, staged, *legal_args = args
    try:
        prepare_safety = legal_args == [PREPARE_SAFETY]
        require(
            (state == "prepare-safety") == prepare_safety, "Invalid safety preparation invocation"
        )
        request = parse_legal_mode([] if prepare_safety else legal_args)
        require(
            (state == "preview") == (request.mode is LegalMode.PREVIEW),
            "Invalid preview invocation",
        )
        require(explicit in ("0", "1"), "Invalid resolved software ref context")
        software = SoftwareRelease(sha, ref if explicit == "1" else None)
        with interrupt_on_termination():
            projection = preflight(
                request,
                state,
                Path(__file__).resolve().parents[2] / "legal",
                Path(etc),
                software,
                prepare_safety=prepare_safety,
            )
            if projection is not None and staged:
                path = Path(staged)
                try:
                    stream = path.open("xb")
                    try:
                        with stream:
                            stream.write(projection.encode())
                    except OSError:
                        with suppress(OSError):
                            path.unlink()
                        raise
                except OSError:
                    print(
                        "firedash warning: could not stage infrastructure legal status",
                        file=sys.stderr,
                    )
    except EULAError as error:
        print(f"firedash error: {error}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt, UnicodeError, OSError):
        print("firedash error: legal preflight cancelled or unavailable", file=sys.stderr)
        return 1
    return 0
