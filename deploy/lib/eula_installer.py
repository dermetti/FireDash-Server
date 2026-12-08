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
    require,
    verify_document_set,
)
from deploy.lib.eula_acceptance import (
    AcceptanceOutcome,
    AcceptanceRecord,
    Terminal,
    interrupt_on_termination,
    invalid_selection,
    menu_choice,
    production_terminal,
    run_interactive_acceptance,
    section_heading,
    select_presentation_language,
    validate_identity,
)
from deploy.lib.eula_evidence import EvidenceStore, SoftwareRelease, _utc, _uuid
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
    publish_accepted_evidence,
    publish_projection,
    read_acceptance_identity,
    read_accepted_documents,
    read_projection,
)
from deploy.lib.installer_safety import installer_acknowledgment, installer_licensing_acknowledgment
from deploy.lib.safety_notice import (
    LICENSE_DOCUMENTS,
    read_licensing_information,
    read_safety_notices,
    supplementary_decision_identity,
)

WITHOUT_EULA = "AGPLv3 with applicable Section 7 terms, without the supplementary EULA"
PREPARE_SAFETY = "--prepare-safety-acknowledgment"
DOCUMENT_OPTIONS = dict(zip(("L", "D", "E"), LICENSE_DOCUMENTS, strict=True))
DOCUMENT_MENU = {
    "de": (
        "GNU AGPLv3 anzeigen",
        "Zusatzbedingungen gemäß Ziffer 7 anzeigen (Deutsch, maßgeblich)",
        "Zusatzbedingungen gemäß Ziffer 7 anzeigen (Englisch)",
    ),
    "en": (
        "Display GNU AGPLv3",
        "Display Section 7 additional terms (German, authoritative)",
        "Display Section 7 additional terms (English)",
    ),
}
PROMPTS = {
    "de": (
        "FireDash Server steht stets unter AGPLv3 und den\n"
        "anwendbaren Zusatzbedingungen gemäß Ziffer 7.\n\n"
        "Die ergänzende Vereinbarung ist freiwillig.\n"
        "Beide Wege bieten dieselbe Funktionalität."
    ),
    "en": (
        "FireDash Server is always licensed under AGPLv3 with\n"
        "the applicable Section 7 additional terms.\n\n"
        "The supplementary agreement is voluntary.\n"
        "Both choices provide identical functionality."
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


def _cancel(language: str) -> tuple[str, str]:
    return "0", "Abbrechen" if language == "de" else "Cancel"


def _acknowledge(language: str) -> tuple[str, str]:
    if language == "de":
        return "BESTÄTIGEN", "Kenntnisnahme bestätigen"
    return "ACKNOWLEDGE", "Confirm acknowledgment"


def _choice_with_documents(
    terminal: Terminal,
    documents: dict[str, bytes],
    language: str,
    choices: tuple[tuple[str, str], ...],
) -> str:
    options = tuple(zip(DOCUMENT_OPTIONS, DOCUMENT_MENU[language], strict=True)) + choices
    note = (
        "Die Anzeige eines Dokuments erfasst keine Zustimmung."
        if language == "de"
        else "Displaying a document records no acceptance."
    )
    while True:
        choice = menu_choice(terminal, language, options, note=note)
        if choice not in DOCUMENT_OPTIONS:
            return choice
        terminal.show_document(documents[DOCUMENT_OPTIONS[choice]])


def _acknowledge_safety(
    etc: Path,
    terminal: Terminal,
    language: str,
    notices: dict[str, bytes],
    identity: dict[str, str],
) -> DocumentAcknowledgment:
    german = language == "de"
    terminal.show(
        section_heading("Sicherheitshinweise" if german else "Operational safety information")
    )
    terminal.show_document(notices[language])
    terminal.show(
        "\nIch habe die aktuellen Sicherheitshinweise für den Betrieb zur Kenntnis genommen."
        if german
        else "\nI have taken note of the current operational safety information."
    )
    confirm = _acknowledge(language)
    options = (
        ("D", "Deutsch anzeigen (maßgeblich)" if german else "Display German (authoritative)"),
        ("E", "Englisch anzeigen" if german else "Display English"),
        confirm,
        _cancel(language),
    )
    while True:
        choice = menu_choice(terminal, language, options)
        if choice == "0":
            raise EULAError(
                "Installation vor Kenntnisnahme der Sicherheitshinweise abgebrochen"
                if german
                else "Installation cancelled before safety acknowledgment"
            )
        if choice == confirm[0]:
            break
        terminal.show_document(notices["de" if choice == "D" else "en"])
    timestamp = installer_acknowledgment(etc, identity, record=True)
    if timestamp is None:
        raise EULAError("Could not save local installer safety acknowledgment")
    terminal.show(
        "Kenntnisnahme der Sicherheitshinweise gespeichert."
        if german
        else "Operational safety acknowledgment recorded."
    )
    return DocumentAcknowledgment(identity, timestamp)


def _acknowledge_licensing(
    etc: Path,
    terminal: Terminal,
    language: str,
    documents: dict[str, bytes],
    identity: dict[str, str],
    revision: str,
) -> DocumentAcknowledgment:
    german = language == "de"
    terminal.show(section_heading("Lizenzinformationen" if german else "Licensing information"))
    terminal.show(
        f"FireDash Server steht unter GNU AGPLv3 mit den anwendbaren Zusatzbedingungen "
        f"gemäß Ziffer 7 (Revision {revision}).\n\n"
        "Nur die freiwillige ergänzende Vereinbarung erfordert eine vertragliche Zustimmung."
        if german
        else f"FireDash Server is licensed under GNU AGPLv3 with applicable Section 7 terms "
        f"(revision {revision}).\n\nOnly the voluntary supplementary agreement requires "
        "contractual acceptance."
    )
    if (
        _choice_with_documents(
            terminal, documents, language, (_acknowledge(language), _cancel(language))
        )
        == "0"
    ):
        raise EULAError(
            "Installation vor Kenntnisnahme der Lizenzinformationen abgebrochen"
            if german
            else "Installation cancelled before acknowledgment of licensing information"
        )
    timestamp = installer_licensing_acknowledgment(etc, identity, record=True)
    if timestamp is None:
        raise EULAError("Could not save local installer licensing acknowledgment")
    terminal.show(
        "Kenntnisnahme der Lizenzinformationen gespeichert."
        if german
        else "Licensing acknowledgment recorded."
    )
    return DocumentAcknowledgment(identity, timestamp)


def _selection(terminal: Terminal, language: str) -> LegalMode:
    german = language == "de"
    terminal.show(
        section_heading("Ergänzende Vereinbarung" if german else "Supplementary agreement")
    )
    terminal.show(PROMPTS[language])
    choices = (
        (
            "1",
            "Ergänzende Vereinbarung prüfen (empfohlen)"
            if german
            else "Review supplementary agreement (recommended)",
        ),
        (
            "2",
            "Ohne ergänzende Vereinbarung fortfahren"
            if german
            else "Continue without the supplementary agreement",
        ),
        _cancel(language),
    )
    choice = menu_choice(terminal, language, choices)
    if choice == "0":
        raise EULAError("Installation abgebrochen" if german else "Installation cancelled")
    return LegalMode.INTERACTIVE if choice == "1" else LegalMode.AGPL_ONLY


def _operating_model(terminal: Terminal, language: str, state: str) -> OperatingModel | None:
    german = language == "de"
    terminal.show(
        section_heading(
            "Betriebsmodell der Infrastruktur" if german else "Infrastructure operating model"
        )
    )
    terminal.show(
        "Für welche Organisationen stellen Sie diese FireDash-Installation bereit?"
        if german
        else "For whom do you provide this FireDash installation?"
    )
    options: tuple[tuple[str, str], ...] = (
        (
            "1",
            "Eigenbetrieb — ausschließlich für die eigene Feuerwehr oder Abteilung"
            if german
            else "Self-hosted — exclusively for your own fire department or department",
        ),
        (
            "2",
            "Hosting — für weitere, eigenständige Abteilungen"
            if german
            else "Hosting — for additional, organizationally separate departments",
        ),
    )
    if state == "ESTABLISHED":
        options += (("0", "Später festlegen" if german else "Decide later"),)
    else:
        options += (_cancel(language),)
    choice = menu_choice(terminal, language, options)
    if choice == "0" and state != "ESTABLISHED":
        raise EULAError("Installation abgebrochen" if german else "Installation cancelled")
    return {"1": OperatingModel.SELF_HOSTED, "2": OperatingModel.HOSTED}.get(choice)


def _reuse(
    terminal: Terminal,
    language: str,
    store: EvidenceStore,
    legal_dir: Path,
    previous_id: str | None,
    retire_previous: Callable[[str | None], None],
) -> AcceptanceRecord | None:
    german = language == "de"
    terminal.show(
        section_heading("Bestehende Annahme prüfen" if german else "Check existing acceptance")
    )
    organization_prompt = (
        "Zur Wiederverwendung oder Reparatur den exakten Namen der tatsächlichen "
        "Betreiberorganisation eingeben. Enter öffnet die erneute Vertragsprüfung."
        if german
        else "To reuse or repair acceptance, enter the exact legal name of the actual "
        "Operating Organization. Press Enter to review the agreement again."
    )
    while True:
        try:
            candidate = terminal.ask(organization_prompt)
            if not candidate.strip():
                return None
            organization = validate_identity(candidate)
            break
        except EULAError:
            terminal.show(invalid_selection(language))
    terminal.show(
        "Betreibt diese Organisation FireDash hier weiterhin tatsächlich?"
        if german
        else "Does this organization still actually operate FireDash here?"
    )
    affirmative = "JA" if german else "YES"
    if (
        menu_choice(
            terminal,
            language,
            ((affirmative, "Bestätigen" if german else "Confirm"), _cancel(language)),
            exact=True,
        )
        == "0"
    ):
        raise EULAError(
            "Betreiberorganisation wurde nicht bestätigt"
            if german
            else "Actual operating organization was not confirmed"
        )
    if previous_id is not None:
        try:
            earlier = store.read_historical(previous_id)
        except (OSError, EULAError):
            retire_previous(None)
        else:
            if earlier.acceptance.organization_legal_name != organization:
                retire_previous(None)
    reference_prompt = (
        "Annahme-UUID für gezielte Wiederherstellung eingeben. Enter prüft den aktuellen Verweis."
        if german
        else "Enter an acceptance UUID for explicit recovery, "
        "or press Enter to check the current reference."
    )
    while True:
        try:
            choice = terminal.ask(reference_prompt).strip()
            acceptance_id = _uuid(choice) if choice else ""
            break
        except EULAError:
            terminal.show(invalid_selection(language))
    _ensure_minisign()
    if acceptance_id:
        # Explicit selection avoids searching other organizations' evidence or
        # collecting new consent while an earlier publication is unresolved.
        store.repair_current(
            legal_dir, organization, acceptance_id, before_reference_update=retire_previous
        )
        terminal.show(
            "Annahmenachweis abgeglichen." if german else "Acceptance evidence reconciled."
        )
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
        terminal.show(
            "Anwendbare Annahme geprüft." if german else "Applicable acceptance evidence verified."
        )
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
    german = record.presentation_language == "de"
    try:
        result = store.persist(outcome, software)
        if result.bundle_synced and result.reference_updated and result.audit_written:
            message = (
                "Zustimmung zur ergänzenden Vereinbarung gespeichert"
                if german
                else "Supplementary agreement acceptance recorded"
            )
            print(f"firedash: {message} ({acceptance_id})")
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
    message = "Annahmenachweis abgeglichen" if german else "Acceptance evidence reconciled"
    print(f"firedash: {message} ({acceptance_id})")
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
    german = language == "de"
    if outcome.status != "declined" or requested is LegalMode.INTERACTIVE:
        if german:
            message = (
                "Ergänzende Vereinbarung abgelehnt"
                if outcome.status == "declined"
                else "Prüfung der ergänzenden Vereinbarung abgebrochen"
            )
            raise EULAError(f"{message}. Installation abgebrochen.")
        raise EULAError(f"Supplementary EULA {outcome.status}; installation stopped")
    terminal.show(
        section_heading(
            "Ergänzende Vereinbarung abgelehnt" if german else "Supplementary agreement declined"
        )
    )
    options = (
        (
            "2",
            "Ohne ergänzende Vereinbarung fortfahren"
            if german
            else "Continue without the supplementary agreement",
        ),
        _cancel(language),
    )
    if menu_choice(terminal, language, options) == "0":
        raise EULAError("Installation abgebrochen" if german else "Installation cancelled")


def _repair_accepted_evidence(acceptance: ProjectedAcceptance, etc: Path, legal_dir: Path) -> None:
    missing = set()
    for component, reader in (
        ("documents", read_accepted_documents),
        ("identity", read_acceptance_identity),
    ):
        try:
            reader(acceptance)
        except (OSError, EULAError, KeyError):
            missing.add(component)
    if not missing:
        return
    try:
        publish_accepted_evidence(
            acceptance,
            etc,
            legal_dir,
            documents="documents" in missing,
            identity="identity" in missing,
        )
    except (OSError, EULAError, KeyError):
        print(
            "firedash warning: accepted agreement evidence could not be fully projected. "
            "Verify the retained acceptance bundle and use the installer recovery workflow.",
            file=sys.stderr,
        )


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
            with suppress(FileNotFoundError):
                previous = read_projection()
        except (OSError, EULAError, KeyError):
            status_read_failed = True
    if previous.acceptance and evaluate_projection(previous, legal_dir).applicable_acceptance_id:
        _repair_accepted_evidence(previous.acceptance, etc, legal_dir)
    if previous.licensing:
        try:
            installer_licensing_acknowledgment(
                etc, previous.licensing.identity, original=previous.licensing.acknowledged_at
            )
        except (EULAError, OSError):
            # Preserve established recovery even when the factual evidence needs repair.
            print(
                "firedash warning: could not migrate installer licensing evidence", file=sys.stderr
            )
    with ExitStack() as stack:
        try:
            terminal = stack.enter_context(production_terminal())
        except EULAError:
            terminal = None
        if terminal is None and not fresh and request.mode is LegalMode.INTERACTIVE:
            raise EULAError(
                "Supplementary EULA selection requires a controlling terminal (/dev/tty)"
            )
        if terminal is None and not fresh and status_read_failed:
            return None
        if terminal is None and not fresh:
            # Project already recorded facts only after activation. Unavailable evidence
            # never prevents unattended maintenance or marks a new identity acknowledged.
            licensing = previous.licensing
            try:
                _, identity, _ = read_licensing_information(legal_dir)
                acknowledged_at = installer_licensing_acknowledgment(etc, identity)
                if acknowledged_at:
                    licensing = DocumentAcknowledgment(identity, acknowledged_at)
            except (OSError, EULAError, UnicodeError):
                print(
                    "firedash warning: current installer licensing evidence could not be verified",
                    file=sys.stderr,
                )
            decision = previous.decision
            if request.mode is LegalMode.AGPL_ONLY:
                agreement = supplementary_decision_identity(legal_dir)
                if not (
                    decision
                    and decision.mode == "agpl_only"
                    and decision.agreement_identity == agreement
                ):
                    decision = LegalModeDecision("agpl_only", agreement, _utc(datetime.now(UTC)))
            if decision == previous.decision and licensing == previous.licensing:
                return None
            return replace(previous, licensing=licensing, decision=decision)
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
        try:
            licensing_documents, licensing_identity, licensing_revision = (
                read_licensing_information(legal_dir)
            )
            licensing_timestamp = installer_licensing_acknowledgment(etc, licensing_identity)
        except (EULAError, OSError, UnicodeError):
            if fresh or request.mode is LegalMode.INTERACTIVE:
                raise
            print(
                "firedash warning: current installer licensing evidence could not be verified",
                file=sys.stderr,
            )
            return None
        agreement = supplementary_decision_identity(legal_dir)
        licensing = (
            DocumentAcknowledgment(licensing_identity, licensing_timestamp)
            if licensing_timestamp
            else None
        )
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
            require(
                not status_read_failed,
                "Could not inspect the protected infrastructure legal status",
            )
            return replace(
                previous,
                safety=safety,
                licensing=licensing,
                decision=LegalModeDecision("agpl_only", agreement, _utc(datetime.now(UTC))),
            )
        if safety and licensing:
            if request.mode is LegalMode.UNSPECIFIED and decision_current:
                return (
                    None
                    if previous.safety == safety
                    and previous.licensing == licensing
                    and previous.decision == decision
                    else replace(previous, safety=safety, licensing=licensing, decision=decision)
                )
            if request.mode is LegalMode.AGPL_ONLY and not status_read_failed:
                if (
                    decision
                    and decision.mode == "agpl_only"
                    and decision.agreement_identity == agreement
                ):
                    return (
                        None
                        if previous.safety == safety and previous.licensing == licensing
                        else replace(previous, safety=safety, licensing=licensing)
                    )
                return replace(
                    previous,
                    safety=safety,
                    licensing=licensing,
                    decision=LegalModeDecision("agpl_only", agreement, _utc(datetime.now(UTC))),
                )
        language = select_presentation_language(terminal)
        if safety is None:
            safety = _acknowledge_safety(etc, terminal, language, notices, identity)
        if licensing is None:
            if previous.licensing and previous.licensing.identity != licensing_identity:
                terminal.show(
                    "Die Lizenzinformationen haben sich seit der letzten Kenntnisnahme geändert."
                    if language == "de"
                    else "The licensing information has changed since the previous acknowledgment."
                )
            licensing = _acknowledge_licensing(
                etc, terminal, language, licensing_documents, licensing_identity, licensing_revision
            )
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
            _selection(terminal, language)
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
    if language == "de":
        print(
            "firedash: AGPLv3 mit anwendbaren Zusatzbedingungen gemäß Ziffer 7 "
            "ohne ergänzende Vereinbarung ausgewählt."
        )
    else:
        print(f"firedash: {WITHOUT_EULA} selected")
    return InfrastructureProjection(
        model,
        None if retired else previous.acceptance,
        safety,
        licensing,
        LegalModeDecision("agpl_only", agreement, _utc(datetime.now(UTC))),
    )


def _publish_staged(staged: Path, etc: Path, legal_dir: Path) -> None:
    try:
        with staged.open("rb") as stream:
            projection = decode_projection(stream.read(STATUS_LIMIT + 1))
        if (
            projection.acceptance
            and evaluate_projection(projection, legal_dir).applicable_acceptance_id
        ):
            _repair_accepted_evidence(projection.acceptance, etc, legal_dir)
        publish_projection(projection)
    except (OSError, EULAError, KeyError):
        print("firedash warning: could not publish infrastructure legal status", file=sys.stderr)


def main(args: list[str]) -> int:
    legal_dir = Path(__file__).resolve().parents[2] / "legal"
    if args[0] == "publish-status":
        _publish_staged(Path(args[1]), Path(args[2]), legal_dir)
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
                legal_dir,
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
