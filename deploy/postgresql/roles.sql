-- Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
-- Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
-- See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

-- Run as database_owner after every schema migration operation.
GRANT USAGE ON SCHEMA public TO application_runtime;
GRANT USAGE ON SCHEMA public TO backup_role;

-- Do not use GRANT ... ON ALL ... IN SCHEMA public here. PostGIS installs
-- extension-owned relations in public (for example spatial_ref_sys and its
-- compatibility views), which database_owner must neither own nor grant.
-- Reapply privileges only to FireDash objects owned by database_owner.
DO $$
DECLARE
    object_record record;
BEGIN
    FOR object_record IN
        SELECT namespace.nspname, relation.relname
        FROM pg_class AS relation
        JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
        JOIN pg_roles AS owner ON owner.oid = relation.relowner
        WHERE namespace.nspname = 'public'
          AND owner.rolname = 'database_owner'
          AND relation.relkind IN ('r', 'p', 'v', 'm', 'f')
    LOOP
        EXECUTE format(
            'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE %I.%I TO application_runtime',
            object_record.nspname,
            object_record.relname
        );
        EXECUTE format(
            'GRANT SELECT ON TABLE %I.%I TO backup_role',
            object_record.nspname,
            object_record.relname
        );
    END LOOP;

    FOR object_record IN
        SELECT namespace.nspname, relation.relname
        FROM pg_class AS relation
        JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
        JOIN pg_roles AS owner ON owner.oid = relation.relowner
        WHERE namespace.nspname = 'public'
          AND owner.rolname = 'database_owner'
          AND relation.relkind = 'S'
    LOOP
        EXECUTE format(
            'GRANT USAGE, SELECT ON SEQUENCE %I.%I TO application_runtime',
            object_record.nspname,
            object_record.relname
        );
        EXECUTE format(
            'REVOKE USAGE, UPDATE ON SEQUENCE %I.%I FROM backup_role',
            object_record.nspname,
            object_record.relname
        );
        EXECUTE format(
            'GRANT SELECT ON SEQUENCE %I.%I TO backup_role',
            object_record.nspname,
            object_record.relname
        );
    END LOOP;
END $$;

ALTER DEFAULT PRIVILEGES FOR ROLE database_owner IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO application_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE database_owner IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO application_runtime;

ALTER DEFAULT PRIVILEGES FOR ROLE database_owner IN SCHEMA public
    GRANT SELECT ON TABLES TO backup_role;
ALTER DEFAULT PRIVILEGES FOR ROLE database_owner IN SCHEMA public
    REVOKE USAGE, UPDATE ON SEQUENCES FROM backup_role;
ALTER DEFAULT PRIVILEGES FOR ROLE database_owner IN SCHEMA public
    GRANT SELECT ON SEQUENCES TO backup_role;

REVOKE ALL ON TABLE audit_event FROM PUBLIC;
REVOKE UPDATE, DELETE, TRUNCATE ON TABLE audit_event FROM application_runtime;
GRANT SELECT, INSERT ON TABLE audit_event TO application_runtime;

-- Authoritative departmental evidence is append-only, including after reconciliation.
REVOKE ALL ON TABLE organizations_departmentacceptance FROM PUBLIC;
REVOKE UPDATE, DELETE, TRUNCATE ON TABLE organizations_departmentacceptance FROM application_runtime;
GRANT SELECT, INSERT ON TABLE organizations_departmentacceptance TO application_runtime;

-- This table is a projection of the immutable code-level dataset registry.
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE publications_datasettyperegistry
    FROM application_runtime;
GRANT SELECT ON TABLE publications_datasettyperegistry TO application_runtime;

-- Migration history belongs to the migration identity, never the web runtime.
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE django_migrations
    FROM application_runtime;
GRANT SELECT ON TABLE django_migrations TO application_runtime;

-- Seal migration identity and origin history independently of delivery cleanup.
REVOKE ALL ON TABLE privacy_portalmigration FROM PUBLIC;
REVOKE UPDATE, DELETE, TRUNCATE ON TABLE privacy_portalmigration FROM application_runtime;
GRANT SELECT, INSERT, UPDATE (recipients) ON TABLE privacy_portalmigration TO application_runtime;

-- Consent history is append-only. A column-level privilege allows the explicit
-- parent row lock used by the consent definition version append trigger.
REVOKE ALL ON TABLE privacy_privacyportalversion, privacy_privacydeclaration,
    privacy_consentevent, privacy_consentdefinitionversion, privacy_consentdefinition FROM PUBLIC;
REVOKE UPDATE, DELETE, TRUNCATE ON TABLE privacy_privacyportalversion, privacy_privacydeclaration,
    privacy_consentevent, privacy_consentdefinitionversion, privacy_consentdefinition
    FROM application_runtime;
GRANT SELECT, INSERT ON TABLE privacy_privacyportalversion, privacy_privacydeclaration,
    privacy_consentevent, privacy_consentdefinitionversion, privacy_consentdefinition
    TO application_runtime;
GRANT UPDATE (id) ON privacy_consentdefinition TO application_runtime;


REVOKE ALL ON TABLE privacy_declarationidentity FROM PUBLIC;
REVOKE UPDATE, DELETE, TRUNCATE ON TABLE privacy_declarationidentity FROM application_runtime;
GRANT SELECT, INSERT ON TABLE privacy_declarationidentity TO application_runtime;
REVOKE ALL ON FUNCTION public.privacy_reduce_closed_family(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.privacy_reduce_closed_family(uuid, uuid) TO application_runtime;

REVOKE ALL ON FUNCTION public.privacy_delete_expired_family(uuid, uuid), public.retain_audit_events()
    FROM PUBLIC, backup_role;
GRANT EXECUTE ON FUNCTION public.privacy_delete_expired_family(uuid, uuid), public.retain_audit_events()
    TO application_runtime;

-- The allowlist helper is pure. Runtime INSERTs maintain the partial audit index.
REVOKE ALL ON FUNCTION public.retained_audit_metadata(text, jsonb) FROM PUBLIC, backup_role;
GRANT EXECUTE ON FUNCTION public.retained_audit_metadata(text, jsonb) TO application_runtime;
