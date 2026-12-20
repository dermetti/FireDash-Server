# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the GNU AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from statistics import median
from threading import Event
from time import perf_counter

import pytest

# ruff: noqa: F811
from django.db import close_old_connections, connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.assignments.services import create_temporary_assignment
from apps.organizations.models import Station
from apps.outbound_mail.models import DepartmentRecipientPolicy
from apps.outbound_mail.recipients import ReportRecipientError, resolve_report_recipient
from apps.outbound_mail.services import set_department_recipient_policy
from apps.personnel.models import Person
from apps.personnel.services import update_person
from apps.privacy.models import IdentityReconciliation, OperationalCleanup, PrivacySubject
from apps.privacy.operations import OperationalConsent
from apps.privacy.tests.test_consent_engine import (
    DECLINED,
    GRANTED,
    PERSONNEL,
    PHONEBOOK,
    REPORT,
    _publish,
    _submit,
    _version,
    _withdraw,
    tenant,  # noqa: F401
)
from apps.privacy.tests.test_operational_consent import _entry, _person
from apps.publications import services
from apps.publications.artifacts import cleanup_stale_artifacts
from apps.publications.builders import build_source_payload, source_fingerprint_for_payload
from apps.publications.manifests import ManifestError, request_dataset_key_grant, request_manifest
from apps.publications.models import DatasetPublication, DatasetScopeState, PublicationJob
from apps.publications.paths import publication_artifact_relative_path
from apps.publications.registry import FAIL_FORWARD_DATASETS, get_dataset_definition
from apps.publications.restore import scopes_with_eligible_predecessor
from apps.publications.retention import run_publication_retention
from apps.publications.tests.test_grants import pub_fixture  # noqa: F401
from apps.publications.tests.test_history_queries import _publication
from apps.publications.worker_grants import (
    build_claimed_signed_manifest,
    claim_next_signed_manifest,
    process_next_dataset_key_grant,
)
from apps.reference_data.models import PhonebookEntry
from apps.tablets.services import _secret_digest, generate_credential

pytestmark = pytest.mark.django_db


def _source(tenant, code):
    _, department, subject = tenant
    return build_source_payload(
        definition=get_dataset_definition(code),
        department=department,
        station=None if code == "department_phonebook" else subject.station,
    )


@pytest.mark.parametrize("consent", ["UNDECIDED", GRANTED, DECLINED])
def test_publication_consent_matrix_and_functional_contact(tenant, consent):
    _, department, subject = tenant
    person = _person(tenant, incident_commander_eligible=True)
    station_entry = _entry(tenant, personal_email=None)
    department_entry = _entry(tenant, station=None)
    functional = PhonebookEntry.objects.create(
        department=department,
        organization_unit="Leitstelle",
        phone_number="112",
        personal_email=subject.email,
    )
    block = _version(tenant, PERSONNEL, PHONEBOOK)
    portal = _publish(tenant, block)
    if consent != "UNDECIDED":
        _submit(tenant, portal, {block.definition_id: consent})

    # On-commit deletion has not run. The snapshots use the new effective
    # consent and the durable intent even while all the rows still exist.
    assert Person.objects.filter(pk=person.pk).exists()
    assert PhonebookEntry.objects.filter(pk=department_entry.pk).exists()
    personnel = _source(tenant, "station_personnel")["people"]
    assert [row["id"] for row in personnel] == ([] if consent == DECLINED else [str(person.id)])
    if personnel:
        assert personnel[0]["incident_commander_eligible"] is True
        assert (
            resolve_report_recipient(
                department=department, recipient_personnel_id=person.id
            ).personnel_id
            == person.id
        )
    assert [row["id"] for row in _source(tenant, "station_phonebook")["entries"]] == (
        [] if consent == DECLINED else [str(station_entry.id)]
    )
    assert {row["id"] for row in _source(tenant, "department_phonebook")["entries"]} == (
        {str(functional.id)}
        if consent == DECLINED
        else {str(functional.id), str(department_entry.id)}
    )
    if consent == DECLINED:
        assert OperationalCleanup.objects.count() == 3
        for job in PublicationJob.objects.filter(department=department, status="PENDING"):
            assert _frozen_source(job) == _source(tenant, job.dataset_type_code)


