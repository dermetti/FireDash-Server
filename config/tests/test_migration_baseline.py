# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Permanent beta schema and accepted Phase 1 upgrade compatibility."""

import hashlib
import importlib
import io
import json
import re
from collections.abc import Set
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import DatabaseError, connection, transaction
from django.db.migrations.exceptions import InconsistentMigrationHistory
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.operations.fields import RemoveField
from django.db.migrations.operations.models import CreateModel
from django.db.migrations.recorder import MigrationRecorder
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.privacy.management.commands.verify_firedash_recovery import verify_schema
from tools.migration_catalog import (
    catalog,
    disposable_database,
    normalized_schema_dump,
    schema_dump,
    schema_dump_available,
)


@pytest.mark.django_db(transaction=True)
def test_normalized_postgresql_schema_dumps_match():
    if not schema_dump_available():
        pytest.skip("pg_dump unavailable locally; CI uses the PostgreSQL 17 service client")
    dumps = []
    for phase_one in (True, False):
        with disposable_database() as db:
            migrate_all(db, phase_one=phase_one, historical=phase_one)
            if phase_one:
                migrate_all(db)
            dumps.append(normalized_schema_dump(schema_dump(db)))
    assert dumps[0] == dumps[1]


HISTORY_DIR = Path(__file__).resolve().parents[2] / "docs" / "migrations"
PHASE1_MAPPING = json.loads(
    (HISTORY_DIR / "beta-baseline-mapping.json").read_text(encoding="utf-8")
)
HISTORICAL_MIGRATIONS = {tuple(name.split(".", 1)) for name in PHASE1_MAPPING}
LICENSING_ACKNOWLEDGMENT_MIGRATION = (
    "organizations",
    "0010_departmentlegaldecision_decision_identity_and_more",
)
SYSTEM_PRESENTATION_MIGRATION = ("organizations", "0011_system_presentation_policy")
SYSTEM_IMPRESSUM_MIGRATION = ("organizations", "0012_system_impressum")
STATION_LIFECYCLE_MIGRATION = ("organizations", "0013_station_lifecycle")
PERSONNEL_EMAIL_MIGRATION = ("personnel", "0003_remove_person_email_verification")
REPORT_RETENTION_MIGRATION = ("report_transfer", "0004_report_deletion_lifecycle")
REPORT_SUBMISSION_TABLE = "report_transfer_reportsubmission"
REPORT_SCOPE_ID_COLUMNS = ("department_id", "recipient_id", "station_id")
REPORT_RETENTION_COLUMNS = {
    (REPORT_SUBMISSION_TABLE, "deletion_reason", "character varying(24)", True, "", None),
    *((REPORT_SUBMISSION_TABLE, name, "uuid", False, "", None) for name in REPORT_SCOPE_ID_COLUMNS),
}
REPORT_RETENTION_CONSTRAINTS = {
    (
        REPORT_SUBMISSION_TABLE,
        "report_submission_lifecycle_valid",
        "c",
        "CHECK (((((deletion_reason)::text = ''::text) AND (department_id IS NOT NULL) "
        "AND (recipient_id IS NOT NULL) AND ((state)::text = 'READY'::text) "
        "AND (station_id IS NOT NULL)) OR (((deletion_reason)::text = ANY "
        "((ARRAY['retention_expiry'::character varying, 'recipient_completed'::character varying, "
        "'legacy_expired'::character varying])::text[])) AND ((document_digest)::text = ''::text) "
        "AND (document_schema_version IS NULL) AND ((key_version)::text = ''::text) "
        "AND (recipient_id IS NULL) AND ((state)::text = 'EXPIRED'::text)) "
        "OR (((deletion_reason)::text = ''::text) AND (department_id IS NULL) "
        "AND ((document_digest)::text = ''::text) AND (document_schema_version IS NULL) "
        "AND ((key_version)::text = ''::text) AND ((payload_key)::text = ''::text) "
        "AND (recipient_id IS NULL) AND ((state)::text = 'EXPIRED'::text) "
        "AND (station_id IS NULL))))",
        False,
        False,
        True,
    )
}
REPORT_RETENTION_REMOVALS: dict[str, Set[tuple[object, ...]]] = {
    "columns": {
        (REPORT_SUBMISSION_TABLE, "first_download_at", "timestamp with time zone", False, "", None),
        *(
            (REPORT_SUBMISSION_TABLE, name, "uuid", True, "", None)
            for name in REPORT_SCOPE_ID_COLUMNS
        ),
    },
    "constraints": {
        (
            REPORT_SUBMISSION_TABLE,
            "report_submission_state_valid",
            "c",
            "CHECK (((state)::text = ANY "
            "((ARRAY['READY'::character varying, 'EXPIRED'::character varying])::text[])))",
            False,
            False,
            True,
        )
    },
}
PERSONNEL_EMAIL_FK_INDEX = "personnel_person_email_verified_by_id_0e2cf218"
PERSONNEL_EMAIL_REMOVALS: dict[str, Set[tuple[object, ...]]] = {
    "columns": {
        ("personnel_person", "email_verified_at", "timestamp with time zone", False, "", None),
        ("personnel_person", "email_verified_by_id", "uuid", False, "", None),
    },
    "constraints": {
        (
            "personnel_person",
            PERSONNEL_EMAIL_FK_INDEX + "_fk_accounts_",
            "f",
            "FOREIGN KEY (email_verified_by_id) REFERENCES accounts_user(id) "
            "DEFERRABLE INITIALLY DEFERRED",
            True,
            True,
            True,
        )
    },
    "indexes": {
        (
            "personnel_person",
            PERSONNEL_EMAIL_FK_INDEX,
            f"CREATE INDEX {PERSONNEL_EMAIL_FK_INDEX} ON public.personnel_person "
            "USING btree (email_verified_by_id)",
        )
    },
}
PRIVACY_POLICY_MIGRATION = ("privacy", "0001_initial")
PRIVACY_STATION_MIGRATION = ("organizations", "0014_consent_domain")
PRIVACY_CONSENT_MIGRATION = ("privacy", "0002_consent_domain")
PRIVACY_ENGINE_MIGRATION = ("privacy", "0003_consent_engine")
PRIVACY_IDENTITY_MIGRATION = ("privacy", "0004_operational_identity")
PRIVACY_CANONICAL_MIGRATION = ("privacy", "0005_canonical_identities")
PRIVACY_BUILDER_MIGRATION = ("privacy", "0006_portal_builder_draft")
PRIVACY_ACCESS_MIGRATION = ("privacy", "0007_invitation_access")
PRIVACY_INVITATION_INVALIDATION_MIGRATION = ("privacy", "0008_invalidate_obsolete_invitations")
PRIVACY_MEMBER_MIGRATION = ("privacy", "0009_member_confirmations")
PRIVACY_ACCESS_TABLES = (
    "privacy_privacyaccessgrant",
    "privacy_privacyaccessrequest",
    "privacy_privacyinvitation",
    "privacy_privacyportalsession",
    "privacy_privacyratebucket",
)
PRIVACY_ADMISSION_COLUMNS = {
    "privacy_privacysubject": (
        "access_changed_at",
        "access_email_digest",
        "access_revoked_at",
        "admitted_at",
        "invitation_attempted_at",
        "invitation_sent_at",
        "invitation_state",
    )
}
PERSON_IDENTITY_MIGRATION = ("personnel", "0004_operational_identity")
PHONEBOOK_IDENTITY_MIGRATION = ("reference_data", "0016_operational_identity")
OPERATIONAL_IDENTITY_MIGRATIONS = {
    PRIVACY_IDENTITY_MIGRATION,
    PERSON_IDENTITY_MIGRATION,
    PHONEBOOK_IDENTITY_MIGRATION,
}
IDENTITY_RECONCILIATION_TABLE = "privacy_identityreconciliation"
SUBJECT_DUPLICATE_REVIEW_TABLE = "privacy_subjectduplicatereview"
PORTAL_DRAFT_TABLE = "privacy_privacyportaldraft"
CANONICAL_IDENTITY_COLUMNS = {"privacy_privacysubject": ("merged_into_id",)}
IDENTITY_COLUMNS_BY_TABLE = {
    "personnel_person": ("privacy_subject_id",),
    "reference_data_phonebookentry": ("privacy_subject_id", "personal_email"),
}
PRIVACY_ENGINE_TABLES = (
    "privacy_privacyportalversion",
    "privacy_privacydeclaration",
    "privacy_consentevent",
    "privacy_effectiveconsent",
    "privacy_effectivescopeconsent",
)
PRIVACY_CONSENT_TABLES = (
    "privacy_privacysubject",
    "privacy_consentdefinition",
    "privacy_consentdefinitionversion",
)
PRIVACY_POLICY_TABLE = "privacy_privacypolicy"
PRIVACY_POLICY_SEQUENCE = f"{PRIVACY_POLICY_TABLE}_id_seq"
PRIVACY_POLICY_COLUMNS = {
    (PRIVACY_POLICY_TABLE, column, kind, True, "", None)
    for column, kind in (
        ("department_id", "uuid"),
        ("updated_by_id", "uuid"),
        ("portal_enabled", "boolean"),
        ("expect_personnel_consent", "boolean"),
        ("expect_phonebook_consent", "boolean"),
        ("expect_report_recipient_consent", "boolean"),
        ("portal_email_domains", "character varying(253)[]"),
        ("portal_url", "character varying(2048)"),
        ("created_at", "timestamp with time zone"),
        ("updated_at", "timestamp with time zone"),
    )
} | {(PRIVACY_POLICY_TABLE, "id", "bigint", True, "d", None)}
PRIVACY_POLICY_CONSTRAINTS = {
    (PRIVACY_POLICY_TABLE, name, kind, definition, False, False, True)
    for name, kind, definition in (
        ("privacy_policy_portal_disabled", "c", "CHECK ((NOT portal_enabled))"),
        (f"{PRIVACY_POLICY_TABLE}_department_id_key", "u", "UNIQUE (department_id)"),
        (f"{PRIVACY_POLICY_TABLE}_pkey", "p", "PRIMARY KEY (id)"),
    )
} | {
    (
        PRIVACY_POLICY_TABLE,
        name,
        "f",
        f"FOREIGN KEY ({column}) REFERENCES {target}(id) DEFERRABLE INITIALLY DEFERRED",
        True,
        True,
        True,
    )
    for name, column, target in (
        (
            "privacy_privacypolic_department_id_f229ed41_fk_organizat",
            "department_id",
            "organizations_department",
        ),
        (
            "privacy_privacypolic_updated_by_id_1bf8763f_fk_accounts_",
            "updated_by_id",
            "accounts_user",
        ),
    )
}
PRIVACY_POLICY_INDEXES = {
    (
        PRIVACY_POLICY_TABLE,
        name,
        f"CREATE {unique}INDEX {name} ON public.{PRIVACY_POLICY_TABLE} USING btree ({column})",
    )
    for name, unique, column in (
        (f"{PRIVACY_POLICY_TABLE}_department_id_key", "UNIQUE ", "department_id"),
        (f"{PRIVACY_POLICY_TABLE}_pkey", "UNIQUE ", "id"),
        (f"{PRIVACY_POLICY_TABLE}_updated_by_id_1bf8763f", "", "updated_by_id"),
    )
}
OFFICIAL_EMAIL_MIGRATION = ("personnel", "0005_person_official_email")
PERSONNEL_SCHEMA_MIGRATION = ("publications", "0034_personnel_schema_v2")
OLD_OFFICIAL_EMAIL = (
    "personnel_person",
    "incident_commander_email",
    "character varying(254)",
    False,
    "",
    None,
)
NEW_OFFICIAL_EMAIL = ("personnel_person", "email", "character varying(254)", False, "", None)
PRIVACY_OPERATIONAL_NEED_MIGRATION = ("privacy", "0010_no_operational_need")
PRIVACY_OPERATIONAL_NEED_TABLE = "privacy_nooperationalneed"
PRIVACY_OFFBOARDING_MIGRATIONS = {
    ("privacy", "0011_closure_and_evidence"),
    ("privacy", "0012_operational_cleanup"),
    ("personnel", "0006_remove_legacy_retention"),
}
PRIVACY_RETENTION_MIGRATION = ("privacy", "0013_closed_evidence_retention")
RECOVERY_RETENTION_MIGRATIONS = {
    ("privacy", "0014_audit_technical_metadata"),
    ("report_transfer", "0005_generation_retention_index"),
}
PERSONNEL_REMOVED_COLUMNS = {"anonymized_at", "anonymized_by_id", "departed_at", "retention_until"}
PERSONNEL_RETENTION_TABLE = "personnel_personnelretentionpolicy"

