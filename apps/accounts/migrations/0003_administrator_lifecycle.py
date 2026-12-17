# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import re

from django.db import migrations, models
from django.utils import timezone

from ._legacy_scope import redundant_department


def reconcile(apps, schema_editor):
    db = schema_editor.connection.alias
    users = apps.get_model("accounts", "User").objects.using(db)
    tokens = apps.get_model("accounts", "AccountSetupToken").objects.using(db)
    devices = apps.get_model("otp_totp", "TOTPDevice").objects.using(db)
    accesses = apps.get_model("file_library", "TemporaryStationAccess").objects.using(db)
    roles = apps.get_model("authorization", "SystemRole").objects.using(db)

    # Two rows detect multiplicity. Validate the entire scope before allowing overlap.
    def current_rows(relation, model, attr):
        rows = apps.get_model("authorization", model).objects.using(db)
        return models.Prefetch(
            relation,
            queryset=rows.exclude(status="REVOKED")
            .only("user", "status", "suspended_at", "suspended_by")
            .order_by("pk")[:2],
            to_attr=attr,
        )

    candidates = users.annotate(
        system=models.Exists(roles.filter(user_id=models.OuterRef("pk"))),
        pending=models.Exists(tokens.filter(user_id=models.OuterRef("pk"), used_at=None)),
    ).prefetch_related(
        current_rows("department_memberships", "DepartmentMembership", "memberships"),
        current_rows("station_admin_assignments", "StationAdminAssignment", "assignments"),
    )
    for user in candidates.order_by("pk").iterator(chunk_size=256):
        current = user.memberships + user.assignments
        unused = tokens.filter(user=user, used_at=None)
        anonymous = re.fullmatch(r"deleted-[0-9a-f]{32}@anonymized\.invalid", user.email)
        if not current and not anonymous:
            # Revoked-only history is reconciled in 0004, including existing installations.
            continue
        error = f"Review administrator {user.pk}"
        if len(current) > 1 and not redundant_department(user, db):
            raise RuntimeError(f"{error}: conflicting current authorities")
        if user.is_staff or user.is_superuser or user.system:
            raise RuntimeError(f"{error}: conflicting system privileges")
        if anonymous:
            authorities = [
                user.department_memberships.using(db),
                user.station_admin_assignments.using(db),
            ]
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
                raise RuntimeError(f"{error}: inconsistent anonymization")
            users.filter(pk=user.pk).update(offboarded_at=max(dates), mfa_enabled=False)
            devices.filter(user_id=user.pk).delete()
        elif current[0].status == "SUSPENDED":
            row = current[0]
            if not row.suspended_at or not row.suspended_by_id:
                raise RuntimeError(f"{error}: invalid suspension provenance")
            if user.is_active:
                if not user.password or user.password.startswith("!"):
                    raise RuntimeError(f"{error}: inconsistent suspended credentials")
            elif (
                row.suspended_by_id == user.pk
                or not user.password.startswith("!")
                or user.last_login is not None
                or user.mfa_enabled
                or not user.pending
                or devices.filter(user_id=user.pk).exists()
            ):
                raise RuntimeError(f"{error}: inconsistent suspended setup")
            users.filter(pk=user.pk).update(
                suspended_at=row.suspended_at, is_active=False, security_version=1
            )
        elif not user.is_active:
            if user.mfa_enabled or not user.pending or not user.password.startswith("!"):
                raise RuntimeError(f"{error}: inconsistent pending setup")
            continue
        if anonymous or current[0].status == "SUSPENDED":
            accesses.filter(user_id=user.pk, revoked_at=None).update(
                revoked_at=timezone.now(), revocation_reason="authority_revoked"
            )
        if user.pending:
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
