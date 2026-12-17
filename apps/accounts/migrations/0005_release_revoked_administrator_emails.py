# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations
from django.db.models import CharField, Exists, OuterRef, Value
from django.db.models.functions import Cast, Concat, Lower, Replace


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
    active = orphaned.filter(is_active=True).values_list("pk", flat=True).first()
    if active:
        raise RuntimeError(f"{active}: active revoked-only account")

    placeholder = Concat(
        Value("revoked-"),
        Replace(Cast("pk", CharField()), Value("-")),
        Value("@anonymized.invalid"),
    )
    # Check all current owners before releasing any address, including case variants.
    misplaced = (
        users.filter(email__iendswith="@anonymized.invalid")
        .exclude(email=placeholder)
        .order_by()
        .values_list(Lower("email"), flat=True)
    )
    conflict = (
        orphaned.alias(retired_email=placeholder)
        .filter(retired_email__in=misplaced)
        .values_list("pk", flat=True)
        .first()
    )
    if conflict:
        raise RuntimeError(f"{conflict}: conflicting retired account address")
    orphaned.filter(is_active=False).exclude(email=placeholder).update(email=placeholder)


class Migration(migrations.Migration):
    dependencies = [("accounts", "0004_revoked_administrators")]
    operations = [migrations.RunPython(reconcile)]
