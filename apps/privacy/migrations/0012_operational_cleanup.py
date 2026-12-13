# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("privacy", "0011_closure_and_evidence"),
    ]

    operations = [
        migrations.CreateModel(
            name="OperationalCleanup",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[
                            ("PERSONNEL", "Personnel"),
                            ("PHONEBOOK", "Phonebook"),
                            ("REPORT_RECIPIENT", "Report recipients"),
                        ],
                        max_length=16,
                    ),
                ),
                ("target_id", models.UUIDField(db_index=True)),
                ("target_created_at", models.DateTimeField()),
                ("retry_at", models.DateTimeField(db_index=True)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("PENDING", "Ausstehend"),
                            ("CONFLICT", "Identitätsklärung erforderlich"),
                            ("FAILED", "Fehlgeschlagen"),
                        ],
                        default="PENDING",
                        max_length=12,
                    ),
                ),
                (
                    "subject",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="cleanup",
                        to="privacy.privacysubject",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("subject", "scope", "target_id"),
                        name="privacy_cleanup_target_unique",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("scope__in", ["PERSONNEL", "PHONEBOOK", "REPORT_RECIPIENT"])
                        ),
                        name="privacy_cleanup_scope_valid",
                    ),
                ],
            },
        ),
    ]
