# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("organizations", "0014_consent_domain"),
        ("personnel", "0004_operational_identity"),
        ("privacy", "0003_consent_engine"),
        ("reference_data", "0016_operational_identity"),
    ]

    operations = [
        migrations.CreateModel(
            name="IdentityReconciliation",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("PROPOSED", "Proposed"),
                            ("CONFLICT", "Conflict"),
                            ("CONFIRMED", "Confirmed"),
                            ("REJECTED", "Rejected"),
                        ],
                        max_length=16,
                    ),
                ),
                (
                    "basis",
                    models.CharField(
                        choices=[
                            ("LINKED", "Existing link"),
                            ("EMAIL", "Email match"),
                            ("NAME_STATION", "Name and station match"),
                            ("NAME", "Name match"),
                            ("SELECTED", "Administrative selection"),
                        ],
                        max_length=16,
                    ),
                ),
                (
                    "conflict",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("OTHER_SUBJECT", "Record linked to another subject"),
                            ("ACTIVE_PERSON", "Subject already linked to an active person"),
                            ("CONTRADICTORY", "Contradictory identity evidence"),
                            ("AMBIGUOUS", "Multiple plausible matches"),
                            ("IDENTITY_CHANGED", "Identity evidence changed"),
                        ],
                        max_length=24,
                    ),
                ),
                ("identity_fingerprint", models.CharField(editable=False, max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "department",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="organizations.department",
                    ),
                ),
                (
                    "person",
                    models.ForeignKey(
                        blank=True,
                        db_constraint=False,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="personnel.person",
                    ),
                ),
                (
                    "phonebook_entry",
                    models.ForeignKey(
                        blank=True,
                        db_constraint=False,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="reference_data.phonebookentry",
                    ),
                ),
                (
                    "subject",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="privacy.privacysubject",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("person__isnull", False), ("phonebook_entry__isnull", True)),
                            models.Q(("person__isnull", True), ("phonebook_entry__isnull", False)),
                            _connector="OR",
                        ),
                        name="privacy_identity_one_target",
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(("person__isnull", False)),
                        fields=("subject", "person"),
                        name="privacy_identity_subject_person_unique",
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(("phonebook_entry__isnull", False)),
                        fields=("subject", "phonebook_entry"),
                        name="privacy_identity_subject_phonebook_unique",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("basis__in", ["LINKED", "EMAIL", "NAME_STATION", "NAME", "SELECTED"]),
                            (
                                "conflict__in",
                                [
                                    "",
                                    "OTHER_SUBJECT",
                                    "ACTIVE_PERSON",
                                    "CONTRADICTORY",
                                    "AMBIGUOUS",
                                    "IDENTITY_CHANGED",
                                ],
                            ),
                            ("identity_fingerprint__regex", "^[0-9a-f]{64}$"),
                            ("status__in", ["PROPOSED", "CONFLICT", "CONFIRMED", "REJECTED"]),
                            models.Q(
                                models.Q(("status", "CONFLICT"), _negated=True),
                                models.Q(("conflict", ""), _negated=True),
                                _connector="OR",
                            ),
                            models.Q(
                                models.Q(("status", "PROPOSED"), _negated=True),
                                ("conflict", ""),
                                _connector="OR",
                            ),
                        ),
                        name="privacy_identity_review_valid",
                    ),
                ],
            },
        ),
        migrations.RunSQL(
            sql="""
                ALTER TABLE public.privacy_identityreconciliation
                    ADD CONSTRAINT privacy_identity_subject_tenant_fk
                    FOREIGN KEY (subject_id, department_id)
                    REFERENCES public.privacy_privacysubject (id, department_id);

                ALTER TABLE public.privacy_identityreconciliation
                    ADD CONSTRAINT privacy_identity_person_tenant_fk
                    FOREIGN KEY (person_id, department_id)
                    REFERENCES public.personnel_person (id, department_id);

                ALTER TABLE public.privacy_identityreconciliation
                    ADD CONSTRAINT privacy_identity_phonebook_tenant_fk
                    FOREIGN KEY (phonebook_entry_id, department_id)
                    REFERENCES public.reference_data_phonebookentry (id, department_id);
            """,
            reverse_sql="""
                ALTER TABLE public.privacy_identityreconciliation DROP CONSTRAINT privacy_identity_phonebook_tenant_fk;
                ALTER TABLE public.privacy_identityreconciliation DROP CONSTRAINT privacy_identity_person_tenant_fk;
                ALTER TABLE public.privacy_identityreconciliation DROP CONSTRAINT privacy_identity_subject_tenant_fk;
            """,
        ),
    ]
