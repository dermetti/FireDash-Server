# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("privacy", "0012_operational_cleanup"),
        ("audit", "0001_squashed_0004_beta"),
        ("report_transfer", "0001_squashed_0003_beta"),
    ]

    operations = [
        migrations.AddField(
            model_name="privacypolicy",
            name="closed_evidence_retention_years",
            field=models.PositiveSmallIntegerField(default=3),
        ),
        migrations.AddConstraint(
            model_name="privacypolicy",
            constraint=models.CheckConstraint(
                condition=models.Q(closed_evidence_retention_years__gte=1),
                name="privacy_closed_retention_positive",
            ),
        ),
        migrations.RunSQL(r"""
            CREATE FUNCTION public.privacy_evidence_expires_at(closed timestamptz, years integer)
            RETURNS timestamptz LANGUAGE sql IMMUTABLE STRICT
            SET search_path = pg_catalog, pg_temp AS $$
                SELECT ((closed AT TIME ZONE 'UTC') + make_interval(years => years))
                       AT TIME ZONE 'UTC';
            $$;

            CREATE OR REPLACE FUNCTION public.privacy_keep_closed_subject()
            RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
            BEGIN
                IF current_user = pg_get_userbyid((
                    SELECT relowner FROM pg_class WHERE oid = TG_RELID
                )) AND current_setting('fd_retention.closed_family', true) = 'on' THEN
                    RETURN OLD;
                END IF;
                RAISE EXCEPTION 'Closed privacy identities require the evidence retention deletion path'
                    USING ERRCODE = 'check_violation';
            END;
            $$;

            CREATE FUNCTION public.privacy_delete_expired_family(tenant uuid, root uuid)
            RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $$
            DECLARE
                family uuid[];
                retention_years integer;
                cutoff timestamptz := statement_timestamp();
                previous_guard text := current_setting('fd_retention.closed_family', true);
            BEGIN
                -- The Department row also serializes policy creation and edits.
                PERFORM 1 FROM public.organizations_department WHERE id = tenant FOR NO KEY UPDATE;
                IF NOT FOUND THEN
                    RETURN false;
                END IF;
                SELECT COALESCE((
                    SELECT closed_evidence_retention_years FROM public.privacy_privacypolicy
                    WHERE department_id = tenant FOR SHARE
                ), 3) INTO retention_years;
                PERFORM 1 FROM public.privacy_privacysubject
                WHERE id = root AND department_id = tenant AND merged_into_id IS NULL
                    AND public.privacy_evidence_expires_at(closed_at, retention_years) <= cutoff
                FOR UPDATE;
                IF NOT FOUND THEN
                    RETURN false;
                END IF;

                SELECT array_agg(id) INTO family FROM (
                    SELECT id FROM public.privacy_privacysubject
                    WHERE department_id = tenant AND (id = root OR merged_into_id = root)
                    ORDER BY id FOR UPDATE
                ) AS members;

                IF EXISTS (
                    SELECT 1 FROM public.privacy_privacysubject
                    WHERE id = ANY(family) AND (
                        closed_at IS NULL
                        OR public.privacy_evidence_expires_at(closed_at, retention_years) > cutoff
                    )
                ) OR EXISTS (
                    SELECT 1 FROM public.personnel_person WHERE privacy_subject_id = ANY(family)
                ) OR EXISTS (
                    SELECT 1 FROM public.reference_data_phonebookentry WHERE privacy_subject_id = ANY(family)
                ) OR EXISTS (
                    SELECT 1 FROM public.privacy_operationalcleanup WHERE subject_id = ANY(family)
                ) OR EXISTS (
                    SELECT 1 FROM public.privacy_identityreconciliation
                    WHERE subject_id = ANY(family) AND status IN ('PROPOSED', 'CONFLICT')
                ) OR EXISTS (
                    SELECT 1 FROM public.privacy_subjectduplicatereview
                    WHERE (first_id = ANY(family) OR second_id = ANY(family)) AND status = 'PROPOSED'
                ) OR EXISTS (
                    SELECT 1 FROM public.privacy_privacyconfirmation
                    WHERE subject_id = ANY(family) AND delivery IN ('PENDING', 'SENDING')
                ) OR EXISTS (
                    SELECT 1 FROM public.privacy_privacyinvitation
                    WHERE subject_id = ANY(family) AND delivery IN ('PENDING', 'SENDING')
                ) THEN
                    RAISE EXCEPTION 'Closed family has unresolved retention dependencies'
                        USING ERRCODE = 'check_violation';
                END IF;
                DELETE FROM public.privacy_privacyconfirmation WHERE subject_id = ANY(family);
                DELETE FROM public.privacy_privacyinvitation WHERE subject_id = ANY(family);
                DELETE FROM public.privacy_privacyportalsession WHERE subject_id = ANY(family);
                DELETE FROM public.privacy_privacyaccessgrant WHERE subject_id = ANY(family);
                DELETE FROM public.privacy_identityreconciliation WHERE subject_id = ANY(family);
                DELETE FROM public.privacy_subjectduplicatereview
                    WHERE first_id = ANY(family) OR second_id = ANY(family);
                DELETE FROM public.privacy_nooperationalneed WHERE subject_id = ANY(family);
                DELETE FROM public.privacy_effectiveconsent WHERE subject_id = ANY(family);
                DELETE FROM public.privacy_effectivescopeconsent WHERE subject_id = ANY(family);
                PERFORM public.privacy_reduce_closed_family(tenant, root);
                DELETE FROM public.privacy_consentevent WHERE subject_id = ANY(family);
                DELETE FROM public.privacy_privacydeclaration WHERE subject_id = ANY(family);
                PERFORM set_config('fd_retention.closed_family', 'on', true);
                DELETE FROM public.privacy_privacysubject WHERE id = ANY(family);
                PERFORM set_config('fd_retention.closed_family', COALESCE(previous_guard, ''), true);
                RETURN true;
            END;
            $$;

            CREATE OR REPLACE FUNCTION public.reject_audit_event_mutation()
            RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
            BEGIN
                IF TG_OP = 'UPDATE' AND current_user = pg_get_userbyid((
                    SELECT relowner FROM pg_class WHERE oid = TG_RELID
                )) AND current_setting('fd_retention.audit', true) = 'on' THEN
                    RETURN NULL;
                END IF;
                RAISE EXCEPTION 'audit_event is append-only';
            END;
            $$;

            CREATE FUNCTION public.retain_audit_events()
            RETURNS integer LANGUAGE plpgsql SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp AS $$
            DECLARE
                affected integer;
                previous_guard text := current_setting('fd_retention.audit', true);
            BEGIN
                PERFORM set_config('fd_retention.audit', 'on', true);
                WITH expired AS (
                    SELECT event.id, policy.protected_action OR policy.protected_report AS keep_binding
                    FROM public.audit_event AS event
                    CROSS JOIN LATERAL (
                        SELECT event.action IN (
                            'safety.notice_acknowledged',
                            'legal.department_licensing_acknowledged',
                            'tablet.domain_transition_acknowledged'
                        ) AS protected_action, (
                            event.target_type = 'report_submission' AND EXISTS (
                                SELECT 1 FROM public.report_transfer_reportsubmission
                                WHERE submission_id = event.target_uuid
                            )
                        ) AS protected_report
                    ) AS policy
                    WHERE event.timestamp <= statement_timestamp() - interval '2160 hours'
                        AND (
                            event.source_ip IS NOT NULL OR event.user_agent <> '' OR event.request_id <> event.id
                            OR (
                                NOT policy.protected_action AND NOT policy.protected_report AND (
                                    event.actor_user_id IS NOT NULL OR event.actor_installation_uuid IS NOT NULL
                                    OR event.target_uuid IS NOT NULL OR event.metadata <> '{}'::jsonb
                                )
                            )
                        )
                    ORDER BY event.timestamp, event.id LIMIT 500 FOR UPDATE OF event SKIP LOCKED
                )
                UPDATE public.audit_event AS event
                SET actor_user_id = CASE WHEN expired.keep_binding THEN event.actor_user_id END,
                    actor_installation_uuid = CASE WHEN expired.keep_binding THEN event.actor_installation_uuid END,
                    target_uuid = CASE WHEN expired.keep_binding THEN event.target_uuid END,
                    metadata = CASE WHEN expired.keep_binding THEN event.metadata ELSE '{}'::jsonb END,
                    source_ip = NULL, user_agent = '', request_id = event.id
                FROM expired WHERE event.id = expired.id;
                GET DIAGNOSTICS affected = ROW_COUNT;
                PERFORM set_config('fd_retention.audit', COALESCE(previous_guard, ''), true);
                RETURN affected;
            END;
            $$;

            CREATE INDEX privacy_closed_root_retention_idx ON public.privacy_privacysubject (closed_at, id)
                WHERE closed_at IS NOT NULL AND merged_into_id IS NULL;
            CREATE INDEX audit_personal_retention_idx ON public.audit_event (timestamp, id)
                WHERE source_ip IS NOT NULL OR user_agent <> '' OR request_id <> id
                    OR (
                        action NOT IN (
                            'safety.notice_acknowledged',
                            'legal.department_licensing_acknowledged',
                            'tablet.domain_transition_acknowledged'
                        ) AND (
                            actor_user_id IS NOT NULL OR actor_installation_uuid IS NOT NULL
                            OR target_uuid IS NOT NULL OR metadata <> '{}'::jsonb
                        )
                    );

            REVOKE ALL ON FUNCTION public.privacy_delete_expired_family(uuid, uuid) FROM PUBLIC;
            REVOKE ALL ON FUNCTION public.retain_audit_events() FROM PUBLIC;
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'application_runtime') THEN
                    GRANT EXECUTE ON FUNCTION public.privacy_delete_expired_family(uuid, uuid) TO application_runtime;
                    GRANT EXECUTE ON FUNCTION public.retain_audit_events() TO application_runtime;
                END IF;
            END;
            $$;
        """),
    ]
