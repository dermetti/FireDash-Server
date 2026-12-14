# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.core.management.base import BaseCommand, CommandError

from apps.ingestion.maintenance import cleanup_expired_staging


class Command(BaseCommand):
    help = "Remove eligible private import staging files and personal source data."

    def handle(self, *args, **options):
        try:
            removed = cleanup_expired_staging()
        except OSError as error:
            raise CommandError(str(error)) from None
        self.stdout.write(f"import_batches_cleaned={removed}")
