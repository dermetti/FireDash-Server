# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Nightly publication scheduling and job coalescing regression tests."""

from datetime import timedelta

import pytest
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.authorization.models import DepartmentMembership
from apps.organizations.models import Department, Station
from apps.outbound_mail.services import set_department_recipient_policy
from apps.personnel.services import create_person
from apps.publications.builders import summarize_personnel_snapshot
from apps.publications.models import DatasetPublication, DatasetScopeState, PublicationJob
from apps.publications.services import (
    PublicationError,
    claim_next_job,
    fail_publication_job,
    finalize_publication_job,
    mark_dirty,
    request_rebuild,
)


@pytest.fixture
def debounce_context(db):
    admin = User.objects.create_user("debounce@example.test", "Debounce Admin", "safe-password")
    department = Department.objects.create(name="Debounce Dept", short_code="DBC", created_by=admin)
    DepartmentMembership.objects.create(user=admin, department=department, created_by=admin)
    station_a = Station.objects.create(department=department, name="Station A", short_code="STA")
    station_b = Station.objects.create(department=department, name="Station B", short_code="STB")
    return admin, department, station_a, station_b


def _hydrant_summary(revision):
    return {"active_count": 0, "source_revision": revision, "status_counts": {}}


def _personnel_summary(revision, station):
    return {
        "person_count": 0,
        "station_id": str(station.id),
        "commander_eligible_count": 0,
        "source_revision": revision,
    }


def _artifact_metadata(department_id, publication_id):
    return {
        "artifact_path": f"{department_id}/{publication_id}/artifact.bin",
        "artifact_size": 1,
        "artifact_sha256": "a" * 64,
        "artifact_nonce": b"n" * 12,
        "artifact_wrapped_cek": b"w" * 40,
        "artifact_encryption_algorithm": "AES-256-GCM",
        "artifact_wrapping_algorithm": "AES-KW-RFC3394",
        "artifact_kek_version": "test",
        "artifact_signature": b"s" * 64,
        "artifact_signature_algorithm": "Ed25519",
        "artifact_signing_key_version": "test",
    }


@pytest.mark.django_db
def test_first_change_creates_one_pending_debounced_job(debounce_context):
    admin, department, station_a, _ = debounce_context
    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )

    jobs = PublicationJob.objects.filter(department=department)
    assert jobs.count() == 1
    job = jobs.get()
    assert job.status == PublicationJob.Status.PENDING
    assert job.trigger_type == PublicationJob.TriggerType.DATA_CHANGE
    assert job.not_before is not None and job.not_before > timezone.now()
    assert job.debounce_started_at is not None
    assert job.source_revision == 1


@pytest.mark.django_db
def test_repeated_edits_coalesce_and_track_latest_revision(debounce_context):
    admin, department, station_a, _ = debounce_context
    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )
    first_not_before = PublicationJob.objects.get(department=department).not_before

    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )

    jobs = PublicationJob.objects.filter(department=department)
    assert jobs.count() == 1
    job = jobs.get()
    assert job.source_revision == 2
    assert job.not_before is not None and first_not_before is not None
    assert job.not_before == first_not_before


@pytest.mark.django_db
def test_legacy_debounce_timestamp_does_not_move_the_nightly_window(debounce_context):
    admin, department, station_a, _ = debounce_context
    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )
    job = PublicationJob.objects.get(department=department)
    PublicationJob.objects.filter(pk=job.pk).update(
        debounce_started_at=timezone.now() - timedelta(minutes=15)
    )

    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )

    job.refresh_from_db()
    assert job.not_before is not None and job.debounce_started_at is not None
    assert job.not_before.time().isoformat() == "00:05:00"


@pytest.mark.django_db
def test_debounced_job_is_not_claimable_before_eligibility(debounce_context):
    admin, department, station_a, _ = debounce_context
    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )

    assert claim_next_job() is None


@pytest.mark.django_db
def test_debounced_job_is_claimable_after_eligibility(debounce_context):
    admin, department, station_a, _ = debounce_context
    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )
    PublicationJob.objects.filter(department=department).update(
        not_before=timezone.now() - timedelta(seconds=1)
    )

    job = claim_next_job()
    assert job is not None
    assert job.status == PublicationJob.Status.RUNNING


