# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


import uuid

import django.contrib.postgres.fields
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("organizations", "0014_consent_domain"),
        ("privacy", "0002_consent_domain"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ConsentEvent",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("purpose_revision", models.PositiveIntegerField()),
                ("position", models.PositiveIntegerField()),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("CONSENT_GRANTED", "Consent Granted"),
                            ("CONSENT_DECLINED", "Consent Declined"),
                            ("CONSENT_WITHDRAWN", "Consent Withdrawn"),
                        ],
                        max_length=17,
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
                        size=None,
                    ),
                ),
            ],
            options={
                "ordering": ["position"],
            },
        ),
        migrations.CreateModel(
            name="EffectiveConsent",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("purpose_revision", models.PositiveIntegerField()),
            ],
        ),
        migrations.CreateModel(
            name="EffectiveScopeConsent",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[
                            ("PERSONNEL", "Personnel"),
                            ("PHONEBOOK", "Phonebook"),
                            ("REPORT_RECIPIENT", "Report recipients"),
                        ],
                        max_length=16,
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="PrivacyDeclaration",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("sequence", models.PositiveIntegerField()),
                (
                    "kind",
                    models.CharField(
                        choices=[("SUBMISSION", "Full submission"), ("WITHDRAWAL", "Withdrawal")],
                        max_length=10,
                    ),
                ),
                (
                    "authentication_method",
                    models.CharField(choices=[("MAGIC_LINK", "Magic link")], max_length=16),
                ),
                ("recorded_at", models.DateTimeField()),
                ("evidence_snapshot", models.JSONField()),
                ("evidence_digest", models.CharField(editable=False, max_length=64)),
                ("idempotency_key", models.UUIDField()),
                ("request_digest", models.CharField(editable=False, max_length=64)),
            ],
        ),
        migrations.CreateModel(
            name="PrivacyPortalVersion",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("version_number", models.PositiveIntegerField()),
                ("published_at", models.DateTimeField()),
                ("content_snapshot", models.JSONField()),
                ("content_digest", models.CharField(editable=False, max_length=64)),
            ],
        ),
        migrations.AddConstraint(
            model_name="consentdefinition",
            constraint=models.UniqueConstraint(
                fields=("id", "department"), name="privacy_definition_tenant_key"
            ),
        ),
        migrations.AddConstraint(
            model_name="privacysubject",
            constraint=models.UniqueConstraint(
                fields=("id", "department"), name="privacy_subject_tenant_key"
            ),
        ),
        migrations.AddField(
            model_name="consentevent",
            name="definition",
            field=models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="privacy.consentdefinition",
            ),
        ),
        migrations.AddField(
            model_name="consentevent",
            name="definition_version",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="privacy.consentdefinitionversion",
            ),
        ),
        migrations.AddField(
            model_name="consentevent",
            name="department",
            field=models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="organizations.department",
            ),
        ),
        migrations.AddField(
            model_name="consentevent",
            name="subject",
            field=models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="privacy.privacysubject",
            ),
        ),
        migrations.AddField(
            model_name="effectiveconsent",
            name="definition",
            field=models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="privacy.consentdefinition",
            ),
        ),
        migrations.AddField(
            model_name="effectiveconsent",
            name="event",
            field=models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="privacy.consentevent",
            ),
        ),
        migrations.AddField(
            model_name="effectiveconsent",
            name="subject",
            field=models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="privacy.privacysubject",
            ),
        ),
        migrations.AddField(
            model_name="effectivescopeconsent",
            name="event",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="privacy.consentevent",
            ),
        ),
        migrations.AddField(
            model_name="effectivescopeconsent",
            name="subject",
            field=models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="privacy.privacysubject",
            ),
        ),
        migrations.AddField(
            model_name="privacydeclaration",
            name="department",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="organizations.department",
            ),
        ),
        migrations.AddField(
            model_name="privacydeclaration",
            name="previous",
            field=models.ForeignKey(
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="privacy.privacydeclaration",
            ),
        ),
        migrations.AddField(
            model_name="privacydeclaration",
            name="subject",
            field=models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="privacy.privacysubject",
            ),
        ),
        migrations.AddField(
            model_name="consentevent",
            name="declaration",
            field=models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="events",
                to="privacy.privacydeclaration",
            ),
        ),
        migrations.AddField(
            model_name="privacyportalversion",
            name="department",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="organizations.department",
            ),
        ),
        migrations.AddField(
            model_name="privacyportalversion",
            name="published_by",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="privacydeclaration",
            name="portal_version",
            field=models.ForeignKey(
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="privacy.privacyportalversion",
            ),
        ),
        migrations.AddConstraint(
            model_name="effectiveconsent",
            constraint=models.UniqueConstraint(
                fields=("subject", "definition", "purpose_revision"),
                name="privacy_effective_purpose_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="effectivescopeconsent",
            constraint=models.UniqueConstraint(
                fields=("subject", "scope"), name="privacy_effective_scope_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="effectivescopeconsent",
            constraint=models.CheckConstraint(
                condition=models.Q(("scope__in", ["PERSONNEL", "PHONEBOOK", "REPORT_RECIPIENT"])),
                name="privacy_effective_scope_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="consentevent",
            constraint=models.UniqueConstraint(
                fields=("declaration", "position"), name="privacy_event_position_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="consentevent",
            constraint=models.UniqueConstraint(
                fields=("declaration", "definition", "purpose_revision"),
                name="privacy_event_purpose_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="consentevent",
            constraint=models.UniqueConstraint(
                fields=("id", "subject", "definition", "purpose_revision"),
                name="privacy_event_purpose_key",
            ),
        ),
        migrations.AddConstraint(
            model_name="consentevent",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("position__gte", 1),
                    ("purpose_revision__gte", 1),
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
                    ),
                ),
                name="privacy_event_canonical",
            ),
        ),
        migrations.AddConstraint(
            model_name="consentevent",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("kind__in", ["CONSENT_GRANTED", "CONSENT_DECLINED", "CONSENT_WITHDRAWN"])
                ),
                name="privacy_event_kind_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="privacyportalversion",
            constraint=models.UniqueConstraint(
                fields=("department", "version_number"), name="privacy_portal_version_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="privacyportalversion",
            constraint=models.UniqueConstraint(
                fields=("id", "department"), name="privacy_portal_tenant_key"
            ),
        ),
        migrations.AddConstraint(
            model_name="privacyportalversion",
            constraint=models.CheckConstraint(
                condition=models.Q(("version_number__gte", 1)),
                name="privacy_portal_version_positive",
            ),
        ),
        migrations.AddConstraint(
            model_name="privacyportalversion",
            constraint=models.CheckConstraint(
                condition=models.Q(("content_digest__regex", "^[0-9a-f]{64}$")),
                name="privacy_portal_digest_format",
            ),
        ),
        migrations.AddConstraint(
            model_name="privacydeclaration",
            constraint=models.UniqueConstraint(
                fields=("subject", "sequence"), name="privacy_declaration_sequence_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="privacydeclaration",
            constraint=models.UniqueConstraint(
                fields=("subject", "idempotency_key"), name="privacy_declaration_replay_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="privacydeclaration",
            constraint=models.UniqueConstraint(
                fields=("id", "subject", "department"), name="privacy_declaration_subject_key"
            ),
        ),
        migrations.AddConstraint(
            model_name="privacydeclaration",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("previous__isnull", True), ("sequence", 1)),
                    models.Q(("previous__isnull", False), ("sequence__gt", 1)),
                    _connector="OR",
                ),
                name="privacy_declaration_chain_shape",
            ),
        ),
        migrations.AddConstraint(
            model_name="privacydeclaration",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("kind", "SUBMISSION"), ("portal_version__isnull", False)),
                    models.Q(("kind", "WITHDRAWAL"), ("portal_version__isnull", True)),
                    _connector="OR",
                ),
                name="privacy_declaration_form_required",
            ),
        ),
        migrations.AddConstraint(
            model_name="privacydeclaration",
            constraint=models.CheckConstraint(
                condition=models.Q(("authentication_method__in", ["MAGIC_LINK"])),
                name="privacy_declaration_auth_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="privacydeclaration",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("evidence_digest__regex", "^[0-9a-f]{64}$"),
                    ("request_digest__regex", "^[0-9a-f]{64}$"),
                ),
                name="privacy_declaration_digest_format",
            ),
        ),
        migrations.RunSQL(
            sql=r"""
                ALTER TABLE public.privacy_privacydeclaration
                    ADD CONSTRAINT privacy_declaration_subject_fk
                        FOREIGN KEY (subject_id, department_id)
                        REFERENCES public.privacy_privacysubject (id, department_id),
                    ADD CONSTRAINT privacy_declaration_portal_fk
                        FOREIGN KEY (portal_version_id, department_id)
                        REFERENCES public.privacy_privacyportalversion (id, department_id),
                    ADD CONSTRAINT privacy_declaration_previous_fk
                        FOREIGN KEY (previous_id, subject_id, department_id)
                        REFERENCES public.privacy_privacydeclaration (id, subject_id, department_id);

                ALTER TABLE public.privacy_consentevent
                    ADD CONSTRAINT privacy_event_declaration_fk
                        FOREIGN KEY (declaration_id, subject_id, department_id)
                        REFERENCES public.privacy_privacydeclaration (id, subject_id, department_id),
                    ADD CONSTRAINT privacy_event_definition_fk
                        FOREIGN KEY (definition_id, department_id)
                        REFERENCES public.privacy_consentdefinition (id, department_id);

                ALTER TABLE public.privacy_effectiveconsent
                    ADD CONSTRAINT privacy_effective_purpose_event_fk
                        FOREIGN KEY (event_id, subject_id, definition_id, purpose_revision)
                        REFERENCES public.privacy_consentevent (id, subject_id, definition_id, purpose_revision);

                ALTER TABLE public.privacy_effectivescopeconsent
                    ADD CONSTRAINT privacy_effective_scope_event_fk
                        FOREIGN KEY (event_id) REFERENCES public.privacy_consentevent (id);

                CREATE FUNCTION public.privacy_guard_subject_identity()
                RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                BEGIN
                    IF NEW.id IS DISTINCT FROM OLD.id OR NEW.department_id IS DISTINCT FROM OLD.department_id THEN
                        RAISE EXCEPTION 'Privacy subject identity and department are immutable'
                            USING ERRCODE = 'check_violation';
                    END IF;
                    RETURN NEW;
                END;
                $$;

                CREATE FUNCTION public.privacy_guard_evidence()
                RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                BEGIN
                    IF TG_OP = 'UPDATE' OR current_user <> (
                        SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = TG_RELID
                    ) THEN
                        RAISE EXCEPTION 'Privacy evidence is immutable'
                            USING ERRCODE = 'object_not_in_prerequisite_state';
                    END IF;
                    RETURN NULL;
                END;
                $$;

                CREATE FUNCTION public.privacy_check_definition_labels()
                RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                BEGIN
                    IF NEW.accept_label !~ '\S' OR NEW.decline_label !~ '\S'
                        OR regexp_replace(NEW.accept_label, '^\s+|\s+$', '', 'g')
                            = regexp_replace(NEW.decline_label, '^\s+|\s+$', '', 'g')
                    THEN
                        RAISE EXCEPTION 'Consent answer labels must be distinct and nonblank'
                            USING ERRCODE = 'check_violation';
                    END IF;
                    RETURN NEW;
                END;
                $$;

                CREATE FUNCTION public.privacy_check_portal_sequence()
                RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                BEGIN
                    -- Writers take the department advisory lock before allocating. The unique
                    -- index prevents a concurrent direct insert from committing the same number.
                    IF NEW.version_number::bigint <> COALESCE((
                        SELECT version_number FROM public.privacy_privacyportalversion
                        WHERE department_id = NEW.department_id ORDER BY version_number DESC LIMIT 1
                    ), 0)::bigint + 1 THEN
                        RAISE EXCEPTION 'Portal versions must be published sequentially'
                            USING ERRCODE = 'check_violation';
                    END IF;
                    RETURN NEW;
                END;
                $$;

                CREATE FUNCTION public.privacy_check_declaration_chain()
                RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                BEGIN
                    IF NEW.previous_id IS NOT NULL AND NOT EXISTS (
                        SELECT 1 FROM public.privacy_privacydeclaration
                        WHERE id = NEW.previous_id AND subject_id = NEW.subject_id
                            AND department_id = NEW.department_id AND sequence::bigint + 1 = NEW.sequence
                    ) THEN
                        RAISE EXCEPTION 'Invalid previous privacy declaration'
                            USING ERRCODE = 'check_violation';
                    END IF;
                    RETURN NEW;
                END;
                $$;

                CREATE FUNCTION public.privacy_check_event_evidence()
                RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM public.privacy_consentdefinitionversion
                        WHERE id = NEW.definition_version_id AND definition_id = NEW.definition_id
                            AND purpose_revision = NEW.purpose_revision AND scopes = NEW.scopes
                    ) OR NOT EXISTS (
                        SELECT 1 FROM public.privacy_privacydeclaration
                        WHERE id = NEW.declaration_id
                            AND ((kind = 'WITHDRAWAL') = (NEW.kind = 'CONSENT_WITHDRAWN'))
                    ) THEN
                        RAISE EXCEPTION 'Consent event must match its declaration and versioned purpose'
                            USING ERRCODE = 'check_violation';
                    END IF;
                    RETURN NEW;
                END;
                $$;

                CREATE FUNCTION public.privacy_check_effective_scope_event()
                RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM public.privacy_consentevent
                        WHERE id = NEW.event_id AND subject_id = NEW.subject_id AND NEW.scope = ANY(scopes)
                    ) THEN
                        RAISE EXCEPTION 'Scope decision must reference an event covering this subject and scope'
                            USING ERRCODE = 'check_violation';
                    END IF;
                    RETURN NEW;
                END;
                $$;

                CREATE TRIGGER privacy_subject_identity_immutable
                    BEFORE UPDATE ON public.privacy_privacysubject FOR EACH ROW
                    EXECUTE FUNCTION public.privacy_guard_subject_identity();
                CREATE TRIGGER privacy_definition_labels_valid
                    BEFORE INSERT ON public.privacy_consentdefinitionversion FOR EACH ROW
                    EXECUTE FUNCTION public.privacy_check_definition_labels();
                CREATE TRIGGER privacy_portal_version_append
                    BEFORE INSERT ON public.privacy_privacyportalversion FOR EACH ROW
                    EXECUTE FUNCTION public.privacy_check_portal_sequence();
                CREATE TRIGGER privacy_declaration_chain_valid
                    BEFORE INSERT ON public.privacy_privacydeclaration FOR EACH ROW
                    EXECUTE FUNCTION public.privacy_check_declaration_chain();
                CREATE TRIGGER privacy_event_evidence_valid
                    BEFORE INSERT ON public.privacy_consentevent FOR EACH ROW
                    EXECUTE FUNCTION public.privacy_check_event_evidence();
                CREATE TRIGGER privacy_effective_scope_event_valid
                    BEFORE INSERT OR UPDATE ON public.privacy_effectivescopeconsent FOR EACH ROW
                    EXECUTE FUNCTION public.privacy_check_effective_scope_event();

                CREATE TRIGGER privacy_portal_version_immutable
                    BEFORE UPDATE OR DELETE OR TRUNCATE ON public.privacy_privacyportalversion
                    FOR EACH STATEMENT EXECUTE FUNCTION public.privacy_guard_evidence();
                CREATE TRIGGER privacy_declaration_immutable
                    BEFORE UPDATE OR DELETE OR TRUNCATE ON public.privacy_privacydeclaration
                    FOR EACH STATEMENT EXECUTE FUNCTION public.privacy_guard_evidence();
                CREATE TRIGGER privacy_event_immutable
                    BEFORE UPDATE OR DELETE OR TRUNCATE ON public.privacy_consentevent
                    FOR EACH STATEMENT EXECUTE FUNCTION public.privacy_guard_evidence();

                REVOKE ALL ON TABLE public.privacy_privacyportalversion, public.privacy_privacydeclaration,
                    public.privacy_consentevent, public.privacy_consentdefinitionversion,
                    public.privacy_consentdefinition FROM PUBLIC;

                DO $$ BEGIN
                    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'application_runtime') THEN
                        REVOKE UPDATE, DELETE, TRUNCATE ON TABLE
                            public.privacy_privacyportalversion, public.privacy_privacydeclaration,
                            public.privacy_consentevent, public.privacy_consentdefinitionversion,
                            public.privacy_consentdefinition FROM application_runtime;
                        GRANT SELECT, INSERT ON TABLE
                            public.privacy_privacyportalversion, public.privacy_privacydeclaration,
                            public.privacy_consentevent, public.privacy_consentdefinitionversion,
                            public.privacy_consentdefinition TO application_runtime;
                        -- PostgreSQL requires UPDATE on at least one column for a row lock.
                        -- The immutable definition trigger still rejects actual UPDATEs.
                        GRANT UPDATE (id) ON public.privacy_consentdefinition TO application_runtime;
                    END IF;
                END $$;
            """,
            reverse_sql="""
                DO $$ BEGIN
                    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'application_runtime') THEN
                        REVOKE UPDATE (id) ON public.privacy_consentdefinition FROM application_runtime;
                        GRANT UPDATE, DELETE ON TABLE
                            public.privacy_consentdefinition, public.privacy_consentdefinitionversion
                            TO application_runtime;
                    END IF;
                END $$;
                DROP TRIGGER privacy_effective_scope_event_valid ON public.privacy_effectivescopeconsent;
                DROP TRIGGER privacy_event_evidence_valid ON public.privacy_consentevent;
                DROP TRIGGER privacy_event_immutable ON public.privacy_consentevent;
                DROP TRIGGER privacy_declaration_chain_valid ON public.privacy_privacydeclaration;
                DROP TRIGGER privacy_declaration_immutable ON public.privacy_privacydeclaration;
                DROP TRIGGER privacy_portal_version_append ON public.privacy_privacyportalversion;
                DROP TRIGGER privacy_portal_version_immutable ON public.privacy_privacyportalversion;
                DROP TRIGGER privacy_definition_labels_valid ON public.privacy_consentdefinitionversion;
                DROP TRIGGER privacy_subject_identity_immutable ON public.privacy_privacysubject;
                DROP FUNCTION public.privacy_check_effective_scope_event();
                DROP FUNCTION public.privacy_check_event_evidence();
                DROP FUNCTION public.privacy_check_declaration_chain();
                DROP FUNCTION public.privacy_check_portal_sequence();
                DROP FUNCTION public.privacy_check_definition_labels();
                DROP FUNCTION public.privacy_guard_evidence();
                DROP FUNCTION public.privacy_guard_subject_identity();
                ALTER TABLE public.privacy_effectivescopeconsent DROP CONSTRAINT privacy_effective_scope_event_fk;
                ALTER TABLE public.privacy_effectiveconsent DROP CONSTRAINT privacy_effective_purpose_event_fk;
                ALTER TABLE public.privacy_consentevent
                    DROP CONSTRAINT privacy_event_declaration_fk, DROP CONSTRAINT privacy_event_definition_fk;
                ALTER TABLE public.privacy_privacydeclaration
                    DROP CONSTRAINT privacy_declaration_subject_fk, DROP CONSTRAINT privacy_declaration_portal_fk,
                    DROP CONSTRAINT privacy_declaration_previous_fk;
            """,
        ),
    ]
