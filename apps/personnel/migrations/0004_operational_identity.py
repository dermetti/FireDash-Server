# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("organizations", "0014_consent_domain"),
        ("personnel", "0003_remove_person_email_verification"),
        ("privacy", "0003_consent_engine"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="person",
            name="privacy_subject",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="person_records",
                to="privacy.privacysubject",
            ),
        ),
        migrations.AddConstraint(
            model_name="person",
            constraint=models.UniqueConstraint(
                fields=("id", "department"), name="person_identity_tenant_key"
            ),
        ),
        migrations.AddConstraint(
            model_name="person",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("lifecycle_status", "ACTIVE"), ("privacy_subject__isnull", False)
                ),
                fields=("privacy_subject",),
                name="person_one_active_per_privacy_subject",
            ),
        ),
        migrations.RunSQL(
            sql="""
                ALTER TABLE public.personnel_person
                    ADD CONSTRAINT person_privacy_subject_tenant_fk
                    FOREIGN KEY (privacy_subject_id, department_id)
                    REFERENCES public.privacy_privacysubject (id, department_id);
            """,
            reverse_sql="""
                ALTER TABLE public.personnel_person DROP CONSTRAINT person_privacy_subject_tenant_fk;
            """,
        ),
    ]