def test_persisted_phonebook_conflict_and_pending_cleanup_survive_regrant(tenant):
    _, department, subject = tenant
    entry = _entry(tenant, first_name="Different", personal_email=subject.email)
    case = IdentityReconciliation.objects.get(phonebook_entry=entry, subject=subject)
    assert case.status == IdentityReconciliation.Status.CONFLICT
    PhonebookEntry.objects.filter(pk=entry.pk).update(personal_email=None)
    block = _version(tenant, PHONEBOOK)
    portal = _publish(tenant, block)
    refused = _submit(tenant, portal, {block.definition_id: DECLINED})
    assert _source(tenant, "station_phonebook")["entries"] == []
    _submit(tenant, portal, {block.definition_id: GRANTED}, previous=refused)
    assert OperationalCleanup.objects.filter(target_id=entry.id).exists()
    assert _source(tenant, "station_phonebook")["entries"] == []
    assert PhonebookEntry.objects.filter(department=department, pk=entry.pk).exists()


def test_report_refusal_affects_only_commander_field(tenant):
    _, department, _ = tenant
    person = _person(tenant, incident_commander_eligible=True)
    personnel = _version(tenant, PERSONNEL)
    report = _version(tenant, REPORT)
    portal = _publish(tenant, personnel, report)
    answers = {personnel.definition_id: GRANTED, report.definition_id: DECLINED}
    declaration = _submit(tenant, portal, answers)
    assert _source(tenant, "station_personnel")["people"] == [
        {
            "id": str(person.id),
            "display_name": person.display_name,
            "incident_commander_eligible": False,
        }
    ]
    assert declaration is not None
    with pytest.raises(ReportRecipientError, match="recipient_not_authorized"):
        resolve_report_recipient(department=department, recipient_personnel_id=person.id)


def test_pending_report_cleanup_blocks_published_and_actual_eligibility(tenant):
    _, department, subject = tenant
    person = _person(tenant, incident_commander_eligible=True)
    OperationalCleanup.objects.create(
        subject=subject,
        scope=REPORT,
        target_id=person.pk,
        target_created_at=person.created_at,
        retry_at=timezone.now(),
    )
    assert _source(tenant, "station_personnel")["people"][0]["incident_commander_eligible"] is False
    with pytest.raises(ReportRecipientError, match="recipient_not_authorized"):
        resolve_report_recipient(department=department, recipient_personnel_id=person.id)


def test_personnel_refusal_history_requires_fresh_report_grant(tenant):
    _, department, subject = tenant
    person = _person(tenant, incident_commander_eligible=True)
    personnel = _version(tenant, PERSONNEL)
    report = _version(tenant, REPORT)
    portal = _publish(tenant, personnel, report)
    declaration = _submit(
        tenant, portal, {personnel.definition_id: GRANTED, report.definition_id: GRANTED}
    )
    portal = _publish(tenant, personnel)
    refused = _submit(tenant, portal, {personnel.definition_id: DECLINED}, previous=declaration)
    _submit(tenant, portal, {personnel.definition_id: GRANTED}, previous=refused)
    # Isolate D-40 from pending work and the operational eligibility mutation.
    OperationalCleanup.objects.filter(subject=subject).delete()
    Person.objects.filter(pk=person.pk).update(incident_commander_eligible=True)
    assert _source(tenant, "station_personnel")["people"][0]["incident_commander_eligible"] is False
    with pytest.raises(ReportRecipientError, match="recipient_not_authorized"):
        resolve_report_recipient(department=department, recipient_personnel_id=person.id)


