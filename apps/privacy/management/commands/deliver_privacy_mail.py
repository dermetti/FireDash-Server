# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from django.core.management.base import BaseCommand, CommandError
from django.views.decorators.debug import sensitive_variables

from apps.privacy.delivery import run_delivery_batch


class Command(BaseCommand):
    help = "Deliver a bounded batch of privacy portal messages and clear expired transient work."

    @sensitive_variables()
    def handle(self, *args, **options) -> None:
        try:
            run_delivery_batch()
        except Exception:
            raise CommandError("Privacy delivery worker unavailable.") from None
