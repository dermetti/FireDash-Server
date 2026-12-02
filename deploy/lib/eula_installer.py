# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Legal preflight invoked by stage 1 while it owns the installer lock."""

import os
import subprocess  # nosec B404
import sys
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import replace
from datetime import UTC, datetime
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
from deploy.lib.eula_evidence import EvidenceStore, SoftwareRelease, _utc
from deploy.lib.eula_modes import (
    LegalMode,
    LegalModeRequest,
    parse_legal_mode,
    run_legal_mode,
)
from deploy.lib.eula_status import (
    STATUS_LIMIT,
    DocumentAcknowledgment,
    InfrastructureProjection,
    InfrastructureState,
    LegalModeDecision,
    OperatingModel,
    ProjectedAcceptance,
    decode_projection,
    evaluate_projection,
    publish_projection,
    read_projection,
)
from deploy.lib.installer_safety import installer_acknowledgment
from deploy.lib.safety_notice import (
    LICENSE_DOCUMENTS,
    read_licensing_information,
    read_safety_notices,
    supplementary_decision_identity,
)

WITHOUT_EULA = "AGPLv3 with applicable Section 7 terms, without the supplementary EULA"
PREPARE_SAFETY = "--prepare-safety-acknowledgment"
DOCUMENT_OPTIONS = dict(zip(("L", "D", "E"), LICENSE_DOCUMENTS.values(), strict=True))
DOCUMENT_MENU = {
    "de": (
        "L = GNU AGPLv3 anzeigen\n"
        "D = Zusatzbedingungen gemäß Ziffer 7 anzeigen (Deutsch, maßgeblich)\n"
        "E = Zusatzbedingungen gemäß Ziffer 7 anzeigen (Englisch)\n"
        "Die Anzeige erfasst keine Zustimmung und führt zurück zum Menü."
    ),
    "en": (
        "L = Display GNU AGPLv3\n"
        "D = Display Section 7 additional terms (German, authoritative)\n"
        "E = Display Section 7 additional terms (English)\n"
        "Displaying a document records no acceptance and returns to this menu."
    ),
}

