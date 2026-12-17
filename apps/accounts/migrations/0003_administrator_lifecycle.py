# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import re

from django.db import migrations, models
from django.utils import timezone


def reconcile(apps, schema_editor):
    db = schema_editor.connection.alias
    users = apps.get_model("accounts", "User").objects.using(db)
    tokens = apps.get_model("accounts", "AccountSetupToken").objects.using(db)
    devices = apps.get_model("otp_totp", "TOTPDevice").objects.using(db)
    accesses = apps.get_model("file_library", "TemporaryStationAccess").objects.using(db)
    for user in users.iterator():
        authorities = [
            user.department_memberships.using(db),
            user.station_admin_assignments.using(db),
        ]
        current = [row for rows in authorities for row in rows.exclude(status="REVOKED")[:2]]
        unused = tokens.filter(user=user, used_at=None)
        anonymous = re.fullmatch(r"deleted-[0-9a-f]{32}@anonymized\.invalid", user.email)
        if not current and not anonymous:
            if any(rows.exists() for rows in authorities):
                unused.update(used_at=timezone.now())
            continue
        error = RuntimeError(
            f"Review administrator {user.pk} before upgrade: verify system roles, setup credentials and current authority."
        )
        if (
            len(current) > 1
            or user.is_staff
            or user.is_superuser
            or user.system_roles.using(db).exists()
        ):
            raise error
        if anonymous:
            dates = [
                date
                for rows in authorities
                if (
                    date := rows.order_by("-revoked_at")
                    .values_list("revoked_at", flat=True)
                    .first()
                )
            ]
            if (
                current
                or not dates
                or user.is_active
                or user.display_name != "Deleted administrator"
                or not user.password.startswith("!")
            ):
                raise error
            users.filter(pk=user.pk).update(offboarded_at=max(dates), mfa_enabled=False)
            devices.filter(user_id=user.pk).delete()
        elif current[0].status == "SUSPENDED":
            if (
                not user.is_active
                or not user.password
                or user.password.startswith("!")
                or not current[0].suspended_at
                or not current[0].suspended_by_id
            ):
                raise error
            users.filter(pk=user.pk).update(suspended_at=current[0].suspended_at, is_active=False)
        elif not user.is_active:
            if user.mfa_enabled or not unused.exists() or not user.password.startswith("!"):
                raise error
            continue
        if anonymous or current[0].status == "SUSPENDED":
            accesses.filter(user_id=user.pk, revoked_at=None).update(
                revoked_at=timezone.now(), revocation_reason="authority_revoked"
            )
        unused.update(used_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0001_squashed_0002_beta"),
        ("authorization", "0001_squashed_0007_beta"),
        ("file_library", "0001_squashed_0010_beta"),
        ("otp_totp", "0003_add_timestamps"),
    ]
    operations = [
        migrations.AddField(
            model_name="user", name="security_version", field=models.BigIntegerField(default=0)
        ),
        migrations.AddField(
            model_name="user",
            name="suspended_at",
            field=models.DateTimeField(null=True, blank=True),
        ),
        migrations.AddField(
            model_name="user",
            name="offboarded_at",
            field=models.DateTimeField(null=True, blank=True),
        ),
        migrations.RunPython(reconcile),
    ]
