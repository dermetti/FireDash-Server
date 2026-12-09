# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("personnel", "0001_squashed_0002_beta")]

    operations = [
        migrations.RemoveField(model_name="person", name="email_verified_at"),
        migrations.RemoveField(model_name="person", name="email_verified_by"),
    ]
