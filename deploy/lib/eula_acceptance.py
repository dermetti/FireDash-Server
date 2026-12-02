# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Interactive acceptance without direct installer or evidence-store dependencies.

Production callers must supply assemble_agreement_set(verify_document_set(...)).
Python dataclasses are an internal trust boundary, not cryptographic credentials.
An accepted result retains the exact agreements and provenance for the isolated
evidence store. Release metadata comes from the trusted caller.
"""

import contextlib
import json
import os
import re
import signal
import stat
import threading
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal, TextIO

from deploy.lib.eula import (
    AssembledAgreementSet,
    EULAError,
    Manifest,
    VerifiedDocumentSet,
    assemble_agreement_set,
    parse_manifest,
    require,
)


@dataclass(frozen=True)
class AcceptanceRecord:
    acceptance_id: str
    organization_legal_name: str = field(repr=False)
    representative_full_name: str = field(repr=False)
    representative_role: str = field(repr=False)
    authority_confirmed: bool
    annex_a_confirmed: bool
    agreement_version: str
    agreement_revision: int
    provider_revision: int
    effective_date: str
    german_sha256: str
    english_sha256: str
    agreement_set_sha256: str
    accepted_at: datetime
    presentation_language: str
    agreements: AssembledAgreementSet = field(repr=False)
    acceptance_method: Literal["interactive"] = field(default="interactive", init=False)


@dataclass(frozen=True)
class AcceptanceOutcome:
    status: Literal["accepted", "declined", "cancelled"]
    acceptance: AcceptanceRecord | None = field(default=None, repr=False)


def _safe(text: str, *, multiline: bool = False) -> str:
    try:
        text.encode("utf-8", errors="strict")
    except UnicodeError:
        raise EULAError("Text is not valid UTF-8") from None
    require(
        not any(
            unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
            and not (multiline and char in "\n\t")
            for char in text
        ),
        "Unsafe terminal control characters",
    )
    return text


def _document(content: bytes) -> str:
    try:
        return _safe(content.decode("utf-8"), multiline=True)
    except UnicodeError:
        raise EULAError("Agreement text is not valid UTF-8") from None


def validate_identity(value: str, *, representative: bool = False) -> str:
    """Self-declared identity only. Never include the rejected input in errors."""
    _safe(value)
    value = value.strip()
    require(2 <= len(value) <= 200, "Identity field must contain 2 to 200 characters")
    require(not representative or len(value.split()) >= 2, "Enter first and last name")
    return value


def _utc_now(clock: Callable[[], datetime]) -> datetime:
    try:
        value = clock()
        require(
            isinstance(value, datetime)
            and value.tzinfo is not None
            and value.utcoffset() is not None,
            "System clock unusable: an aware UTC timestamp is required; check the clock",
        )
        value = value.astimezone(UTC)
        require(2020 <= value.year <= 9998, "System clock unusable; check the date and time")
        return value
    except (OSError, OverflowError, TypeError, ValueError):
        raise EULAError("System clock unusable; check the date and time") from None


def validate_eligibility(agreements: AssembledAgreementSet, now: datetime) -> None:
    now = _utc_now(lambda: now)
    require(type(agreements) is AssembledAgreementSet, "A verified assembled agreement is required")
    require(type(agreements.provenance) is VerifiedDocumentSet, "Verified provenance is required")
    manifest = agreements.provenance.manifest
    require(type(manifest) is Manifest, "Verified manifest is required")
    require(manifest.status == "approved", "Agreement is not approved for acceptance")
    # Reuse the release schema validator rather than accepting loosely typed metadata.
    raw = asdict(manifest)
    raw["languages"] = {
        record.language: {key: value for key, value in asdict(record).items() if key != "language"}
        for record in manifest.languages
    }
    require(parse_manifest(json.dumps(raw).encode()) == manifest, "Inconsistent verified manifest")
    require(agreements.authoritative_language == "de", "German must be authoritative")
    require(
        re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", agreements.effective_date) is not None,
        "Invalid agreement effective date",
    )
    try:
        effective = date.fromisoformat(agreements.effective_date)
    except ValueError:
        raise EULAError("Invalid agreement effective date") from None
    require(effective <= now.date(), "Agreement is future-effective; check the system clock")
    require(
        all(
            type(document.signature) is bytes and 0 < len(document.signature) <= 8192
            for document in agreements.provenance.documents
        ),
        "Verified signature provenance is incomplete",
    )
    require(
        all(
            re.fullmatch(r"[0-9a-f]{64}", value) is not None
            for value in (
                agreements.provenance.manifest_sha256,
                agreements.provenance.public_key_sha256,
            )
        ),
        "Verified release provenance is incomplete",
    )
    require(
        assemble_agreement_set(agreements.provenance) == agreements,
        "Agreement metadata, content or hashes are inconsistent",
    )
    for agreement in (agreements.german, agreements.english):
        _document(agreement.content)
    _safe(agreements.agreement_version)


def annex_a_statement(agreements: AssembledAgreementSet, language: str) -> str:
    """Return the exact Annex A section, including its five unfilled fields."""
    require(language in ("de", "en"), "Unsupported presentation language")
    agreement = agreements.german if language == "de" else agreements.english
    text = _document(agreement.content)
    heading = (
        "## Anlage A — Ausdrückliche Zustimmung"
        if language == "de"
        else "## Annex A — Explicit acceptance"
    )
    end = (
        "## Anlage B — Anbieteridentifikation"
        if language == "de"
        else "## Annex B — Provider identification"
    )
    require(text.count(heading + "\n") == text.count(end + "\n") == 1, "Invalid Annex A structure")
    statement = text.split(heading + "\n", 1)[1].split(end + "\n", 1)[0]
    require(statement.endswith("\n\n---\n\n"), "Invalid Annex A termination")
    lines = statement.splitlines()
    numbered = [line for line in lines if re.match(r"[0-9]+\.", line)]
    require(
        len(numbered) == 10
        and all(
            line.startswith(f"{number}. ") and len(line) > 4
            for number, line in enumerate(numbered, 1)
        )
        and "§ 16a" in numbered[8],
        "Expected ten complete Annex A acknowledgments",
    )
    marker = "[einzutragen]" if language == "de" else "[to be entered]"
    fields = [line for line in lines if line.startswith("- ")]
    require(
        len(fields) == statement.count(marker) == 5
        and all(line.endswith(": " + marker) for line in fields)
        and statement.index(numbered[-1]) < statement.index(fields[0])
        and len([line for line in lines if line.startswith("**") and line.endswith("**")]) == 1,
        "Expected five unfilled Annex A fields and explicit acceptance statement",
    )
    return heading + "\n" + statement[: -len("\n\n---\n\n")]


class _ExportCleanupError(EULAError):
    """Cleanup could not complete; the operator must inspect the selected destination."""


def export_agreements(
    agreements: AssembledAgreementSet, destination: str, *, include_digest_summary: bool = False
) -> None:
    """Create a NEW private directory, never overwrite or follow destination links.

    Requires Unix dir_fd/O_NOFOLLOW semantics; fail closed on other platforms.
    On ordinary failure/interruption remove only files created in our owned dir.
    This explicit document export is not a persistent acceptance record.
    Preview includes a digest summary in the same export and handles termination
    signals without requiring a terminal.
    """
    require(
        type(agreements) is AssembledAgreementSet
        and assemble_agreement_set(agreements.provenance) == agreements,
        "Export requires consistent verified assembled agreements",
    )
    files = [("EULA.de.md", agreements.german.content), ("EULA.en.md", agreements.english.content)]
    if not include_digest_summary:
        _export_files(destination, files)
        return

    summary = {
        "schema_version": 1,
        "agreement_version": agreements.agreement_version,
        "agreement_revision": agreements.agreement_revision,
        "provider_revision": agreements.provider_revision,
        "effective_date": agreements.effective_date,
        "status": agreements.provenance.manifest.status,
        "authoritative_language": agreements.authoritative_language,
        "assembled_sha256": {"de": agreements.german.sha256, "en": agreements.english.sha256},
        "agreement_set_sha256": agreements.agreement_set_sha256,
    }
    files.append(("EULA-digests.json", (json.dumps(summary, indent=2) + "\n").encode("utf-8")))
    try:
        with interrupt_on_termination():
            _export_files(destination, files)
    except KeyboardInterrupt:
        raise EULAError("Agreement preview interrupted") from None


def export_destination(destination: str) -> Path:
    """Validate the path syntax before starting verification or touching the destination."""
    _safe(destination)
    path = Path(destination)
    require(path.is_absolute() and ".." not in path.parts, "Select a new absolute directory path")
    require(path.anchor != "//", "Select a local absolute directory without a double-slash root")
    return path


def _export_files(destination: str, files: list[tuple[str, bytes]]) -> None:
    path = export_destination(destination)
    source = Path(__file__).resolve().parents[2]
    require(path != source and source not in path.parents, "Export outside the source repository")
    require(
        os.name == "posix" and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY"),
        "Secure export requires native Unix filesystem protections",
    )
    # Open every ancestor relative to an already-open directory: no resolve/check/open race.
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow
    parent = None
    owned = None
    created = False
    written = []
    success = False
    try:
        parent = os.open(path.anchor, directory_flags)
        for component in path.parts[1:-1]:
            next_parent = os.open(component, directory_flags, dir_fd=parent)
            os.close(parent)
            parent = next_parent
        parent_stat = os.fstat(parent)
        require(
            parent_stat.st_uid == getattr(os, "geteuid", lambda: -1)()
            and not parent_stat.st_mode & 0o022,
            "Export parent must be owned by the current user and not writable by other users",
        )
        os.mkdir(path.name, mode=0o700, dir_fd=parent)
        created = True
        owned = os.open(path.name, directory_flags, dir_fd=parent)
        require(stat.S_IMODE(os.fstat(owned).st_mode) == 0o700, "Export directory is not private")
        for name, content in files:
            descriptor = os.open(
                name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600, dir_fd=owned
            )
            written.append(name)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        success = True
    except OSError:
        raise EULAError(
            "Export failed: choose a new writable directory without symlinks or conflicts"
        ) from None
    finally:
        try:
            if owned is not None:
                try:
                    if not success:
                        for name in written:
                            os.unlink(name, dir_fd=owned)
                finally:
                    os.close(owned)
            if created and not success and parent is not None:
                os.rmdir(path.name, dir_fd=parent)
        except OSError:
            raise _ExportCleanupError(
                "Export cleanup failed; inspect the explicitly selected destination"
            ) from None
        finally:
            if parent is not None:
                os.close(parent)


@dataclass
class Terminal:
    reader: TextIO = field(repr=False)
    writer: TextIO = field(repr=False)

    def show(self, text: str) -> None:
        self.writer.write(_safe(text, multiline=True).replace("\t", "    ") + "\n")
        self.writer.flush()

    def show_document(self, content: bytes) -> None:
        text = content.decode("utf-8")
        _safe(text.replace("\r\n", "\n"), multiline=True)
        self.writer.write(text)
        if not text.endswith("\n"):
            self.writer.write("\n")
        self.writer.flush()

    def ask(self, prompt: str) -> str:
        self.show(prompt)
        line = self.reader.readline(4098)
        if not line or len(line) > 4096 or not line.endswith("\n"):
            raise EOFError
        try:
            return _safe(line[:-1])
        except EULAError:
            raise _TerminalInputError("Invalid terminal input; no acceptance recorded") from None


class _TerminalInputError(EULAError):
    """Retryable input rejection, separate from failed legal verification."""


@contextlib.contextmanager
def interrupt_on_termination() -> Iterator[None]:
    require(
        threading.current_thread() is threading.main_thread(),
        "EULA operations must run on the main thread for interruption-safe cleanup",
    )
    previous = {}

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt

    try:
        for name in ("SIGTERM", "SIGHUP"):
            if hasattr(signal, name):
                signum = getattr(signal, name)
                previous[signum] = signal.signal(signum, interrupted)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextlib.contextmanager
def production_terminal() -> Iterator[Terminal]:
    with contextlib.ExitStack() as streams:
        try:
            reader = streams.enter_context(open("/dev/tty", encoding="utf-8", errors="strict"))
            writer = streams.enter_context(open("/dev/tty", "w", encoding="utf-8", errors="strict"))
            require(reader.isatty() and writer.isatty(), "Interactive /dev/tty required")
        except OSError:
            raise EULAError(
                "Interactive /dev/tty unavailable; supplementary acceptance was not recorded"
            ) from None
        yield Terminal(reader, writer)


def section_heading(title: str) -> str:
    rule = "=" * 60
    return f"{rule}\n FireDash Server — {title}\n{rule}\n"


def invalid_selection(language: str) -> str:
    return (
        "Ungültige Eingabe. Bitte wählen Sie eine der angegebenen Optionen."
        if language == "de"
        else "Invalid input. Please select one of the listed options."
    )


def menu_prompt(language: str, options: tuple[tuple[str, str], ...], *, note: str = "") -> str:
    width = max(len(key) for key, _ in options)
    lines = ["", "-" * 60, ""]
    for key, label in options:
        first, *continuation = label.splitlines()
        lines.append(f"  {key:<{width}}  {first}")
        lines.extend(" " * (width + 4) + line for line in continuation)
    if note:
        lines.extend(("", note))
    lines.extend(("", "Ihre Auswahl:" if language == "de" else "Your selection:"))
    return "\n".join(lines)


def menu_choice(
    terminal: Terminal,
    language: str,
    options: tuple[tuple[str, str], ...],
    *,
    note: str = "",
    exact: bool = False,
) -> str:
    prompt = menu_prompt(language, options, note=note)
    choices = {key for key, _ in options}
    while True:
        try:
            choice = terminal.ask(prompt)
            if not exact:
                choice = choice.strip()
        except _TerminalInputError:
            choice = None
        if choice is not None and choice in choices:
            return choice
        terminal.show(invalid_selection(language))


# Presentation text only; contractual wording is always extracted from Annex A.
_TEXT = {
    "warning": (
        "BETA: Fehler/Ausfälle können Einsatzverzögerungen, Einsatzversagen, Sachschäden, "
        "finanzielle Schäden, schwere Verletzungen oder Tod verursachen. FireDash darf keine "
        "unverzichtbare Einsatzkomponente sein. Unabhängige, dokumentierte und regelmäßig "
        "getestete Rückfalllösungen sind erforderlich. Die Zustimmung ist freiwillig; "
        "AGPL-Rechte bleiben unberührt. Die Systemzeit ist kein unabhängig "
        "vertrauenswürdiger Zeitnachweis.",
        "BETA: Defects/failures may contribute to operational delays, mission failure, property "
        "damage, financial loss, serious injury or death. FireDash must not be indispensable "
        "to operational readiness. Independent, documented and regularly tested fallback "
        "solutions are required. Acceptance is voluntary; AGPL rights remain unaffected. "
        "The system clock is not independently trusted time.",
    ),
    "privacy": (
        "§ 14(7–8): Organisation, Name und Funktion werden lokal als Nachweis der erklärten "
        "Zustimmung mit der exakten Vereinbarungsidentität aufbewahrt. Keine automatische "
        "Übermittlung an den FireDash-Anbieter. Identität und Vertretungsbefugnis sind "
        "Selbstauskünfte, nicht unabhängig geprüft. Erforderliche Datenschutzinformationen "
        "und Rechtsgrundlagen werden durch die Zustimmung nicht ersetzt. Ein Hosting-Anbieter "
        "oder externer Installateur darf nur mit entsprechender Vertretungsbefugnis für eine "
        "andere Organisation zustimmen. Diese Eingabe allein speichert noch keinen Nachweis.",
        "§ 14(7–8): Organization, representative name and role will be retained locally as "
        "evidence of declared acceptance, associated with the exact agreement identity. No "
        "automatic transmission to the FireDash Provider. Identity and authority are "
        "self-declared, not independently verified. Acceptance replaces neither an appropriate "
        "data protection legal basis nor required privacy information. A hosting provider or "
        "external installer may accept for another organization only with appropriate authority. "
        "Entering details alone does not store a record.",
    ),
    "organization": (
        "Vollständiger rechtlicher Name der Betreiberorganisation:",
        "Operating Organization full legal name:",
    ),
    "name": (
        "Vor- und Nachname der zustimmenden Person:",
        "Accepting representative first and last name:",
    ),
    "role": (
        "Funktion innerhalb der Organisation:",
        "Position or function within the organization:",
    ),
    "authority": (
        "Vertretungsbefugnis ausdrücklich bestätigen.",
        "Explicitly confirm representation authority.",
    ),
    "invalid": (
        "Ungültige Eingabe. Keine Zustimmung erfasst.",
        "Invalid input. No acceptance recorded.",
    ),
    "declined": (
        "Ergänzende Zustimmung abgelehnt. AGPL-Rechte bleiben unberührt. "
        "Die Installation unter AGPLv3 mit den "
        "anwendbaren Zusatzbedingungen gemäß Ziffer 7 ohne ergänzende Vereinbarung bleibt möglich.",
        "Supplementary acceptance declined. AGPL rights remain unaffected. "
        "Installation under AGPLv3 with applicable "
        "Section 7 terms without the supplementary agreement remains available.",
    ),
}


def _message(key: str, language: str) -> str:
    return _TEXT[key][int(language == "en")]


def _identity(terminal: Terminal, language: str) -> tuple[str, str, str] | None:
    terminal.show(_message("privacy", language))
    values = []
    for key in ("organization", "name", "role"):
        while True:
            try:
                values.append(
                    validate_identity(
                        terminal.ask(_message(key, language)), representative=key == "name"
                    )
                )
                break
            except EULAError:
                terminal.show(_message("invalid", language))
    german = language == "de"
    terminal.show(_message("authority", language))
    choices = (
        (("JA", "Bestätigen"), ("0", "Zurück"))
        if german
        else (
            ("YES", "Confirm"),
            ("0", "Back"),
        )
    )
    if menu_choice(terminal, language, choices, exact=True) == "0":
        return None
    return values[0], values[1], values[2]


def _review(
    agreements: AssembledAgreementSet,
    terminal: Terminal,
    clock: Callable[[], datetime],
    started: datetime,
    language: str | None,
) -> AcceptanceOutcome:
    language = language or select_presentation_language(terminal)
    statements = {lang: annex_a_statement(agreements, lang) for lang in ("de", "en")}
    german = language == "de"
    title = "Supplementary End User License Agreement"
    if german:
        title = "Ergänzende Endnutzervereinbarung"
    provider_label = "Anbieterrevision" if german else "Provider revision"
    metadata = "\n".join(
        (
            section_heading(title),
            f"Version: {agreements.agreement_version}",
            f"Revision: {agreements.agreement_revision}",
            "Maßgebliche Fassung: Deutsch" if german else "Authoritative language: German",
            f"{provider_label}: {agreements.provider_revision}",
            f"{'Gültig ab' if german else 'Effective date'}: {agreements.effective_date}",
            f"SHA-256: {agreements.agreement_set_sha256}",
        )
    )
    terminal.show(metadata)
    terminal.show(_message("warning", language))
    reviews = (
        (
            "Deutsche Vertragsfassung vollständig anzeigen",
            "Englische Vertragsfassung vollständig anzeigen",
            "Zur ausdrücklichen Zustimmung",
            "Ergänzende Vereinbarung ablehnen",
            "Installation abbrechen",
        )
        if german
        else (
            "Display complete German agreement",
            "Display complete English agreement",
            "Proceed to explicit acceptance",
            "Decline supplementary agreement",
            "Cancel installation",
        )
    )
    review_options = tuple(zip(("1", "2", "3", "4", "0"), reviews, strict=True))
    accept, correct, back = ("AKZEPTIEREN", "K", "Z") if german else ("ACCEPT", "C", "B")
    final_options = (
        (correct, "Angaben korrigieren" if german else "Correct identity"),
        (back, "Zurück zur Vertragsprüfung" if german else "Back to review"),
        (accept, "Ausdrücklich zustimmen" if german else "Deliberately accept"),
        ("0", "Installation abbrechen" if german else "Cancel installation"),
    )
    while True:
        try:
            choice = menu_choice(terminal, language, review_options, exact=True)
            if choice in ("1", "2"):
                terminal.show_document(
                    (agreements.german if choice == "1" else agreements.english).content
                )
            elif choice == "3":
                while True:
                    identity = _identity(terminal, language)
                    if identity is None:
                        break
                    terminal.show(metadata)
                    for key, value in zip(("organization", "name", "role"), identity, strict=True):
                        terminal.show(_message(key, language) + " " + value)
                    terminal.show(statements[language])
                    response = menu_choice(terminal, language, final_options, exact=True)
                    if response == accept:
                        accepted_at = _utc_now(clock)
                        require(
                            accepted_at >= started, "System clock moved backwards; check the clock"
                        )
                        validate_eligibility(agreements, accepted_at)
                        record = AcceptanceRecord(
                            acceptance_id=str(uuid.uuid4()),
                            organization_legal_name=identity[0],
                            representative_full_name=identity[1],
                            representative_role=identity[2],
                            authority_confirmed=True,
                            annex_a_confirmed=True,
                            agreement_version=agreements.agreement_version,
                            agreement_revision=agreements.agreement_revision,
                            provider_revision=agreements.provider_revision,
                            effective_date=agreements.effective_date,
                            german_sha256=agreements.german.sha256,
                            english_sha256=agreements.english.sha256,
                            agreement_set_sha256=agreements.agreement_set_sha256,
                            accepted_at=accepted_at,
                            presentation_language=language,
                            agreements=agreements,
                        )
                        return AcceptanceOutcome("accepted", record)
                    if response == "0":
                        return AcceptanceOutcome("cancelled")
                    if response == back:
                        break
            elif choice == "4":
                terminal.show(_message("declined", language))
                return AcceptanceOutcome("declined")
            elif choice == "0":
                return AcceptanceOutcome("cancelled")
        except _TerminalInputError:
            terminal.show(invalid_selection(language))


def select_presentation_language(terminal: Terminal) -> str:
    terminal.show(section_heading("Sprache / Language"))
    prompt = menu_prompt(
        "de", (("de", "Deutsch (Enter)"), ("en", "English"), ("0", "Abbrechen / Cancel"))
    )
    prompt += " / Your selection:"
    while True:
        try:
            answer = terminal.ask(prompt)
        except _TerminalInputError:
            answer = None
        if answer == "":
            return "de"
        if answer in ("de", "en"):
            return answer
        if answer == "0":
            raise EOFError
        terminal.show(invalid_selection("de") + "\n" + invalid_selection("en"))


def run_interactive_acceptance(
    agreements: AssembledAgreementSet,
    *,
    terminal: Terminal | None = None,
    language: str | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> AcceptanceOutcome:
    """No stdin fallback, logging, network or acceptance-record writes.

    EOF, ordinary interruption and terminal I/O failure cancel without identity,
    timestamps or affirmative records. Invalid/unverifiable inputs raise EULAError.
    """
    started = _utc_now(clock)
    require(language in (None, "de", "en"), "Unsupported EULA presentation language")
    validate_eligibility(agreements, started)
    # Both Annex A structures must be usable even if only one is presented.
    for annex_language in ("de", "en"):
        annex_a_statement(agreements, annex_language)
    try:
        with interrupt_on_termination():
            if terminal is not None:
                return _review(agreements, terminal, clock, started, language)
            with production_terminal() as tty:
                return _review(agreements, tty, clock, started, language)
    except (EOFError, KeyboardInterrupt, UnicodeError, OSError):
        return AcceptanceOutcome("cancelled")