DOMAIN_MAIL = ("privacy", "0018_domain_mail")
CHANGE_MAIL = ("privacy", "0017_change_notifications")
SEPARATION = ("privacy", "0016_operational_separation")
SEPARATION_TABLE = "privacy_operationalseparation"
PORTAL_ACTIVATION = ("privacy", "0015_portal_activation")
SEPARATION_INDEXES = {
    (
        SEPARATION_TABLE,
        name,
        f"CREATE {unique}INDEX {name} ON public.{SEPARATION_TABLE} USING btree ({columns})",
    )
    for name, unique, columns in (
        (f"{SEPARATION_TABLE}_pkey", "UNIQUE ", "id"),
        ("privacy_separate_pair", "UNIQUE ", "department_id, first, second"),
        (f"{SEPARATION_TABLE}_department_id_e6b83e09", "", "department_id"),
    )
}
DISABLED_CONSTRAINT = (
    PRIVACY_POLICY_TABLE,
    "privacy_policy_portal_disabled",
    "c",
    "CHECK ((NOT portal_enabled))",
    False,
    False,
    True,
)
APPROVED_FORWARD_MIGRATIONS = {
    PORTAL_ACTIVATION,
    SEPARATION,
    CHANGE_MAIL,
    DOMAIN_MAIL,
    ("authorization", "0008_normalize_department_scope"),
    ("accounts", "0004_revoked_administrators"),
    ("accounts", "0005_release_revoked_administrator_emails"),
    ("accounts", "0003_administrator_lifecycle"),
    ("feedback", "0001_initial"),
    *RECOVERY_RETENTION_MIGRATIONS,
    PRIVACY_RETENTION_MIGRATION,
    *PRIVACY_OFFBOARDING_MIGRATIONS,
    PRIVACY_OPERATIONAL_NEED_MIGRATION,
    OFFICIAL_EMAIL_MIGRATION,
    PERSONNEL_SCHEMA_MIGRATION,
    PRIVACY_POLICY_MIGRATION,
    PRIVACY_STATION_MIGRATION,
    PRIVACY_CONSENT_MIGRATION,
    PRIVACY_ENGINE_MIGRATION,
    PRIVACY_CANONICAL_MIGRATION,
    PRIVACY_BUILDER_MIGRATION,
    PRIVACY_ACCESS_MIGRATION,
    PRIVACY_INVITATION_INVALIDATION_MIGRATION,
    PRIVACY_MEMBER_MIGRATION,
    REPORT_RETENTION_MIGRATION,
    PERSONNEL_EMAIL_MIGRATION,
    ("tablets", "0010_installation_credential_index"),
    ("tablets", "0011_installation_version_change"),
    ("organizations", "0008_infrastructure_department_association"),
    ("organizations", "0009_departmental_legal_evidence"),
    LICENSING_ACKNOWLEDGMENT_MIGRATION,
    SYSTEM_PRESENTATION_MIGRATION,
    SYSTEM_IMPRESSUM_MIGRATION,
    STATION_LIFECYCLE_MIGRATION,
} | OPERATIONAL_IDENTITY_MIGRATIONS
PRESENTATION_TABLE = "organizations_systempresentationpolicy"
PRESENTATION_COLUMNS = {
    (PRESENTATION_TABLE, "id", "smallint", True, "", None),
    (PRESENTATION_TABLE, "locale", "character varying(8)", True, "", None),
    (PRESENTATION_TABLE, "timezone", "character varying(64)", True, "", None),
}
PRESENTATION_CONSTRAINTS = {
    (
        PRESENTATION_TABLE,
        f"{PRESENTATION_TABLE}_id_check",
        "c",
        "CHECK ((id >= 0))",
        False,
        False,
        True,
    ),
    (
        PRESENTATION_TABLE,
        "one_system_presentation_policy",
        "c",
        "CHECK ((id = 1))",
        False,
        False,
        True,
    ),
    (PRESENTATION_TABLE, f"{PRESENTATION_TABLE}_pkey", "p", "PRIMARY KEY (id)", False, False, True),
}
PRESENTATION_INDEXES = {
    (
        PRESENTATION_TABLE,
        f"{PRESENTATION_TABLE}_pkey",
        f"CREATE UNIQUE INDEX {PRESENTATION_TABLE}_pkey "
        f"ON public.{PRESENTATION_TABLE} USING btree (id)",
    )
}
IMPRESSUM_TABLE = "organizations_systemimpressum"
IMPRESSUM_COLUMNS = {
    (IMPRESSUM_TABLE, name, data_type, True, "", None)
    for name, data_type in (
        ("id", "smallint"),
        ("mode", "character varying(8)"),
        ("external_url", "character varying(2048)"),
        ("content", "text"),
        ("contact_email", "character varying(254)"),
    )
}
IMPRESSUM_CONSTRAINTS = {
    (IMPRESSUM_TABLE, name, kind, definition, False, False, True)
    for name, kind, definition in (
        (f"{IMPRESSUM_TABLE}_id_check", "c", "CHECK ((id >= 0))"),
        ("one_system_impressum", "c", "CHECK ((id = 1))"),
        (f"{IMPRESSUM_TABLE}_pkey", "p", "PRIMARY KEY (id)"),
    )
}
IMPRESSUM_INDEXES = {
    (
        IMPRESSUM_TABLE,
        f"{IMPRESSUM_TABLE}_pkey",
        f"CREATE UNIQUE INDEX {IMPRESSUM_TABLE}_pkey ON public.{IMPRESSUM_TABLE} USING btree (id)",
    )
}
STATION_TABLE = "organizations_station"
STATION_LIFECYCLE_COLUMNS = {
    (STATION_TABLE, "retired_at", "timestamp with time zone", False, "", None),
}
STATION_LIFECYCLE_CONSTRAINTS = {
    (
        STATION_TABLE,
        "station_retired_requires_inactive",
        "c",
        "CHECK (((retired_at IS NULL) OR (NOT active)))",
        False,
        False,
        True,
    ),
}
ASSOCIATION_TABLE = "organizations_infrastructuredepartmentassociation"
# Exact PostgreSQL catalog additions, reviewed independently of the live model.
ASSOCIATION_COLUMNS = {
    (ASSOCIATION_TABLE, "confirmed_acceptance_id", "uuid", False, "", None),
    (ASSOCIATION_TABLE, "department_id", "uuid", False, "", None),
    (ASSOCIATION_TABLE, "id", "smallint", True, "", None),
}
LEGAL_DECISION_TABLE = "organizations_departmentlegaldecision"
# The empty identity backfills existing rows. PostgreSQL retains no column defaults.
LEGAL_DECISION_COLUMNS = {
    (LEGAL_DECISION_TABLE, "decision_identity", "character varying(64)", True, "", None),
    (
        LEGAL_DECISION_TABLE,
        "licensing_acknowledged_at",
        "timestamp with time zone",
        False,
        "",
        None,
    ),
    (LEGAL_DECISION_TABLE, "licensing_identity", "jsonb", False, "", None),
}
ASSOCIATION_CONSTRAINTS = {
    (ASSOCIATION_TABLE, name, kind, definition, deferred, deferred, True)
    for name, kind, definition, deferred in (
        (
            "infrastructure_acceptance_requires_department",
            "c",
            "CHECK (((department_id IS NOT NULL) OR (confirmed_acceptance_id IS NULL)))",
            False,
        ),
        ("one_infrastructure_department", "c", "CHECK ((id = 1))", False),
        (
            "organizations_infras_department_id_630c628f_fk_organizat",
            "f",
            "FOREIGN KEY (department_id) REFERENCES organizations_department(id) "
            "DEFERRABLE INITIALLY DEFERRED",
            True,
        ),
        (
            "organizations_infrastructuredepartmentassocia_department_id_key",
            "u",
            "UNIQUE (department_id)",
            False,
        ),
        (f"{ASSOCIATION_TABLE}_id_check", "c", "CHECK ((id >= 0))", False),
        (f"{ASSOCIATION_TABLE}_pkey", "p", "PRIMARY KEY (id)", False),
    )
}
ASSOCIATION_INDEXES = {
    (
        ASSOCIATION_TABLE,
        name,
        f"CREATE UNIQUE INDEX {name} ON public.{ASSOCIATION_TABLE} USING btree ({column})",
    )
    for name, column in (
        ("organizations_infrastructuredepartmentassocia_department_id_key", "department_id"),
        (f"{ASSOCIATION_TABLE}_pkey", "id"),
    )
}
TABLET_INDEXES = {
    (
        "tablets_appinstallation",
        "tablets_appinstallation_credential_hash_c0a9352e",
        "CREATE INDEX tablets_appinstallation_credential_hash_c0a9352e "
        "ON public.tablets_appinstallation USING btree (credential_hash)",
    ),
    (
        "tablets_appinstallation",
        "tablets_appinstallation_credential_hash_c0a9352e_like",
        "CREATE INDEX tablets_appinstallation_credential_hash_c0a9352e_like "
        "ON public.tablets_appinstallation USING btree (credential_hash varchar_pattern_ops)",
    ),
}


def historical_targets(loader):
    # Pin the accepted schema independently of later approved graph leaves.
    return [
        key
        for key in HISTORICAL_MIGRATIONS
        if not any(
            child.key in HISTORICAL_MIGRATIONS for child in loader.graph.node_map[key].children
        )
    ] + [
        key
        for key in loader.graph.leaf_nodes()
        if key[0] not in {k[0] for k in HISTORICAL_MIGRATIONS}
        and key not in APPROVED_FORWARD_MIGRATIONS
    ]


