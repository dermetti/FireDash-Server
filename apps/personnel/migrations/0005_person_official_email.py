# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("personnel", "0004_operational_identity")]
    operations = [
        migrations.RenameField(
            model_name="person", old_name="incident_commander_email", new_name="email"
        ),
    ]
