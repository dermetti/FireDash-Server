# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


import json
from argparse import ArgumentParser

from django.core.management.base import BaseCommand

from apps.health import services

EXIT_CODES = {"ok": 0, "degraded": 1, "critical": 2, "unknown": 3}


class Command(BaseCommand):
    help = "Evaluate local application health and return its monitoring exit code."
    requires_system_checks: list[str] = []

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--json", action="store_true", help="Emit compact JSON.")

    def handle(self, *args: object, **options: object) -> None:
        result = services.evaluate_health(liveness="not_checked")
        if options["json"]:
            self.stdout.write(json.dumps(result, separators=(",", ":")))
        else:
            self.stdout.write(json.dumps(result, indent=2))
        exit_code = EXIT_CODES[result["status"]]
        if exit_code:
            raise SystemExit(exit_code)
