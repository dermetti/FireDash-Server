# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.
import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("privacy", "0015_portal_activation")]
    operations = [
        migrations.CreateModel(
            name="OperationalSeparation",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        primary_key=True, default=uuid.uuid4, editable=False, serialize=False
                    ),
                ),
                (
                    "department",
                    models.ForeignKey(
                        "organizations.department", on_delete=models.CASCADE, related_name="+"
                    ),
                ),
                ("first", models.CharField(max_length=46)),
                ("second", models.CharField(max_length=46)),
                ("fingerprint", models.CharField(max_length=64)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("department", "first", "second"), name="privacy_separate_pair"
                    )
                ]
            },
        )
    ]
