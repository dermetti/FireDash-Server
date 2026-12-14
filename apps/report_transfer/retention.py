# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Server acceptance clocks for report content and terminal submission identity."""

from datetime import timedelta

RETENTION_HOURS = 48
CONTENT_RETENTION = timedelta(hours=RETENTION_HOURS)
TECHNICAL_RETENTION = timedelta(hours=96)
TRANSFER_RETENTION = timedelta(hours=96)


def effective_expiry(row):
    return min(row.expires_at, row.created_at + CONTENT_RETENTION)


def generation_expired(row, now):
    return row.issued_at <= now - TRANSFER_RETENTION