def assert_only_approved_forward_changes(before, after, *, pg_version):
    department_owner, department_acl = next(
        (owner, acl)
        for name, kind, owner, acl in before["ownership"]
        if name == "organizations_department" and kind == "r"
    )
    additions: dict[str, Set[tuple[object, ...]]] = {
        "columns": ASSOCIATION_COLUMNS
        | LEGAL_DECISION_COLUMNS
        | PRESENTATION_COLUMNS
        | IMPRESSUM_COLUMNS
        | STATION_LIFECYCLE_COLUMNS
        | REPORT_RETENTION_COLUMNS
        | PRIVACY_POLICY_COLUMNS
        | {
            (
                "authorization_stationadminassignment",
                "revocation_reason",
                "character varying(40)",
                True,
                "",
                None,
            ),
            NEW_OFFICIAL_EMAIL,
            ("accounts_user", "security_version", "bigint", True, "", None),
            ("accounts_user", "suspended_at", "timestamp with time zone", False, "", None),
            ("accounts_user", "offboarded_at", "timestamp with time zone", False, "", None),
        },
        "constraints": ASSOCIATION_CONSTRAINTS
        | PRESENTATION_CONSTRAINTS
        | IMPRESSUM_CONSTRAINTS
        | STATION_LIFECYCLE_CONSTRAINTS
        | REPORT_RETENTION_CONSTRAINTS
        | PRIVACY_POLICY_CONSTRAINTS,
        "indexes": TABLET_INDEXES
        | ASSOCIATION_INDEXES
        | PRESENTATION_INDEXES
        | IMPRESSUM_INDEXES
        | PRIVACY_POLICY_INDEXES,
        "ownership": {
            (table, "r", department_owner, department_acl)
            for table in (
                ASSOCIATION_TABLE,
                PRESENTATION_TABLE,
                IMPRESSUM_TABLE,
                PRIVACY_POLICY_TABLE,
            )
        }
        | {(PRIVACY_POLICY_SEQUENCE, "S", department_owner, None)},
    }
    departmental = departmental_forward_additions(department_owner, pg_version=pg_version)
    for contract in (
        departmental,
        forward_contract("feedback-forward-contract.json", department_owner),
        forward_contract("tablet-version-forward-contract.json", department_owner),
        forward_contract("privacy-change-forward-contract.json", department_owner),
        privacy_consent_forward_additions(department_owner),
        privacy_engine_forward_additions(department_owner, pg_version=pg_version),
        privacy_identity_forward_additions(department_owner),
        privacy_builder_forward_additions(department_owner),
        privacy_operational_need_forward_additions(department_owner),
    ):
        for category, rows in contract.items():
            additions[category] = additions.get(category, set()) | rows
    additions["ownership"] -= {
        (table, "r", department_owner, None)
        for table in ("privacy_consentdefinition", "privacy_consentdefinitionversion")
    }
    canonical = privacy_canonical_forward_contract(department_owner)
    for category, removed in canonical["removals"].items():
        assert removed <= additions[category]
        additions[category] -= removed
    for category, rows in canonical["additions"].items():
        additions[category] |= rows
    access = privacy_access_forward_contract(department_owner)
    for category, rows in access["additions"].items():
        additions[category] |= rows
    for category, rows in access["removals"].items():
        additions[category] -= rows
    for category, rows in privacy_invitation_invalidation_forward_additions(
        department_owner
    ).items():
        additions[category] |= rows
    member = privacy_member_forward_contract(department_owner)
    for category, rows in member["additions"].items():
        additions[category] |= rows
    for category, rows in member["removals"].items():
        assert rows <= additions[category]
        additions[category] -= rows
    offboarding = privacy_offboarding_forward_contract(department_owner, pg_version=pg_version)
    legacy_removed = {}
    for category, rows in offboarding["removals"].items():
        added = additions.get(category, set())
        legacy_removed[category] = rows - added
        additions[category] = added - rows
    for category, rows in offboarding["additions"].items():
        additions[category] = additions.get(category, set()) | rows
    for contract in (
        privacy_retention_forward_contract(department_owner),
        recovery_retention_forward_contract(department_owner),
    ):
        for category, rows in contract["removals"].items():
            added = additions.get(category, set())
            legacy_removed[category] = legacy_removed.get(category, set()) | (rows - added)
            additions[category] = added - rows
        for category, rows in contract["additions"].items():
            additions[category] = additions.get(category, set()) | rows
    table = SEPARATION_TABLE
    pk = f"{table}_pkey"
    additions["ownership"] |= {(table, "r", department_owner, None)}
    additions["columns"] |= set(
        (table, column, kind, True, "", None)
        for column, kind in (
            ("id", "uuid"),
            ("department_id", "uuid"),
            ("first", "character varying(46)"),
            ("second", "character varying(46)"),
            ("fingerprint", "character varying(64)"),
        )
    )
    additions["constraints"] |= {
        (table, pk, "p", "PRIMARY KEY (id)", False, False, True),
        (
            table,
            "privacy_separate_pair",
            "u",
            "UNIQUE (department_id, first, second)",
            False,
            False,
            True,
        ),
        (
            table,
            "privacy_operationals_department_id_e6b83e09_fk_organizat",
            "f",
            "FOREIGN KEY (department_id) REFERENCES organizations_department(id) "
            "DEFERRABLE INITIALLY DEFERRED",
            True,
            True,
            True,
        ),
    }
    additions["indexes"] |= SEPARATION_INDEXES
    assert DISABLED_CONSTRAINT in additions["constraints"]
    additions["constraints"] -= {DISABLED_CONSTRAINT}
    provenance = (
        "authorization_stationadminassignment",
        "station_assignment_lifecycle_provenance",
        "c",
    )
    additions["constraints"] |= {
        (
            *provenance,
            "CHECK (((((revocation_reason)::text = ''::text) AND (revoked_at IS NULL) AND "
            "(revoked_by_id IS NULL) AND ((status)::text"
            " = ANY ((ARRAY['ACTIVE'::character varying, "
            "'SUSPENDED'::character varying])::text[])))"
            " OR (((revocation_reason)::text = ''::text) "
            "AND (revoked_at IS NOT NULL) AND (revoked_by_id IS NOT NULL) AND ((status)::text = "
            "'REVOKED'::text)) OR (((revocation_reason)::text"
            " = 'legacy_redundant_department_scope'::text) "
            "AND (revoked_at IS NOT NULL) AND (revoked_by_id"
            " IS NULL) AND ((status)::text = 'REVOKED'::text))))",
            False,
            False,
            True,
        )
    }
    legacy_removed["constraints"].add(
        (
            *provenance,
            "CHECK ((((revoked_at IS NULL) AND (revoked_by_id IS NULL) AND ((status)::text = ANY "
            "((ARRAY['ACTIVE'::character varying, 'SUSPENDED'::character varying])::text[]))) OR "
            "((revoked_at IS NOT NULL) AND (revoked_by_id"
            " IS NOT NULL) AND ((status)::text = 'REVOKED'::text))))",
            False,
            False,
            True,
        )
    )
    assert after.keys() == before.keys()
    for category, previous in before.items():
        expected = additions.get(category, set())
        assert set(after[category]) - set(previous) == expected, category
        removed = PERSONNEL_EMAIL_REMOVALS.get(category, set()) | REPORT_RETENTION_REMOVALS.get(
            category, set()
        )
        if category == "columns":
            removed = removed | {OLD_OFFICIAL_EMAIL}
        removed |= legacy_removed.get(category, set())
        assert set(previous) - set(after[category]) == removed, category
        assert [row for row in after[category] if row not in expected] == [
            row for row in previous if row not in removed
        ], category


def forward_contract(filename, owner):
    contract = json.loads((HISTORY_DIR / filename).read_text(encoding="utf-8"))
    return contract_rows(contract, owner)


def contract_rows(contract, owner):
    return {
        category: {
            tuple(cell.replace("$OWNER", owner) if isinstance(cell, str) else cell for cell in row)
            for row in rows
        }
        for category, rows in contract.items()
    }


def privacy_retention_forward_contract(owner):
    document = json.loads(
        (HISTORY_DIR / "privacy-retention-forward-contract.json").read_text(encoding="utf-8")
    )
    return {key: contract_rows(rows, owner) for key, rows in document.items()}


def recovery_retention_forward_contract(owner):
    document = json.loads(
        (HISTORY_DIR / "recovery-retention-forward-contract.json").read_text(encoding="utf-8")
    )
    return {key: contract_rows(rows, owner) for key, rows in document.items()}


def privacy_offboarding_forward_contract(owner, *, pg_version=170000):
    document = json.loads(
        (HISTORY_DIR / "privacy-offboarding-forward-contract.json").read_text(encoding="utf-8")
    )
    contract = {key: contract_rows(rows, owner) for key, rows in document.items()}
    if pg_version < 170000:
        acl = f"{{{owner}=arwdDxtm/{owner},application_runtime=ar/{owner}}}"
        contract["additions"]["ownership"] = {
            (name, kind, role, access.replace("arwdDxtm/", "arwdDxt/") if access == acl else access)
            for name, kind, role, access in contract["additions"]["ownership"]
        }
    return contract


def privacy_operational_need_forward_additions(owner):
    return forward_contract("privacy-operational-need-forward-contract.json", owner)


def privacy_consent_forward_additions(owner):
    return forward_contract("privacy-consent-domain-forward-contract.json", owner)


def privacy_engine_forward_additions(owner, *, pg_version=160000):
    return owner_maintenance_acl(
        forward_contract("privacy-consent-engine-forward-contract.json", owner), owner, pg_version
    )


def privacy_identity_forward_additions(owner):
    return forward_contract("privacy-operational-identity-forward-contract.json", owner)


def privacy_builder_forward_additions(owner):
    return forward_contract("privacy-portal-draft-forward-contract.json", owner)


def privacy_access_forward_contract(owner):
    document = json.loads(
        (HISTORY_DIR / "privacy-invitation-access-forward-contract.json").read_text(
            encoding="utf-8"
        )
    )
    return {key: contract_rows(rows, owner) for key, rows in document.items()}


def privacy_invitation_invalidation_forward_additions(owner):
    return forward_contract("privacy-invitation-invalidation-forward-contract.json", owner)


def privacy_member_forward_contract(owner):
    document = json.loads(
        (HISTORY_DIR / "privacy-member-forward-contract.json").read_text(encoding="utf-8")
    )
    return {key: contract_rows(rows, owner) for key, rows in document.items()}


def privacy_canonical_forward_contract(owner):
    contract = json.loads(
        (HISTORY_DIR / "privacy-canonical-identities-forward-contract.json").read_text(
            encoding="utf-8"
        )
    )
    return {change: contract_rows(rows, owner) for change, rows in contract.items()}


def departmental_forward_additions(owner, *, pg_version=160000):
    return owner_maintenance_acl(
        forward_contract("departmental-evidence-forward-contract.json", owner), owner, pg_version
    )


def owner_maintenance_acl(additions, owner, pg_version):
    if pg_version >= 170000:
        # PostgreSQL 17 adds owner MAINTAIN to ALL. Permit precisely that owner
        # privilege on this new table, never any extra application-runtime grant.
        old_acl = f"{{{owner}=arwdDxt/{owner},application_runtime=ar/{owner}}}"
        new_acl = f"{{{owner}=arwdDxtm/{owner},application_runtime=ar/{owner}}}"
        additions["ownership"] = {
            (name, kind, role, new_acl if acl == old_acl else acl)
            for name, kind, role, acl in additions["ownership"]
        }
    return additions


def test_pg17_forward_acl_is_exact_owner_only():
    old = departmental_forward_additions("synthetic_owner", pg_version=160000)
    new = departmental_forward_additions("synthetic_owner", pg_version=170000)
    for category in old:
        if category != "ownership":
            assert old[category] == new[category]
    base = ("organizations_departmentacceptance", "r", "synthetic_owner")
    assert new["ownership"] - old["ownership"] == {
        (*base, "{synthetic_owner=arwdDxtm/synthetic_owner,application_runtime=ar/synthetic_owner}")
    }
    assert old["ownership"] - new["ownership"] == {
        (*base, "{synthetic_owner=arwdDxt/synthetic_owner,application_runtime=ar/synthetic_owner}")
    }
    assert len(old["ownership"]) == len(new["ownership"]) == 3


def assert_unassigned_upgrade_fingerprints(db, before):
    new_columns = IDENTITY_COLUMNS_BY_TABLE | CANONICAL_IDENTITY_COLUMNS
    assert_null_identity_columns(db, new_columns)
    with db.cursor() as cursor:
        cursor.execute("SELECT security_version,suspended_at,offboarded_at FROM accounts_user")
        assert cursor.fetchall() == [(0, None, None)]
    new_columns["accounts_user"] = ("security_version", "suspended_at", "offboarded_at")
    after = business_fingerprints(db, omit_columns=new_columns, compare_pre_official_email=True)
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT current_schema_version, supported_schema_versions::text "
            "FROM publications_datasettyperegistry WHERE code = 'station_personnel'"
        )
        assert cursor.fetchone() == (2, "[1, 2]")
    assert ASSOCIATION_TABLE not in before
    # No association row means neither a designated department nor inferred acceptance.
    assert after.pop(ASSOCIATION_TABLE) == (0, None)
    assert PRESENTATION_TABLE not in before
    assert after.pop(PRESENTATION_TABLE) == (0, None)
    assert IMPRESSUM_TABLE not in before
    assert after.pop(IMPRESSUM_TABLE) == (0, None)
    for table in (
        "organizations_departmentacceptance",
        "organizations_departmentagreementreview",
        "organizations_departmentlegaldecision",
    ):
        assert table not in before
        assert after.pop(table) == (0, None)
    for table in (
        "tablets_installationversionchange",
        "feedback_feedbackticket",
        "feedback_feedbackpolicy",
        "feedback_feedbackpayload",
        "feedback_feedbackreplay",
        "feedback_feedbacknotification",
        PRIVACY_POLICY_TABLE,
        *PRIVACY_CONSENT_TABLES,
        *PRIVACY_ENGINE_TABLES,
        IDENTITY_RECONCILIATION_TABLE,
        SUBJECT_DUPLICATE_REVIEW_TABLE,
        SEPARATION_TABLE,
        PORTAL_DRAFT_TABLE,
        *PRIVACY_ACCESS_TABLES,
        "privacy_privacyconfirmation",
        "privacy_privacychangenotification",
        "privacy_portalmigration",
        PRIVACY_OPERATIONAL_NEED_TABLE,
    ):
        assert table not in before
        assert after.pop(table) == (0, None)
    for table in ("privacy_declarationidentity", "privacy_operationalcleanup"):
        assert table not in before
        assert after.pop(table) == (0, None)
    assert PERSONNEL_RETENTION_TABLE not in after
    assert before[PERSONNEL_RETENTION_TABLE] == (0, None)
    before = {key: value for key, value in before.items() if key != PERSONNEL_RETENTION_TABLE}
    assert after == before


def index_ownership(db):
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT c.relname, pg_get_userbyid(c.relowner), c.relacl::text "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind='i' "
            "AND c.relname NOT LIKE 'django_migrations%' ORDER BY c.relname"
        )
        return {name: (owner, acl) for name, owner, acl in cursor.fetchall()}


def recorder_rows(db):
    return list(
        MigrationRecorder(db)
        .migration_qs.order_by("id")
        .values_list("id", "app", "name", "applied")
    )


class AcceptedPhaseOneLoader(MigrationLoader):
    """Reconstruct accepted replacement metadata for simulation only.

    Source hashes pin every operation, initializer and dependency to the accepted
    release. Django itself creates all recorder entries through normal migrate.
    No historical migration modules or manual recorder writes are needed.
    """

    def load_disk(self):
        super().load_disk()
        for key, migration in list(self.disk_migrations.items()):
            names = PHASE1_MAPPING.get(".".join(key))
            if names is not None:
                accepted_class = type(
                    "AcceptedPhaseOneMigration",
                    (migration.__class__,),
                    {"replaces": [tuple(name.split(".", 1)) for name in names]},
                )
                self.disk_migrations[key] = accepted_class(migration.name, migration.app_label)


def phase_one_executor(db):
    executor = MigrationExecutor(db)
    executor.loader = AcceptedPhaseOneLoader(db)
    return executor


