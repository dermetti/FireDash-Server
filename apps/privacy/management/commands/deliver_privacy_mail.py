# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from django.core.management.base import BaseCommand, CommandError
from django.views.decorators.debug import sensitive_variables

from apps.personnel.services import cleanup_removed_personnel
from apps.privacy.delivery import cleanup_transient, run_delivery_batch
from apps.privacy.retention import cleanup_closed_families, retain_audit_events


class Command(BaseCommand):
    help = "Deliver privacy mail, retry operational cleanup and apply privacy retention."

    @sensitive_variables()
    def handle(self, *args, **options) -> None:
        try:
            run_delivery_batch()
            transient = cleanup_transient()
            families, failed = cleanup_closed_families(limit=25)
            audit = retain_audit_events()
            personnel = cleanup_removed_personnel()
            if transient or families or audit or personnel or failed:
                self.stdout.write(
                    f"privacy_transient_removed={transient} closed_families_removed={families} "
                    f"closed_family_failures={failed} audit_events_minimized={audit} "
                    f"removed_personnel_deleted={personnel}"
                )
        except Exception:
            raise CommandError("Privacy delivery or retention worker unavailable.") from None
        if failed:
            raise CommandError("Privacy evidence retention has unresolved failures.")
