# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from uuid import uuid4

from django.db import migrations, models
from django.db.models import Exists, F, OuterRef
from django.utils import timezone

from apps.accounts.migrations._legacy_scope import redundant_department


def reconcile(apps, schema_editor):
    db = schema_editor.connection.alias
    users = apps.get_model("accounts", "User").objects.using(db)
    roles = apps.get_model("authorization", "SystemRole").objects.using(db)
    memberships = apps.get_model("authorization", "DepartmentMembership").objects.using(db)
    assignments = (
        apps.get_model("authorization", "StationAdminAssignment")
        .objects.using(db)
        .exclude(status="REVOKED")
    )
    tokens = apps.get_model("accounts", "AccountSetupToken").objects.using(db)
    accesses = apps.get_model("file_library", "TemporaryStationAccess").objects.using(db)
    event = apps.get_model("audit", "AuditEvent")
    departments = memberships.filter(user_id=OuterRef("pk")).exclude(status="REVOKED")
    stations = assignments.filter(user_id=OuterRef("pk"))
    overlapping = users.filter(
        (Exists(departments) & Exists(stations)) | Exists(departments[1:]) | Exists(stations[1:])
    ).annotate(system=Exists(roles.filter(user_id=OuterRef("pk"))))
    now = timezone.now()
    reason = "legacy_redundant_department_scope"
    for user in overlapping.order_by("pk").iterator(chunk_size=256):
        department_id = redundant_department(user, db)
        if not department_id:
            raise RuntimeError(f"Review administrator {user.pk}: conflicting current authorities")
        current = assignments.filter(user_id=user.pk)
        request_id = uuid4()
        while batch := list(current.order_by("pk").values_list("pk", "station_id")[:256]):
            event.objects.using(db).bulk_create(
                [
                    event(
                        actor_user_id=None,
                        action="authorization.station_admin_revoked",
                        department_id=department_id,
                        station_id=station_id,
                        target_type="station_admin_assignment",
                        target_uuid=pk,
                        request_id=request_id,
                        metadata={
                            "reason": reason,
                            "migration": "authorization.0008_normalize_department_scope",
                        },
                    )
                    for pk, station_id in batch
                ]
            )
            current.filter(pk__in=[pk for pk, _ in batch]).update(
                status="REVOKED", revoked_at=now, revocation_reason=reason
            )
        users.filter(pk=user.pk).update(security_version=F("security_version") + 1)
        tokens.filter(user_id=user.pk, used_at=None).update(used_at=now)
        accesses.filter(user_id=user.pk, revoked_at=None).update(
            revoked_at=now, revocation_reason="authority_revoked"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("authorization", "0001_squashed_0007_beta"),
        ("accounts", "0005_release_revoked_administrator_emails"),
        ("audit", "0001_squashed_0004_beta"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="stationadminassignment",
            name="station_assignment_lifecycle_provenance",
        ),
        migrations.AddField(
            model_name="stationadminassignment",
            name="revocation_reason",
            field=models.CharField(blank=True, default="", editable=False, max_length=40),
        ),
        migrations.AddConstraint(
            model_name="stationadminassignment",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("revocation_reason", ""),
                        ("revoked_at__isnull", True),
                        ("revoked_by__isnull", True),
                        ("status__in", ("ACTIVE", "SUSPENDED")),
                    ),
                    models.Q(
                        ("revocation_reason", ""),
                        ("revoked_at__isnull", False),
                        ("revoked_by__isnull", False),
                        ("status", "REVOKED"),
                    ),
                    models.Q(
                        ("revocation_reason", "legacy_redundant_department_scope"),
                        ("revoked_at__isnull", False),
                        ("revoked_by__isnull", True),
                        ("status", "REVOKED"),
                    ),
                    _connector="OR",
                ),
                name="station_assignment_lifecycle_provenance",
            ),
        ),
        migrations.RunPython(reconcile),
    ]
