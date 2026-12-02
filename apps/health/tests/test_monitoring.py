# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import DatabaseError, OperationalError, connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from psycopg.errors import ConnectionTimeout

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.health import services
from apps.organizations.models import Department, Station
from apps.personnel.models import Person
from apps.publications.models import (
    DatasetKeyGrant,
    DatasetPublication,
    DatasetScopeState,
    DocumentGenerationKeyGrant,
    PublicationJob,
    SignedManifest,
)
from apps.report_transfer.models import ReportTransfer
from apps.tablets.models import AppInstallation, Tablet

pytestmark = pytest.mark.django_db(transaction=True)

NOW = datetime(2026, 12, 1, 15, tzinfo=UTC)
RECENT = NOW - timedelta(seconds=3600)
OLD = RECENT - timedelta(microseconds=1)
Job = PublicationJob.Status
DELIVERY = (DatasetKeyGrant, DocumentGenerationKeyGrant, SignedManifest)


@pytest.fixture(autouse=True)
def evaluation_clock(monkeypatch, settings):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz == UTC
            return NOW

    monkeypatch.setattr(services, "datetime", FixedClock)
    settings.PUBLICATION_JOB_HEARTBEAT_TIMEOUT_SECONDS = 300
    return FixedClock


@pytest.fixture
def department():
    admin = User.objects.create_user(email="operator@example.test", display_name="Test Operator")
    return Department.objects.create(name="Test Department", short_code="MON", created_by=admin)


@pytest.fixture
def installation(department):
    return AppInstallation.objects.create(
        tablet=Tablet.objects.create(department=department, display_name="Test Tablet"),
        installation_uuid=uuid4(),
        credential_hash="a" * 64,
        app_version="1.0.0",
        adopted_app_version="1.0.0",
        app_version_seen_at=NOW,
        hpke_public_key=b"synthetic",
        hpke_ciphersuite="test",
        hpke_key_fingerprint="b" * 64,
        hpke_key_verified_at=NOW,
        adopted_at=NOW,
        authorization_valid_until=NOW + timedelta(days=1),
    )


@pytest.fixture
def publication(department):
    scope = DatasetScopeState.objects.create(
        department=department, dataset_type_code="department_hydrants"
    )
    return make_publication(scope, 1)


def make_publication(scope, version):
    return DatasetPublication.objects.create(
        scope_state=scope,
        dataset_type_code=scope.dataset_type_code,
        department=scope.department,
        version_number=version,
        schema_version=1,
        source_revision=1,
    )


def make_job(department, status, **fields):
    station = Station.objects.create(
        department=department, name="Test Station", short_code=uuid4().hex[:8]
    )
    scope = DatasetScopeState.objects.create(
        scope_type="STATION",
        department=department,
        station=station,
        dataset_type_code="station_personnel",
    )
    return PublicationJob.objects.create(
        scope_type=scope.scope_type,
        scope_state=scope,
        department=department,
        station=station,
        dataset_type_code=scope.dataset_type_code,
        source_revision=1,
        trigger_type=PublicationJob.TriggerType.DATA_CHANGE,
        status=status,
        **fields,
    )


def make_delivery(model, installation, publication, status, completed_at):
    fields = (
        {"state_hash": uuid4().hex, "payload": {"test": "private manifest"}}
        if model is SignedManifest
        else {"publication": publication}
    )
    return model.objects.create(
        app_installation=installation,
        status=status,
        completed_at=completed_at,
        error_message="private delivery diagnostic",
        **fields,
    )


def make_transfer(installation, state, *, issued_at=NOW, expires_at=None, revoked_at=None):
    return ReportTransfer.objects.create(
        installation=installation,
        recipient=Person.objects.create(
            department=installation.tablet.department,
            display_name="Test Recipient",
            incident_commander_email="recipient@example.test",
        ),
        transfer_request_id=uuid4(),
        request_digest="d" * 64,
        recipient_email_digest="e" * 64,
        token_digest=uuid4().hex,
        issued_at=issued_at,
        token_expires_at=expires_at or NOW + timedelta(minutes=5),
        revoked_at=revoked_at,
        mail_state=state,
        mail_code="private_mail_diagnostic",
    )


def evaluate():
    return services.evaluate_health(liveness="not_checked")