@pytest.mark.parametrize(
    ("email", "eligible", "failure"),
    [
        (None, True, "recipient_email_unavailable"),
        ("bad-address", True, "recipient_email_unavailable"),
        ("person@other.test", True, "recipient_domain_not_allowed"),
        ("person@example.test", False, "recipient_not_authorized"),
        ("person@example.test", True, None),
    ],
)
def test_published_recipient_parity_without_changing_administrative_flag(
    tenant, email, eligible, failure
):
    actor, department, _ = tenant
    person = _person(tenant, incident_commander_eligible=eligible)
    Person.objects.filter(pk=person.pk).update(email=email)
    set_department_recipient_policy(
        actor=actor,
        department=department,
        restriction_enabled=True,
        approved_domains=["example.test"],
    )
    assert _source(tenant, "station_personnel")["people"] == [
        {
            "id": str(person.pk),
            "display_name": person.display_name,
            "incident_commander_eligible": failure is None,
        }
    ]
    person.refresh_from_db()
    assert person.incident_commander_eligible is eligible
    if failure:
        with pytest.raises(ReportRecipientError, match=failure):
            resolve_report_recipient(department=department, recipient_personnel_id=person.pk)
    else:
        assert (
            resolve_report_recipient(department=department, recipient_personnel_id=person.pk).email
            == email
        )


@pytest.fixture
def artifact_settings(settings, tmp_path):
    settings.PUBLICATION_ARTIFACT_ROOT = tmp_path / "artifacts"
    settings.PUBLICATION_ARTIFACT_TEMP_ROOT = settings.PUBLICATION_ARTIFACT_ROOT / ".tmp"
    settings.PUBLICATION_KEK_CREDENTIAL_PATH = tmp_path / "kek"
    settings.PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH = tmp_path / "signing"
    settings.PUBLICATION_KEK_VERSION = settings.PUBLICATION_SIGNING_KEY_VERSION = "1"
    settings.PUBLICATION_KEK_CREDENTIAL_PATH.write_bytes(b"k" * 32)
    settings.PUBLICATION_SIGNING_KEY_CREDENTIAL_PATH.write_bytes(b"s" * 32)
    return settings.PUBLICATION_ARTIFACT_ROOT


def _frozen_source(job):
    assert job.build_publication is not None
    assert job.build_publication.source_snapshot is not None
    return job.build_publication.source_snapshot


def _claim_pending(scope):
    job = PublicationJob.objects.get(scope_state=scope, status="PENDING")
    return services._claim_job(job)


