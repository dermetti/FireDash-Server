# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Client-side failure type for the fake iPad tool."""

from __future__ import annotations

from typing import NoReturn


class ClientError(RuntimeError):
    """A client-side, protocol, or transport failure.

    Raised for anything that should terminate the current command with a
    non-zero exit code and a safe, human-readable message. It deliberately
    never carries secret material in its message.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.context: dict[str, object] = {}


def fail(message: str) -> NoReturn:
    raise ClientError(message)