def track_monitoring_connection(monkeypatch, wrapper):
    original = services._monitoring_connection

    @contextmanager
    def instrumented():
        with original() as db, db.execute_wrapper(wrapper):
            yield db

    monkeypatch.setattr(services, "_monitoring_connection", instrumented)


def test_empty_schema_utc_and_liveness(settings):
    settings.TIME_ZONE = "Europe/Berlin"
    settings.MONITORING_API_ENABLED = False
    assert evaluate() == {
        "schema_version": 1,
        "status": "ok",
        "checked_at": "2026-12-01T15:00:00Z",
        "checks": {
            "liveness": "not_checked",
            "database": "ok",
            "publication_build": "ok",
            "publication_delivery": "ok",
            "report_transfer": "ok",
            "outbound_mail": "ok",
        },
        "metrics": {
            "publication_jobs_stalled": 0,
            "recent_publication_failures": 0,
            "recent_delivery_failures": 0,
            "recent_mail_failures": 0,
            "recent_mail_unknown": 0,
            "stalled_report_transfers": 0,
        },
        "issues": [],
    }
    assert services.evaluate_health(liveness="ok")["checks"]["liveness"] == "ok"


@pytest.mark.parametrize(
    ("heartbeat_age", "start_age", "status", "count", "issues"),
    [
        (25, 900, "ok", 0, []),
        (300, 900, "ok", 0, []),
        (301, 900, "critical", 1, ["publication_job_stalled"]),
        (None, 301, "critical", 1, ["publication_job_stalled"]),
        (None, 300, "unknown", None, ["publication_heartbeat_missing"]),
        (None, 25, "unknown", None, ["publication_heartbeat_missing"]),
        (None, None, "unknown", None, ["publication_heartbeat_missing"]),
    ],
)
def test_running_heartbeat_boundaries(department, heartbeat_age, start_age, status, count, issues):
    make_job(
        department,
        Job.RUNNING,
        heartbeat_at=NOW - timedelta(seconds=heartbeat_age) if heartbeat_age is not None else None,
        started_at=NOW - timedelta(seconds=start_age) if start_age is not None else None,
    )
    result = evaluate()
    assert result["checks"]["publication_build"] == result["status"] == status
    assert result["metrics"]["publication_jobs_stalled"] == count
    assert result["issues"] == issues


def test_simultaneous_stalled_missing_and_failed_jobs(department):
    make_job(department, Job.RUNNING, heartbeat_at=OLD)
    make_job(department, Job.RUNNING)
    make_job(department, Job.FAILED, completed_at=RECENT)

    result = evaluate()

    assert result["status"] == "critical"
    assert result["checks"]["publication_build"] == "critical"
    assert result["metrics"]["publication_jobs_stalled"] is None
    assert result["metrics"]["recent_publication_failures"] == 1
    assert result["issues"] == [
        "publication_job_stalled",
        "publication_heartbeat_missing",
        "publication_job_failed",
    ]


def test_build_history_excludes_normal_scheduled_and_terminal_nonfailure_jobs(department):
    make_job(department, Job.FAILED, completed_at=OLD)
    make_job(department, Job.PENDING)
    make_job(department, Job.PENDING, not_before=NOW + timedelta(hours=9))
    for status in (Job.CANCELLED, Job.OBSOLETE, Job.SUCCEEDED):
        make_job(department, status, completed_at=NOW, heartbeat_at=OLD)

    assert evaluate()["status"] == "ok"
    make_job(department, Job.FAILED, completed_at=RECENT)
    make_job(department, Job.FAILED, completed_at=NOW)

    result = evaluate()
    assert result["status"] == "degraded"
    assert result["metrics"]["recent_publication_failures"] == 2
    assert result["issues"] == ["publication_job_failed"]


def test_build_completion_after_reference_is_counted_in_subsequent_evaluation(
    department, evaluation_clock
):
    completion = NOW + timedelta(microseconds=1)
    make_job(department, Job.FAILED, completed_at=completion)

    result = evaluate()
    assert result["checks"]["publication_build"] == result["status"] == "ok"
    assert result["metrics"]["recent_publication_failures"] == 0
    assert result["issues"] == []

    make_job(department, Job.FAILED, completed_at=NOW)
    result = evaluate()
    assert result["checks"]["publication_build"] == result["status"] == "degraded"
    assert result["metrics"]["recent_publication_failures"] == 1
    assert result["issues"] == ["publication_job_failed"]

    with patch.object(evaluation_clock, "now", return_value=completion):
        result = evaluate()
    assert result["checked_at"] == "2026-12-01T15:00:00.000001Z"
    assert result["checks"]["publication_build"] == result["status"] == "degraded"
    assert result["metrics"]["recent_publication_failures"] == 2
    assert result["issues"] == ["publication_job_failed"]


