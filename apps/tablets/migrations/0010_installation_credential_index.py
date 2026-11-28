# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tablets", "0003_squashed_0009_beta")]

    operations = [
        migrations.AlterField(
            model_name="appinstallation",
            name="credential_hash",
            field=models.CharField(max_length=64, db_index=True),
        ),
    ]
