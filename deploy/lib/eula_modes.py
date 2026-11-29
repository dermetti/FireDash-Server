# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Isolated legal-mode selection for a trusted FireDash Server release."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from deploy.lib.eula import (
    EULAError,
    assemble_agreement_set,
    read_release_file,
    require,
    verify_document_set,
)
from deploy.lib.eula_acceptance import (
    AcceptanceOutcome,
    export_agreements,
    export_destination,
    run_interactive_acceptance,
)


class LegalMode(StrEnum):
    UNSPECIFIED = "unspecified"
    PREVIEW = "preview"
    INTERACTIVE = "interactive"
    AGPL_ONLY = "agpl-only"


@dataclass(frozen=True)
class LegalModeRequest:
    mode: LegalMode
    preview_directory: str | None = None

    def __post_init__(self) -> None:
        require(isinstance(self.mode, LegalMode), "Invalid legal mode")
        if self.mode is LegalMode.PREVIEW:
            directory = self.preview_directory
            if not isinstance(directory, str) or not directory.strip() or directory.startswith("-"):
                raise EULAError("Agreement preview requires a destination directory")
            export_destination(directory)
        else:
            require(self.preview_directory is None, "Only preview takes a destination directory")


def parse_legal_mode(args: Sequence[str]) -> LegalModeRequest:
    """Parse only the legal-mode arguments, leaving installer parsing to E.7."""
    require(not isinstance(args, str), "Supply legal-mode arguments as a sequence of tokens")
    match tuple(args):
        case ():
            return LegalModeRequest(LegalMode.UNSPECIFIED)
        case ("--eula-preview", directory):
            return LegalModeRequest(LegalMode.PREVIEW, directory)
        case ("--eula-interactive",):
            return LegalModeRequest(LegalMode.INTERACTIVE)
        case ("--eula-agpl-only",):
            return LegalModeRequest(LegalMode.AGPL_ONLY)
        case ("--eula-preview",):
            raise EULAError("Agreement preview requires a destination directory")
        case _:
            raise EULAError("Specify at most one supported legal mode with its required arguments")


@dataclass(frozen=True)
class PreviewOutcome:
    directory: Path


@dataclass(frozen=True)
class AGPLOnlyOutcome:
    german_safety_notice: bytes = field(repr=False)
    english_safety_notice: bytes = field(repr=False)


def run_legal_mode(
    request: LegalModeRequest, legal_dir: Path
) -> PreviewOutcome | AGPLOnlyOutcome | AcceptanceOutcome | None:
    """Run an explicit mode using the trusted release-local legal directory.

    None defers an unspecified mode to future installer integration. Only the
    interactive mode can return acceptance evidence, and failures propagate.
    """
    if request.mode is LegalMode.UNSPECIFIED:
        return None
    if request.mode is LegalMode.AGPL_ONLY:
        require(not legal_dir.is_symlink(), "Trusted legal directory must not be a symlink")
        german = read_release_file(legal_dir / "SAFETY-NOTICE.de.md", 64 * 1024)
        english = read_release_file(legal_dir / "SAFETY-NOTICE.en.md", 64 * 1024)
        require(bool(german.strip()) and bool(english.strip()), "Local safety notices are empty")
        return AGPLOnlyOutcome(german, english)

    agreements = assemble_agreement_set(verify_document_set(legal_dir))
    if request.mode is LegalMode.INTERACTIVE:
        return run_interactive_acceptance(agreements)
    directory = request.preview_directory
    if directory is None:
        raise EULAError("Agreement preview requires a destination directory")
    export_agreements(agreements, directory, include_digest_summary=True)
    return PreviewOutcome(Path(directory))