def test_missing_build_completion_keeps_independent_findings(department):
    make_job(department, Job.FAILED, completed_at=None)

    result = evaluate()
    assert result["checks"]["publication_build"] == result["status"] == "unknown"
    assert result["metrics"]["recent_publication_failures"] is None
    assert result["issues"] == ["monitoring_unavailable"]

    make_job(department, Job.FAILED, completed_at=RECENT)
    make_job(department, Job.RUNNING, heartbeat_at=OLD)

    result = evaluate()

    assert result["status"] == "critical"
    assert result["metrics"]["publication_jobs_stalled"] == 1
    assert result["metrics"]["recent_publication_failures"] is None
    assert result["issues"] == [
        "publication_job_stalled",
        "publication_job_failed",
        "monitoring_unavailable",
    ]


@pytest.mark.parametrize("timeout", [0, -1, "300", True, 10**20])
def test_invalid_heartbeat_timeout_does_not_hide_recent_failure(department, settings, timeout):
    settings.PUBLICATION_JOB_HEARTBEAT_TIMEOUT_SECONDS = timeout
    make_job(department, Job.FAILED, completed_at=NOW)

    result = evaluate()

    assert result["status"] == "unknown"
    assert result["metrics"]["publication_jobs_stalled"] is None
    assert result["metrics"]["recent_publication_failures"] == 1
    assert result["issues"] == ["publication_job_failed", "monitoring_unavailable"]


def test_delivery_sums_records_across_models_and_excludes_other_states(installation, publication):
    version = 1
    for model in DELIVERY:
        for status, completed in (
            (model.Status.FAILED, RECENT),
            (model.Status.FAILED, OLD),
            (model.Status.PENDING, None),
            (model.Status.RUNNING, None),
            (model.Status.READY, NOW),
            ("OBSOLETE" if model is SignedManifest else "REVOKED", NOW),
        ):
            version += 1
            related = (
                publication
                if completed == RECENT
                else make_publication(publication.scope_state, version)
            )
            make_delivery(model, installation, related, status, completed)

    result = evaluate()
    assert result["checks"]["publication_delivery"] == result["status"] == "degraded"
    assert result["metrics"]["recent_delivery_failures"] == 3
    assert result["issues"] == ["publication_delivery_failed"]


@pytest.mark.parametrize("model", DELIVERY)
def test_delivery_completion_after_reference_preserves_reliable_total(
    installation, publication, model
):
    make_delivery(model, installation, publication, "FAILED", NOW + timedelta(microseconds=1))

    result = evaluate()
    assert result["checks"]["publication_delivery"] == result["status"] == "ok"
    assert result["metrics"]["recent_delivery_failures"] == 0
    assert result["issues"] == []

    recent_publication = make_publication(publication.scope_state, 2)
    make_delivery(model, installation, recent_publication, "FAILED", NOW)
    result = evaluate()
    assert result["checks"]["publication_delivery"] == result["status"] == "degraded"
    assert result["metrics"]["recent_delivery_failures"] == 1
    assert result["issues"] == ["publication_delivery_failed"]


def test_missing_delivery_completion_keeps_confirmed_failure(installation, publication):
    make_delivery(DatasetKeyGrant, installation, publication, "FAILED", NOW)
    make_delivery(DocumentGenerationKeyGrant, installation, publication, "FAILED", None)

    result = evaluate()

    assert result["checks"]["publication_delivery"] == result["status"] == "unknown"
    assert result["metrics"]["recent_delivery_failures"] is None
    assert result["issues"] == ["publication_delivery_failed", "monitoring_unavailable"]


