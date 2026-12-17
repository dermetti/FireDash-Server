# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.core.management.base import BaseCommand, CommandError

from apps.feedback.worker import cleanup, deliver


class Command(BaseCommand):
    def handle(self, *args, **options):
        failure = None
        try:
            cleanup()
        except CommandError as error:
            failure = error
        for _ in range(25):
            if not deliver():
                break
        if failure:
            raise failure
