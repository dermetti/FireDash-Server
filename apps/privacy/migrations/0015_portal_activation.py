# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("privacy", "0014_audit_technical_metadata")]
    operations = [
        migrations.RemoveConstraint(
            model_name="privacypolicy", name="privacy_policy_portal_disabled"
        )
    ]
