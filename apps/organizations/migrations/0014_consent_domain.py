# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("organizations", "0013_station_lifecycle"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="station",
            constraint=models.UniqueConstraint(
                fields=("id", "department"), name="station_id_department_uniq"
            ),
        ),
    ]
