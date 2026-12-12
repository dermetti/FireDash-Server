# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import django.db.models.deletion
import django.db.models.functions.text
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("organizations", "0014_consent_domain"),
        ("privacy", "0003_consent_engine"),
        ("reference_data", "0001_squashed_0015_beta"),
    ]

    operations = [
        migrations.AddField(
            model_name="phonebookentry",
            name="personal_email",
            field=models.EmailField(blank=True, max_length=254, null=True),
        ),
        migrations.AddField(
            model_name="phonebookentry",
            name="privacy_subject",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="phonebook_records",
                to="privacy.privacysubject",
            ),
        ),
        migrations.AddConstraint(
            model_name="phonebookentry",
            constraint=models.UniqueConstraint(
                fields=("id", "department"), name="phonebook_identity_tenant_key"
            ),
        ),
        migrations.AddConstraint(
            model_name="phonebookentry",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("personal_email__isnull", True),
                    models.Q(
                        (
                            "personal_email",
                            django.db.models.functions.text.Lower(
                                django.db.models.functions.text.Trim("personal_email")
                            ),
                        ),
                        ("personal_email__regex", "^[ -~]+$"),
                    ),
                    _connector="OR",
                ),
                name="phonebook_personal_email_canonical",
            ),
        ),
        migrations.RunSQL(
            sql="""
                ALTER TABLE public.reference_data_phonebookentry
                    ADD CONSTRAINT phonebook_privacy_subject_tenant_fk
                    FOREIGN KEY (privacy_subject_id, department_id)
                    REFERENCES public.privacy_privacysubject (id, department_id);
            """,
            reverse_sql="""
                ALTER TABLE public.reference_data_phonebookentry DROP CONSTRAINT phonebook_privacy_subject_tenant_fk;
            """,
        ),
    ]
