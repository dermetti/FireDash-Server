# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.core.management.base import BaseCommand

from apps.tablets.services import mark_stale_installations


class Command(BaseCommand):
    help = "Mark active app installations with expired authorization leases as stale."

    def handle(self, *args, **options):
        count = mark_stale_installations()
        self.stdout.write(f"Marked {count} app installation(s) stale.")
