# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.core.management.base import BaseCommand

from apps.organizations.legal_services import cleanup_reviews


class Command(BaseCommand):
    help = "Remove at most 100 expired temporary legal reviews; never committed evidence."

    def handle(self, *args, **options):
        self.stdout.write(f"Removed temporary legal reviews: {cleanup_reviews()}")