@pytest.mark.parametrize("code", sorted(FAIL_FORWARD_DATASETS))
@pytest.mark.parametrize("restore_aware", [False, True])
def test_fail_forward_and_immediate_retention(
    tenant, code, restore_aware, artifact_settings, settings
):
    actor, department, subject = tenant
    settings.PUBLICATION_RETENTION_RESTORE_AWARE_ENABLED = restore_aware
    settings.PUBLICATION_RETAINED_ROLLBACK_PREDECESSORS = 10
    settings.PUBLICATION_TERMINAL_SNAPSHOT_RETENTION_DAYS = 90
    station = None if code == "department_phonebook" else subject.station
    scope = services.mark_dirty(department=department, station=station, dataset_type_code=code)
    job = services.build_claimed_job(job_id=_claim_pending(scope).pk)
    assert job.status == PublicationJob.Status.SUCCEEDED
    historical = job.build_publication
    assert historical is not None
    archived_path = artifact_settings / historical.artifact_path
    assert archived_path.is_file()
    assert historical.source_snapshot is not None
    assert historical.source_snapshot["people" if code == "station_personnel" else "entries"] == []
    assert (
        historical.build_summary["person_count" if code == "station_personnel" else "entry_count"]
        == 0
    )
    services.request_rebuild(
        actor=actor, department=department, station=station, dataset_type_code=code
    )
    current = services.build_claimed_job(job_id=_claim_pending(scope).pk).build_publication
    assert current is not None and current.version_number > historical.version_number
    assert not scopes_with_eligible_predecessor([scope.id])
    with pytest.raises(services.PublicationError, match="new successor"):
        services.rollback_publication(actor=actor, publication=historical)
    with pytest.raises(services.PublicationError, match="new successor"):
        services.delete_publication(actor=actor, publication=current)
    manual = _publication(
        department=department,
        scope=scope,
        version_number=3,
        status="SUPERSEDED",
        source_snapshot={"obsolete": "content"},
    )
    services.delete_publication(actor=actor, publication=manual)
    manual.refresh_from_db()
    assert manual.status == "OBSOLETE" and manual.source_snapshot is None
    for version, status in enumerate(("REJECTED", "FAILED", "CANCELLED", "OBSOLETE"), 4):
        terminal = DatasetPublication.objects.create(
            scope_state=scope,
            department=department,
            station=station,
            scope_type=scope.scope_type,
            dataset_type_code=code,
            status=status,
            version_number=version,
            schema_version=historical.schema_version,
            source_revision=scope.source_revision,
            source_snapshot={"obsolete": "payload"},
        )
    residue = artifact_settings / publication_artifact_relative_path(
        department_id=department.pk,
        publication_id=terminal.pk,
        scope_type=scope.scope_type,
    )
    residue.parent.mkdir(parents=True)
    residue.write_bytes(b"worker residue")
    result = run_publication_retention()
    assert result["obsoleted"] == 1
    assert result["snapshots_purged"] == 4
    cleanup_stale_artifacts()
    assert not archived_path.exists()
    assert not residue.exists()
    assert (artifact_settings / current.artifact_path).is_file()
    historical.refresh_from_db()
    scope.refresh_from_db()
    assert historical.status == "OBSOLETE" and historical.source_snapshot is None
    assert historical.artifact_signature and historical.artifact_sha256
    assert scope.current_published_publication_id == current.id