def migrate_all(db, *, phase_one=False, historical=False):
    executor = phase_one_executor(db) if phase_one else MigrationExecutor(db)
    targets = (
        historical_targets(executor.loader) if historical else executor.loader.graph.leaf_nodes()
    )
    return executor.migrate(targets)


def _related_models(state):
    # As in Django's migrate command, resolve delayed relations before assigning
    # historical instances across models. Both sides must use the same classes.
    state.clear_delayed_apps_cache()
    return state.apps


def assert_seeds(state):
    from apps.publications.registry import DATASET_REGISTRY

    rows = state.get_model("publications", "DatasetTypeRegistry").objects
    assert rows.count() == len(DATASET_REGISTRY) - 1
    for definition in DATASET_REGISTRY.values():
        if definition.code == "test_system_dataset":
            continue
        row = rows.get(code=definition.code)
        assert (
            row.scope,
            row.current_schema_version,
            row.supported_schema_versions,
            row.required,
            row.feature_code,
        ) == (
            definition.scope,
            1 if definition.code == "station_personnel" else definition.current_schema_version,
            [1]
            if definition.code == "station_personnel"
            else list(definition.supported_schema_versions),
            definition.required,
            definition.feature_code,
        )
    scope = state.get_model("publications", "DatasetScopeState").objects.get(
        dataset_type_code="dangerous_goods"
    )
    assert (scope.scope_type, scope.department_id, scope.station_id) == ("SYSTEM", None, None)
    mail = state.get_model("outbound_mail", "SystemMailConfiguration").objects.get(singleton=True)
    assert mail.delivery_mode == "DISABLED"
    rescue = state.get_model("authorization", "VehicleRescueGuidesConfiguration").objects.get(
        singleton=True
    )
    assert (rescue.provider, rescue.mode, rescue.web_url) == (
        "euro_rescue",
        "web",
        "https://rescue.euroncap.com/",
    )


def make_records(state):
    get = state.get_model
    user = get("accounts", "User").objects.create(
        email="baseline@example.test", display_name="Test"
    )
    department = get("organizations", "Department").objects.create(
        name="Preserved", short_code="BETA", created_by_id=user.pk
    )
    tablet = get("tablets", "Tablet").objects.create(
        department_id=department.pk, display_name="Preserved tablet"
    )
    now = timezone.now()
    get("tablets", "AppInstallation").objects.create(
        tablet_id=tablet.pk,
        installation_uuid=uuid4(),
        credential_hash="a" * 64,
        app_version="1.0.0",
        adopted_app_version="1.0.0",
        app_version_seen_at=now,
        hpke_public_key=b"synthetic-public-key",
        hpke_ciphersuite="synthetic-suite",
        hpke_key_fingerprint="b" * 64,
        hpke_key_verified_at=now,
        adopted_at=now,
        authorization_valid_until=now,
    )
    get("file_library", "DepartmentQuotaPolicy").objects.create(
        department_id=department.pk, department_files_bytes=123456789, station_files_bytes=987654321
    )
    scope = get("publications", "DatasetScopeState").objects.create(
        scope_type="DEPARTMENT",
        department_id=department.pk,
        dataset_type_code="department_hydrants",
    )
    publication = get("publications", "DatasetPublication").objects.create(
        scope_state_id=scope.pk,
        scope_type="DEPARTMENT",
        department_id=department.pk,
        dataset_type_code="department_hydrants",
        version_number=1,
        schema_version=1,
        source_revision=0,
        status="STAGED",
        artifact_kek_version="preserved-test-selector",
        artifact_signing_key_version="preserved-test-signing-selector",
    )
    get("audit", "AuditEvent").objects.create(
        actor_user_id=user.pk,
        department_id=department.pk,
        action="baseline.fixture",
        target_type="dataset_publication",
        target_uuid=publication.pk,
        request_id=uuid4(),
    )
    get("publications", "DocumentArtifactCleanup").objects.create(
        artifact_id=uuid4(), artifact_path="test/preserved-cleanup.bin"
    )
    # Deliberately retain an operator value that differs from the default seed.
    get("authorization", "VehicleRescueGuidesConfiguration").objects.update(
        web_url="https://rescue.euroncap.com/operator-setting"
    )
    get("outbound_mail", "SystemMailConfiguration").objects.update(smtp_host="operator.invalid")
    return user, department, publication


def assert_null_identity_columns(db, columns_by_table):
    with db.cursor() as cursor:
        for table, columns in columns_by_table.items():
            predicate = " OR ".join(
                f"{db.ops.quote_name(column)} IS NOT NULL" for column in columns
            )
            cursor.execute(f"SELECT count(*) FROM {db.ops.quote_name(table)} WHERE {predicate}")
            assert cursor.fetchone() == (0,)


def business_fingerprints(db, *, omit_columns=None, compare_pre_official_email=False):
    """Compare complete synthetic records without emitting their contents."""
    result = {}
    tables = db.introspection.table_names()
    with db.cursor() as cursor:
        for table in tables:
            if table == "django_migrations" or table == "reference_data_hydrantimportpreview":
                continue
            columns = omit_columns.get(table) if omit_columns else None
            row_text = "row_to_json(t)::text"
            if columns:
                # Project the original fields in physical column order so the old
                # and new row hashes cover exactly the same data and serialization.
                cursor.execute(
                    "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass "
                    "AND attnum > 0 AND NOT attisdropped AND NOT (attname = ANY(%s)) "
                    "ORDER BY attnum",
                    [table, list(columns)],
                )
                projection = ", ".join(
                    "email AS incident_commander_email"
                    if compare_pre_official_email
                    and table == "personnel_person"
                    and name == "email"
                    else db.ops.quote_name(name)
                    for (name,) in cursor.fetchall()
                )
                source = f"(SELECT {projection} FROM {db.ops.quote_name(table)})"
            else:
                source = db.ops.quote_name(table)
            if compare_pre_official_email and table == "publications_datasettyperegistry":
                # Normalize the single explicitly changed seed to compare all other values.
                source = """(SELECT code, scope,
                    CASE WHEN code = 'station_personnel' THEN 1 ELSE current_schema_version END
                        AS current_schema_version,
                    CASE WHEN code = 'station_personnel' THEN '[1]'::jsonb
                         ELSE supported_schema_versions END AS supported_schema_versions,
                    required, feature_code FROM publications_datasettyperegistry)"""
            cursor.execute(
                f"SELECT count(*), md5(string_agg({row_text}, '' ORDER BY {row_text})) "
                f"FROM {source} t"
            )
            result[table] = cursor.fetchone()
    return result


def test_permanent_graph_and_accepted_source_are_unchanged():
    loader = MigrationLoader(None)
    loader.graph.ensure_not_cyclic()
    assert not loader.replacements
    app_labels = {
        config.label for config in apps.get_app_configs() if config.name.startswith("apps.")
    }
    own = {key for key in loader.disk_migrations if key[0] in app_labels}
    assert own == HISTORICAL_MIGRATIONS | APPROVED_FORWARD_MIGRATIONS
    assert len(HISTORICAL_MIGRATIONS) == 16
    assert loader.disk_migrations[
        ("tablets", "0010_installation_credential_index")
    ].dependencies == [("tablets", "0003_squashed_0009_beta")]
    assert loader.disk_migrations[("tablets", "0011_installation_version_change")].dependencies == [
        ("tablets", "0010_installation_credential_index")
    ]
    association = loader.disk_migrations[
        ("organizations", "0008_infrastructure_department_association")
    ]
    assert association.dependencies == [("organizations", "0001_squashed_0007_beta")]
    # PROTECT is an ORM policy; PostgreSQL's FK must also remain non-cascading.
    from django.db.models import PROTECT

    assert len(association.operations) == 1
    assert isinstance(association.operations[0], CreateModel)
    assert association.operations[0].name == "InfrastructureDepartmentAssociation"
    fields = dict(association.operations[0].fields)
    assert fields["department"].remote_field is not None
    assert fields["department"].remote_field.on_delete is PROTECT
    assert fields["department"].unique and fields["department"].null
    assert fields["id"].primary_key and fields["id"].default == 1
    assert loader.disk_migrations[
        ("organizations", "0009_departmental_legal_evidence")
    ].dependencies == [("organizations", "0008_infrastructure_department_association")]
    presentation = loader.disk_migrations[SYSTEM_PRESENTATION_MIGRATION]
    assert presentation.dependencies == [LICENSING_ACKNOWLEDGMENT_MIGRATION]
    assert len(presentation.operations) == 1
    assert isinstance(presentation.operations[0], CreateModel)
    assert presentation.operations[0].name == "SystemPresentationPolicy"
    impressum = loader.disk_migrations[SYSTEM_IMPRESSUM_MIGRATION]
    assert impressum.dependencies == [SYSTEM_PRESENTATION_MIGRATION]
    assert len(impressum.operations) == 1
    assert isinstance(impressum.operations[0], CreateModel)
    assert impressum.operations[0].name == "SystemImpressum"
    lifecycle = loader.disk_migrations[STATION_LIFECYCLE_MIGRATION]
    assert lifecycle.dependencies == [SYSTEM_IMPRESSUM_MIGRATION]
    assert loader.disk_migrations[PRIVACY_STATION_MIGRATION].dependencies == [
        STATION_LIFECYCLE_MIGRATION
    ]
    assert {PRIVACY_POLICY_MIGRATION, PRIVACY_STATION_MIGRATION} <= set(
        loader.disk_migrations[PRIVACY_CONSENT_MIGRATION].dependencies
    )
    assert (
        PRIVACY_CONSENT_MIGRATION in loader.disk_migrations[PRIVACY_ENGINE_MIGRATION].dependencies
    )
    personnel_email = loader.disk_migrations[PERSONNEL_EMAIL_MIGRATION]
    assert personnel_email.dependencies == [("personnel", "0001_squashed_0002_beta")]
    assert len(personnel_email.operations) == 2
    for operation, name in zip(
        personnel_email.operations, ("email_verified_at", "email_verified_by"), strict=True
    ):
        assert isinstance(operation, RemoveField)
        assert (operation.model_name, operation.name) == ("person", name)
    report_retention = loader.disk_migrations[REPORT_RETENTION_MIGRATION]
    assert report_retention.dependencies == [("report_transfer", "0001_squashed_0003_beta")]
    assert not all(operation.reversible for operation in report_retention.operations)
    hashes = json.loads((HISTORY_DIR / "beta-phase1-source-hashes.json").read_text())
    assert set(hashes) == set(PHASE1_MAPPING)
    for app, name in HISTORICAL_MIGRATIONS:
        path = HISTORY_DIR.parents[1] / "apps" / app / "migrations" / f"{name}.py"
        source = path.read_text(encoding="utf-8")
        assert hashlib.sha256(source.encode()).hexdigest() == hashes[f"{app}.{name}"]
        assert "replaces =" not in source
    files = list((HISTORY_DIR.parents[1] / "apps").glob("*/migrations/[0-9]*.py"))
    assert {(path.parent.parent.name, path.stem) for path in files} == own
    root = loader.graph.root_nodes("accounts")
    assert root == [("accounts", "0001_squashed_0002_beta")]
    assert any(
        op.__class__.__name__ == "CreateModel" and op.name == "User"
        for op in loader.graph.nodes[root[0]].operations
    )


@pytest.mark.django_db(transaction=True)
def test_fresh_baseline_matches_accepted_phase_one_schema():
    with disposable_database() as db:
        state = migrate_all(db, phase_one=True, historical=True).apps
        assert_seeds(state)
        reference = catalog(db)
    with disposable_database() as db:
        state = migrate_all(db, historical=True).apps
        assert_seeds(state)
        fresh = catalog(db)
        assert fresh == reference
        evidence = json.loads((HISTORY_DIR / "beta-postgresql16-reference.json").read_text())
        assert {key: len(rows) for key, rows in fresh.items()} == evidence["catalog_counts"]
        state = migrate_all(db).apps
        current = catalog(db)
        assert_only_approved_forward_changes(fresh, current, pg_version=db.pg_version)
        columns_by_table: dict[str, set[str]] = {}
        for table, column, *_ in current["columns"]:
            columns_by_table.setdefault(table, set()).add(column)
        tables = set(db.introspection.table_names())
        assert "reference_data_hydrantimportpreview" not in tables
        assert not any("fireplan" in t for t in tables if t.startswith("publications_"))
        assert {
            "file_library_capacityreview",
            "file_library_storageimpact",
            "outbound_mail_tabletreportdeliveryrequest",
        } <= tables
        for model in state.get_models():
            if model._meta.managed and not model._meta.proxy:
                assert model._meta.db_table in tables
                columns = columns_by_table[model._meta.db_table]
                assert {field.column for field in model._meta.local_fields} <= columns
        call_command("makemigrations", check=True, dry_run=True, stdout=io.StringIO())
        call_command("migrate", check_unapplied=True, verbosity=0)
        executor = MigrationExecutor(db)
        assert not executor.migration_plan(executor.loader.graph.leaf_nodes())
        recorded = MigrationRecorder(db).applied_migrations()
        assert {tuple(name.split(".", 1)) for name in PHASE1_MAPPING} <= recorded.keys()
        originals = {
            tuple(name.split(".", 1)) for names in PHASE1_MAPPING.values() for name in names
        }
        assert not originals.intersection(recorded)
        verify_schema()
        # Independent evidence from the original-history reference pins security SQL.
        assert [
            (name, args, hashlib.sha256(definition.encode()).hexdigest())
            for name, args, definition, *_ in fresh["functions"]
        ] == [
            (row["name"], row["arguments"], row["definition_sha256"])
            for row in evidence["functions"]
        ]