def test_report_processing_and_mail_have_independent_boundaries(installation):
    make_transfer(installation, "PROCESSING")
    make_transfer(installation, "PROCESSING", issued_at=NOW - timedelta(seconds=600))
    make_transfer(installation, "PROCESSING", issued_at=OLD, expires_at=NOW)
    make_transfer(installation, "PROCESSING", issued_at=OLD, revoked_at=NOW)
    make_transfer(installation, "SENT", issued_at=OLD)
    make_transfer(installation, "FAILED", issued_at=OLD)
    make_transfer(installation, "UNKNOWN", issued_at=OLD)
    assert evaluate()["status"] == "ok"

    make_transfer(installation, "FAILED", issued_at=RECENT, expires_at=NOW)
    make_transfer(installation, "FAILED", revoked_at=NOW)
    make_transfer(installation, "UNKNOWN", issued_at=RECENT, revoked_at=NOW)
    mail_only = evaluate()
    assert mail_only["checks"]["report_transfer"] == "ok"
    assert mail_only["checks"]["outbound_mail"] == "degraded"

    make_transfer(installation, "PROCESSING", issued_at=NOW - timedelta(seconds=601))
    make_transfer(installation, "PROCESSING", issued_at=OLD)
    result = evaluate()

    assert result["checks"]["report_transfer"] == result["checks"]["outbound_mail"] == "degraded"
    assert result["metrics"]["stalled_report_transfers"] == 2
    assert result["metrics"]["recent_mail_failures"] == 2
    assert result["metrics"]["recent_mail_unknown"] == 1
    assert result["issues"] == [
        "report_transfer_stalled",
        "report_mail_failed",
        "report_mail_unknown",
    ]


@pytest.mark.parametrize(
    ("error", "status", "issue"),
    [
        (OperationalError("private connection detail"), "critical", "database_unavailable"),
        (DatabaseError("private monitoring detail"), "unknown", "monitoring_unavailable"),
    ],
)
def test_failed_database_probe_skips_components(monkeypatch, error, status, issue):
    statements = []

    def track(execute, sql, params, many, context):
        statements.append(sql)
        return execute(sql, params, many, context)

    track_monitoring_connection(monkeypatch, track)
    with patch.object(services, "check_postgis", side_effect=error):
        result = evaluate()

    assert result["status"] == result["checks"]["database"] == status
    assert list(result["checks"].values()) == ["not_checked", status] + ["unknown"] * 4
    assert set(result["metrics"].values()) == {None}
    assert result["issues"] == [issue]
    assert len(statements) == 2
    assert "private" not in repr(result)


def test_connect_timeout_keeps_database_status_unknown(monkeypatch):
    backend = type(connections["default"])
    original_connect = backend.get_new_connection

    def time_out(self, params):
        if self.alias == services._MONITORING_ALIAS:
            raise ConnectionTimeout("private connection detail")
        return original_connect(self, params)

    monkeypatch.setattr(backend, "get_new_connection", time_out)
    result = evaluate()

    assert result["checks"]["database"] == result["status"] == "unknown"
    assert result["issues"] == ["monitoring_unavailable"]
    assert set(result["metrics"].values()) == {None}


@pytest.mark.parametrize(
    ("failed_field", "status", "stalled", "failures", "issue"),
    [
        ("heartbeat_at", "unknown", None, 1, "publication_job_failed"),
        ("completed_at", "critical", 1, None, "publication_job_stalled"),
    ],
)
def test_build_queries_preserve_independent_observations(
    monkeypatch, department, failed_field, status, stalled, failures, issue
):
    make_job(department, Job.RUNNING, heartbeat_at=OLD)
    make_job(department, Job.FAILED, completed_at=NOW)

    def fail_build_query(execute, sql, params, many, context):
        if PublicationJob._meta.db_table in sql and failed_field in sql:
            return execute("SELECT 1 / 0", None, False, context)
        return execute(sql, params, many, context)

    track_monitoring_connection(monkeypatch, fail_build_query)
    result = evaluate()

    assert result["checks"]["publication_build"] == result["status"] == status
    assert result["metrics"]["publication_jobs_stalled"] == stalled
    assert result["metrics"]["recent_publication_failures"] == failures
    assert result["issues"] == [issue, "monitoring_unavailable"]


def test_undefined_postgis_function_is_confirmed_unavailable(monkeypatch):
    def simulate_without_postgis(execute, sql, params, many, context):
        if sql == "SELECT postgis_version()":
            return execute("SELECT missing_test_postgis_function()", None, False, context)
        return execute(sql, params, many, context)

    track_monitoring_connection(monkeypatch, simulate_without_postgis)

    result = evaluate()
    assert result["status"] == result["checks"]["database"] == "critical"
    assert result["issues"] == ["database_unavailable"]
    assert set(result["metrics"].values()) == {None}


