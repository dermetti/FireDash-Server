# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Fixed exit codes and safe messages shared by recovery validation and its launcher."""

from enum import IntEnum


class RecoveryCheck(IntEnum):
    SCHEMA = 20
    CREDENTIALS = 21
    ASSETS = 22
    RUNTIME = 23


FAILURE_MESSAGES = {
    RecoveryCheck.SCHEMA: "Recovery validation failed for schema, PostGIS or member portal state.",
    RecoveryCheck.CREDENTIALS: (
        "Recovery validation failed for required credentials or key versions."
    ),
    RecoveryCheck.ASSETS: (
        "Recovery validation failed for accepted sources or publication references."
    ),
    RecoveryCheck.RUNTIME: (
        "Recovery validation failed for web runtime identity or service credentials."
    ),
}
UNKNOWN_FAILURE = "Recovery validation command failed."