@pytest.mark.django_db
def test_recovery_schema_rejects_unknown_migration():
    MigrationRecorder(connection).record_applied("accounts", "9999_unknown")
    with pytest.raises(ValueError, match="Database migrations do not match this release"):
        verify_schema()


@pytest.mark.django_db
def test_recovery_schema_rejects_historical_migration_without_baseline():
    recorder = MigrationRecorder(connection)
    # Leave only the original in the recorder so consistency does not mask the
    # missing baseline check.
    recorder.migration_qs.all().delete()
    original_labels = next(iter(PHASE1_MAPPING.values()))
    recorder.record_applied(*original_labels[0].split(".", 1))
    with pytest.raises(
        ValueError, match="Historical migration is missing its applied beta baseline"
    ):
        verify_schema()


@pytest.mark.django_db
def test_recovery_schema_rejects_pending_migration():
    graph = MigrationLoader(connection).graph
    leaf = next(key for key in graph.leaf_nodes() if not graph.node_map[key].children)
    MigrationRecorder(connection).record_unapplied(*leaf)
    with pytest.raises(ValueError, match="Database migrations do not match this release"):
        verify_schema()


@pytest.mark.django_db
def test_recovery_schema_rejects_inconsistent_history():
    MigrationRecorder(connection).record_unapplied(*PRIVACY_RETENTION_MIGRATION)
    with pytest.raises(InconsistentMigrationHistory):
        verify_schema()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("content", "error"),
    [
        (None, FileNotFoundError),
        ("{", ValueError),
        ("{}", ValueError),
        ('{"accounts.9999_unknown": ["accounts.0001_initial"]}', ValueError),
        ('{"accounts.0001_squashed_0002_beta": ["organizations.0001_initial"]}', ValueError),
    ],
)
def test_recovery_schema_rejects_missing_or_invalid_mapping(settings, tmp_path, content, error):
    settings.BASE_DIR = tmp_path
    path = tmp_path / "docs" / "migrations" / "beta-baseline-mapping.json"
    if content is not None:
        path.parent.mkdir(parents=True)
        path.write_text(content, encoding="utf-8")
    with pytest.raises(error):
        verify_schema()


@pytest.mark.django_db(transaction=True)
def test_consent_upgrades_preserve_privacy_and_operational_records():
    with disposable_database() as db:
        executor = MigrationExecutor(db)
        leaves = [
            key
            for key in executor.loader.graph.leaf_nodes()
            if key
            not in {
                ("feedback", "0001_initial"),
                *PRIVACY_OFFBOARDING_MIGRATIONS,
                PORTAL_ACTIVATION,
                SEPARATION,
                CHANGE_MAIL,
                DOMAIN_MAIL,
                *RECOVERY_RETENTION_MIGRATIONS,
                PRIVACY_RETENTION_MIGRATION,
                OFFICIAL_EMAIL_MIGRATION,
                PERSONNEL_SCHEMA_MIGRATION,
                PRIVACY_OPERATIONAL_NEED_MIGRATION,
            }
        ]
        leaves += [
            PERSON_IDENTITY_MIGRATION,
            ("publications", "0031_squashed_0033_beta"),
            PRIVACY_MEMBER_MIGRATION,
        ]
        pm061_targets = [key for key in leaves if key != PRIVACY_MEMBER_MIGRATION] + [
            PRIVACY_INVITATION_INVALIDATION_MIGRATION
        ]
        pm06_targets = [
            key for key in pm061_targets if key != PRIVACY_INVITATION_INVALIDATION_MIGRATION
        ] + [PRIVACY_ACCESS_MIGRATION]
        pm04_targets = [key for key in pm06_targets if key != PRIVACY_ACCESS_MIGRATION] + [
            PRIVACY_BUILDER_MIGRATION
        ]
        pm032_targets = [key for key in pm04_targets if key != PRIVACY_BUILDER_MIGRATION] + [
            PRIVACY_CANONICAL_MIGRATION
        ]
        pm031_targets = [key for key in pm032_targets if key != PRIVACY_CANONICAL_MIGRATION] + [
            PRIVACY_IDENTITY_MIGRATION
        ]
        pm022_targets = [
            key for key in pm031_targets if key not in OPERATIONAL_IDENTITY_MIGRATIONS
        ] + [
            PRIVACY_ENGINE_MIGRATION,
            PERSONNEL_EMAIL_MIGRATION,
            ("reference_data", "0001_squashed_0015_beta"),
        ]
        pm01_targets = [
            key
            for key in pm022_targets
            if key
            not in {PRIVACY_CONSENT_MIGRATION, PRIVACY_STATION_MIGRATION, PRIVACY_ENGINE_MIGRATION}
        ] + [PRIVACY_POLICY_MIGRATION, STATION_LIFECYCLE_MIGRATION]
        state = executor.migrate(pm01_targets).apps
        user, department, _ = make_records(state)
        state.get_model("privacy", "PrivacyPolicy").objects.create(
            department_id=department.pk,
            updated_by_id=user.pk,
            portal_email_domains=["example.test"],
            portal_url="https://portal.example.test/members",
            expect_phonebook_consent=True,
        )
        state.get_model("personnel", "Person").objects.create(
            department_id=department.pk, first_name="Existing", last_name="Person"
        )
        state.get_model("reference_data", "PhonebookEntry").objects.create(
            department_id=department.pk, organization_unit="Office", phone_number="123"
        )
        before = business_fingerprints(db)
        history = recorder_rows(db)

        pm021_targets = [key for key in pm022_targets if key != PRIVACY_ENGINE_MIGRATION] + [
            PRIVACY_CONSENT_MIGRATION
        ]
        executor = MigrationExecutor(db)
        assert {
            (migration.app_label, migration.name, backwards)
            for migration, backwards in executor.migration_plan(pm021_targets)
        } == {(*key, False) for key in (PRIVACY_STATION_MIGRATION, PRIVACY_CONSENT_MIGRATION)}
        state = executor.migrate(pm021_targets).apps
        after = business_fingerprints(db)
        for table in PRIVACY_CONSENT_TABLES:
            assert table not in before
            assert after.pop(table) == (0, None)
        assert after == before
        assert recorder_rows(db)[: len(history)] == history

        subject = state.get_model("privacy", "PrivacySubject").objects.create(
            department_id=department.pk, email="existing-privacy@example.test"
        )
        definition = state.get_model("privacy", "ConsentDefinition").objects.create(
            department_id=department.pk
        )
        version = state.get_model("privacy", "ConsentDefinitionVersion").objects.create(
            definition_id=definition.pk,
            scopes=["PERSONNEL"],
            created_by_id=user.pk,
            version_number=1,
            purpose_revision=1,
            title="Previously accepted definition",
            markdown_body="Exact text",
            accept_label="Same label",
            decline_label="Same label",
            content_fingerprint="a" * 64,
        )
        before = business_fingerprints(db)
        history = recorder_rows(db)
        executor = MigrationExecutor(db)
        assert [
            (migration.app_label, migration.name, backwards)
            for migration, backwards in executor.migration_plan(pm022_targets)
        ] == [(*PRIVACY_ENGINE_MIGRATION, False)]
        executor.migrate(pm022_targets)
        after = business_fingerprints(db)
        assert before.keys().isdisjoint(PRIVACY_ENGINE_TABLES)
        assert after == {**before, **dict.fromkeys(PRIVACY_ENGINE_TABLES, (0, None))}
        before = after
        previous_history = history
        history = recorder_rows(db)
        assert history[: len(previous_history)] == previous_history
        executor = MigrationExecutor(db)
        assert {
            (migration.app_label, migration.name, backwards)
            for migration, backwards in executor.migration_plan(pm031_targets)
        } == {(*key, False) for key in OPERATIONAL_IDENTITY_MIGRATIONS}
        state = executor.migrate(pm031_targets).apps
        assert_null_identity_columns(db, IDENTITY_COLUMNS_BY_TABLE)
        after = business_fingerprints(db, omit_columns=IDENTITY_COLUMNS_BY_TABLE)
        assert IDENTITY_RECONCILIATION_TABLE not in before
        assert after.pop(IDENTITY_RECONCILIATION_TABLE) == (0, None)
        assert after == before
        assert recorder_rows(db)[: len(history)] == history
        portal = state.get_model("privacy", "PrivacyPortalVersion").objects.create(
            department_id=department.pk,
            published_by_id=user.pk,
            version_number=1,
            published_at=timezone.now(),
            content_snapshot={},
            content_digest="b" * 64,
        )
        declaration = state.get_model("privacy", "PrivacyDeclaration").objects.create(
            department_id=department.pk,
            subject_id=subject.pk,
            sequence=1,
            portal_version_id=portal.pk,
            kind="SUBMISSION",
            authentication_method="MAGIC_LINK",
            recorded_at=timezone.now(),
            idempotency_key=uuid4(),
            request_digest="c" * 64,
            evidence_digest="d" * 64,
            evidence_snapshot={},
        )
        event = state.get_model("privacy", "ConsentEvent").objects.create(
            department_id=department.pk,
            subject_id=subject.pk,
            declaration_id=declaration.pk,
            definition_id=definition.pk,
            definition_version_id=version.pk,
            purpose_revision=1,
            position=1,
            kind="CONSENT_GRANTED",
            scopes=["PERSONNEL"],
        )
        state.get_model("privacy", "EffectiveConsent").objects.create(
            subject_id=subject.pk,
            definition_id=definition.pk,
            purpose_revision=1,
            event_id=event.pk,
        )
        state.get_model("privacy", "EffectiveScopeConsent").objects.create(
            subject_id=subject.pk,
            scope="PERSONNEL",
            event_id=event.pk,
        )
        before = business_fingerprints(db)
        previous_catalog = catalog(db)
        history = recorder_rows(db)
        executor = MigrationExecutor(db)
        assert [
            (migration.app_label, migration.name, backwards)
            for migration, backwards in executor.migration_plan(pm032_targets)
        ] == [(*PRIVACY_CANONICAL_MIGRATION, False)]
        executor.migrate(pm032_targets)
        assert_null_identity_columns(db, CANONICAL_IDENTITY_COLUMNS)
        after = business_fingerprints(db, omit_columns=CANONICAL_IDENTITY_COLUMNS)
        assert after.pop(SUBJECT_DUPLICATE_REVIEW_TABLE) == (0, None)
        assert after == before
        assert recorder_rows(db)[: len(history)] == history
        with pytest.raises(DatabaseError), transaction.atomic():
            with db.cursor() as cursor:
                cursor.execute("UPDATE privacy_privacypolicy SET portal_enabled = TRUE")
        canonical_catalog = catalog(db)
        canonical_data = business_fingerprints(db)
        canonical_history = recorder_rows(db)
        executor = MigrationExecutor(db)
        assert [
            (migration.app_label, migration.name, backwards)
            for migration, backwards in executor.migration_plan(pm04_targets)
        ] == [(*PRIVACY_BUILDER_MIGRATION, False)]
        executor.migrate(pm04_targets)
        changed = catalog(db)
        additions = privacy_builder_forward_additions(
            next(row[2] for row in changed["ownership"] if row[0] == PORTAL_DRAFT_TABLE)
        )
        for category, rows in canonical_catalog.items():
            assert set(rows) <= set(changed[category])
            assert set(changed[category]) - set(rows) == additions.get(category, set())
        upgraded = business_fingerprints(db)
        assert upgraded.pop(PORTAL_DRAFT_TABLE) == (0, None)
        assert upgraded == canonical_data
        assert recorder_rows(db)[: len(canonical_history)] == canonical_history
        with pytest.raises(DatabaseError), transaction.atomic():
            with db.cursor() as cursor:
                cursor.execute("UPDATE privacy_privacypolicy SET portal_enabled = TRUE")
        builder_data = business_fingerprints(db)
        builder_history = recorder_rows(db)
        executor = MigrationExecutor(db)
        assert [
            (migration.app_label, migration.name, backwards)
            for migration, backwards in executor.migration_plan(pm06_targets)
        ] == [(*PRIVACY_ACCESS_MIGRATION, False)]
        executor.migrate(pm06_targets)
        access_catalog = catalog(db)
        owner = next(row[2] for row in access_catalog["ownership"] if row[0] == PORTAL_DRAFT_TABLE)
        access = privacy_access_forward_contract(owner)
        for category, rows in changed.items():
            assert set(rows) - set(access_catalog[category]) == access["removals"].get(
                category, set()
            )
            assert set(access_catalog[category]) - set(rows) == access["additions"].get(
                category, set()
            )
        upgraded = business_fingerprints(db, omit_columns=PRIVACY_ADMISSION_COLUMNS)
        for table in PRIVACY_ACCESS_TABLES:
            assert upgraded.pop(table) == (0, None)
        assert upgraded == builder_data
        assert recorder_rows(db)[: len(builder_history)] == builder_history
        with db.cursor() as cursor:
            cursor.execute(
                "SELECT admitted_at, access_revoked_at, access_email_digest, invitation_state "
                "FROM privacy_privacysubject"
            )
            assert cursor.fetchall() == [(None, None, None, "UNSENT")]
        with pytest.raises(DatabaseError), transaction.atomic():
            with db.cursor() as cursor:
                cursor.execute("UPDATE privacy_privacypolicy SET portal_enabled = TRUE")
        access_data = business_fingerprints(db)
        access_history = recorder_rows(db)
        executor = MigrationExecutor(db)
        assert [
            (migration.app_label, migration.name, backwards)
            for migration, backwards in executor.migration_plan(pm061_targets)
        ] == [(*PRIVACY_INVITATION_INVALIDATION_MIGRATION, False)]
        executor.migrate(pm061_targets)
        current_catalog = catalog(db)
        invalidation = privacy_invitation_invalidation_forward_additions(owner)
        for category, rows in access_catalog.items():
            assert set(rows) <= set(current_catalog[category])
            assert set(current_catalog[category]) - set(rows) == invalidation.get(category, set())
        assert business_fingerprints(db) == access_data
        assert recorder_rows(db)[: len(access_history)] == access_history
        with pytest.raises(DatabaseError), transaction.atomic():
            with db.cursor() as cursor:
                cursor.execute("UPDATE privacy_privacypolicy SET portal_enabled = TRUE")
        executor = MigrationExecutor(db)
        assert [
            (migration.app_label, migration.name, backwards)
            for migration, backwards in executor.migration_plan(leaves)
        ] == [(*PRIVACY_MEMBER_MIGRATION, False)]
        executor.migrate(leaves)
        member_catalog = catalog(db)
        member = privacy_member_forward_contract(owner)
        for category, rows in current_catalog.items():
            assert set(rows) - set(member_catalog[category]) == member["removals"].get(
                category, set()
            )
            assert set(member_catalog[category]) - set(rows) == member["additions"].get(
                category, set()
            )
        member_data = business_fingerprints(db)
        for table, rows in access_data.items():
            assert member_data[table] == rows
        assert set(member_data) - set(access_data) == {"privacy_privacyconfirmation"}
        with db.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM privacy_privacyconfirmation")
            assert cursor.fetchone() == (0,)
        with pytest.raises(DatabaseError), transaction.atomic():
            with db.cursor() as cursor:
                cursor.execute("UPDATE privacy_privacypolicy SET portal_enabled = TRUE")
        MigrationExecutor(db).migrate(pm061_targets)
        assert catalog(db) == current_catalog
        assert business_fingerprints(db) == access_data
        MigrationExecutor(db).migrate(pm06_targets)
        assert catalog(db) == access_catalog
        assert business_fingerprints(db) == access_data
        MigrationExecutor(db).migrate(pm04_targets)
        assert catalog(db) == changed
        assert business_fingerprints(db) == builder_data
        MigrationExecutor(db).migrate(pm032_targets)
        assert catalog(db) == canonical_catalog
        assert business_fingerprints(db) == canonical_data

        executor = MigrationExecutor(db)
        executor.migrate(pm031_targets)
        assert catalog(db) == previous_catalog
        assert business_fingerprints(db) == before


