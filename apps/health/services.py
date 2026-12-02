# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from time import monotonic
from typing import Literal, TypedDict, TypeVar

from django.conf import settings
from django.db import DatabaseError, OperationalError, connections, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import Count, Model, Q, QuerySet, Value
from psycopg.errors import ConnectionTimeout

from apps.publications.models import (
    DatasetKeyGrant,
    DocumentGenerationKeyGrant,
    PublicationJob,
    SignedManifest,
)
from apps.report_transfer.models import ReportTransfer

OBSERVATION_SECONDS = 3600
REPORT_PROCESSING_SECONDS = 600
DATABASE_BUDGET_SECONDS = 5
LOCK_TIMEOUT_MS = 500
_MONITORING_ALIAS = "_health_monitoring"

Status = Literal["ok", "degraded", "unknown", "critical"]
Liveness = Literal["ok", "not_checked"]
Issue = Literal[
    "database_unavailable",
    "publication_job_stalled",
    "publication_heartbeat_missing",
    "publication_job_failed",
    "publication_delivery_failed",
    "report_transfer_stalled",
    "report_mail_failed",
    "report_mail_unknown",
    "monitoring_unavailable",
]
ISSUE_ORDER: tuple[Issue, ...] = (
    "database_unavailable",
    "publication_job_stalled",
    "publication_heartbeat_missing",
    "publication_job_failed",
    "publication_delivery_failed",
    "report_transfer_stalled",
    "report_mail_failed",
    "report_mail_unknown",
    "monitoring_unavailable",
)
STATUS_ORDER: tuple[Status, ...] = ("ok", "degraded", "unknown", "critical")


class HealthChecks(TypedDict):
    liveness: Liveness
    database: Status
    publication_build: Status
    publication_delivery: Status
    report_transfer: Status
    outbound_mail: Status


class HealthMetrics(TypedDict):
    publication_jobs_stalled: int | None
    recent_publication_failures: int | None
    recent_delivery_failures: int | None
    recent_mail_failures: int | None
    recent_mail_unknown: int | None
    stalled_report_transfers: int | None


class HealthResult(TypedDict):
    schema_version: Literal[1]
    status: Status
    checked_at: str
    checks: HealthChecks
    metrics: HealthMetrics
    issues: list[Issue]


def check_postgis(connection: BaseDatabaseWrapper) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT postgis_version()")
        cursor.fetchone()


class _DatabaseUnavailable(Exception):
    pass


class _BudgetExhausted(Exception):
    pass


def _is_database_unavailable(error: DatabaseError, *, postgis_probe: bool = False) -> bool:
    cause = error.__cause__
    if isinstance(cause, ConnectionTimeout):
        return False
    sqlstate = getattr(cause, "sqlstate", None)
    # A missing or inaccessible PostGIS function is a confirmed probe failure.
    if postgis_probe and sqlstate in {"42501", "42883", "58P01"}:
        return True
    if isinstance(sqlstate, str) and (
        sqlstate.startswith(("08", "28")) or sqlstate in {"3D000", "57P01", "57P02", "57P03"}
    ):
        return True
    # libpq connection failures often have no server SQLSTATE.
    return isinstance(error, OperationalError) and sqlstate is None


@contextmanager
def _monitoring_connection() -> Iterator[BaseDatabaseWrapper]:
    default = connections["default"]
    options = dict(default.settings_dict["OPTIONS"])
    options.pop("pool", None)
    # Scope the startup limits to this connection, including Django's backend setup.
    options["connect_timeout"] = DATABASE_BUDGET_SECONDS
    options["options"] = (
        f"{options.get('options', '')} -c statement_timeout={DATABASE_BUDGET_SECONDS * 1000}"
        f" -c lock_timeout={LOCK_TIMEOUT_MS}"
    ).strip()
    connection = type(default)(
        {**default.settings_dict, "OPTIONS": options, "AUTOCOMMIT": True},
        alias=_MONITORING_ALIAS,
    )
    # Django ORM and atomic() resolve aliases through this thread-local handler.
    connections[_MONITORING_ALIAS] = connection
    try:
        try:
            connection.ensure_connection()
        except DatabaseError as error:
            if _is_database_unavailable(error):
                raise _DatabaseUnavailable from None
            raise
        yield connection
    finally:
        try:
            connection.close()
        finally:
            del connections[_MONITORING_ALIAS]


T = TypeVar("T")


