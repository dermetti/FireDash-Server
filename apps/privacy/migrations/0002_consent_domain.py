# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import uuid

import django.contrib.postgres.fields
import django.core.validators
import django.db.models.deletion
import django.db.models.functions.text
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("organizations", "0014_consent_domain"),
        ("privacy", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ConsentDefinition",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                (
                    "department",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="organizations.department",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="ConsentDefinitionVersion",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "version_number",
                    models.PositiveIntegerField(
                        validators=[django.core.validators.MinValueValidator(1)]
                    ),
                ),
                (
                    "purpose_revision",
                    models.PositiveIntegerField(
                        validators=[django.core.validators.MinValueValidator(1)]
                    ),
                ),
                (
                    "title",
                    models.CharField(
                        max_length=255,
                        validators=[
                            django.core.validators.RegexValidator(
                                "\\S", "Enter nonblank consent text."
                            )
                        ],
                    ),
                ),
                (
                    "markdown_body",
                    models.TextField(
                        validators=[
                            django.core.validators.RegexValidator(
                                "\\S", "Enter nonblank consent text."
                            )
                        ]
                    ),
                ),
                (
                    "accept_label",
                    models.CharField(
                        max_length=255,
                        validators=[
                            django.core.validators.RegexValidator(
                                "\\S", "Enter nonblank consent text."
                            )
                        ],
                    ),
                ),
                (
                    "decline_label",
                    models.CharField(
                        max_length=255,
                        validators=[
                            django.core.validators.RegexValidator(
                                "\\S", "Enter nonblank consent text."
                            )
                        ],
                    ),
                ),
                (
                    "scopes",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.CharField(
                            choices=[
                                ("PERSONNEL", "Personnel"),
                                ("PHONEBOOK", "Phonebook"),
                                ("REPORT_RECIPIENT", "Report recipients"),
                            ],
                            max_length=16,
                        ),
                        blank=True,
                        default=list,
                        size=None,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("content_fingerprint", models.CharField(editable=False, max_length=64)),
                (
                    "created_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "definition",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="versions",
                        to="privacy.consentdefinition",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("definition", "version_number"), name="privacy_consent_version_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("purpose_revision__gte", 1), ("version_number__gte", 1)
                        ),
                        name="privacy_consent_revisions_positive",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "scopes__in",
                                [
                                    [],
                                    ["PERSONNEL"],
                                    ["PHONEBOOK"],
                                    ["REPORT_RECIPIENT"],
                                    ["PERSONNEL", "PHONEBOOK"],
                                    ["PERSONNEL", "REPORT_RECIPIENT"],
                                    ["PHONEBOOK", "REPORT_RECIPIENT"],
                                    ["PERSONNEL", "PHONEBOOK", "REPORT_RECIPIENT"],
                                ],
                            )
                        ),
                        name="privacy_consent_scopes_canonical",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("content_fingerprint__regex", "^[0-9a-f]{64}$")),
                        name="privacy_consent_fingerprint_format",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="PrivacySubject",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("email", models.EmailField(max_length=254)),
                ("first_name", models.CharField(blank=True, max_length=150)),
                ("last_name", models.CharField(blank=True, max_length=150)),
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
                    "station",
                    models.ForeignKey(
                        blank=True,
                        db_constraint=False,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="organizations.station",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("department", "email"), name="privacy_subject_email_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "email",
                                django.db.models.functions.text.Lower(
                                    django.db.models.functions.text.Trim("email")
                                ),
                            ),
                            ("email__regex", "^[ -~]+$"),
                        ),
                        name="privacy_subject_email_canonical",
                    ),
                ],
            },
        ),
        migrations.RunSQL(
            sql="""
                ALTER TABLE public.privacy_privacysubject
                    ADD CONSTRAINT privacy_subject_station_department_fk
                    FOREIGN KEY (station_id, department_id)
                    REFERENCES public.organizations_station (id, department_id);

                CREATE FUNCTION public.privacy_check_consent_version_append()
                RETURNS trigger LANGUAGE plpgsql AS $$
                DECLARE
                    previous public.privacy_consentdefinitionversion%ROWTYPE;
                BEGIN
                    PERFORM 1 FROM public.privacy_consentdefinition
                        WHERE id = NEW.definition_id FOR NO KEY UPDATE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'Consent definition must exist before appending a version'
                            USING ERRCODE = 'foreign_key_violation';
                    END IF;
                    SELECT * INTO previous FROM public.privacy_consentdefinitionversion
                        WHERE definition_id = NEW.definition_id
                        ORDER BY version_number DESC LIMIT 1;

                    IF NOT FOUND THEN
                        IF NEW.version_number <> 1 OR NEW.purpose_revision <> 1 THEN
                            RAISE EXCEPTION 'Initial consent version and revision must be 1'
                                USING ERRCODE = 'check_violation';
                        END IF;
                    ELSIF NEW.version_number::bigint <> previous.version_number::bigint + 1
                        OR NEW.purpose_revision::bigint NOT BETWEEN previous.purpose_revision
                            AND previous.purpose_revision::bigint + 1
                        OR (NEW.scopes IS DISTINCT FROM previous.scopes
                            AND NEW.purpose_revision = previous.purpose_revision)
                    THEN
                        RAISE EXCEPTION 'Invalid consent version or purpose revision progression'
                            USING ERRCODE = 'check_violation';
                    END IF;

                    RETURN NEW;
                END;
                $$;

                CREATE FUNCTION public.privacy_guard_consent_history()
                RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF TG_OP = 'UPDATE' OR current_user <> (
                        SELECT pg_get_userbyid(relowner) FROM pg_catalog.pg_class WHERE oid = TG_RELID
                    ) THEN
                        RAISE EXCEPTION 'Consent definition history is immutable'
                            USING ERRCODE = 'object_not_in_prerequisite_state';
                    END IF;
                    RETURN NULL;
                END;
                $$;

                CREATE TRIGGER privacy_consent_version_append
                    BEFORE INSERT ON public.privacy_consentdefinitionversion
                    FOR EACH ROW EXECUTE FUNCTION public.privacy_check_consent_version_append();
                CREATE TRIGGER privacy_consent_version_immutable
                    BEFORE UPDATE OR DELETE OR TRUNCATE ON public.privacy_consentdefinitionversion
                    FOR EACH STATEMENT EXECUTE FUNCTION public.privacy_guard_consent_history();
                CREATE TRIGGER privacy_consent_definition_immutable
                    BEFORE UPDATE OR DELETE OR TRUNCATE ON public.privacy_consentdefinition
                    FOR EACH STATEMENT EXECUTE FUNCTION public.privacy_guard_consent_history();
            """,
            reverse_sql="""
                DROP TRIGGER privacy_consent_definition_immutable
                    ON public.privacy_consentdefinition;
                DROP TRIGGER privacy_consent_version_immutable
                    ON public.privacy_consentdefinitionversion;
                DROP TRIGGER privacy_consent_version_append
                    ON public.privacy_consentdefinitionversion;
                DROP FUNCTION public.privacy_guard_consent_history();
                DROP FUNCTION public.privacy_check_consent_version_append();
                ALTER TABLE public.privacy_privacysubject
                    DROP CONSTRAINT privacy_subject_station_department_fk;
            """,
        ),
    ]