@pytest.mark.django_db(transaction=True)
def test_established_phase_one_forward_upgrade_preserves_schema_records_and_history():
    with disposable_database() as db:
        migrate_all(db)
        fresh_current = catalog(db)
    with disposable_database() as db:
        state = migrate_all(db, phase_one=True, historical=True).apps
        make_records(state)
        before = business_fingerprints(
            db, omit_columns={"personnel_person": PERSONNEL_REMOVED_COLUMNS}
        )
        schema = catalog(db)
        owners = index_ownership(db)
        records = MigrationRecorder(db).applied_migrations()
        historical_rows = recorder_rows(db)
        expected = {tuple(name.split(".", 1)) for name in PHASE1_MAPPING}
        expected.update(
            tuple(name.split(".", 1)) for names in PHASE1_MAPPING.values() for name in names
        )
        assert expected <= records.keys()
        assert not APPROVED_FORWARD_MIGRATIONS.intersection(records)
        executor = MigrationExecutor(db)
        executor.loader.check_consistent_history(db)
        targets = executor.loader.graph.leaf_nodes()
        plan = [
            (migration.app_label, migration.name, backwards)
            for migration, backwards in executor.migration_plan(targets)
        ]
        assert len(plan) == len(APPROVED_FORWARD_MIGRATIONS)
        assert set(plan) == {(*key, False) for key in APPROVED_FORWARD_MIGRATIONS}
        executor.migrate(targets)
        verify_schema()
        upgraded = catalog(db)
        assert_only_approved_forward_changes(schema, upgraded, pg_version=db.pg_version)
        assert upgraded == fresh_current
        current_owners = index_ownership(db)
        offboarding = privacy_offboarding_forward_contract(
            next(
                owner
                for name, kind, owner, _ in schema["ownership"]
                if name == "organizations_department" and kind == "r"
            ),
            pg_version=db.pg_version,
        )
        assert owners.keys() - current_owners.keys() == {PERSONNEL_EMAIL_FK_INDEX} | {
            row[1] for row in offboarding["removals"]["indexes"]
        }
        retained_indexes = owners.keys() & current_owners.keys()
        assert {name: current_owners[name] for name in retained_indexes} == {
            name: owners[name] for name in retained_indexes
        }
        assert current_owners.keys() - owners.keys() == {
            row[1]
            for row in TABLET_INDEXES
            | ASSOCIATION_INDEXES
            | PRESENTATION_INDEXES
            | IMPRESSUM_INDEXES
            | PRIVACY_POLICY_INDEXES
        } | {
            row[1]
            for row in (
                departmental_forward_additions("")["indexes"]
                | privacy_consent_forward_additions("")["indexes"]
                | privacy_engine_forward_additions("")["indexes"]
                | privacy_identity_forward_additions("")["indexes"]
                | SEPARATION_INDEXES
                | forward_contract("privacy-change-forward-contract.json", "")["indexes"]
                | privacy_builder_forward_additions("")["indexes"]
                | privacy_access_forward_contract("")["additions"]["indexes"]
                | privacy_canonical_forward_contract("")["additions"]["indexes"]
                | privacy_member_forward_contract("")["additions"]["indexes"]
                | privacy_operational_need_forward_additions("")["indexes"]
                | offboarding["additions"]["indexes"]
                | privacy_retention_forward_contract("")["additions"]["indexes"]
                | recovery_retention_forward_contract("")["additions"]["indexes"]
                | forward_contract("feedback-forward-contract.json", "")["indexes"]
                | forward_contract("tablet-version-forward-contract.json", "")["indexes"]
            )
            - offboarding["removals"]["indexes"]
        }
        for table, indexes in (
            ("tablets_appinstallation", TABLET_INDEXES),
            (ASSOCIATION_TABLE, ASSOCIATION_INDEXES),
            (PRESENTATION_TABLE, PRESENTATION_INDEXES),
            (IMPRESSUM_TABLE, IMPRESSUM_INDEXES),
            (PRIVACY_POLICY_TABLE, PRIVACY_POLICY_INDEXES),
        ):
            table_owner, table_acl = next(
                (owner, acl) for name, _, owner, acl in upgraded["ownership"] if name == table
            )
            assert all(current_owners[row[1]] == (table_owner, table_acl) for row in indexes)
        for table in (
            "organizations_departmentacceptance",
            "organizations_departmentagreementreview",
            "organizations_departmentlegaldecision",
        ):
            owner, acl = next((o, a) for name, _, o, a in upgraded["ownership"] if name == table)
            assert all(
                current_owners[row[1]] == (owner, None)
                for row in departmental_forward_additions(owner)["indexes"]
                if row[0] == table
            )
        for table, index, _ in (
            privacy_consent_forward_additions("")["indexes"]
            | privacy_engine_forward_additions("")["indexes"]
            | privacy_identity_forward_additions("")["indexes"]
            | SEPARATION_INDEXES
            | forward_contract("privacy-change-forward-contract.json", "")["indexes"]
            | privacy_builder_forward_additions("")["indexes"]
            | privacy_access_forward_contract("")["additions"]["indexes"]
            | privacy_canonical_forward_contract("")["additions"]["indexes"]
            | privacy_member_forward_contract("")["additions"]["indexes"]
            | privacy_operational_need_forward_additions("")["indexes"]
            | offboarding["additions"]["indexes"]
            | privacy_retention_forward_contract("")["additions"]["indexes"]
            | recovery_retention_forward_contract("")["additions"]["indexes"]
            | forward_contract("feedback-forward-contract.json", "")["indexes"]
            | forward_contract("tablet-version-forward-contract.json", "")["indexes"]
        ):
            owner = next(owner for name, _, owner, _ in upgraded["ownership"] if name == table)
            assert current_owners[index] == (owner, None)
        assert_unassigned_upgrade_fingerprints(db, before)
        current_records = MigrationRecorder(db).applied_migrations()
        assert current_records.keys() == records.keys() | APPROVED_FORWARD_MIGRATIONS
        assert all(current_records[key] == value for key, value in records.items())
        current_rows = recorder_rows(db)
        assert current_rows[: len(historical_rows)] == historical_rows
        schema, records = upgraded, current_records
        for _ in range(2):
            executor = MigrationExecutor(db)
            executor.loader.check_consistent_history(db)
            targets = executor.loader.graph.leaf_nodes()
            assert not executor.migration_plan(targets)
            with CaptureQueriesContext(db) as queries:
                executor.migrate(targets)
            assert not any(
                re.match(r"\s*(CREATE|ALTER|DROP|INSERT|UPDATE|DELETE|TRUNCATE)\s", q["sql"], re.I)
                for q in queries
            )
            assert_unassigned_upgrade_fingerprints(db, before)
            assert catalog(db) == schema
            assert MigrationRecorder(db).applied_migrations() == records
            assert recorder_rows(db) == current_rows


@pytest.mark.django_db(transaction=True)
def test_legal_decision_upgrade_preserves_acceptance_without_licensing_evidence():
    before_target = ("organizations", "0009_departmental_legal_evidence")
    after_target = LICENSING_ACKNOWLEDGMENT_MIGRATION
    with disposable_database() as db:
        executor = MigrationExecutor(db)
        before = executor.migrate([before_target]).apps
        user = before.get_model("accounts", "User").objects.create(
            email="operator@example.test", display_name="Synthetic operator"
        )
        department = before.get_model("organizations", "Department").objects.create(
            name="Synthetic department", short_code="LEGAL", created_by_id=user.pk
        )
        acceptances = before.get_model("organizations", "DepartmentAcceptance").objects
        decisions = before.get_model("organizations", "DepartmentLegalDecision").objects
        now = timezone.now()
        payload = b"synthetic acceptance evidence"
        acceptance = acceptances.create(
            department_id=department.pk,
            department_name=department.name,
            department_short_code=department.short_code,
            actor_id=user.pk,
            organization_name="Synthetic organization",
            representative_name=user.display_name,
            representative_role="Operator",
            authority_confirmed=True,
            annex_a_confirmed=True,
            final_confirmed=True,
            agreement_version="1",
            agreement_revision=1,
            provider_revision=1,
            effective_date=now.date(),
            presentation_language="en",
            german_sha256="a" * 64,
            english_sha256="b" * 64,
            agreement_set_sha256="c" * 64,
            manifest_sha256="d" * 64,
            public_key_sha256="e" * 64,
            payload=payload,
            payload_sha256=hashlib.sha256(payload).hexdigest(),
            accepted_at=now,
            review_id=uuid4(),
        )
        decisions.create(
            department_id=department.pk,
            mode="SUPPLEMENTARY",
            decided_at=now,
            actor_id=user.pk,
            generation=3,
            onboarding_required=True,
            onboarding_completed_at=now,
            current_acceptance_id=acceptance.pk,
        )
        previous_decision = decisions.values().get(pk=department.pk)
        previous_acceptance = acceptances.values().get(pk=acceptance.pk)

        executor = MigrationExecutor(db)
        after = executor.migrate([after_target]).apps
        upgraded = after.get_model("organizations", "DepartmentLegalDecision").objects
        assert upgraded.values().get(pk=department.pk) == {
            **previous_decision,
            "decision_identity": "",
            "licensing_acknowledged_at": None,
            "licensing_identity": None,
        }
        retained = after.get_model("organizations", "DepartmentAcceptance").objects
        assert retained.values().get(pk=acceptance.pk) == previous_acceptance