def test_aborted_query_rolls_back_preserving_findings_and_later_checks(
    monkeypatch, department, installation, publication
):
    make_job(department, Job.RUNNING, heartbeat_at=OLD)
    make_delivery(DatasetKeyGrant, installation, publication, "FAILED", NOW)
    make_delivery(SignedManifest, installation, publication, "FAILED", NOW)
    make_transfer(installation, "FAILED")

    def fail_one_delivery_model(execute, sql, params, many, context):
        if DocumentGenerationKeyGrant._meta.db_table in sql:
            return execute("SELECT 1 / 0", None, False, context)
        return execute(sql, params, many, context)

    track_monitoring_connection(monkeypatch, fail_one_delivery_model)
    result = evaluate()

    assert result["status"] == "critical"
    assert result["checks"]["database"] == "ok"
    assert result["checks"]["publication_delivery"] == "unknown"
    assert result["checks"]["outbound_mail"] == "degraded"
    assert result["metrics"]["publication_jobs_stalled"] == 1
    assert result["metrics"]["recent_delivery_failures"] is None
    assert result["metrics"]["recent_mail_failures"] == 1
    assert result["issues"] == [
        "publication_job_stalled",
        "publication_delivery_failed",
        "report_mail_failed",
        "monitoring_unavailable",
    ]


def test_later_delivery_evidence_survives_earlier_query_failure(
    monkeypatch, installation, publication
):
    make_delivery(SignedManifest, installation, publication, "FAILED", NOW)

    def fail_first_delivery_model(execute, sql, params, many, context):
        if DatasetKeyGrant._meta.db_table in sql:
            return execute("SELECT 1 / 0", None, False, context)
        return execute(sql, params, many, context)

    track_monitoring_connection(monkeypatch, fail_first_delivery_model)
    result = evaluate()

    assert result["status"] == "unknown"
    assert result["metrics"]["recent_delivery_failures"] is None
    assert result["issues"] == ["publication_delivery_failed", "monitoring_unavailable"]


def test_budget_exhaustion_starts_no_further_queries(monkeypatch, department):
    make_job(department, Job.RUNNING, heartbeat_at=OLD)
    clock = [100.0]
    statements = []
    monkeypatch.setattr(services, "monotonic", lambda: clock[0])

    def exhaust_after_stalled_check(execute, sql, params, many, context):
        statements.append(sql)
        result = execute(sql, params, many, context)
        if PublicationJob._meta.db_table in sql:
            clock[0] += services.DATABASE_BUDGET_SECONDS
        return result

    track_monitoring_connection(monkeypatch, exhaust_after_stalled_check)
    result = evaluate()

    assert len(statements) == 6  # Transaction setup and one SELECT per completed check.
    assert result["status"] == "critical"
    assert result["metrics"]["publication_jobs_stalled"] == 1
    assert result["metrics"]["recent_publication_failures"] is None
    assert result["checks"]["report_transfer"] == "unknown"
    assert result["issues"] == ["publication_job_stalled", "monitoring_unavailable"]


def test_postgresql_statement_timeout(monkeypatch):
    monkeypatch.setattr(services, "DATABASE_BUDGET_SECONDS", 1)
    sqlstates = []

    def make_readiness_statement_slow(execute, sql, params, many, context):
        if sql == "SELECT postgis_version()":
            try:
                return execute("SELECT pg_sleep(3)", None, False, context)
            except DatabaseError as error:
                sqlstates.append(getattr(error.__cause__, "sqlstate", None))
                raise
        return execute(sql, params, many, context)

    track_monitoring_connection(monkeypatch, make_readiness_statement_slow)
    result = evaluate()

    assert sqlstates == ["57014"]
    assert result["status"] == result["checks"]["database"] == "unknown"
    assert result["issues"] == ["monitoring_unavailable"]
    assert set(result["metrics"].values()) == {None}


