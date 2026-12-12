# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("organizations", "0014_consent_domain"),
        ("privacy", "0004_operational_identity"),
    ]

    operations = [
        migrations.CreateModel(
            name="SubjectDuplicateReview",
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
                            ("REJECTED", "Rejected"),
                            ("CONSOLIDATED", "Consolidated"),
                            ("SUPERSEDED", "Superseded"),
                        ],
                        max_length=16,
                    ),
                ),
                ("identity_fingerprint", models.CharField(editable=False, max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
        migrations.AddField(
            model_name="privacysubject",
            name="merged_into",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="retired_subjects",
                to="privacy.privacysubject",
            ),
        ),
        migrations.AddConstraint(
            model_name="privacysubject",
            constraint=models.CheckConstraint(
                condition=models.Q(("id", models.F("merged_into")), _negated=True),
                name="privacy_subject_no_self_merge",
            ),
        ),
        migrations.AddField(
            model_name="subjectduplicatereview",
            name="department",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="organizations.department",
            ),
        ),
        migrations.AddField(
            model_name="subjectduplicatereview",
            name="first",
            field=models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="privacy.privacysubject",
            ),
        ),
        migrations.AddField(
            model_name="subjectduplicatereview",
            name="second",
            field=models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="privacy.privacysubject",
            ),
        ),
        migrations.AddConstraint(
            model_name="subjectduplicatereview",
            constraint=models.UniqueConstraint(
                fields=("first", "second"), name="privacy_duplicate_pair_unique"
            ),
        ),
        migrations.AddConstraint(
            model_name="subjectduplicatereview",
            constraint=models.CheckConstraint(
                condition=models.Q(("first__lt", models.F("second"))),
                name="privacy_duplicate_pair_order",
            ),
        ),
        migrations.AddConstraint(
            model_name="subjectduplicatereview",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("identity_fingerprint__regex", "^[0-9a-f]{64}$"),
                    ("status__in", ["PROPOSED", "REJECTED", "CONSOLIDATED", "SUPERSEDED"]),
                ),
                name="privacy_duplicate_review_valid",
            ),
        ),
        migrations.RunSQL(
            sql=r"""
                ALTER TABLE public.privacy_privacysubject
                    ADD CONSTRAINT privacy_subject_canonical_tenant_fk
                    FOREIGN KEY (merged_into_id, department_id)
                    REFERENCES public.privacy_privacysubject (id, department_id);
                ALTER TABLE public.privacy_subjectduplicatereview
                    ADD CONSTRAINT privacy_duplicate_first_tenant_fk
                    FOREIGN KEY (first_id, department_id)
                    REFERENCES public.privacy_privacysubject (id, department_id),
                    ADD CONSTRAINT privacy_duplicate_second_tenant_fk
                    FOREIGN KEY (second_id, department_id)
                    REFERENCES public.privacy_privacysubject (id, department_id);
                ALTER TABLE public.privacy_effectiveconsent
                    DROP CONSTRAINT privacy_effective_purpose_event_fk,
                    ADD CONSTRAINT privacy_effective_purpose_family_event_fk
                    FOREIGN KEY (event_id) REFERENCES public.privacy_consentevent (id);

                CREATE FUNCTION public.privacy_serialize_canonical_change()
                RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                BEGIN
                    IF TG_OP = 'INSERT' THEN
                        IF NEW.merged_into_id IS NOT NULL THEN
                            RAISE EXCEPTION 'A new privacy subject must be active'
                                USING ERRCODE = 'check_violation';
                        END IF;
                    ELSIF NEW.merged_into_id IS DISTINCT FROM OLD.merged_into_id THEN
                        IF NEW.merged_into_id IS NULL THEN
                            RAISE EXCEPTION 'A retired privacy subject cannot become active'
                                USING ERRCODE = 'check_violation';
                        END IF;
                        PERFORM 1 FROM public.organizations_department
                            WHERE id = NEW.department_id FOR NO KEY UPDATE;
                    END IF;
                    RETURN NEW;
                END;
                $$;

                CREATE FUNCTION public.privacy_check_canonical_change()
                RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                DECLARE
                    canonical uuid;
                BEGIN
                    SELECT merged_into_id INTO canonical FROM public.privacy_privacysubject
                        WHERE id = NEW.id;
                    IF NOT FOUND THEN
                        RETURN NULL;
                    END IF;
                    IF NOT EXISTS (
                        SELECT 1 FROM public.privacy_privacysubject
                        WHERE id = canonical AND department_id = NEW.department_id AND merged_into_id IS NULL
                    ) OR (OLD.merged_into_id IS NOT NULL AND OLD.merged_into_id <> canonical AND NOT EXISTS (
                        SELECT 1 FROM public.privacy_privacysubject
                        WHERE id = OLD.merged_into_id AND merged_into_id = canonical
                    )) OR EXISTS (
                        SELECT 1 FROM public.privacy_privacysubject WHERE merged_into_id = NEW.id
                    ) OR EXISTS (
                        SELECT 1 FROM public.privacy_effectiveconsent WHERE subject_id = NEW.id
                    ) OR EXISTS (
                        SELECT 1 FROM public.privacy_effectivescopeconsent WHERE subject_id = NEW.id
                    ) OR EXISTS (
                        SELECT 1 FROM public.personnel_person WHERE privacy_subject_id = NEW.id
                    ) OR EXISTS (
                        SELECT 1 FROM public.reference_data_phonebookentry WHERE privacy_subject_id = NEW.id
                    ) THEN
                        RAISE EXCEPTION 'Retiring a privacy subject requires a flat family and transferred links and projections'
                            USING ERRCODE = 'check_violation';
                    END IF;
                    RETURN NULL;
                END;
                $$;

                CREATE FUNCTION public.privacy_event_in_canonical_family(
                    target_id uuid, origin_id uuid, tenant_id uuid
                ) RETURNS boolean LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                BEGIN
                    PERFORM 1
                        FROM public.privacy_privacysubject AS target
                        JOIN public.privacy_privacysubject AS origin
                            ON origin.id = origin_id AND origin.department_id = target.department_id
                        WHERE target.id = target_id AND target.department_id = tenant_id
                            AND target.merged_into_id IS NULL
                            AND COALESCE(origin.merged_into_id, origin.id) = target.id
                        FOR SHARE OF target, origin;
                    RETURN FOUND;
                END;
                $$;

                CREATE FUNCTION public.privacy_check_effective_purpose_event()
                RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM public.privacy_consentevent AS event
                        WHERE event.id = NEW.event_id AND event.definition_id = NEW.definition_id
                            AND event.purpose_revision = NEW.purpose_revision
                            AND public.privacy_event_in_canonical_family(
                                NEW.subject_id, event.subject_id, event.department_id
                            )
                    ) THEN
                        RAISE EXCEPTION 'Purpose decision must reference an event for this canonical family and purpose'
                            USING ERRCODE = 'check_violation';
                    END IF;
                    RETURN NEW;
                END;
                $$;

                CREATE OR REPLACE FUNCTION public.privacy_check_effective_scope_event()
                RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM public.privacy_consentevent AS event
                        WHERE event.id = NEW.event_id AND NEW.scope = ANY(event.scopes)
                            AND public.privacy_event_in_canonical_family(
                                NEW.subject_id, event.subject_id, event.department_id
                            )
                    ) THEN
                        RAISE EXCEPTION 'Scope decision must reference an event covering this canonical family and scope'
                            USING ERRCODE = 'check_violation';
                    END IF;
                    RETURN NEW;
                END;
                $$;

                CREATE FUNCTION public.privacy_require_active_subject()
                RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                DECLARE
                    subject uuid;
                BEGIN
                    IF TG_TABLE_NAME = 'privacy_privacydeclaration' THEN
                        subject := NEW.subject_id;
                    ELSE
                        subject := NEW.privacy_subject_id;
                    END IF;
                    IF subject IS NOT NULL THEN
                        PERFORM 1 FROM public.privacy_privacysubject
                            WHERE id = subject AND department_id = NEW.department_id
                                AND merged_into_id IS NULL
                            FOR SHARE;
                        IF NOT FOUND THEN
                            -- Keep the composite foreign keys responsible for tenant/missing references.
                            IF EXISTS (
                                SELECT 1 FROM public.privacy_privacysubject
                                WHERE id = subject AND department_id = NEW.department_id
                            ) THEN
                                RAISE EXCEPTION 'New links and declarations require an active privacy subject'
                                    USING ERRCODE = 'check_violation';
                            END IF;
                        END IF;
                    END IF;
                    RETURN NEW;
                END;
                $$;

                CREATE TRIGGER privacy_canonical_change_serialized
                    BEFORE INSERT OR UPDATE OF merged_into_id ON public.privacy_privacysubject
                    FOR EACH ROW EXECUTE FUNCTION public.privacy_serialize_canonical_change();
                CREATE CONSTRAINT TRIGGER privacy_canonical_change_valid
                    AFTER UPDATE OF merged_into_id ON public.privacy_privacysubject
                    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
                    WHEN (OLD.merged_into_id IS DISTINCT FROM NEW.merged_into_id)
                    EXECUTE FUNCTION public.privacy_check_canonical_change();
                CREATE TRIGGER privacy_effective_purpose_event_valid
                    BEFORE INSERT OR UPDATE ON public.privacy_effectiveconsent
                    FOR EACH ROW EXECUTE FUNCTION public.privacy_check_effective_purpose_event();
                CREATE TRIGGER privacy_declaration_subject_active
                    BEFORE INSERT ON public.privacy_privacydeclaration
                    FOR EACH ROW EXECUTE FUNCTION public.privacy_require_active_subject();
                CREATE TRIGGER privacy_person_subject_active
                    BEFORE INSERT OR UPDATE OF privacy_subject_id, department_id ON public.personnel_person
                    FOR EACH ROW EXECUTE FUNCTION public.privacy_require_active_subject();
                CREATE TRIGGER privacy_phonebook_subject_active
                    BEFORE INSERT OR UPDATE OF privacy_subject_id, department_id ON public.reference_data_phonebookentry
                    FOR EACH ROW EXECUTE FUNCTION public.privacy_require_active_subject();
            """,
            reverse_sql=r"""
                DO $$
                BEGIN
                    IF EXISTS (SELECT 1 FROM public.privacy_privacysubject WHERE merged_into_id IS NOT NULL) THEN
                        RAISE EXCEPTION 'Cannot remove canonical identity support after consolidation';
                    END IF;
                END;
                $$;
                DROP TRIGGER privacy_phonebook_subject_active ON public.reference_data_phonebookentry;
                DROP TRIGGER privacy_person_subject_active ON public.personnel_person;
                DROP TRIGGER privacy_declaration_subject_active ON public.privacy_privacydeclaration;
                DROP TRIGGER privacy_effective_purpose_event_valid ON public.privacy_effectiveconsent;
                DROP TRIGGER privacy_canonical_change_valid ON public.privacy_privacysubject;
                DROP TRIGGER privacy_canonical_change_serialized ON public.privacy_privacysubject;
                DROP FUNCTION public.privacy_require_active_subject();
                DROP FUNCTION public.privacy_check_effective_purpose_event();
                DROP FUNCTION public.privacy_check_canonical_change();
                DROP FUNCTION public.privacy_serialize_canonical_change();

                CREATE OR REPLACE FUNCTION public.privacy_check_effective_scope_event()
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
                DROP FUNCTION public.privacy_event_in_canonical_family(uuid, uuid, uuid);
                ALTER TABLE public.privacy_effectiveconsent
                    DROP CONSTRAINT privacy_effective_purpose_family_event_fk,
                    ADD CONSTRAINT privacy_effective_purpose_event_fk
                    FOREIGN KEY (event_id, subject_id, definition_id, purpose_revision)
                    REFERENCES public.privacy_consentevent (id, subject_id, definition_id, purpose_revision);
                ALTER TABLE public.privacy_subjectduplicatereview
                    DROP CONSTRAINT privacy_duplicate_first_tenant_fk,
                    DROP CONSTRAINT privacy_duplicate_second_tenant_fk;
                ALTER TABLE public.privacy_privacysubject
                    DROP CONSTRAINT privacy_subject_canonical_tenant_fk;
            """,
        ),
    ]
