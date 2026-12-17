# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations
from django.db.models import Exists, F, OuterRef
from django.utils import timezone


def reconcile(apps, schema_editor):
    db = schema_editor.connection.alias
    users = apps.get_model("accounts", "User").objects.using(db)
    memberships = (
        apps.get_model("authorization", "DepartmentMembership")
        .objects.using(db)
        .filter(user_id=OuterRef("pk"))
    )
    assignments = (
        apps.get_model("authorization", "StationAdminAssignment")
        .objects.using(db)
        .filter(user_id=OuterRef("pk"))
    )
    roles = (
        apps.get_model("authorization", "SystemRole")
        .objects.using(db)
        .filter(user_id=OuterRef("pk"))
    )
    orphaned = users.filter(
        Exists(memberships) | Exists(assignments),
        ~Exists(memberships.exclude(status="REVOKED")),
        ~Exists(assignments.exclude(status="REVOKED")),
        ~Exists(roles),
        is_staff=False,
        is_superuser=False,
        offboarded_at=None,
    ).order_by()
    now = timezone.now()
    apps.get_model("accounts", "AccountSetupToken").objects.using(db).filter(
        user_id__in=orphaned, used_at=None
    ).update(used_at=now)
    apps.get_model("file_library", "TemporaryStationAccess").objects.using(db).filter(
        user_id__in=orphaned, revoked_at=None
    ).update(revoked_at=now, revocation_reason="authority_revoked")
    # Already disabled, versioned accounts have crossed the session boundary.
    orphaned.exclude(is_active=False, security_version__gt=0).update(
        is_active=False, security_version=F("security_version") + 1
    )


class Migration(migrations.Migration):
    dependencies = [("accounts", "0003_administrator_lifecycle")]
    operations = [migrations.RunPython(reconcile)]