def test_postgresql_lock_timeout_and_connection_cleanup(monkeypatch):
    monkeypatch.setattr(services, "LOCK_TIMEOUT_MS", 75)
    sqlstates = []
    monitor = []

    def record_lock_timeout(execute, sql, params, many, context):
        monitor.append(context["connection"])
        try:
            return execute(sql, params, many, context)
        except DatabaseError as error:
            sqlstates.append(getattr(error.__cause__, "sqlstate", None))
            raise

    def connection_settings():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT current_setting('statement_timeout'), current_setting('lock_timeout'), "
                "current_setting('transaction_read_only')"
            )
            return cursor.fetchone()

    track_monitoring_connection(monkeypatch, record_lock_timeout)
    before = connection_settings()
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                "LOCK TABLE publications_documentgenerationkeygrant IN ACCESS EXCLUSIVE MODE"
            )
        result = evaluate()
        assert connection_settings() == before

    assert sqlstates == ["55P03"]
    assert result["status"] == result["checks"]["publication_delivery"] == "unknown"
    assert result["metrics"]["recent_delivery_failures"] is None
    assert result["metrics"]["recent_mail_failures"] == 0
    assert connection_settings() == before
    assert monitor[0].connection is None
    with pytest.raises(connections.exception_class):
        connections[services._MONITORING_ALIAS]


def test_postgresql_rejects_writes_inside_monitoring_transaction(monkeypatch, department):
    row = make_job(department, Job.RUNNING, heartbeat_at=OLD)
    sqlstates = []

    def attempt_write(execute, sql, params, many, context):
        if PublicationJob._meta.db_table in sql:
            try:
                return execute("DELETE FROM publications_publicationjob", None, False, context)
            except DatabaseError as error:
                sqlstates.append(getattr(error.__cause__, "sqlstate", None))
                raise
        return execute(sql, params, many, context)

    track_monitoring_connection(monkeypatch, attempt_write)
    result = evaluate()

    assert sqlstates == ["25006", "25006"]
    assert PublicationJob.objects.filter(pk=row.pk, status=Job.RUNNING).exists()
    assert result["checks"]["publication_build"] == "unknown"
    assert result["checks"]["publication_delivery"] == "ok"


def test_read_only_and_constant_query_count(
    monkeypatch, installation, publication, record_property
):
    query_batches = []
    original = services._monitoring_connection

    @contextmanager
    def capture_queries():
        with original() as db, CaptureQueriesContext(db) as queries:
            yield db
        query_batches.append([entry["sql"] for entry in queries.captured_queries])

    monkeypatch.setattr(services, "_monitoring_connection", capture_queries)
    side_effects = [
        "apps.publications.services.recover_stale_jobs",
        "apps.publications.services.claim_next_job",
        "apps.publications.signing_keys.active_publication_signing_key",
        "apps.publications.document_v2._kek",
        "apps.report_transfer.transfers.send_link",
        "apps.report_transfer.transfers.resolve_department_mail_provider",
        "apps.report_transfer.contract.decrypt_and_validate",
        "apps.report_transfer.services.cleanup",
        "apps.report_transfer.storage.payload_path",
    ]
    baseline = evaluate()
    assert baseline["status"] == "ok"
    for index in range(100):
        related = make_publication(publication.scope_state, index + 2)
        for model in DELIVERY:
            make_delivery(model, installation, related, "FAILED", NOW)
        make_transfer(installation, "FAILED", revoked_at=NOW)
    PublicationJob.objects.bulk_create(
        [
            PublicationJob(
                scope_state=publication.scope_state,
                department=publication.department,
                dataset_type_code=publication.dataset_type_code,
                source_revision=1,
                trigger_type=PublicationJob.TriggerType.DATA_CHANGE,
                status=Job.FAILED,
                completed_at=NOW,
            )
            for _ in range(100)
        ]
    )
    models = (PublicationJob, *DELIVERY, ReportTransfer, AuditEvent)
    before = [list(model.objects.order_by("pk").values()) for model in models]
    with ExitStack() as stack:
        mocks = [stack.enter_context(patch(target)) for target in side_effects]
        started = monotonic()
        result = evaluate()
        record_property("populated_evaluation_seconds", monotonic() - started)
        for mock in mocks:
            mock.assert_not_called()

    assert result["status"] == "degraded"
    assert result["metrics"]["recent_publication_failures"] == 100
    assert result["metrics"]["recent_delivery_failures"] == 300
    assert result["metrics"]["recent_mail_failures"] == 100
    assert [list(model.objects.order_by("pk").values()) for model in models] == before
    record_property("empty_queries", len(query_batches[0]))
    record_property("populated_queries", len(query_batches[1]))
    assert len(query_batches[0]) == len(query_batches[1])
    sql = "\n".join(query_batches[1]).lower()
    assert "count(" in sql
    for field in (
        "payload",
        "signature",
        "wrapped_",
        "error_message",
        "mail_code",
        "digest",
        "_id",
    ):
        assert field not in sql
