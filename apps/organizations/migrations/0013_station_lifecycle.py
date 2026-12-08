# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("organizations", "0012_system_impressum")]

    operations = [
        migrations.AddField(
            model_name="station",
            name="retired_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddConstraint(
            model_name="station",
            constraint=models.CheckConstraint(
                condition=models.Q(retired_at__isnull=True) | models.Q(active=False),
                name="station_retired_requires_inactive",
            ),
        ),
    ]
