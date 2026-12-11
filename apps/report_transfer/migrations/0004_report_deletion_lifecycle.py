# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import timedelta

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models
from django.db.models.functions import Least


def reconcile_deadlines(apps, schema_editor):
    # Keep cutover atomic. PostgreSQL must discharge the foreign-key triggers
    # from the data updates before the subsequent ALTER TABLE operations.
    schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    submission = apps.get_model("report_transfer", "ReportSubmission")
    transfer = apps.get_model("report_transfer", "ReportTransfer")
    using = schema_editor.connection.alias
    rows = submission.objects.using(using)
    # Pin the cutover constants in migration history. A valid file receipt is
    # at or after acceptance, so its +48h deadline cannot beat acceptance +48h.
    limit = timedelta(hours=48)
    rows.update(
        expires_at=Least(
            "expires_at",
            models.F("created_at") + limit,
            models.F("first_download_at") + limit,
        )
    )
    expired = rows.filter(state="EXPIRED")
    expired.update(
        deletion_reason="legacy_expired",
        recipient=None,
        document_digest="",
        document_schema_version=None,
        key_version="",
    )
    transfer.submissions.through.objects.using(using).filter(
        reportsubmission_id__in=expired.values("pk"),
    ).delete()


class Migration(migrations.Migration):
    # The report baseline already depends on the referenced tables. Later
    # changes to those apps are independent of this forward-only migration.
    dependencies = [("report_transfer", "0001_squashed_0003_beta")]

    operations = [
        migrations.RemoveConstraint(
            model_name="reportsubmission",
            name="report_submission_state_valid",
        ),
        migrations.AddField(
            model_name="reportsubmission",
            name="deletion_reason",
            field=models.CharField(blank=True, max_length=24),
        ),
        migrations.AlterField(
            model_name="reportsubmission",
            name="created_at",
            field=models.DateTimeField(default=django.utils.timezone.now),
        ),
        migrations.AlterField(
            model_name="reportsubmission",
            name="department",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="organizations.department",
            ),
        ),
        migrations.AlterField(
            model_name="reportsubmission",
            name="key_version",
            field=models.CharField(blank=True, max_length=64),
        ),
        migrations.AlterField(
            model_name="reportsubmission",
            name="recipient",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to="personnel.person"
            ),
        ),
        migrations.AlterField(
            model_name="reportsubmission",
            name="station",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to="organizations.station"
            ),
        ),
        migrations.RunPython(reconcile_deadlines),
        migrations.RemoveField(
            model_name="reportsubmission",
            name="first_download_at",
        ),
        migrations.AddConstraint(
            model_name="reportsubmission",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("deletion_reason", ""),
                        ("department__isnull", False),
                        ("recipient__isnull", False),
                        ("state", "READY"),
                        ("station__isnull", False),
                    ),
                    models.Q(
                        (
                            "deletion_reason__in",
                            ("retention_expiry", "recipient_completed", "legacy_expired"),
                        ),
                        ("document_digest", ""),
                        ("document_schema_version__isnull", True),
                        ("key_version", ""),
                        ("recipient__isnull", True),
                        ("state", "EXPIRED"),
                    ),
                    models.Q(
                        ("deletion_reason", ""),
                        ("department__isnull", True),
                        ("document_digest", ""),
                        ("document_schema_version__isnull", True),
                        ("key_version", ""),
                        ("payload_key", ""),
                        ("recipient__isnull", True),
                        ("state", "EXPIRED"),
                        ("station__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="report_submission_lifecycle_valid",
            ),
        ),
    ]
