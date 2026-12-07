# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Read acknowledgement totals under the deployed application runtime role."""

import json
from uuid import UUID

from django.core.management.base import BaseCommand

from apps.tablets.domain_transition import acknowledgement_counts


class Command(BaseCommand):
    help = "Print active installation counts for a migration ID (pending, acknowledged)."
    requires_system_checks: list[str] = []

    def add_arguments(self, parser):
        parser.add_argument("migration_id", type=UUID)

    def handle(self, *args, **options):
        self.stdout.write(json.dumps(acknowledgement_counts(options["migration_id"])))