@pytest.mark.django_db(transaction=True)
def test_fresh_document_schema_guards_and_initializer_idempotence():
    with disposable_database() as db:
        state = migrate_all(db).apps
        _assert_document_schema(db, state)
        user, department, publication = make_records(state)
        _assert_fresh_guards(db, state, user, department, publication)
        _assert_initializers_preserve_operator_values(db, state)


def _assert_document_schema(db, state):
    queue = state.get_model("publications", "DocumentArtifactCleanup")
    with db.cursor() as cursor:
        tables = db.introspection.table_names(cursor)
        assert "publications_documentartifactcleanup" in tables
        assert not any("fireplan" in table for table in tables if table.startswith("publications_"))
        cursor.execute(
            "SELECT proname FROM pg_proc WHERE pronamespace=current_schema()::regnamespace "
            "AND proname LIKE 'publications_%'"
        )
        functions = {row[0] for row in cursor.fetchall()}
        assert not any("fire_plan" in name for name in functions)
        assert {
            "publications_document_generation_complete",
            "publications_guard_document_generation",
            "publications_guard_document_reference",
            "publications_guard_document_crypto_delete",
        } <= functions
        cursor.execute(
            "SELECT pg_get_functiondef("
            "'publications_document_generation_complete(publications_datasetpublication)'::regprocedure)"
        )
        definition = cursor.fetchone()[0]
        assert "jsonb_typeof(d->'generation_wrapped_cek')='string'" in definition
        assert "THEN 'path'" not in definition
        cursor.execute("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal")
        assert not any("fire_plan" in row[0] for row in cursor.fetchall())
    assert queue._meta.get_field("artifact_id").unique
    assert queue._meta.get_field("artifact_path").unique


def _assert_fresh_guards(db, state, user, department, publication):
    for statement in (
        "UPDATE audit_event SET action='changed'",
        "DELETE FROM audit_event",
        "TRUNCATE audit_event",
    ):
        with pytest.raises(DatabaseError, match="append-only"), transaction.atomic():
            with db.cursor() as cursor:
                cursor.execute(statement)
    other = state.get_model("organizations", "Department").objects.create(
        name="Other", short_code="OTHER", created_by_id=user.pk
    )
    station = state.get_model("organizations", "Station").objects.create(
        department_id=other.pk, name="Other station", short_code="OTHER"
    )
    with pytest.raises(DatabaseError, match="Station must belong"), transaction.atomic():
        state.get_model("publications", "DatasetScopeState").objects.create(
            department_id=department.pk,
            station_id=station.pk,
            scope_type="STATION",
            dataset_type_code="station_personnel",
        )
    library = state.get_model("file_library", "Library").objects.create(department_id=department.pk)
    content = state.get_model("file_library", "Content").objects.create(
        library_id=library.pk, storage_key="test/immutable", size_bytes=1, sha256="a" * 64
    )
    with pytest.raises(DatabaseError, match="immutable"), transaction.atomic():
        state.get_model("file_library", "Content").objects.filter(pk=content.pk).update(
            size_bytes=2
        )
    activation = state.get_model("publications", "PublicationActivation").objects.create(
        scope_state_id=publication.scope_state_id,
        publication_id=publication.pk,
        activated_by_id=user.pk,
    )
    with pytest.raises(DatabaseError, match="immutable"), transaction.atomic():
        state.get_model("publications", "PublicationActivation").objects.filter(
            pk=activation.pk
        ).delete()
    with pytest.raises(DatabaseError), transaction.atomic():
        state.get_model("publications", "DatasetPublication").objects.filter(
            pk=publication.pk
        ).update(status="PUBLISHED", artifact_status="READY")


def _assert_initializers_preserve_operator_values(db, state):
    before = business_fingerprints(db)
    seeds = (
        ("authorization", "0001_squashed_0007_beta", "initialize_rescue_guides"),
        ("outbound_mail", "0001_squashed_0006_beta", "initialize_system_mail"),
        ("publications", "0001_squashed_0011_beta", "initialize_beta_registry"),
    )
    with db.schema_editor() as editor:
        for app, migration, name in seeds:
            function = getattr(importlib.import_module(f"apps.{app}.migrations.{migration}"), name)
            function(state, editor)
            function(state, editor)
    assert business_fingerprints(db) == before


@pytest.mark.django_db(transaction=True)
def test_retention_and_portal_activation_forward_upgrades():
    with disposable_database() as db:
        executor = MigrationExecutor(db)
        base = [
            key
            for key in executor.loader.graph.leaf_nodes()
            if key
            not in {
                *RECOVERY_RETENTION_MIGRATIONS,
                PORTAL_ACTIVATION,
                SEPARATION,
                CHANGE_MAIL,
                DOMAIN_MAIL,
            }
        ]
        old = executor.migrate(
            [*base, ("privacy", "0012_operational_cleanup"), REPORT_RETENTION_MIGRATION]
        )
        retained = _check_privacy_retention(db, _related_models(old))
        recovery = _advance_checkpoint(db, RECOVERY_RETENTION_MIGRATIONS)
        before_activation = catalog(db)
        _assert_retention_changes(
            db, retained, before_activation, recovery_retention_forward_contract
        )
        _check_portal_activation(db, _related_models(recovery), before_activation)


def _advance_checkpoint(db, migrations):
    executor = MigrationExecutor(db)
    targets = sorted(migrations)
    plan = executor.migration_plan(targets)
    assert {(step.app_label, step.name, backwards) for step, backwards in plan} == {
        (*key, False) for key in migrations
    }
    return executor.migrate(targets, plan=plan)


def _assert_retention_changes(db, before, after, load_contract):
    with db.cursor() as cursor:
        cursor.execute("SELECT current_user")
        contract = load_contract(cursor.fetchone()[0])
    assert after.keys() == before.keys()
    for category in before:
        assert set(after[category]) - set(before[category]) == contract["additions"].get(
            category, set()
        ), category
        assert set(before[category]) - set(after[category]) == contract["removals"].get(
            category, set()
        ), category


def _check_privacy_retention(db, old):
    user = old.get_model("accounts", "User").objects.create(
        email="retention-migration@example.test", display_name="Migration Administrator"
    )
    department = old.get_model("organizations", "Department").objects.create(
        name="Retention", short_code="RET", created_by=user
    )
    policy = old.get_model("privacy", "PrivacyPolicy").objects.create(
        department=department, updated_by=user, expect_personnel_consent=True
    )
    subjects = old.get_model("privacy", "PrivacySubject").objects
    subject = subjects.create(department=department)
    subjects.filter(pk=subject.pk).update(closed_at=timezone.now() - timedelta(days=1600))
    assert policy.expect_personnel_consent and not policy.portal_enabled
    before = catalog(db)
    new = _advance_checkpoint(db, {PRIVACY_RETENTION_MIGRATION}).apps
    after = catalog(db)
    _assert_retention_changes(db, before, after, privacy_retention_forward_contract)
    upgraded = new.get_model("privacy", "PrivacyPolicy").objects.get(pk=policy.pk)
    assert upgraded.expect_personnel_consent and not upgraded.portal_enabled
    assert upgraded.closed_evidence_retention_years == 3
    assert new.get_model("privacy", "PrivacySubject").objects.filter(pk=subject.pk).exists()
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT public.privacy_delete_expired_family(%s, %s)", [department.pk, subject.pk]
        )
        assert cursor.fetchone() == (True,)
    assert not new.get_model("privacy", "PrivacySubject").objects.filter(pk=subject.pk).exists()
    return after


def _check_portal_activation(db, old, before):
    actor = old.get_model("accounts", "User").objects.create(
        email="portal@example.test", display_name="Portal"
    )
    department = old.get_model("organizations", "Department").objects.create(
        name="Portal", short_code="POR", created_by=actor
    )
    policy = old.get_model("privacy", "PrivacyPolicy").objects.create(
        department=department, updated_by=actor
    )
    assert not policy.portal_enabled
    activated = _advance_checkpoint(db, {PORTAL_ACTIVATION}).apps
    after = catalog(db)
    assert after.keys() == before.keys()
    for key in before:
        removed = {DISABLED_CONSTRAINT} if key == "constraints" else set()
        assert set(before[key]) - set(after[key]) == removed, key
        assert not set(after[key]) - set(before[key]), key
    policies = activated.get_model("privacy", "PrivacyPolicy").objects
    assert not policies.get(pk=policy.pk).portal_enabled
    policies.filter(pk=policy.pk).update(portal_enabled=True)
    current = migrate_all(db).apps
    assert current.get_model("privacy", "PrivacyPolicy").objects.get(pk=policy.pk).portal_enabled


@pytest.mark.django_db(transaction=True)
def test_administrator_forward_reconciliation():
    from django.contrib.auth.hashers import make_password

    with disposable_database() as db:
        state = _related_models(migrate_all(db, historical=True))
        users = state.get_model("accounts", "User").objects
        membership = state.get_model("authorization", "DepartmentMembership").objects
        actor = users.create(email="actor@example.test", display_name="Actor")
        department = state.get_model("organizations", "Department").objects.create(
            name="One", short_code="ONE", created_by=actor
        )
        suspended = users.create(
            email="suspended@example.test",
            display_name="Suspended",
            password=make_password("password"),
        )
        now = timezone.now()
        membership.create(
            user=suspended,
            department=department,
            created_by=actor,
            status="SUSPENDED",
            suspended_at=now,
            suspended_by=actor,
        )
        anonymous = users.create(
            email="deleted-" + "a" * 32 + "@anonymized.invalid",
            display_name="Deleted administrator",
            password=make_password(None),
            is_active=False,
        )
        membership.create(
            user=anonymous,
            department=department,
            created_by=actor,
            status="REVOKED",
            revoked_at=now,
            revoked_by=actor,
        )
        pending = users.create(
            email="pending@example.test",
            display_name="Pending",
            password=make_password(None),
            is_active=False,
        )
        membership.create(user=pending, department=department, created_by=actor)
        target = [("accounts", "0003_administrator_lifecycle")]
        with pytest.raises(RuntimeError, match=str(pending.pk)):
            MigrationExecutor(db).migrate(target)
        state.get_model("accounts", "AccountSetupToken").objects.create(
            user=pending, created_by=actor, expires_at=now, token_hash="a" * 64
        )
        upgraded = MigrationExecutor(db).migrate(target)
        accounts = upgraded.apps.get_model("accounts", "User").objects
        assert accounts.filter(
            pk=pending.pk, is_active=False, suspended_at=None, offboarded_at=None
        ).exists()
        assert accounts.filter(pk=anonymous.pk, is_active=False, offboarded_at=now).exists()
        MigrationExecutor(db).migrate([("accounts", "0005_release_revoked_administrator_emails")])
        assert accounts.filter(pk=anonymous.pk, email=anonymous.email, offboarded_at=now).exists()
        assert accounts.filter(
            pk=suspended.pk, is_active=False, suspended_at=now, password=suspended.password
        ).exists()


