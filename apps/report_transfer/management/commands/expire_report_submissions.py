# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from apps.report_transfer.contract import TransferError
from apps.report_transfer.deletion import cleanup


class Command(BaseCommand):
    help = "Expire report ciphertext and remove orphan files; safe to retry."

    def handle(self, *args, **options):
        try:
            counts = cleanup()
        except (DatabaseError, OSError, TransferError):
            raise CommandError("Report storage unavailable; retry cleanup.") from None
        self.stdout.write(" ".join(f"{key}={value}" for key, value in counts.items()))
        if counts["failed"]:
            raise CommandError("Some report files could not be removed; retry cleanup.")
