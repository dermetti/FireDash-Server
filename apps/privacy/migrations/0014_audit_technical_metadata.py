# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("privacy", "0013_closed_evidence_retention")]

    operations = [
        migrations.RunSQL(
            sql=r"""
            CREATE FUNCTION public.retained_audit_metadata(action text, metadata jsonb)
            RETURNS jsonb LANGUAGE sql IMMUTABLE STRICT
            SET search_path = pg_catalog, pg_temp AS $$
                SELECT jsonb_strip_nulls(CASE action
                    WHEN 'report_transfer.content_purged' THEN jsonb_build_object(
                        'reason', CASE WHEN metadata->>'reason' IN (
                            'retention_expiry', 'recipient_completed', 'legacy_expired'
                        ) THEN metadata->'reason' END
                    )
                    WHEN 'report_transfer.link_issued' THEN jsonb_build_object(
                        'result', CASE WHEN metadata->>'result' IN (
                            'SENT', 'FAILED', 'UNKNOWN'
                        ) THEN metadata->'result' END
                    )
                    WHEN 'privacy.offboarded' THEN jsonb_build_object(
                        'personnel', CASE WHEN jsonb_typeof(metadata->'personnel') = 'number'
                            AND metadata->>'personnel' ~ '^[0-9]{1,10}$'
                            THEN metadata->'personnel' END,
                        'phonebook', CASE WHEN jsonb_typeof(metadata->'phonebook') = 'number'
                            AND metadata->>'phonebook' ~ '^[0-9]{1,10}$'
                            THEN metadata->'phonebook' END
                    )
                    ELSE '{}'::jsonb END)
            $$;
            REVOKE ALL ON FUNCTION public.retained_audit_metadata(text, jsonb) FROM PUBLIC;
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'application_runtime') THEN
                    GRANT EXECUTE ON FUNCTION public.retained_audit_metadata(text, jsonb)
                        TO application_runtime;
                END IF;
            END;
            $$;

            CREATE OR REPLACE FUNCTION public.retain_audit_events()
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
                                    OR event.target_uuid IS NOT NULL OR event.metadata <> public.retained_audit_metadata(event.action, event.metadata)
                                )
                            )
                        )
                    ORDER BY event.timestamp, event.id LIMIT 500 FOR UPDATE OF event SKIP LOCKED
                )
                UPDATE public.audit_event AS event
                SET actor_user_id = CASE WHEN expired.keep_binding THEN event.actor_user_id END,
                    actor_installation_uuid = CASE WHEN expired.keep_binding THEN event.actor_installation_uuid END,
                    target_uuid = CASE WHEN expired.keep_binding THEN event.target_uuid END,
                    metadata = CASE WHEN expired.keep_binding THEN event.metadata ELSE public.retained_audit_metadata(event.action, event.metadata) END,
                    source_ip = NULL, user_agent = '', request_id = event.id
                FROM expired WHERE event.id = expired.id;
                GET DIAGNOSTICS affected = ROW_COUNT;
                PERFORM set_config('fd_retention.audit', COALESCE(previous_guard, ''), true);
                RETURN affected;
            END;
            $$;
            DROP INDEX public.audit_personal_retention_idx;
            CREATE INDEX audit_personal_retention_idx ON public.audit_event (timestamp, id)
                WHERE source_ip IS NOT NULL OR user_agent <> '' OR request_id <> id
                    OR (
                        action NOT IN (
                            'safety.notice_acknowledged',
                            'legal.department_licensing_acknowledged',
                            'tablet.domain_transition_acknowledged'
                        ) AND (
                            actor_user_id IS NOT NULL OR actor_installation_uuid IS NOT NULL
                            OR target_uuid IS NOT NULL OR metadata <> public.retained_audit_metadata(action, metadata)
                        )
                    );
            """,
            reverse_sql=r"""
            CREATE OR REPLACE FUNCTION public.retain_audit_events()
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
            DROP INDEX public.audit_personal_retention_idx;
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
            DROP FUNCTION public.retained_audit_metadata(text, jsonb);
            """,
        ),
    ]