@pytest.mark.django_db
def test_different_scopes_have_independent_debounce_windows(debounce_context):
    admin, department, station_a, station_b = debounce_context
    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )
    mark_dirty(
        department=department, station=station_b, dataset_type_code="station_personnel", actor=admin
    )

    jobs = list(PublicationJob.objects.filter(department=department))
    assert len(jobs) == 2
    assert {job.station_id for job in jobs} == {station_a.id, station_b.id}
    for job in jobs:
        assert job.status == PublicationJob.Status.PENDING
        assert job.not_before is not None


@pytest.mark.django_db(transaction=True)
def test_user_request_rejects_an_existing_pending_attempt(debounce_context):
    admin, department, station_a, _ = debounce_context
    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )

    before = list(PublicationJob.objects.filter(department=department).values())
    with pytest.raises(PublicationError, match="queued"):
        request_rebuild(
            actor=admin,
            department=department,
            station=station_a,
            dataset_type_code="station_personnel",
        )
    assert list(PublicationJob.objects.filter(department=department).values()) == before


@pytest.mark.django_db(transaction=True)
def test_user_request_without_pending_work_is_immediately_claimable(debounce_context):
    admin, department, station_a, _ = debounce_context
    # A staged attempt is allocated in the caller transaction, but remains
    # invisible to another worker connection until commit.
    from concurrent.futures import ThreadPoolExecutor

    from django.db import close_old_connections

    def visible_to_worker():
        close_old_connections()
        try:
            return PublicationJob.objects.filter(department=department).exists()
        finally:
            close_old_connections()

    with transaction.atomic():
        request_rebuild(
            actor=admin,
            department=department,
            station=station_a,
            dataset_type_code="station_personnel",
        )
        assert PublicationJob.objects.filter(department=department).count() == 1
        with ThreadPoolExecutor(max_workers=1) as worker:
            assert worker.submit(visible_to_worker).result(timeout=10) is False

    job = claim_next_job()
    assert job is not None
    assert job.trigger_type == PublicationJob.TriggerType.USER_REQUEST


@pytest.mark.django_db(transaction=True)
def test_historical_terminal_candidate_consumes_its_immutable_attempt_version(debounce_context):
    admin, department, station_a, _ = debounce_context
    scope = DatasetScopeState.objects.create(
        scope_type="STATION",
        department=department,
        station=station_a,
        dataset_type_code="station_personnel",
    )
    # Historical terminal attempts retain their signed version and it remains
    # part of the monotonically increasing attempt sequence.
    DatasetPublication.objects.create(
        scope_type="STATION",
        department=department,
        station=station_a,
        dataset_type_code="station_personnel",
        scope_state=scope,
        version_number=99,
        schema_version=1,
        source_revision=1,
        status=DatasetPublication.Status.REJECTED,
    )
    request_rebuild(
        actor=admin, department=department, station=station_a, dataset_type_code="station_personnel"
    )

    job = claim_next_job()

    assert job is not None
    assert job.build_publication is not None
    assert job.build_publication.version_number == 100


@pytest.mark.django_db(transaction=True)
def test_revision_only_change_during_running_build_does_not_requeue_identical_source(
    debounce_context,
):
    admin, department, station_a, _ = debounce_context
    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )
    PublicationJob.objects.filter(department=department).update(
        not_before=timezone.now() - timedelta(seconds=1)
    )
    job = claim_next_job()
    assert job is not None

    # A further edit while RUNNING must not create a second active job.
    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )
    assert PublicationJob.objects.filter(status__in=("PENDING", "RUNNING")).count() == 1

    finalized = finalize_publication_job(
        job_id=job.id,
        summary=_personnel_summary(job.source_revision, station_a),
        artifact=_artifact_metadata(department.id, job.build_publication_id),
    )
    finalized.refresh_from_db()
    assert finalized.status == PublicationJob.Status.SUCCEEDED
    pending = PublicationJob.objects.filter(
        department=department, status=PublicationJob.Status.PENDING
    )
    assert pending.count() == 0


@pytest.mark.django_db(transaction=True)
def test_rolled_back_mutation_creates_no_job(debounce_context):
    admin, department, station_a, _ = debounce_context
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            mark_dirty(
                department=department,
                station=station_a,
                dataset_type_code="station_personnel",
                actor=admin,
            )
            raise RuntimeError("simulate rollback")

    assert PublicationJob.objects.filter(department=department).count() == 0
    assert DatasetScopeState.objects.filter(department=department).count() == 0


