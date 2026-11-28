# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.core.management.base import BaseCommand

from apps.tablets.activity import prune_tablet_api_activity


class Command(BaseCommand):
    help = "Prune tablet API activity outside the bounded retention window."

    def handle(self, *args, **options):
        deleted = prune_tablet_api_activity()
        self.stdout.write(f"Pruned {deleted} tablet API activity record(s).")