OPERATING_MODEL_PROMPTS = {
    "de": (
        "Betriebsmodell der Infrastruktur\n\n"
        "Für welche Organisationen stellen Sie diese FireDash-Installation bereit?\n\n"
        "1. Eigenbetrieb\n   Ausschließlich für die eigene Feuerwehr beziehungsweise Abteilung.\n\n"
        "2. Hosting\n   Für eine oder mehrere weitere, organisatorisch eigenständige Abteilungen."
    ),
    "en": (
        "Infrastructure operating model\n\n"
        "For whom do you provide this FireDash installation?\n\n"
        "1. Self-hosted\n   Exclusively for your own fire department or department.\n\n"
        "2. Hosting\n   For one or more additional, organizationally separate departments."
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
        "3. Installation abbrechen\n"
    ),
    "en": (
        "FireDash Server is always licensed under AGPLv3 with applicable Section 7 "
        "additional terms. The supplementary EULA is voluntary. "
        "Both choices provide identical functionality.\n"
        "1. AGPLv3 + applicable Section 7 terms + supplementary EULA "
        "(recommended; proceed to review and deliberate acceptance)\n"
        "2. AGPLv3 + applicable Section 7 terms — without supplementary EULA\n"
        "3. Cancel installation\n"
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


def _choice(terminal: Terminal, prompt: str, choices: tuple[str, ...]) -> str:
    while True:
        try:
            choice = terminal.ask(prompt).strip()
        except EULAError:
            continue  # Terminal.ask rejects unsafe input without echoing it here.
        if choice in choices:
            return choice


def _choice_with_documents(
    terminal: Terminal, legal_dir: Path, language: str, prompt: str, choices: tuple[str, ...]
) -> str:
    while True:
        choice = _choice(
            terminal, prompt + "\n" + DOCUMENT_MENU[language], (*choices, *DOCUMENT_OPTIONS)
        )
        if choice not in DOCUMENT_OPTIONS:
            return choice
        path = DOCUMENT_OPTIONS[choice]
        terminal.show(
            read_release_file(legal_dir / path, 64 * 1024).decode("utf-8").replace("\r\n", "\n")
        )


def _acknowledge_safety(
    etc: Path,
    terminal: Terminal,
    language: str,
    notices: dict[str, bytes],
    identity: dict[str, str],
) -> DocumentAcknowledgment:
    terminal.show(notices[language].decode().replace("\r\n", "\n"))
    while True:
        prompt = (
            "Ich habe die aktuellen Sicherheitshinweise für den Betrieb zur Kenntnis genommen.\n"
            "D = Deutsch (maßgeblich), E = Englisch, ACKNOWLEDGE = bestätigen, 0 = abbrechen"
            if language == "de"
            else "I acknowledge that I have taken note of the current operational safety notice.\n"
            "D = German (authoritative), E = English, ACKNOWLEDGE = acknowledge, 0 = cancel"
        )
        choice = _choice(terminal, prompt, ("ACKNOWLEDGE", "D", "E", "0"))
        if choice == "0":
            raise EULAError("Installation cancelled before safety acknowledgment")
        if choice == "ACKNOWLEDGE":
            break
        terminal.show(notices["de" if choice == "D" else "en"].decode().replace("\r\n", "\n"))
    timestamp = installer_acknowledgment(etc, identity, record=True)
    if timestamp is None:
        raise EULAError("Could not save local installer safety acknowledgment")
    print("firedash: operational safety acknowledgment recorded")
    return DocumentAcknowledgment(identity, timestamp)


def _acknowledge_licensing(
    terminal: Terminal, language: str, legal_dir: Path, identity: dict[str, str]
) -> DocumentAcknowledgment:
    prompt = (
        "FireDash Server steht unter GNU AGPLv3 mit den anwendbaren Zusatzbedingungen "
        "gemäß Ziffer 7. Nur die ergänzende Vereinbarung erfordert eine vertragliche Zustimmung.\n"
        "ACKNOWLEDGE = Lizenzinformationen zur Kenntnis genommen, 0 = abbrechen"
        if language == "de"
        else "FireDash Server is licensed under GNU AGPLv3 with applicable Section 7 terms. "
        "Only the supplementary agreement requires contractual acceptance.\n"
        "ACKNOWLEDGE = acknowledge licensing information, 0 = cancel"
    )
    if _choice_with_documents(terminal, legal_dir, language, prompt, ("ACKNOWLEDGE", "0")) == "0":
        raise EULAError("Installation cancelled before acknowledgment of licensing information")
    return DocumentAcknowledgment(identity, _utc(datetime.now(UTC)))


def _selection(terminal: Terminal, language: str, legal_dir: Path) -> LegalMode:
    choice = _choice_with_documents(
        terminal, legal_dir, language, PROMPTS[language], ("1", "2", "3")
    )
    if choice == "3":
        raise EULAError("Installation abgebrochen / Installation cancelled")
    return LegalMode.INTERACTIVE if choice == "1" else LegalMode.AGPL_ONLY


def _operating_model(terminal: Terminal, language: str, state: str) -> OperatingModel | None:
    prompt = OPERATING_MODEL_PROMPTS[language]
    choices: tuple[str, ...] = ("1", "2")
    if state == "ESTABLISHED":
        prompt += "\n0. Später festlegen." if language == "de" else "\n0. Decide later."
        choices += ("0",)
    options = ", ".join(choices[:-1]) + (" oder " if language == "de" else " or ") + choices[-1]
    prompt += f"\n\nBitte wählen Sie {options}:" if language == "de" else f"\n\nSelect {options}:"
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
    if not prepare_safety:
        require(
            state in ("PRISTINE", "BOOTSTRAP_INCOMPLETE", "ESTABLISHED"),
            "Unknown installation state",
        )
    fresh = state != "ESTABLISHED"
    outcome = None
    verified = None
    previous = InfrastructureProjection(None)
    retired = False
    status_read_failed = False
    if not prepare_safety:
        try:
            with suppress(FileNotFoundError, EULAError, KeyError):
                previous = read_projection()
        except OSError:
            status_read_failed = True
    with ExitStack() as stack:
        try:
            terminal = stack.enter_context(production_terminal())
        except EULAError:
            terminal = None
        if terminal is None and not fresh and request.mode is LegalMode.UNSPECIFIED:
            return None
        if terminal is None and not fresh and request.mode is LegalMode.INTERACTIVE:
            raise EULAError(
                "Supplementary EULA selection requires a controlling terminal (/dev/tty)"
            )
        if terminal is None and not fresh and status_read_failed:
            return None
        if terminal is None and not fresh:
            # Explicit alternative is a decision, but maintenance need not inspect missing
            # factual evidence or mark it current.
            agreement = supplementary_decision_identity(legal_dir)
            if (
                previous.decision
                and previous.decision.mode == "agpl_only"
                and previous.decision.agreement_identity == agreement
            ):
                return None
            return replace(
                previous,
                decision=LegalModeDecision("agpl_only", agreement, _utc(datetime.now(UTC))),
            )
        notices, identity = read_safety_notices(legal_dir)
        timestamp = None if prepare_safety else installer_acknowledgment(etc, identity)
        safety = DocumentAcknowledgment(identity, timestamp) if timestamp else None
        if prepare_safety:
            if terminal is None:
                raise EULAError(f"{PREPARE_SAFETY} requires a controlling terminal (/dev/tty)")
            _acknowledge_safety(
                etc, terminal, select_presentation_language(terminal), notices, identity
            )
            return None
        if terminal is None and safety is None:
            raise EULAError(
                "Fresh installation requires explicit safety acknowledgment. Run this installer "
                f"interactively with {PREPARE_SAFETY} on this host for the same release."
            )
        if terminal is None and request.mode is LegalMode.INTERACTIVE:
            raise EULAError(
                "Supplementary EULA selection requires a controlling terminal (/dev/tty)"
            )
        _, licensing_identity = read_licensing_information(legal_dir)
        agreement = supplementary_decision_identity(legal_dir)
        licensing = previous.licensing
        licensing_current = licensing is not None and licensing.identity == licensing_identity
        decision = previous.decision
        prior_acceptance = previous.acceptance
        prior_applicable = (
            request.mode is LegalMode.UNSPECIFIED
            and prior_acceptance is not None
            and evaluate_projection(previous, legal_dir).applicable_acceptance_id is not None
        )
        if decision is None and agreement and prior_acceptance and prior_applicable:
            # A legacy, already verified acceptance explicitly chose the supplementary path.
            # Reuse its real date; missing factual acknowledgments still have to be collected.
            decision = LegalModeDecision("supplementary", agreement, prior_acceptance.accepted_at)
        decision_current = bool(
            decision
            and (
                (
                    decision.agreement_identity == agreement
                    and (decision.mode == "agpl_only" or prior_applicable)
                )
                or (
                    agreement is None
                    and (decision.mode == "agpl_only" or previous.acceptance is not None)
                )
            )
        )
        if terminal is None:
            require(
                request.mode is LegalMode.AGPL_ONLY,
                "Pass --eula-agpl-only for unattended installation",
            )
            return replace(
                previous,
                safety=safety,
                decision=LegalModeDecision("agpl_only", agreement, _utc(datetime.now(UTC))),
            )
        if safety and licensing_current:
            if request.mode is LegalMode.UNSPECIFIED and decision_current:
                return (
                    None
                    if previous.safety == safety and previous.decision == decision
                    else replace(previous, safety=safety, decision=decision)
                )
            if request.mode is LegalMode.AGPL_ONLY and not status_read_failed:
                if (
                    decision
                    and decision.mode == "agpl_only"
                    and decision.agreement_identity == agreement
                ):
                    return None if previous.safety == safety else replace(previous, safety=safety)
                return replace(
                    previous,
                    safety=safety,
                    decision=LegalModeDecision("agpl_only", agreement, _utc(datetime.now(UTC))),
                )
        language = select_presentation_language(terminal)
        if safety is None:
            safety = _acknowledge_safety(etc, terminal, language, notices, identity)
        if not licensing_current:
            licensing = _acknowledge_licensing(terminal, language, legal_dir, licensing_identity)
        if decision_current and (
            request.mode is LegalMode.UNSPECIFIED
            or (request.mode is LegalMode.AGPL_ONLY and decision and decision.mode == "agpl_only")
        ):
            return replace(previous, safety=safety, licensing=licensing, decision=decision)
        if (
            request.mode is not LegalMode.AGPL_ONLY
            and evaluate_projection(previous, legal_dir).state == InfrastructureState.NEW_REVISION
        ):
            terminal.show(
                "Eine neue Fassung der ergänzenden Vereinbarung ist verfügbar."
                if language == "de"
                else "A new supplementary agreement revision is available."
            )
        mode = (
            _selection(terminal, language, legal_dir)
            if request.mode is LegalMode.UNSPECIFIED
            else request.mode
        )
        if status_read_failed:
            if mode is LegalMode.INTERACTIVE or fresh:
                raise EULAError("Could not inspect the protected infrastructure legal status")
            return None
        model = previous.operating_model
        if model is None and request.mode is not LegalMode.AGPL_ONLY:
            model = _operating_model(terminal, language, state)
            if state == "ESTABLISHED":
                terminal.show(
                    "Die eigene Abteilung kann unter Departments zugeordnet werden."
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
                publish_projection(
                    replace(previous, operating_model=model, acceptance=None, decision=None)
                )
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
        return InfrastructureProjection(
            model,
            ProjectedAcceptance.from_verified(verified),
            safety,
            licensing,
            LegalModeDecision("supplementary", agreement, _utc(datetime.now(UTC))),
        )
    print(f"firedash: {WITHOUT_EULA} selected")
    return InfrastructureProjection(
        model,
        None if retired else previous.acceptance,
        safety,
        licensing,
        LegalModeDecision("agpl_only", agreement, _utc(datetime.now(UTC))),
    )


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
