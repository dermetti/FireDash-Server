# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.apps import AppConfig
from django.db.models.signals import post_delete, post_save, pre_delete


class FeedbackConfig(AppConfig):
    name = "apps.feedback"

    def ready(self):
        from apps.accounts.models import User
        from apps.authorization.models import DepartmentMembership, SystemRole
        from apps.organizations.models import Department

        from .services import department_changed, release_ineligible

        post_save.connect(department_changed, sender=Department)

        for model in (User, DepartmentMembership, SystemRole):
            post_save.connect(release_ineligible, sender=model)
        post_delete.connect(release_ineligible, sender=DepartmentMembership)
        pre_delete.connect(release_ineligible, sender=User)
