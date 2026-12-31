# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import uuid

import django.db.models.deletion
from django.db import migrations, models

import apps.tablets.versions


class Migration(migrations.Migration):
    dependencies = [
        ("tablets", "0010_installation_credential_index"),
    ]

    operations = [
        migrations.CreateModel(
            name="InstallationVersionChange",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("detected_at", models.DateTimeField()),
                (
                    "previous_version",
                    models.CharField(
                        max_length=64, validators=[apps.tablets.versions.validate_app_version]
                    ),
                ),
                ("previous_build", models.PositiveBigIntegerField(blank=True, null=True)),
                (
                    "new_version",
                    models.CharField(
                        max_length=64, validators=[apps.tablets.versions.validate_app_version]
                    ),
                ),
                ("new_build", models.PositiveBigIntegerField(blank=True, null=True)),
                (
                    "installation",
                    models.ForeignKey(
                        db_index=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="version_changes",
                        to="tablets.appinstallation",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["installation", "-detected_at", "-id"],
                        name="tablet_version_detected_idx",
                    )
                ],
            },
        ),
    ]
