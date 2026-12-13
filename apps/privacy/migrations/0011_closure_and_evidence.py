# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("organizations", "0014_consent_domain"),
        ("privacy", "0010_no_operational_need"),
    ]

    operations = [
        migrations.RunSQL(r"""
            LOCK TABLE public.privacy_privacydeclaration IN ACCESS EXCLUSIVE MODE;
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM public.privacy_privacydeclaration) THEN
                    RAISE EXCEPTION 'Existing privacy declarations require an approved evidence migration';
                END IF;
            END;
            $$;
        """),
        migrations.CreateModel(
            name="DeclarationIdentity",
            fields=[
                (
                    "declaration",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        related_name="supplement",
                        serialize=False,
                        to="privacy.privacydeclaration",
                    ),
                ),
                ("snapshot", models.JSONField()),
                ("digest", models.CharField(editable=False, max_length=64)),
                ("request_digest", models.CharField(editable=False, max_length=64)),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="privacydeclaration",
            name="privacy_declaration_digest_format",
        ),
        migrations.RemoveField(
            model_name="privacydeclaration",
            name="request_digest",
        ),
        migrations.AddField(
            model_name="privacysubject",
            name="closed_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddConstraint(
            model_name="privacydeclaration",
            constraint=models.CheckConstraint(
                condition=models.Q(("evidence_digest__regex", "^[0-9a-f]{64}$")),
                name="privacy_declaration_digest_format",
            ),
        ),
        migrations.AddConstraint(
            model_name="privacysubject",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("closed_at__isnull", True),
                    models.Q(
                        ("access_email_digest__isnull", True),
                        ("email__isnull", True),
                        ("first_name", ""),
                        ("last_name", ""),
                        ("station__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="privacy_closed_subject_reduced",
            ),
        ),
        migrations.AddConstraint(
            model_name="declarationidentity",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("digest__regex", "^[0-9a-f]{64}$"), ("request_digest__regex", "^[0-9a-f]{64}$")
                ),
                name="privacy_declaration_identity_digests",
            ),
        ),
        migrations.RunSQL(r"""
            ALTER TABLE public.privacy_privacydeclaration
                ADD CONSTRAINT privacy_declaration_core_v2 CHECK (
                    (evidence_snapshot->>'format' = 'firedash-privacy-declaration-v2') IS TRUE
                    AND NOT (evidence_snapshot ?| ARRAY['identity', 'station', 'request_digest'])
                );
            ALTER TABLE public.privacy_declarationidentity
                ADD CONSTRAINT privacy_declaration_identity_binding CHECK (
                    (snapshot->>'format' = 'firedash-privacy-declaration-identity-v1') IS TRUE
                    AND (snapshot->>'declaration_id' = declaration_id::text) IS TRUE
                );

            CREATE FUNCTION public.privacy_guard_supplement()
            RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
            DECLARE
                target_id uuid;
                is_closed boolean;
            BEGIN
                target_id := CASE WHEN TG_OP = 'INSERT' THEN NEW.declaration_id
                                  ELSE OLD.declaration_id END;
                SELECT subject.closed_at IS NOT NULL INTO is_closed
                    FROM public.privacy_privacydeclaration AS declaration
                    JOIN public.privacy_privacysubject AS subject ON subject.id = declaration.subject_id
                    WHERE declaration.id = target_id FOR SHARE OF subject;
                IF TG_OP = 'DELETE' AND is_closed IS TRUE THEN
                    RETURN OLD;
                ELSIF TG_OP = 'INSERT' AND is_closed IS FALSE THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'Supplementary identity evidence is immutable during active use'
                    USING ERRCODE = 'object_not_in_prerequisite_state';
            END;
            $$;

            CREATE FUNCTION public.privacy_reduce_closed_family(tenant uuid, root uuid)
            RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
            BEGIN
                PERFORM 1 FROM public.privacy_privacysubject
                WHERE id = root AND department_id = tenant AND merged_into_id IS NULL
                    AND closed_at IS NOT NULL FOR SHARE;
                IF NOT FOUND OR EXISTS (
                    SELECT 1 FROM public.privacy_privacysubject
                    WHERE department_id = tenant AND merged_into_id = root AND closed_at IS NULL
                ) THEN
                    RAISE EXCEPTION 'Evidence reduction requires a closed canonical family'
                        USING ERRCODE = 'check_violation';
                END IF;
                DELETE FROM public.privacy_declarationidentity AS supplement
                USING public.privacy_privacydeclaration AS declaration,
                      public.privacy_privacysubject AS subject
                WHERE supplement.declaration_id = declaration.id
                    AND subject.id = declaration.subject_id AND subject.department_id = tenant
                    AND subject.closed_at IS NOT NULL AND COALESCE(subject.merged_into_id, subject.id) = root;
            END;
            $$;
            REVOKE ALL ON FUNCTION public.privacy_reduce_closed_family(uuid, uuid) FROM PUBLIC;
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'application_runtime') THEN
                    REVOKE UPDATE, DELETE, TRUNCATE ON public.privacy_declarationidentity FROM application_runtime;
                    GRANT SELECT, INSERT ON public.privacy_declarationidentity TO application_runtime;
                    GRANT EXECUTE ON FUNCTION public.privacy_reduce_closed_family(uuid, uuid) TO application_runtime;
                END IF;
            END;
            $$;

            CREATE FUNCTION public.privacy_require_supplement()
            RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM public.privacy_privacysubject
                    WHERE id = NEW.subject_id AND closed_at IS NULL
                ) AND NOT EXISTS (
                    SELECT 1 FROM public.privacy_declarationidentity WHERE declaration_id = NEW.id
                ) THEN
                    RAISE EXCEPTION 'A new declaration requires its identity supplement'
                        USING ERRCODE = 'check_violation';
                END IF;
                RETURN NULL;
            END;
            $$;

            CREATE TRIGGER privacy_supplement_immutable
                BEFORE INSERT OR UPDATE OR DELETE ON public.privacy_declarationidentity
                FOR EACH ROW EXECUTE FUNCTION public.privacy_guard_supplement();
            CREATE TRIGGER privacy_supplement_truncate
                BEFORE TRUNCATE ON public.privacy_declarationidentity
                FOR EACH STATEMENT EXECUTE FUNCTION public.privacy_guard_evidence();
            CREATE CONSTRAINT TRIGGER privacy_declaration_supplement_required
                AFTER INSERT ON public.privacy_privacydeclaration
                DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.privacy_require_supplement();

            CREATE OR REPLACE FUNCTION public.privacy_require_active_subject()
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
                            AND merged_into_id IS NULL AND closed_at IS NULL FOR SHARE;
                    IF NOT FOUND AND EXISTS (
                        SELECT 1 FROM public.privacy_privacysubject
                        WHERE id = subject AND department_id = NEW.department_id
                    ) THEN
                        RAISE EXCEPTION 'New links and declarations require an active privacy subject'
                            USING ERRCODE = 'check_violation';
                    END IF;
                END IF;
                RETURN NEW;
            END;
            $$;

            CREATE FUNCTION public.privacy_invalidate_confirmation_on_revocation()
            RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
            BEGIN
                UPDATE public.privacy_privacyconfirmation
                SET delivery = CASE WHEN delivery = 'SENDING' THEN 'UNKNOWN' ELSE 'FAILED' END,
                    finished_at = statement_timestamp()
                WHERE grant_id = NEW.id AND department_id = NEW.department_id
                    AND subject_id = NEW.subject_id AND delivery IN ('PENDING', 'SENDING');
                RETURN NULL;
            END;
            $$;

            CREATE TRIGGER privacy_confirmation_grant_revoked
                AFTER UPDATE OF revoked_at ON public.privacy_privacyaccessgrant
                FOR EACH ROW WHEN (OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL)
                EXECUTE FUNCTION public.privacy_invalidate_confirmation_on_revocation();

            CREATE FUNCTION public.privacy_guard_closure()
            RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    IF NEW.closed_at IS NULL THEN
                        RETURN NEW;
                    END IF;
                ELSIF OLD.closed_at IS NOT NULL THEN
                    IF NEW.closed_at = OLD.closed_at AND NEW.closed_at IS NOT NULL
                        AND NEW.merged_into_id IS NOT DISTINCT FROM OLD.merged_into_id THEN
                        RETURN NEW;
                    END IF;
                ELSIF NEW.merged_into_id IS NULL OR NOT EXISTS (
                    SELECT 1 FROM public.privacy_privacysubject
                    WHERE id = NEW.merged_into_id AND closed_at IS NOT NULL
                ) OR (
                    NEW.merged_into_id IS NOT DISTINCT FROM OLD.merged_into_id
                    AND NEW.closed_at IS NOT NULL
                ) THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'Closed privacy identities cannot be created, reopened or merged'
                    USING ERRCODE = 'check_violation';
            END;
            $$;

            CREATE FUNCTION public.privacy_check_closure()
            RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM public.privacy_privacysubject AS family
                    WHERE (family.merged_into_id = NEW.id OR family.id = NEW.merged_into_id)
                        AND family.closed_at IS NULL
                ) OR EXISTS (
                    SELECT 1 FROM public.personnel_person WHERE privacy_subject_id = NEW.id
                ) OR EXISTS (
                    SELECT 1 FROM public.reference_data_phonebookentry WHERE privacy_subject_id = NEW.id
                ) OR EXISTS (
                    SELECT 1 FROM public.privacy_privacydeclaration AS declaration
                    JOIN public.privacy_declarationidentity AS identity
                      ON identity.declaration_id = declaration.id
                    WHERE declaration.subject_id = NEW.id
                ) THEN
                    RAISE EXCEPTION 'Closure requires the entire family, detached records and reduced evidence'
                        USING ERRCODE = 'check_violation';
                END IF;
                RETURN NULL;
            END;
            $$;

            CREATE TRIGGER privacy_closure_immutable
                BEFORE INSERT OR UPDATE OF closed_at, merged_into_id ON public.privacy_privacysubject
                FOR EACH ROW EXECUTE FUNCTION public.privacy_guard_closure();
            CREATE FUNCTION public.privacy_keep_closed_subject()
            RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
            BEGIN
                RAISE EXCEPTION 'Closed privacy identities require the evidence retention deletion path'
                    USING ERRCODE = 'check_violation';
            END;
            $$;
            CREATE TRIGGER privacy_closed_identity_retained
                BEFORE DELETE ON public.privacy_privacysubject
                FOR EACH ROW WHEN (OLD.closed_at IS NOT NULL)
                EXECUTE FUNCTION public.privacy_keep_closed_subject();
            CREATE CONSTRAINT TRIGGER privacy_closure_complete
                AFTER UPDATE OF closed_at ON public.privacy_privacysubject
                DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
                WHEN (OLD.closed_at IS NULL AND NEW.closed_at IS NOT NULL)
                EXECUTE FUNCTION public.privacy_check_closure();
        """),
    ]
