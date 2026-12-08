# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call
from uuid import UUID

import pytest
from django.db import DatabaseError, OperationalError, connections
from psycopg import errors

from tools import migration_catalog

NAME = "test_baseline_" + "a" * 32
CREATE = f'CREATE DATABASE "{NAME}" TEMPLATE "test_template"'
DROP = f'DROP DATABASE "{NAME}"'


@pytest.fixture
def lifecycle(monkeypatch):
    original = MagicMock()
    disposable = Mock()
    original.settings_dict = {"NAME": "test_default", "TEST": {"TEMPLATE": "test_template"}}
    original.__class__ = Mock(return_value=disposable)
    registry = {"default": original}
    cursor = original.cursor.return_value.__enter__.return_value
    events = Mock()
    events.attach_mock(disposable.close, "close")
    events.attach_mock(cursor.execute, "execute")
    sleep = Mock()
    events.attach_mock(sleep, "sleep")
    monkeypatch.setattr(migration_catalog, "connections", registry)
    monkeypatch.setattr(migration_catalog, "time", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(migration_catalog, "uuid4", lambda: UUID(hex="a" * 32))

    def execute(statement):
        sql = statement.as_string()
        if sql == DROP:
            assert registry["default"] is original
        return sql

    cursor.execute.side_effect = execute
    return SimpleNamespace(
        original=original,
        disposable=disposable,
        registry=registry,
        cursor=cursor,
        events=events,
        execute=execute,
    )


def test_drops_exact_database_after_closing_disposable(lifecycle):
    with migration_catalog.disposable_database() as db:
        assert db is lifecycle.disposable
        assert lifecycle.registry["default"] is db

    create, close, drop = lifecycle.events.mock_calls
    assert create.args[0].as_string() == CREATE
    assert close == call.close()
    assert drop.args[0].as_string() == DROP
    assert lifecycle.registry["default"] is lifecycle.original


@pytest.mark.parametrize(
    ("wrapped", "failures"),
    [(True, 1), (False, 1), (True, 5)],
)
def test_retries_object_in_use(lifecycle, wrapped, failures):
    attempts = 0

    def execute(statement):
        nonlocal attempts
        if lifecycle.execute(statement) == DROP:
            attempts += 1
            if attempts <= failures:
                pg_error = errors.ObjectInUse()
                if wrapped:
                    raise OperationalError() from pg_error
                raise pg_error

    lifecycle.cursor.execute.side_effect = execute

    if failures == 5:
        with pytest.raises(OperationalError) as raised, migration_catalog.disposable_database():
            pass
        assert raised.value.__notes__ == [
            f"DROP DATABASE {NAME} failed on attempt 5/5 (OperationalError, SQLSTATE 55006)"
        ]
        assert attempts == 5
    else:
        with migration_catalog.disposable_database():
            pass
        assert attempts == 2

    drop_events = lifecycle.events.mock_calls[2:]
    assert [event[0] for event in drop_events] == ["execute", "sleep"] * (attempts - 1) + [
        "execute"
    ]
    assert all(event == call.sleep(1) for event in drop_events[1::2])


@pytest.mark.parametrize("with_cause", [True, False])
def test_unrelated_drop_error_propagates_with_body_failure(lifecycle, with_cause):
    body_error = ValueError()
    drop_error = OperationalError("object in use")

    def execute(statement):
        if lifecycle.execute(statement) == DROP:
            if with_cause:
                try:
                    raise errors.InsufficientPrivilege()
                except errors.InsufficientPrivilege as cause:
                    raise drop_error from cause
            raise drop_error

    lifecycle.cursor.execute.side_effect = execute

    with pytest.raises(OperationalError) as raised, migration_catalog.disposable_database():
        raise body_error

    assert raised.value is drop_error
    chain = raised.value.__cause__ or raised.value
    assert chain.__context__ is body_error
    expected_state = "42501" if with_cause else "unavailable"
    assert raised.value.__notes__ == [
        f"DROP DATABASE {NAME} failed on attempt 1/5 (OperationalError, SQLSTATE {expected_state})"
    ]
    assert [event[0] for event in lifecycle.events.mock_calls] == ["execute", "close", "execute"]


@pytest.mark.parametrize("stage", ["body", "initialize", "close", "create_cursor_exit"])
def test_restores_original_and_drops_after_lifecycle_failure(lifecycle, stage):
    failure = RuntimeError()
    if stage == "initialize":
        lifecycle.original.__class__.side_effect = failure
    elif stage == "close":
        lifecycle.disposable.close.side_effect = failure
    elif stage == "create_cursor_exit":
        lifecycle.original.cursor.return_value.__exit__.side_effect = [failure, None]

    with pytest.raises(RuntimeError) as raised, migration_catalog.disposable_database():
        if stage == "body":
            raise failure

    assert raised.value is failure
    assert lifecycle.registry["default"] is lifecycle.original
    assert [args[0].as_string() for args, _ in lifecycle.cursor.execute.call_args_list] == [
        CREATE,
        DROP,
    ]


@pytest.mark.parametrize("target", ["invalid", "default", "template"])
def test_rejects_unsafe_target(lifecycle, monkeypatch, target):
    if target == "invalid":
        monkeypatch.setattr(migration_catalog, "uuid4", lambda: SimpleNamespace(hex="z" * 32))
    elif target == "default":
        lifecycle.original.settings_dict["NAME"] = NAME
    else:
        lifecycle.original.settings_dict["TEST"]["TEMPLATE"] = NAME

    with pytest.raises(ValueError, match="Unsafe"), migration_catalog.disposable_database():
        pytest.fail("Unsafe context opened")

    lifecycle.original.cursor.assert_not_called()


def test_rejects_non_test_settings(lifecycle, settings):
    settings.SETTINGS_MODULE = "config.settings.production"
    with pytest.raises(RuntimeError, match="requires config.settings.test"):
        with migration_catalog.disposable_database():
            pytest.fail("Non-test context opened")

    lifecycle.original.cursor.assert_not_called()


def test_failed_create_does_not_drop(lifecycle):
    lifecycle.cursor.execute.side_effect = errors.DuplicateDatabase
    with pytest.raises(errors.DuplicateDatabase), migration_catalog.disposable_database():
        pytest.fail("Context opened after failed creation")

    assert lifecycle.cursor.execute.call_count == 1
    assert lifecycle.cursor.execute.call_args.args[0].as_string() == CREATE
    assert lifecycle.registry["default"] is lifecycle.original


@pytest.mark.django_db(transaction=True)
def test_postgresql_retries_drop_after_independent_connection_closes(monkeypatch):
    original = connections["default"]
    drop_errors: list[DatabaseError] = []
    observed_delays: list[float] = []

    def observe_drop(execute, statement, params, many, context):
        try:
            return execute(statement, params, many, context)
        except DatabaseError as exc:
            if statement.as_string().startswith("DROP DATABASE "):
                drop_errors.append(exc)
            raise

    def release_blocking_connection(delay):
        assert blocker is not None
        observed_delays.append(delay)
        blocker.close()

    monkeypatch.setattr(
        migration_catalog, "time", SimpleNamespace(sleep=release_blocking_connection)
    )
    blocker = None
    try:
        with original.execute_wrapper(observe_drop), migration_catalog.disposable_database() as db:
            blocker = type(db)(db.settings_dict.copy(), alias="default")
            blocker.ensure_connection()
            db.ensure_connection()
            name = db.settings_dict["NAME"]
    finally:
        if blocker is not None:
            blocker.close()

    assert connections["default"] is original
    assert db.connection is None
    assert observed_delays == [1]
    (drop_error,) = drop_errors
    assert isinstance(drop_error, OperationalError)
    assert isinstance(drop_error.__cause__, errors.ObjectInUse)
    assert drop_error.__cause__.sqlstate == "55006"
    with original.cursor() as cursor:
        cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname = %s)", [name])
        assert cursor.fetchone() == (False,)