@pytest.mark.django_db(transaction=True)
def test_legacy_suspension_and_revoked_only_upgrade():
    from django.contrib.auth.hashers import make_password

    with disposable_database() as db:
        state = _related_models(migrate_all(db, historical=True))
        users = state.get_model("accounts", "User").objects
        tokens = state.get_model("accounts", "AccountSetupToken").objects
        memberships = state.get_model("authorization", "DepartmentMembership").objects
        assignments = state.get_model("authorization", "StationAdminAssignment").objects
        accesses = state.get_model("file_library", "TemporaryStationAccess").objects
        actor = users.create(email="actor@example.test", display_name="Actor")
        department = state.get_model("organizations", "Department").objects.create(
            name="One", short_code="ONE", created_by=actor
        )
        memberships.create(user=actor, department=department, created_by=actor)
        station = state.get_model("organizations", "Station").objects.create(
            department=department, name="Station", short_code="STA"
        )
        now = timezone.now()

        def account(name, *, pending=False, **fields):
            return users.create(
                email=f"{name}@example.test",
                display_name=name,
                password=make_password(None if pending else "password"),
                is_active=not pending,
                **fields,
            )

        def credentials(user, hours):
            tokens.create(
                user=user,
                created_by=actor,
                token_hash=uuid4().hex,
                expires_at=now + timedelta(hours=hours),
            )
            accesses.create(
                user=user,
                department=department,
                station=station,
                activated_at=now,
                expires_at=now + timedelta(hours=1),
            )

        incomplete = account("incomplete", pending=True)
        expired = account("expired", pending=True)
        credentials(incomplete, 1)
        credentials(expired, -1)
        membership = memberships.create(
            user=incomplete,
            department=department,
            created_by=actor,
            status="SUSPENDED",
            suspended_at=now,
        )
        assignment = assignments.create(
            user=expired,
            station=station,
            created_by=actor,
            status="SUSPENDED",
            suspended_at=now,
            suspended_by=actor,
        )
        target = [("accounts", "0003_administrator_lifecycle")]
        with pytest.raises(RuntimeError, match=f"{incomplete.pk}: invalid suspension provenance"):
            MigrationExecutor(db).migrate(target)
        memberships.filter(pk=membership.pk).update(suspended_by=actor)
        extra = assignments.create(user=incomplete, station=station, created_by=actor)
        with pytest.raises(RuntimeError, match=f"{incomplete.pk}: conflicting current authorities"):
            MigrationExecutor(db).migrate(target)
        revoked = dict(status="REVOKED", revoked_at=now, revoked_by=actor)
        assignments.filter(pk=extra.pk).update(**revoked)
        users.filter(pk=incomplete.pk).update(mfa_enabled=True)
        with pytest.raises(RuntimeError, match=f"{incomplete.pk}: inconsistent suspended setup"):
            MigrationExecutor(db).migrate(target)
        users.filter(pk=incomplete.pk).update(mfa_enabled=False)
        role = state.get_model("authorization", "SystemRole").objects.create(user=incomplete)
        with pytest.raises(RuntimeError, match=f"{incomplete.pk}: conflicting system privileges"):
            MigrationExecutor(db).migrate(target)
        role.delete()

        former = account("former")
        local = account("local")
        multiple = account("multiple")
        pending = account("pending", pending=True)
        independent = account("independent")
        system = account("system")
        state.get_model("authorization", "SystemRole").objects.create(user=system)
        protected = [system, account("staff", is_staff=True), account("super", is_superuser=True)]
        for user in [former, multiple, pending, *protected]:
            memberships.create(user=user, department=department, created_by=actor, **revoked)
        for user in [local, multiple, actor]:
            assignments.create(user=user, station=station, created_by=actor, **revoked)
        credentials(pending, 1)
        credentials(former, 1)
        upgraded = MigrationExecutor(db).migrate(target)
        accounts = upgraded.apps.get_model("accounts", "User").objects
        for user, row in [(incomplete, membership), (expired, assignment)]:
            assert accounts.filter(
                pk=user.pk,
                suspended_at=now,
                security_version=1,
                password=user.password,
                is_active=False,
                offboarded_at=None,
            ).exists()
            row.refresh_from_db()
            assert (
                row.status == "SUSPENDED"
                and row.suspended_at == now
                and row.suspended_by_id == actor.pk
            )
            assert not tokens.filter(user=user, used_at=None).exists()
            assert not accesses.filter(user=user, revoked_at=None).exists()

        # The original 0003 left revoked-only accounts enabled with version zero.
        assert accounts.filter(pk=former.pk, is_active=True, security_version=0).exists()
        tokens.filter(user=pending).update(used_at=now)
        MigrationExecutor(db).migrate([("accounts", "0004_revoked_administrators")])
        for user in [former, local, multiple, pending]:
            assert accounts.filter(
                pk=user.pk,
                is_active=False,
                security_version=1,
                email=user.email,
                display_name=user.display_name,
                password=user.password,
                offboarded_at=None,
                suspended_at=None,
            ).exists()
        for user in [actor, independent, *protected]:
            assert accounts.filter(pk=user.pk, is_active=True, security_version=0).exists()
        assert not tokens.filter(used_at=None).exists()
        assert not accesses.filter(revoked_at=None).exists()
        assert memberships.filter(user=multiple, **revoked).exists()
        assert assignments.filter(user=multiple, **revoked).exists()
        target = [("accounts", "0005_release_revoked_administrator_emails")]
        collision = f"revoked-{former.pk.hex}@anonymized.invalid"
        accounts.filter(pk=former.pk).update(is_active=True)
        with pytest.raises(RuntimeError, match=f"{former.pk}: active revoked-only account"):
            MigrationExecutor(db).migrate(target)
        accounts.filter(pk=former.pk).update(is_active=False)
        accounts.filter(pk=independent.pk).update(email=collision.upper())
        with pytest.raises(RuntimeError, match=f"{former.pk}: conflicting retired account address"):
            MigrationExecutor(db).migrate(target)
        accounts.filter(pk=independent.pk).update(email=independent.email)
        accounts.filter(pk=former.pk).update(email=collision)
        MigrationExecutor(db).migrate(target)
        for user in [former, local, multiple, pending]:
            assert accounts.filter(
                pk=user.pk,
                email=f"revoked-{user.pk.hex}@anonymized.invalid",
                is_active=False,
                security_version=1,
                display_name=user.display_name,
                offboarded_at=None,
            ).exists()
        for user in [actor, independent, incomplete, expired, *protected]:
            assert accounts.filter(pk=user.pk, email=user.email).exists()


@pytest.mark.django_db(transaction=True)
def test_redundant_station_scope_upgrade(client):
    from django.contrib.auth import authenticate
    from django.contrib.auth.hashers import make_password
    from django.core.exceptions import PermissionDenied
    from django.urls import reverse
    from django_otp.plugins.otp_totp.models import TOTPDevice

    from apps.accounts.models import User
    from apps.accounts.services import pending_mfa_user, verify_totp
    from apps.accounts.tests.test_authentication_integration import _current_token
    from apps.audit.models import AuditEvent
    from apps.authorization.models import DepartmentMembership, StationAdminAssignment
    from apps.authorization.services import (
        change_administrator_email,
        grant_station_admin,
        permanently_remove_administrator,
        reinstate_department_admin,
        suspend_department_admin,
    )
    from apps.feedback.services import admins
    from apps.organizations.models import Station
    from apps.organizations.services import assess_station_lifecycle

    with disposable_database() as db:
        state = _related_models(migrate_all(db, historical=True))
        users = state.get_model("accounts", "User").objects
        departments = state.get_model("organizations", "Department").objects
        stations = state.get_model("organizations", "Station").objects
        assignments = state.get_model("authorization", "StationAdminAssignment").objects
        tokens = state.get_model("accounts", "AccountSetupToken").objects
        accesses = state.get_model("file_library", "TemporaryStationAccess").objects
        now = timezone.now()
        originals = [
            users.create(
                email=f"admin{i}@example.test",
                display_name=f"Admin {i}",
                password=make_password("password"),
                mfa_enabled=True,
            )
            for i in range(3)
        ]
        actor = originals[0]
        department = departments.create(name="One", short_code="ONE", created_by=actor)
        other = departments.create(name="Two", short_code="TWO", created_by=actor)
        local = [
            stations.create(name=f"Station {i}", short_code=f"S{i}", department=department)
            for i in range(3)
        ]
        remote = stations.create(name="Remote", short_code="REM", department=other)
        rows = []
        devices = []
        memberships = []
        for i, user in enumerate(originals):
            memberships.append(
                state.get_model("authorization", "DepartmentMembership").objects.create(
                    user=user, department=department, created_by=actor
                )
            )
            devices.append(
                state.get_model("otp_totp", "TOTPDevice").objects.create(
                    user=user, confirmed=True, name="default"
                )
            )
            for station in local if i == 2 else [local[i]]:
                rows.append(assignments.create(user=user, station=station, created_by=actor))
            accesses.create(
                user=user,
                department=department,
                station=local[0],
                activated_at=now,
                expires_at=now + timedelta(hours=1),
            )
        history = assignments.create(
            user=actor,
            station=remote,
            created_by=actor,
            status="REVOKED",
            revoked_by=actor,
            revoked_at=now,
        )
        # Force the invalid station beyond the two-row prefetch.
        last = max(rows[-3:], key=lambda row: row.pk)
        assignments.filter(pk=last.pk).update(station=remote)
        error = f"{last.user_id}: conflicting current authorities"
        with pytest.raises(RuntimeError, match=error):
            MigrationExecutor(db).migrate([("accounts", "0003_administrator_lifecycle")])
        assignments.filter(pk=last.pk).update(station=last.station)
        # Even inactive system role history disqualifies an otherwise valid overlap.
        role = state.get_model("authorization", "SystemRole").objects.create(
            user=last.user, active=False
        )
        with pytest.raises(RuntimeError, match=error):
            MigrationExecutor(db).migrate([("accounts", "0003_administrator_lifecycle")])
        role.delete()
        MigrationExecutor(db).migrate([("accounts", "0005_release_revoked_administrator_emails")])
        # Complete the previous release before exercising runtime login hooks.
        target = [("authorization", "0008_normalize_department_scope")]
        executor = MigrationExecutor(db)
        executor.migrate([key for key in executor.loader.graph.leaf_nodes() if key not in target])
        before = User.objects.get(pk=actor.pk)
        assert before.is_active and before.security_version == 0
        client.force_login(before)
        pending = dict(
            pending_mfa_version=0,
            pending_mfa_user_id=str(actor.pk),
            pending_mfa_started_at=timezone.now().timestamp(),
        )
        assert pending_mfa_user(pending) == before
        tokens.create(
            user=actor,
            created_by=actor,
            expires_at=now + timedelta(hours=1),
            token_hash=uuid4().hex,
        )
        assignments.filter(pk=last.pk).update(
            status="SUSPENDED", suspended_at=now, suspended_by=actor
        )
        with pytest.raises(RuntimeError, match=error):
            MigrationExecutor(db).migrate(target)
        assignments.filter(pk=last.pk).update(status="ACTIVE", suspended_at=None, suspended_by=None)
        upgraded = migrate_all(db).apps
        verify_schema()
        migration = importlib.import_module(
            "apps.authorization.migrations.0008_normalize_department_scope"
        )
        with db.schema_editor() as editor:
            migration.reconcile(upgraded, editor)
        assert pending_mfa_user(pending) is None
        assert client.get(
            reverse("portal-department-manage", args=[department.pk])
        ).wsgi_request.user.is_anonymous
        assert (
            User.objects.get(pk=actor.pk).get_session_auth_hash() != before.get_session_auth_hash()
        )
        assert not tokens.filter(used_at=None).exists()
        assert (
            accesses.filter(revoked_at__isnull=False, revocation_reason="authority_revoked").count()
            == 3
        )
        assert StationAdminAssignment.objects.filter(
            pk=history.pk,
            status="REVOKED",
            revoked_by_id=actor.pk,
            revoked_at=now,
            revocation_reason="",
        ).exists()
        reason = "legacy_redundant_department_scope"
        for row in rows:
            assert StationAdminAssignment.objects.filter(
                pk=row.pk,
                user_id=row.user_id,
                station_id=row.station_id,
                created_by_id=actor.pk,
                created_at=row.created_at,
                status="REVOKED",
                revoked_at__gte=now,
                revoked_by=None,
                revocation_reason=reason,
            ).exists()
            event = AuditEvent.objects.get(
                target_uuid=row.pk,
                action="authorization.station_admin_revoked",
                actor_user=None,
                station_id=row.station_id,
                department_id=department.pk,
            )
            assert event.metadata == {
                "reason": reason,
                "migration": "authorization.0008_normalize_department_scope",
            }
        station = Station.objects.get(pk=local[0].pk)
        current = []
        for old, device, member in zip(originals, devices, memberships, strict=True):
            user = authenticate(email=old.email, password="password")
            assert user is not None
            assert (
                user.pk == old.pk and user.password == old.password and user.security_version == 1
            )
            assert (
                user.mfa_enabled
                and TOTPDevice.objects.filter(
                    pk=device.pk, user=user, confirmed=True, key=device.key
                ).exists()
            )
            assert DepartmentMembership.objects.filter(
                pk=member.pk, user=user, status="ACTIVE"
            ).exists()
            assert not user.station_admin_assignments.exclude(status="REVOKED").exists()
            assert user in admins(station.department)
            assess_station_lifecycle(actor=user, station=station, action="deactivate")
            current.append(user)
        first, second, third = current
        assert verify_totp(user=second, token=_current_token(TOTPDevice.objects.get(user=second)))
        with pytest.raises(PermissionDenied):
            grant_station_admin(actor=first, user=second, station=station)
        membership = DepartmentMembership.objects.get(pk=memberships[1].pk)
        suspend_department_admin(actor=first, membership=membership)
        second.refresh_from_db()
        assert not second.is_active
        reinstate_department_admin(actor=first, membership=membership)
        second.refresh_from_db()
        assert second.is_active
        change_administrator_email(
            actor=third,
            user=second,
            department=station.department,
            new_email="updated@example.test",
            confirm_email="updated@example.test",
            password="password",
            token=_current_token(TOTPDevice.objects.get(user=third)),
        )
        second.refresh_from_db()
        assert second.email == "updated@example.test"
        permanently_remove_administrator(
            actor=first,
            user=second,
            department=station.department,
            password="password",
            token=_current_token(TOTPDevice.objects.get(user=first)),
        )
        second.refresh_from_db()
        assert second.offboarded_at and not second.is_active