class _Queries:
    def __init__(self, connection: BaseDatabaseWrapper, deadline: float, issues: set[Issue]):
        self.connection = connection
        self.deadline = deadline
        self.issues = issues

    def _remaining_ms(self) -> int:
        remaining = int((self.deadline - monotonic()) * 1000)
        if remaining <= 0:
            raise _BudgetExhausted
        return remaining

    def run(self, query: Callable[[], T]) -> T | None:
        observation = None
        try:
            self._remaining_ms()
            if self.connection.connection is None or self.connection.connection.closed:
                self.issues.add("monitoring_unavailable")
                return None
            # A failed statement rolls back only this check. Observations from
            # other transactions remain usable, and there is no reconnect loop.
            with transaction.atomic(using=_MONITORING_ALIAS, durable=True):
                with self.connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION READ ONLY")
                    remaining = self._remaining_ms()
                    cursor.execute(
                        "SELECT set_config('statement_timeout', %s, true), "
                        "set_config('lock_timeout', %s, true)",
                        [f"{remaining}ms", f"{min(remaining, LOCK_TIMEOUT_MS)}ms"],
                    )
                self._remaining_ms()
                observation = query()
        except _DatabaseUnavailable:
            raise
        except Exception:
            self.issues.add("monitoring_unavailable")
        return observation

    def database_available(self) -> bool:
        try:
            check_postgis(self.connection)
        except DatabaseError as error:
            if _is_database_unavailable(error, postgis_probe=True):
                raise _DatabaseUnavailable from None
            raise
        return True


def _heartbeat_cutoff(now: datetime) -> datetime | None:
    seconds = getattr(settings, "PUBLICATION_JOB_HEARTBEAT_TIMEOUT_SECONDS", None)
    if type(seconds) is not int or seconds <= 0:
        return None
    try:
        return now - timedelta(seconds=seconds)
    except OverflowError:
        return None


def _stalled_jobs(cutoff: datetime) -> tuple[int, int]:
    missing = Q(heartbeat_at__isnull=True)
    counts = (
        PublicationJob.objects.using(_MONITORING_ALIAS)
        .filter(status=PublicationJob.Status.RUNNING)
        .filter(Q(heartbeat_at__lt=cutoff) | missing)
        .aggregate(
            stalled=Count(
                Value(1), filter=Q(heartbeat_at__lt=cutoff) | (missing & Q(started_at__lt=cutoff))
            ),
            unresolved=Count(
                Value(1), filter=missing & (Q(started_at__isnull=True) | Q(started_at__gte=cutoff))
            ),
        )
    )
    return counts["stalled"], counts["unresolved"]


def _failure_counts(failed: QuerySet[Model], since: datetime, now: datetime) -> tuple[int, int]:
    missing = Q(completed_at__isnull=True)
    counts = failed.filter(Q(completed_at__gte=since) | missing).aggregate(
        recent=Count(Value(1), filter=Q(completed_at__lte=now)),
        unreliable=Count(Value(1), filter=missing | Q(completed_at__gt=now)),
    )
    return counts["recent"], counts["unreliable"]


def _publication_build(
    queries: _Queries, now: datetime, since: datetime, metrics: HealthMetrics, issues: set[Issue]
) -> Status:
    cutoff = _heartbeat_cutoff(now)
    stalled = None if cutoff is None else queries.run(lambda: _stalled_jobs(cutoff))
    heartbeat_status: Status = "unknown"
    if stalled is None:
        issues.add("monitoring_unavailable")
    else:
        count, unresolved = stalled
        if count:
            issues.add("publication_job_stalled")
        if unresolved:
            issues.add("publication_heartbeat_missing")
        else:
            metrics["publication_jobs_stalled"] = count
        heartbeat_status = "critical" if count else "unknown" if unresolved else "ok"

    failures = queries.run(
        lambda: _failure_counts(
            PublicationJob.objects.using(_MONITORING_ALIAS).filter(
                status=PublicationJob.Status.FAILED
            ),
            since,
            now,
        )
    )
    metrics["recent_publication_failures"], failure_status = _summarize_failures(
        [failures], "publication_job_failed", issues
    )
    return max(heartbeat_status, failure_status, key=STATUS_ORDER.index)