@pytest.mark.django_db(transaction=True)
def test_running_build_failure_queues_latest_follow_up(debounce_context):
    admin, department, station_a, _ = debounce_context
    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )
    PublicationJob.objects.filter(department=department).update(
        not_before=timezone.now() - timedelta(seconds=1)
    )
    job = claim_next_job()
    assert job is not None

    # A source change while the build is RUNNING cannot create a second active job.
    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )
    assert PublicationJob.objects.filter(status__in=("PENDING", "RUNNING")).count() == 1

    fail_publication_job(job_id=job.id, error_message="boom")

    job.refresh_from_db()
    assert job.status == PublicationJob.Status.FAILED

    follow_ups = PublicationJob.objects.filter(
        department=department, status=PublicationJob.Status.PENDING
    )
    assert follow_ups.count() == 1
    follow_up = follow_ups.get()
    assert follow_up.source_revision == 2
    assert follow_up.trigger_type == PublicationJob.TriggerType.DATA_CHANGE
    assert follow_up.not_before is not None and follow_up.not_before > timezone.now()
    assert follow_up.debounce_started_at is not None

    scope = DatasetScopeState.objects.get(
        department=department, station=station_a, dataset_type_code="station_personnel"
    )
    assert scope.dirty_since is not None


@pytest.mark.django_db(transaction=True)
def test_multiple_changes_during_running_failure_coalesce_into_one_follow_up(debounce_context):
    admin, department, station_a, _ = debounce_context
    mark_dirty(
        department=department, station=station_a, dataset_type_code="station_personnel", actor=admin
    )
    PublicationJob.objects.filter(department=department).update(
        not_before=timezone.now() - timedelta(seconds=1)
    )
    job = claim_next_job()
    assert job is not None

    for _ in range(3):
        mark_dirty(
            department=department,
            station=station_a,
            dataset_type_code="station_personnel",
            actor=admin,
        )

    fail_publication_job(job_id=job.id, error_message="boom")

    job.refresh_from_db()
    assert job.status == PublicationJob.Status.FAILED
    follow_ups = PublicationJob.objects.filter(
        department=department, status=PublicationJob.Status.PENDING
    )
    assert follow_ups.count() == 1
    assert follow_ups.get().source_revision == 4


@pytest.mark.django_db(transaction=True)
def test_domain_policy_tightening_obsoletes_running_personnel_artifact(
    debounce_context,
):
    actor, department, station, _ = debounce_context
    create_person(
        actor=actor,
        department=department,
        home_station=station,
        personnel_number="1",
        first_name="Ada",
        last_name="Example",
        incident_commander_eligible=True,
        email="person@example.test",
    )
    PublicationJob.objects.filter(department=department).update(
        not_before=timezone.now() - timedelta(seconds=1)
    )
    job = claim_next_job()
    assert job is not None and job.build_publication is not None
    snapshot = job.build_publication.source_snapshot
    assert snapshot is not None
    assert set(snapshot["people"][0]) == {"id", "display_name", "incident_commander_eligible"}
    assert snapshot["people"][0]["incident_commander_eligible"] is True
    summary = summarize_personnel_snapshot(snapshot=snapshot, source_revision=job.source_revision)
    assert set(summary) == {
        "person_count",
        "station_id",
        "commander_eligible_count",
        "source_revision",
    }

    set_department_recipient_policy(
        actor=actor,
        department=department,
        restriction_enabled=True,
        approved_domains=["other.test"],
    )
    finalized = finalize_publication_job(
        job_id=job.id,
        summary=summary,
        artifact=_artifact_metadata(department.id, job.build_publication_id),
    )
    assert finalized.status == PublicationJob.Status.OBSOLETE
    scope = DatasetScopeState.objects.get(department=department, station=station)
    assert scope.current_published_publication_id is None and scope.dirty_since
    assert scope.source_revision == job.source_revision + 1
    successor = PublicationJob.objects.get(scope_state=scope, status=PublicationJob.Status.PENDING)
    assert successor.build_publication is not None
    successor_snapshot = successor.build_publication.source_snapshot
    assert successor_snapshot is not None
    assert successor_snapshot["people"][0]["incident_commander_eligible"] is False