@pytest.mark.parametrize("withdraw", [False, True])
def test_known_good_downloads_grants_and_empty_successors(
    pub_fixture, artifact_settings, client, withdraw
):
    actor, department, installation, _, _, _, _ = pub_fixture
    credential = generate_credential()
    installation.credential_hash = _secret_digest(credential)
    installation.save(update_fields=("credential_hash",))
    station = Station.objects.get(department=department)
    subject = PrivacySubject.objects.create(
        department=department,
        station=station,
        first_name="Test",
        last_name="Member",
        email="member@example.test",
    )
    context = actor, department, subject
    _person(context)
    _entry(context)
    _entry(context, station=None)
    block = _version(context, PERSONNEL, PHONEBOOK)
    portal = _publish(context, block)
    if withdraw:
        _submit(context, portal, {block.definition_id: GRANTED})
    scopes = {
        scope.dataset_type_code: scope
        for scope in department.dataset_scopes.filter(dataset_type_code__in=FAIL_FORWARD_DATASETS)
    }

    def build(scope):
        publication = services.build_claimed_job(job_id=_claim_pending(scope).pk).build_publication
        assert publication and publication.status == "PUBLISHED"
        return publication

    def signed_manifest():
        request_manifest(installation=installation)
        while process_next_dataset_key_grant() is not None:
            pass
        claimed = claim_next_signed_manifest()
        assert claimed is not None
        start = perf_counter()
        with CaptureQueriesContext(connection) as worker_queries:
            build_claimed_signed_manifest(manifest_id=claimed.pk)
        installation_reads = sum(
            'FROM "tablets_appinstallation"' in query["sql"] for query in worker_queries
        )
        inventory_reads = sum(
            'FROM "publications_datasetpublication"' in query["sql"] for query in worker_queries
        )
        assert installation_reads == inventory_reads == 1
        print(
            f"Manifest worker {1000 * (perf_counter() - start):.1f} ms: "
            f"{len(worker_queries)} SQL queries, "
            f"{installation_reads} installation and {inventory_reads} inventory reads."
        )
        result = request_manifest(installation=installation)
        assert not result.unavailable and result.payload
        datasets = result.payload["datasets"]
        assert isinstance(datasets, list)
        return {dataset["type"]: dataset["publication_id"] for dataset in datasets}

    def download(publication):
        url = reverse("api-dataset-download", args=(publication.pk,))
        start = perf_counter()
        with CaptureQueriesContext(connection) as reads:
            response = client.get(url, HTTP_AUTHORIZATION=f"Bearer {credential}")
        print(
            "download",
            publication.dataset_type_code,
            response.status_code,
            len(reads),
            round(1000 * (perf_counter() - start), 1),
        )
        return response

    old = {code: build(scope) for code, scope in scopes.items()}
    start = perf_counter()
    with CaptureQueriesContext(connection) as queries:
        request_manifest(installation=installation)
    authorization_reads = sum('FROM "tablets_appinstallation"' in query["sql"] for query in queries)
    assert authorization_reads == 1
    print(
        f"Manifest request {1000 * (perf_counter() - start):.1f} ms with "
        f"{len(old)} personal datasets: {len(queries)} SQL queries, "
        f"{authorization_reads} installation authorization read."
    )
    original_manifest = signed_manifest()
    assert {original_manifest[code] for code in old} == {str(pub.pk) for pub in old.values()}

    if withdraw:
        _withdraw(context)
    else:
        _submit(context, portal, {block.definition_id: DECLINED})
    for publication in old.values():
        assert download(publication).status_code == 200
        assert (
            request_dataset_key_grant(publication=publication, installation=installation).status
            == "READY"
        )

    # A worker failure while processing dirty data leaves all active grants usable.
    failed = _claim_pending(scopes["department_phonebook"])
    assert (
        services.fail_publication_job(job_id=failed.pk, error_message="Test build failure").status
        == "FAILED"
    )
    for publication in old.values():
        assert download(publication).status_code == 200
    services.enqueue_publication_job(
        department=department, dataset_type_code="department_phonebook"
    )

    new = {code: build(scope) for code, scope in scopes.items()}
    manifest = signed_manifest()
    for code, publication in new.items():
        assert manifest[code] == str(publication.pk) != str(old[code].pk)
        assert publication.version_number > old[code].version_number
        assert publication.source_snapshot is not None
        collection = "people" if code == "station_personnel" else "entries"
        initial = old[code].source_snapshot
        assert initial and len(initial[collection]) == 1
        assert publication.source_snapshot[collection] == []
        assert download(publication).status_code == 200
        assert download(old[code]).status_code == 404
        assert publication.key_grants.get(app_installation=installation).status == "READY"
        assert old[code].key_grants.get(app_installation=installation).status == "REVOKED"
        with pytest.raises(ManifestError, match="not authorized"):
            request_dataset_key_grant(publication=old[code], installation=installation)


def test_staged_phonebook_coalesces_before_source_freeze(tenant):
    _, department, _ = tenant
    entry = _entry(tenant, station=None)
    scope = department.dataset_scopes.get(dataset_type_code="department_phonebook")
    staged = PublicationJob.objects.get(scope_state=scope, status="PENDING")
    assert _frozen_source(staged)["entries"][0]["id"] == str(entry.id)
    block = _version(tenant, PHONEBOOK)
    portal = _publish(tenant, block)
    _submit(tenant, portal, {block.definition_id: DECLINED})
    frozen = _claim_pending(scope)
    assert frozen.pk == staged.pk and frozen.build_publication_id == staged.build_publication_id
    assert _frozen_source(frozen) == {"entries": []}