def _summarize_failures(
    counts: list[tuple[int, int] | None], issue: Issue, issues: set[Issue]
) -> tuple[int | None, Status]:
    total = sum(observation[0] for observation in counts if observation is not None)
    if total:
        issues.add(issue)
    if any(observation is None or observation[1] for observation in counts):
        issues.add("monitoring_unavailable")
        return None, "unknown"
    return total, "degraded" if total else "ok"


def _transfer_counts(now: datetime, since: datetime) -> tuple[int, int, int]:
    stalled = Q(
        mail_state="PROCESSING",
        revoked_at__isnull=True,
        token_expires_at__gt=now,
        issued_at__lt=now - timedelta(seconds=REPORT_PROCESSING_SECONDS),
    )
    recent_mail = Q(issued_at__range=(since, now), mail_state__in=("FAILED", "UNKNOWN"))
    counts = (
        ReportTransfer.objects.using(_MONITORING_ALIAS)
        .filter(stalled | recent_mail)
        .aggregate(
            stalled=Count(Value(1), filter=stalled),
            failed=Count(Value(1), filter=Q(mail_state="FAILED")),
            unknown=Count(Value(1), filter=Q(mail_state="UNKNOWN")),
        )
    )
    return counts["stalled"], counts["failed"], counts["unknown"]


def _check_components(
    queries: _Queries,
    now: datetime,
    checks: HealthChecks,
    metrics: HealthMetrics,
    issues: set[Issue],
) -> None:
    since = now - timedelta(seconds=OBSERVATION_SECONDS)
    checks["publication_build"] = _publication_build(queries, now, since, metrics, issues)
    delivery_counts = []
    for model in (DatasetKeyGrant, DocumentGenerationKeyGrant, SignedManifest):
        failed_deliveries = model.objects.using(_MONITORING_ALIAS).filter(
            status=model.Status.FAILED
        )
        observe_failures = partial(_failure_counts, failed_deliveries, since, now)
        delivery_counts.append(queries.run(observe_failures))
    metrics["recent_delivery_failures"], checks["publication_delivery"] = _summarize_failures(
        delivery_counts, "publication_delivery_failed", issues
    )

    transfers = queries.run(lambda: _transfer_counts(now, since))
    if transfers is None:
        return
    stalled, failed, unknown = transfers
    metrics["stalled_report_transfers"] = stalled
    metrics["recent_mail_failures"] = failed
    metrics["recent_mail_unknown"] = unknown
    checks["report_transfer"] = "degraded" if stalled else "ok"
    checks["outbound_mail"] = "degraded" if failed or unknown else "ok"
    if stalled:
        issues.add("report_transfer_stalled")
    if failed:
        issues.add("report_mail_failed")
    if unknown:
        issues.add("report_mail_unknown")


def evaluate_health(*, liveness: Liveness) -> HealthResult:
    """Evaluate application health using the configured runtime database identity."""
    deadline = monotonic() + DATABASE_BUDGET_SECONDS
    now = datetime.now(UTC)
    checks: HealthChecks = {
        "liveness": liveness,
        "database": "unknown",
        "publication_build": "unknown",
        "publication_delivery": "unknown",
        "report_transfer": "unknown",
        "outbound_mail": "unknown",
    }
    metrics: HealthMetrics = {
        "publication_jobs_stalled": None,
        "recent_publication_failures": None,
        "recent_delivery_failures": None,
        "recent_mail_failures": None,
        "recent_mail_unknown": None,
        "stalled_report_transfers": None,
    }
    issues: set[Issue] = set()
    try:
        with _monitoring_connection() as connection:
            queries = _Queries(connection, deadline, issues)
            if queries.run(queries.database_available):
                checks["database"] = "ok"
                _check_components(queries, now, checks, metrics, issues)
    except _DatabaseUnavailable:
        checks["database"] = "critical"
        issues.add("database_unavailable")
    except Exception:
        # Connection setup or teardown can fail outside individual checks.
        issues.add("monitoring_unavailable")

    evaluation_status: Status = "unknown" if "monitoring_unavailable" in issues else "ok"
    status = max(
        checks["database"],
        checks["publication_build"],
        checks["publication_delivery"],
        checks["report_transfer"],
        checks["outbound_mail"],
        evaluation_status,
        key=STATUS_ORDER.index,
    )
    return {
        "schema_version": 1,
        "status": status,
        "checked_at": now.isoformat().replace("+00:00", "Z"),
        "checks": checks,
        "metrics": metrics,
        "issues": [issue for issue in ISSUE_ORDER if issue in issues],
    }
