# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("report_transfer", "0004_report_deletion_lifecycle")]

    operations = [
        migrations.AddIndex(
            model_name="reporttransfer",
            index=models.Index(fields=["issued_at", "id"], name="report_transfer_issued_idx"),
        ),
    ]
