# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations


def _set_personnel_schema(apps, schema_editor, current, supported):
    registry = apps.get_model("publications", "DatasetTypeRegistry")
    registry.objects.using(schema_editor.connection.alias).filter(code="station_personnel").update(
        current_schema_version=current, supported_schema_versions=supported
    )


def upgrade(apps, schema_editor):
    _set_personnel_schema(apps, schema_editor, 2, [1, 2])


def restore(apps, schema_editor):
    _set_personnel_schema(apps, schema_editor, 1, [1])


class Migration(migrations.Migration):
    dependencies = [("publications", "0031_squashed_0033_beta")]
    operations = [migrations.RunPython(upgrade, restore)]
