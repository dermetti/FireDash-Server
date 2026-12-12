# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("privacy", "0007_invitation_access")]

    operations = [
        migrations.RunSQL(
            sql="""
                CREATE FUNCTION public.firedash_privacy_invalidate_department_invitations()
                RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
                DECLARE
                    tenant uuid;
                    invalidate_all boolean;
                    allowed_domains text[];
                BEGIN
                    IF TG_TABLE_NAME = 'organizations_department' THEN
                        IF NEW.status IS NOT DISTINCT FROM OLD.status THEN
                            RETURN NEW;
                        END IF;
                        tenant := NEW.id;
                        invalidate_all := TRUE;
                    ELSE
                        tenant := NEW.department_id;
                        invalidate_all := NEW.portal_enabled IS DISTINCT FROM OLD.portal_enabled
                            OR NEW.portal_url IS DISTINCT FROM OLD.portal_url;
                        IF NOT invalidate_all AND NEW.portal_email_domains
                            IS NOT DISTINCT FROM OLD.portal_email_domains THEN
                            RETURN NEW;
                        END IF;
                        allowed_domains := NEW.portal_email_domains;
                    END IF;

                    -- Lock subjects before attempts, as in claim and completion.
                    WITH affected_subjects AS MATERIALIZED (
                        SELECT subject.id
                        FROM public.privacy_privacysubject AS subject
                        WHERE subject.department_id = tenant
                            AND (invalidate_all OR subject.email IS NULL
                                OR NOT (split_part(subject.email, '@', -1) = ANY(allowed_domains)))
                            AND EXISTS (
                                SELECT 1 FROM public.privacy_privacyinvitation AS attempt
                                WHERE attempt.department_id = tenant
                                    AND attempt.subject_id = subject.id
                                    AND attempt.delivery IN ('PENDING', 'SENDING')
                            )
                        ORDER BY subject.id
                        FOR UPDATE OF subject
                    ), invalidated AS (
                        UPDATE public.privacy_privacyinvitation AS attempt
                        SET delivery = CASE WHEN attempt.delivery = 'SENDING'
                                THEN 'UNKNOWN' ELSE 'FAILED' END,
                            finished_at = statement_timestamp()
                        FROM affected_subjects
                        WHERE attempt.department_id = tenant
                            AND attempt.subject_id = affected_subjects.id
                            AND attempt.delivery IN ('PENDING', 'SENDING')
                        RETURNING attempt.subject_id, attempt.delivery
                    )
                    UPDATE public.privacy_privacysubject AS subject
                    SET invitation_state = invalidated.delivery
                    FROM invalidated
                    WHERE subject.department_id = tenant AND subject.id = invalidated.subject_id
                        AND subject.invitation_state = 'SENDING';
                    RETURN NEW;
                END $$;

                -- PostgreSQL fires matching triggers alphabetically. Take subject locks
                -- before the existing invalidate_access triggers write credentials.
                CREATE TRIGGER privacy_policy_cancel_invitations AFTER UPDATE OF
                    portal_enabled, portal_url, portal_email_domains ON public.privacy_privacypolicy
                    FOR EACH ROW EXECUTE FUNCTION public.firedash_privacy_invalidate_department_invitations();
                CREATE TRIGGER privacy_department_cancel_invitations AFTER UPDATE OF status
                    ON public.organizations_department FOR EACH ROW
                    EXECUTE FUNCTION public.firedash_privacy_invalidate_department_invitations();
            """,
            reverse_sql="""
                DROP TRIGGER privacy_department_cancel_invitations ON public.organizations_department;
                DROP TRIGGER privacy_policy_cancel_invitations ON public.privacy_privacypolicy;
                DROP FUNCTION public.firedash_privacy_invalidate_department_invitations();
            """,
        )
    ]