def test_stale_legacy_review_is_rejected_and_follow_up_kept(tenant):
    actor, department, subject = tenant
    entry = _entry(tenant, station=None)
    scope = DatasetScopeState.objects.get(
        department=department, dataset_type_code="department_phonebook"
    )
    snapshot = _source(tenant, "department_phonebook")
    legacy = _publication(
        department=department,
        scope=scope,
        version_number=2,
        status="READY_FOR_REVIEW",
        source_fingerprint=source_fingerprint_for_payload(snapshot),
        source_snapshot=snapshot,
    )
    # Simulate a legacy candidate produced before the authoritative mutation
    # pipeline captured this change. The manual path still has to recheck.
    PhonebookEntry.objects.filter(pk=entry.pk).update(phone_number="115")
    with pytest.raises(services.PublicationError, match="source changed"):
        services.publish_publication(actor=actor, publication=legacy)
    legacy.refresh_from_db()
    scope.refresh_from_db()
    assert legacy.status == "REJECTED" and legacy.source_snapshot is None
    assert scope.current_published_publication_id is None and scope.dirty_since
    assert (
        _frozen_source(PublicationJob.objects.get(scope_state=scope, status="PENDING"))["entries"][
            0
        ]["phone_number"]
        == "115"
    )


@pytest.mark.django_db(transaction=True)
def test_refusal_between_freeze_and_activation_preserves_known_good(
    tenant,
    artifact_settings,
    monkeypatch,
):
    actor, department, subject = tenant
    code = "department_phonebook"
    entry = _entry(tenant, station=None)
    block = _version(tenant, PHONEBOOK)
    portal = _publish(tenant, block)
    scope = DatasetScopeState.objects.get(department=department, dataset_type_code=code)
    current = services.build_claimed_job(job_id=_claim_pending(scope).pk).build_publication
    assert current is not None
    services.request_rebuild(actor=actor, department=department, dataset_type_code=code)
    claimed = _claim_pending(scope)
    assert _frozen_source(claimed)["entries"][0]["id"] == str(entry.id)
    entered, release = Event(), Event()
    encrypt = services.build_encrypted_artifact
    captured = {}

    def block_artifact(**kwargs):
        captured["plaintext"] = kwargs["plaintext"]
        entered.set()
        assert release.wait(10)
        return encrypt(**kwargs)

    def build():
        try:
            return services.build_claimed_job(job_id=claimed.pk)
        finally:
            close_old_connections()

    monkeypatch.setattr(services, "build_encrypted_artifact", block_artifact)
    monkeypatch.setattr(
        "apps.privacy.cleanup.remove_operational_record",
        lambda record: (_ for _ in ()).throw(RuntimeError("simulated cleanup failure")),
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(build)
        try:
            assert entered.wait(10)
            _submit(tenant, portal, {block.definition_id: DECLINED})
            assert not future.done()
            scope.refresh_from_db()
            assert scope.current_published_publication_id == current.id
            assert (
                scope.dirty_since and OperationalCleanup.objects.filter(target_id=entry.id).exists()
            )
            assert PhonebookEntry.objects.filter(pk=entry.id).exists()
        finally:
            release.set()
        assert future.result(timeout=10).status == PublicationJob.Status.OBSOLETE
    assert str(entry.id).encode() in captured["plaintext"]
    scope.refresh_from_db()
    assert scope.current_published_publication_id == current.id
    assert scope.dirty_since is not None
    successor = PublicationJob.objects.get(scope_state=scope, status="PENDING")
    assert _frozen_source(successor) == {"entries": []}
    monkeypatch.setattr(services, "build_encrypted_artifact", encrypt)
    assert services.build_claimed_job(job_id=_claim_pending(scope).pk).status == "SUCCEEDED"
    scope.refresh_from_db()
    current.refresh_from_db()
    assert current.status == "SUPERSEDED" and scope.dirty_since is None
    assert scope.current_published_publication.build_summary["entry_count"] == 0


def test_assignment_expiry_invalidates_frozen_source_without_revision_change(
    tenant,
    artifact_settings,
    monkeypatch,
):
    actor, department, subject = tenant
    person = _person(tenant)
    station = Station.objects.create(department=department, name="Temporary", short_code="TMP")
    expiry = timezone.now() + timedelta(minutes=5)
    create_temporary_assignment(person=person, station=station, actor=actor, valid_until=expiry)
    scope = DatasetScopeState.objects.get(
        department=department, station=station, dataset_type_code="station_personnel"
    )
    claim = _claim_pending(scope)
    assert _frozen_source(claim)["people"][0]["id"] == str(person.id)
    frozen_revision = scope.source_revision
    monkeypatch.setattr("apps.publications.builders.timezone.now", lambda: expiry)
    assert services.build_claimed_job(job_id=claim.pk).status == "OBSOLETE"
    scope.refresh_from_db()
    assert scope.source_revision == frozen_revision
    assert scope.current_published_publication_id is None and scope.dirty_since
    successor = PublicationJob.objects.get(scope_state=scope, status="PENDING")
    assert _frozen_source(successor)["people"] == []


def test_email_only_change_without_content_impact_does_not_build(tenant, artifact_settings):
    actor, department, subject = tenant
    person = _person(
        tenant, first_name="Other", email="unrelated@example.test", incident_commander_eligible=True
    )
    scope = DatasetScopeState.objects.get(
        department=department, station=subject.station, dataset_type_code="station_personnel"
    )
    current = services.build_claimed_job(job_id=_claim_pending(scope).pk).build_publication
    assert current is not None
    update_person(
        actor=actor,
        person=person,
        email="changed@example.test",
        personnel_number=person.personnel_number,
        first_name=person.first_name or "",
        last_name=person.last_name or "",
    )
    scope.refresh_from_db()
    assert scope.current_published_publication_id == current.id
    assert scope.current_source_fingerprint == current.source_fingerprint
    assert scope.dirty_since is None
    assert not PublicationJob.objects.filter(scope_state=scope, status="PENDING").exists()


def test_email_removal_restriction_and_restoration_invalidate_only_when_eligibility_changes(tenant):
    actor, department, subject = tenant
    person = _person(
        tenant, first_name="Other", email="other@example.test", incident_commander_eligible=True
    )
    set_department_recipient_policy(
        actor=actor,
        department=department,
        restriction_enabled=True,
        approved_domains=["example.test"],
    )
    scope = DatasetScopeState.objects.get(department=department, station=subject.station)
    revision = scope.source_revision
    for email, expected, changed in (
        ("", False, True),
        ("other@excluded.test", False, False),
        ("restored@example.test", True, True),
    ):
        person = update_person(
            actor=actor,
            person=person,
            first_name=person.first_name,
            last_name=person.last_name,
            personnel_number=person.personnel_number,
            email=email,
        )
        scope.refresh_from_db()
        revision += changed
        assert scope.source_revision == revision
        job = PublicationJob.objects.get(scope_state=scope, status="PENDING")
        assert _frozen_source(job)["people"][0]["incident_commander_eligible"] is expected
        assert person.incident_commander_eligible


def test_domain_policy_only_invalidates_affected_current_personnel_scopes(tenant):
    actor, department, subject = tenant
    person = _person(tenant, incident_commander_eligible=True)
    temporary = Station.objects.create(department=department, name="Temporary", short_code="TMP")
    other = Station.objects.create(department=department, name="Other", short_code="OTH")
    create_temporary_assignment(
        person=person,
        station=temporary,
        actor=actor,
        valid_until=timezone.now() + timedelta(days=1),
    )
    _person(
        tenant,
        home_station=other,
        first_name="Other",
        email="other@other.test",
        incident_commander_eligible=True,
    )
    _entry(tenant)
    scopes = DatasetScopeState.objects.filter(department=department)
    before = dict(scopes.values_list("id", "source_revision"))
    affected = set(
        scopes.filter(
            dataset_type_code="station_personnel", station__in=(subject.station, temporary)
        ).values_list("id", flat=True)
    )
    assert len(affected) == 2
    for restricted, domains, expected, increment in (
        (True, ["example.test", "other.test"], True, 0),
        (True, ["other.test"], False, 1),
        (True, ["other.test", "unused.test"], False, 1),
        (False, ["other.test"], True, 2),
    ):
        set_department_recipient_policy(
            actor=actor,
            department=department,
            restriction_enabled=restricted,
            approved_domains=domains,
        )
        assert dict(scopes.values_list("id", "source_revision")) == {
            key: rev + (increment if key in affected else 0) for key, rev in before.items()
        }
        for job in PublicationJob.objects.filter(scope_state_id__in=affected, status="PENDING"):
            assert _frozen_source(job)["people"][0]["incident_commander_eligible"] is expected
    person.refresh_from_db()
    assert person.incident_commander_eligible


def test_targeted_snapshot_inventory_query_counts_and_timings(tenant):
    _, department, subject = tenant
    station = subject.station
    other = Station.objects.create(department=department, name="Other", short_code="OTH")
    _entry(tenant)
    PrivacySubject.objects.bulk_create(
        PrivacySubject(department=department, email=f"user{i}@example.test") for i in range(250)
    )
    PhonebookEntry.objects.bulk_create(
        PhonebookEntry(
            department=department, station=other, first_name=f"Other {i}", phone_number="123"
        )
        for i in range(1500)
    )
    results = {}
    timings = {}
    for location in (station, other):
        durations = []
        for _ in range(5):
            with CaptureQueriesContext(connection) as queries:
                start = perf_counter()
                payload = build_source_payload(
                    definition=get_dataset_definition("station_phonebook"),
                    department=department,
                    station=location,
                )
                durations.append(perf_counter() - start)
            results[location.pk] = (len(queries), len(payload["entries"]))
        timings[location.pk] = median(durations)
    records = list(PhonebookEntry.objects.filter(station=station).select_related("station"))
    with CaptureQueriesContext(connection) as queries:
        started = perf_counter()
        full = OperationalConsent(department, prepare_reviews=True)
        assert all(full.publication_permissions(record)[0] for record in records)
        full_elapsed = perf_counter() - started
    assert full.inventory is not None and len(full.inventory.records) == 1501
    assert results[station.pk][1] == 1 and results[other.pk][1] == 1500
    assert results[station.pk][0] <= 8 and results[other.pk][0] <= 8
    print(
        f"Phonebook batch (queries, rows) and median seconds: {results} {timings}."
        f" Full inventory: {len(queries)} queries, {full_elapsed:.4f}s."
    )


def test_repair_mixed_domain_policy_republishes_newly_eligible_commander(tenant):
    actor, department, subject = tenant
    policy = DepartmentRecipientPolicy.objects.create(
        department=department, restriction_enabled=True
    )
    policy.approved_domains.create(domain="example.test")
    policy.approved_domains.create(domain="*.test")
    _person(tenant, email="other@example.test", incident_commander_eligible=True)
    scope = DatasetScopeState.objects.get(department=department, station=subject.station)
    revision = scope.source_revision
    job = PublicationJob.objects.get(scope_state=scope, status="PENDING")
    assert _frozen_source(job)["people"][0]["incident_commander_eligible"] is False
    set_department_recipient_policy(
        actor=actor,
        department=department,
        restriction_enabled=True,
        approved_domains=["example.test"],
    )
    scope.refresh_from_db()
    assert scope.source_revision == revision + 1
    job = PublicationJob.objects.get(scope_state=scope, status="PENDING")
    assert _frozen_source(job)["people"][0]["incident_commander_eligible"] is True
