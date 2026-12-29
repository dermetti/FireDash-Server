-- Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
-- Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
-- See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

-- Non-mutating effective privilege verification. Run as database_owner.
\set ON_ERROR_STOP on
DO $$
DECLARE
    role_name text;
    relation record;
    evidence record;
BEGIN
    IF NOT has_table_privilege('application_runtime', 'public.organizations_departmentacceptance', 'SELECT')
        OR NOT has_table_privilege('application_runtime', 'public.organizations_departmentacceptance', 'INSERT')
        OR has_any_column_privilege('application_runtime', 'public.organizations_departmentacceptance', 'UPDATE')
        OR has_table_privilege('application_runtime', 'public.organizations_departmentacceptance', 'UPDATE,DELETE,TRUNCATE') THEN
        RAISE EXCEPTION 'Unsafe departmental acceptance evidence privileges';
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relname='organizations_departmentacceptance'
          AND t.tgname='department_acceptance_immutable' AND t.tgenabled='O'
          AND t.tgfoid='public.reject_department_acceptance_mutation()'::regprocedure
          AND t.tgtype=26
    ) THEN
        RAISE EXCEPTION 'Departmental acceptance append-only trigger missing or unsafe';
    END IF;
    FOR evidence IN
        SELECT * FROM (VALUES
            ('privacy_privacyportalversion', 'privacy_portal_version_immutable', 'privacy_guard_evidence'),
            ('privacy_privacydeclaration', 'privacy_declaration_immutable', 'privacy_guard_evidence'),
            ('privacy_consentevent', 'privacy_event_immutable', 'privacy_guard_evidence'),
            ('privacy_consentdefinitionversion', 'privacy_consent_version_immutable', 'privacy_guard_consent_history'),
            ('privacy_consentdefinition', 'privacy_consent_definition_immutable', 'privacy_guard_consent_history')
        ) AS guarded(table_name, trigger_name, function_name)
    LOOP
        SELECT c.oid, c.relowner INTO relation FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = evidence.table_name;
        IF NOT FOUND OR relation.relowner <> 'database_owner'::regrole
            OR NOT has_table_privilege('application_runtime', relation.oid, 'SELECT')
            OR NOT has_table_privilege('application_runtime', relation.oid, 'INSERT')
            OR has_table_privilege('application_runtime', relation.oid, 'UPDATE,DELETE,TRUNCATE')
            OR EXISTS (
                SELECT FROM pg_attribute a WHERE a.attrelid = relation.oid
                    AND a.attnum > 0 AND NOT a.attisdropped
                    AND has_column_privilege('application_runtime', relation.oid, a.attnum, 'UPDATE')
                    AND NOT (evidence.table_name = 'privacy_consentdefinition' AND a.attname = 'id')
            )
            OR NOT EXISTS (
                SELECT FROM pg_trigger t WHERE t.tgrelid = relation.oid
                    AND t.tgname = evidence.trigger_name AND t.tgenabled = 'O' AND t.tgtype = 58
                    AND t.tgfoid = to_regprocedure('public.' || evidence.function_name || '()')
            )
        THEN
            RAISE EXCEPTION 'Unsafe consent evidence privileges or trigger: %', evidence.table_name;
        END IF;
    END LOOP;
    IF NOT has_column_privilege('application_runtime', 'public.privacy_consentdefinition', 'id', 'UPDATE') THEN
        RAISE EXCEPTION 'Missing consent definition row lock privilege';
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_trigger
        WHERE tgrelid = 'public.privacy_privacysubject'::regclass
            AND tgname = 'privacy_subject_identity_immutable' AND tgenabled = 'O' AND tgtype = 19
            AND tgfoid = 'public.privacy_guard_subject_identity()'::regprocedure
    ) THEN
        RAISE EXCEPTION 'Privacy subject identity trigger missing or unsafe';
    END IF;
    IF EXISTS (
        SELECT FROM (VALUES
            ('public.privacy_privacysubject'::regclass, 'privacy_change_access'),
            ('public.privacy_privacypolicy'::regclass, 'privacy_change_policy'),
            ('public.organizations_department'::regclass, 'privacy_change_status')
        ) AS required(relation_id, guard_name)
        WHERE NOT EXISTS (
            SELECT FROM pg_trigger WHERE tgrelid = required.relation_id
                AND tgname = required.guard_name AND tgenabled = 'O' AND tgtype = 17
                AND tgfoid = 'public.privacy_cancel_change_mail()'::regprocedure
        )
    ) OR (
        SELECT count(*) FROM pg_constraint
        WHERE conrelid = 'public.privacy_privacychangenotification'::regclass AND convalidated
          AND conname IN ('privacy_change_subject_fk', 'privacy_change_publication_fk',
                          'privacy_change_once', 'privacy_change_binding', 'privacy_change_lifecycle',
                          'privacy_mail_source', 'privacy_domain_once')
    ) <> 7 THEN
        RAISE EXCEPTION 'Privacy change mail protections missing or unsafe';
    END IF;
    IF NOT has_table_privilege('application_runtime', 'public.privacy_portalmigration', 'SELECT')
        OR NOT has_table_privilege('application_runtime', 'public.privacy_portalmigration', 'INSERT')
        OR NOT has_column_privilege('application_runtime', 'public.privacy_portalmigration', 'recipients', 'UPDATE')
        OR has_table_privilege('application_runtime', 'public.privacy_portalmigration', 'UPDATE,DELETE,TRUNCATE')
        OR EXISTS (
            SELECT FROM pg_attribute WHERE attrelid = 'public.privacy_portalmigration'::regclass
                AND attnum > 0 AND NOT attisdropped AND attname <> 'recipients'
                AND has_column_privilege('application_runtime', attrelid, attnum, 'UPDATE')
        )
    THEN
        RAISE EXCEPTION 'Unsafe domain migration marker privileges';
    END IF;
    IF NOT has_table_privilege('application_runtime', 'public.privacy_declarationidentity', 'SELECT')
        OR NOT has_table_privilege('application_runtime', 'public.privacy_declarationidentity', 'INSERT')
        OR has_table_privilege('application_runtime', 'public.privacy_declarationidentity', 'UPDATE,DELETE,TRUNCATE')
        OR NOT EXISTS (
            SELECT FROM pg_trigger WHERE tgrelid = 'public.privacy_declarationidentity'::regclass
                AND tgname = 'privacy_supplement_immutable' AND tgenabled = 'O' AND tgtype = 31
                AND tgfoid = 'public.privacy_guard_supplement()'::regprocedure
        )
        OR EXISTS (
            SELECT FROM pg_attribute WHERE attrelid = 'public.privacy_declarationidentity'::regclass
                AND attnum > 0 AND NOT attisdropped
                AND has_column_privilege('application_runtime', attrelid, attnum, 'UPDATE')
        )
        OR NOT EXISTS (
            SELECT FROM pg_proc WHERE oid = 'public.privacy_reduce_closed_family(uuid, uuid)'::regprocedure
                AND proowner = 'database_owner'::regrole AND prosecdef
                AND proconfig = ARRAY['search_path=pg_catalog, public']
        )
        OR NOT has_function_privilege('application_runtime', 'public.privacy_reduce_closed_family(uuid, uuid)', 'EXECUTE')
        OR has_function_privilege('backup_role', 'public.privacy_reduce_closed_family(uuid, uuid)', 'EXECUTE')
    THEN
        RAISE EXCEPTION 'Unsafe supplementary evidence privileges';
    END IF;
    IF EXISTS (
        SELECT FROM (VALUES
            ('public.privacy_delete_expired_family(uuid, uuid)'::regprocedure,
             ARRAY['search_path=pg_catalog, pg_temp']),
            ('public.retain_audit_events()'::regprocedure,
             ARRAY['search_path=pg_catalog, pg_temp'])
        ) AS required(identity, settings)
        JOIN pg_proc ON oid = identity
        WHERE proowner <> 'database_owner'::regrole OR NOT prosecdef OR proconfig IS DISTINCT FROM settings
            OR NOT has_function_privilege('application_runtime', oid, 'EXECUTE')
            OR has_function_privilege('backup_role', oid, 'EXECUTE')
            OR EXISTS (SELECT FROM aclexplode(proacl) WHERE grantee = 0 AND privilege_type = 'EXECUTE')
    ) OR NOT EXISTS (
        SELECT FROM pg_trigger WHERE tgrelid = 'public.privacy_privacysubject'::regclass
            AND tgname = 'privacy_closed_identity_retained' AND tgenabled = 'O' AND tgtype = 11
            AND tgfoid = 'public.privacy_keep_closed_subject()'::regprocedure
    ) THEN
        RAISE EXCEPTION 'Unsafe retention function privileges or closure guard';
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_proc WHERE oid = 'public.retained_audit_metadata(text, jsonb)'::regprocedure
            AND proowner = 'database_owner'::regrole AND NOT prosecdef AND proisstrict
            AND provolatile = 'i' AND proconfig = ARRAY['search_path=pg_catalog, pg_temp']
            AND has_function_privilege('application_runtime', oid, 'EXECUTE')
            AND NOT has_function_privilege('backup_role', oid, 'EXECUTE')
            AND NOT EXISTS (SELECT FROM aclexplode(proacl) WHERE grantee = 0 AND privilege_type = 'EXECUTE')
    ) THEN
        RAISE EXCEPTION 'Unsafe technical audit metadata helper';
    END IF;
    FOREACH role_name IN ARRAY ARRAY['application_runtime', 'backup_role'] LOOP
        IF NOT EXISTS (
            SELECT FROM pg_roles WHERE rolname = role_name AND rolcanlogin
            AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
        ) THEN
            RAISE EXCEPTION 'Unsafe or missing service role: %', role_name;
        END IF;
        -- These service identities require no inherited or assumable roles.
        -- Detect unexpected memberships; never remove administrator-managed grants.
        IF EXISTS (
            SELECT FROM pg_roles WHERE rolname <> role_name
            AND (pg_has_role(role_name, oid, 'MEMBER') OR pg_has_role(role_name, oid, 'SET'))
        ) THEN
            RAISE EXCEPTION 'Unexpected effective role membership: %', role_name;
        END IF;
        IF has_schema_privilege(role_name, 'public', 'CREATE')
            OR has_database_privilege(role_name, current_database(), 'CREATE') THEN
            RAISE EXCEPTION 'Service role can create application schema objects: %', role_name;
        END IF;
    END LOOP;

    -- Resolve mandatory relations explicitly so missing tables cannot pass vacuously.
    IF NOT has_table_privilege('application_runtime', 'public.django_migrations', 'SELECT')
        OR NOT has_table_privilege('application_runtime', 'public.publications_datasettyperegistry', 'SELECT')
        OR NOT has_table_privilege('application_runtime', 'public.audit_event', 'SELECT')
        OR NOT has_table_privilege('application_runtime', 'public.audit_event', 'INSERT') THEN
        RAISE EXCEPTION 'Required runtime read/append privileges missing';
    END IF;
    FOREACH role_name IN ARRAY ARRAY['INSERT', 'UPDATE', 'DELETE', 'TRUNCATE'] LOOP
        IF has_table_privilege('application_runtime', 'public.django_migrations', role_name)
            OR has_table_privilege('application_runtime', 'public.publications_datasettyperegistry', role_name) THEN
            RAISE EXCEPTION 'Runtime can mutate protected registry or migration history: %', role_name;
        END IF;
    END LOOP;
    IF has_any_column_privilege('application_runtime', 'public.django_migrations', 'INSERT,UPDATE')
        OR has_any_column_privilege('application_runtime', 'public.publications_datasettyperegistry', 'INSERT,UPDATE')
        OR has_any_column_privilege('application_runtime', 'public.audit_event', 'UPDATE')
        OR has_table_privilege('application_runtime', 'public.audit_event', 'UPDATE,DELETE,TRUNCATE') THEN
        RAISE EXCEPTION 'Runtime has effective protected-table mutation privileges';
    END IF;

    FOR relation IN
        SELECT c.oid, c.relkind, c.relname FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relowner = 'database_owner'::regrole
        AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
    LOOP
        IF relation.relkind = 'S' THEN
            IF NOT has_sequence_privilege('backup_role', relation.oid, 'SELECT')
                OR has_sequence_privilege('backup_role', relation.oid, 'USAGE,UPDATE') THEN
                RAISE EXCEPTION 'Unsafe backup sequence privileges: %', relation.relname;
            END IF;
            IF NOT has_sequence_privilege('application_runtime', relation.oid, 'USAGE') THEN
                RAISE EXCEPTION 'Runtime sequence access missing: %', relation.relname;
            END IF;
        ELSE
            IF NOT has_table_privilege('backup_role', relation.oid, 'SELECT')
                OR has_table_privilege('backup_role', relation.oid, 'INSERT,UPDATE,DELETE,TRUNCATE')
                OR has_any_column_privilege('backup_role', relation.oid, 'INSERT,UPDATE') THEN
                RAISE EXCEPTION 'Unsafe backup table privileges: %', relation.relname;
            END IF;
        END IF;
    END LOOP;
    FOREACH role_name IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE'] LOOP
        IF NOT has_table_privilege('application_runtime', 'public.organizations_department', role_name) THEN
            RAISE EXCEPTION 'Runtime ordinary application DML missing: %', role_name;
        END IF;
    END LOOP;
END $$;
