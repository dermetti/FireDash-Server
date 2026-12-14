# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Non-sensitive PostgreSQL catalog snapshots for migration transition tests."""

import os
import re
import shutil
import subprocess
import time
from contextlib import contextmanager
from copy import deepcopy
from uuid import uuid4

import sqlparse
from django.db import DatabaseError, connections
from psycopg import errors, sql


def schema_dump_available():
    return bool(os.environ.get("FIREDASH_TEST_PG_DUMP_CONTAINER") or shutil.which("pg_dump"))


def schema_dump(connection):
    """Dump disposable schema only, using PG17's client in the CI service."""
    if not connection.settings_dict["NAME"].startswith("test_baseline_"):
        raise ValueError("Schema dumps are restricted to disposable baseline databases")
    config = connection.settings_dict
    container = os.environ.get("FIREDASH_TEST_PG_DUMP_CONTAINER")
    prefix = ["docker", "exec", "-e", "PGPASSWORD", container] if container else []
    command = [
        *prefix,
        "pg_dump",
        "--schema-only",
        "--no-tablespaces",
        "--no-security-labels",
        "--exclude-table=public.django_migrations",
        "--host",
        "127.0.0.1" if container else config["HOST"],
        "--port",
        "5432" if container else str(config["PORT"] or 5432),
        "--username",
        config["USER"],
        "--dbname",
        config["NAME"],
    ]
    result = subprocess.run(
        command,
        env={**os.environ, "PGPASSWORD": config["PASSWORD"]},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode:
        # Never include process environments or connection diagnostics in a test failure.
        raise RuntimeError(f"Disposable schema-only pg_dump failed (exit {result.returncode})")
    return result.stdout


def normalized_schema_dump(dump):
    """Ignore comments, statement ordering and PG17 random restriction tokens.

    Phase 2 retains names, column order, expressions, SQL bodies and privileges.
    """
    dump = re.sub(r"(?m)^\\(?:un)?restrict .*\n?", "", dump)
    return sorted(
        statement.strip()
        for statement in sqlparse.split(sqlparse.format(dump, strip_comments=True))
    )


@contextmanager
def disposable_database():
    """Use only the configured test connection and its empty PostGIS template."""
    from django.conf import settings

    if settings.SETTINGS_MODULE != "config.settings.test":
        raise RuntimeError("Disposable migration validation requires config.settings.test")
    original = connections["default"]
    config = deepcopy(original.settings_dict)
    name = "test_baseline_" + uuid4().hex
    template = config["TEST"]["TEMPLATE"]
    if not re.fullmatch(r"test_baseline_[0-9a-f]{32}", name) or name in (
        original.settings_dict["NAME"],
        template,
    ):
        raise ValueError("Unsafe disposable migration database name")

    config.update(NAME=name, CONN_MAX_AGE=0)
    created = False
    try:
        with original.cursor() as cursor:
            cursor.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(name), sql.Identifier(template)
                )
            )
            created = True

        try:
            disposable = original.__class__(config, alias="default")
            try:
                connections["default"] = disposable
                yield disposable
            finally:
                disposable.close()
        finally:
            connections["default"] = original
    finally:
        if created:
            for attempt in range(1, 6):
                try:
                    with original.cursor() as cursor:
                        cursor.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
                    break
                except (DatabaseError, errors.Error) as exc:
                    pg_error = exc.__cause__ if isinstance(exc, DatabaseError) else exc
                    sqlstate = getattr(pg_error, "sqlstate", None)
                    if sqlstate != errors.ObjectInUse.sqlstate or attempt == 5:
                        exc.add_note(
                            f"DROP DATABASE {name} failed on attempt {attempt}/5 "
                            f"({type(exc).__name__}, SQLSTATE {sqlstate or 'unavailable'})"
                        )
                        raise
                    time.sleep(1)


def catalog(connection):
    """Capture application schema definitions; never read application data."""
    queries = {
        "columns": """
            SELECT c.relname, a.attname, format_type(a.atttypid,a.atttypmod),
                   a.attnotnull, a.attidentity, pg_get_expr(d.adbin,d.adrelid)
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
            LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
            WHERE n.nspname='public' AND c.relkind IN ('r','p') AND c.relname<>'django_migrations'
            ORDER BY c.relname, a.attname
        """,
        "constraints": """
            SELECT c.relname, con.conname, con.contype, pg_get_constraintdef(con.oid),
                   con.condeferrable, con.condeferred, con.convalidated
            FROM pg_constraint con JOIN pg_class c ON c.oid=con.conrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relname<>'django_migrations'
            ORDER BY 1,2,3
        """,
        "indexes": """
            SELECT tablename, indexname, indexdef FROM pg_indexes
            WHERE schemaname='public' AND tablename<>'django_migrations' ORDER BY 1,2
        """,
        "functions": """
            SELECT p.proname, pg_get_function_identity_arguments(p.oid), pg_get_functiondef(p.oid),
                   pg_get_userbyid(p.proowner), p.proacl::text
            FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname='public' AND (p.proname LIKE 'publications_%'
                OR p.proname LIKE 'file_library_%' OR p.proname LIKE 'privacy_%'
                OR p.proname='personnel_prevent_reactivation'
                OR p.proname='reject_audit_event_mutation'
                OR p.proname IN ('retain_audit_events', 'retained_audit_metadata')
                OR p.proname='reject_department_acceptance_mutation')
            ORDER BY 1,2
        """,
        "triggers": """
            SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid), t.tgenabled
            FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND NOT t.tgisinternal ORDER BY 1,2
        """,
        "ownership": """
            SELECT c.relname, c.relkind, pg_get_userbyid(c.relowner), c.relacl::text
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relkind IN ('r','S')
                AND c.relname<>'django_migrations' AND c.relname<>'django_migrations_id_seq'
            ORDER BY 1
        """,
    }
    result = {}
    with connection.cursor() as cursor:
        for key, query in queries.items():
            cursor.execute(query)
            result[key] = cursor.fetchall()
    return result
