# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Synthetic identities and provider documents; signature subprocesses are mocked."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.db import SessionStore
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.reauth import ReauthRedirect
from apps.accounts.services import permanently_deactivate_and_anonymize_user
from apps.accounts.tests.test_authentication_integration import (
    _confirmed_device,
    _current_token,
)
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.authorization.services import (
    create_department,
    permanently_remove_administrator,
    provision_department_admin,
)
from apps.organizations import legal_services as service
from apps.organizations.legal import (
    DepartmentAcceptanceState,
    _independent_state,
    department_legal_status,
)
from apps.organizations.legal_evidence import decode_evidence
from apps.organizations.models import (
    Department,
    DepartmentAcceptance,
    DepartmentAgreementReview,
    DepartmentLegalDecision,
    InfrastructureDepartmentAssociation,
    Station,
)
from deploy.lib import eula as e
from deploy.lib.eula_acceptance import annex_a_statement
from deploy.lib.eula_artifacts import agreement_artifacts
from deploy.lib.eula_status import (
    InfrastructureState,
    InfrastructureStatus,
    OperatingModel,
    ProjectedAcceptance,
)
from deploy.tests.test_eula import release as _release_fixture

provider_release = _release_fixture

pytestmark = pytest.mark.django_db(transaction=True)
ROOT = Path(__file__).resolve().parents[3]


def browser(actor):
    request = RequestFactory().post("/future-department-legal/")
    request.user = actor
    request.session = SessionStore()
    request.session["_auth_user_id"] = str(actor.pk)
    request.session["_auth_user_hash"] = actor.get_session_auth_hash()
    request.session["recent_reauthentication_at"] = time.time()
    request.session.save()
    return request


@pytest.fixture
def case(provider_release, monkeypatch, settings):
    release = provider_release
    settings.BASE_DIR = release.legal.parent
    for document in (ROOT / "legal").glob("SAFETY-NOTICE.*.md"):
        (release.legal / document.name).write_bytes(document.read_bytes())
    for document in (ROOT / "legal").glob("AGPL-ADDITIONAL-TERMS.*.md"):
        (release.legal / document.name).write_bytes(document.read_bytes())
    (settings.BASE_DIR / "LICENSE").write_bytes((ROOT / "LICENSE").read_bytes())
    actor = User.objects.create_user(
        email="synthetic@example.test", display_name="Synthetic Account", password="test-only"
    )
    department = Department.objects.create(
        name="Synthetic department", short_code="SYN", created_by=actor
    )
    membership = DepartmentMembership.objects.create(
        user=actor, department=department, created_by=actor
    )
    request = browser(actor)
    for language, record in release.manifest["languages"].items():
        raw = (ROOT / "legal" / record["template"]).read_bytes()
        (release.legal / record["template"]).write_bytes(raw)
        record["template_sha256"] = e.sha256(raw)
        heading = (
            "## Anlage B — Anbieteridentifikation"
            if language == "de"
            else "## Annex B — Provider identification"
        )
        provider = (heading + "\n\nSynthetic Confidential Provider\n").encode()
        record["provider_sha256"] = e.sha256(provider)
        release.payloads = release.transport.payloads
        release.payloads[record["provider_url"]] = provider
        release.authentic.add((provider, release.payloads[record["signature_url"]], release.key))
    release.save()
    original = e.verify_document_set

    def verify(path, *, request_context):
        assert request_context is True
        assert (
            not connection.in_atomic_block or not connection.get_autocommit()
        )  # pytest outer transaction
        return original(
            path, transport=release.transport, minisign="synthetic", request_context=True
        )

    monkeypatch.setattr(service, "verify_document_set", verify)
    return SimpleNamespace(
        actor=actor, department=department, membership=membership, request=request, release=release
    )


def start(case):
    return service.start_review(request=case.request, department_id=case.department.pk)


def submit(case, review, **changes):
    values = dict(
        request=case.request,
        department_id=case.department.pk,
        review_id=review,
        organization_name="Synthetic Operating Organization",
        representative_name="Example Representative",
        representative_role="Synthetic Role",
        authority_confirmed=True,
        annex_a_confirmed=True,
        final_confirmed=True,
        presentation_language="de",
        return_url="/future-department-legal/",
    )
    values.update(changes)
    return service.accept_review(**values)


def status(case):
    return department_legal_status(
        case.department, None, InfrastructureStatus(InfrastructureState.UNAVAILABLE)
    )


@pytest.mark.parametrize("language", ["de", "en"])
def test_complete_exact_evidence_acceptance_and_private_audit(case, language, caplog):
    review_id = start(case)
    reviewed = service.get_review(
        request=case.request, department_id=case.department.pk, review_id=review_id
    )
    assert len(case.release.transport.calls) == 4
    service.get_review(request=case.request, department_id=case.department.pk, review_id=review_id)
    assert len(case.release.transport.calls) == 4
    record_id = submit(case, review_id, presentation_language=language)
    record = DepartmentAcceptance.objects.get(pk=record_id)
    assert record.method == "web" and record.accepted_at.utcoffset() == timedelta(0)
    assert record.actor_id == case.actor.pk and record.department_name == case.department.name
    assert record.software_commit == ""
    retained = decode_evidence(bytes(record.payload))
    assert retained == reviewed.agreements
    assert agreement_artifacts(retained) == agreement_artifacts(reviewed.agreements)
    assert record.agreement_set_sha256 == retained.agreement_set_sha256
    assert record.organization_name == "Synthetic Operating Organization"
    assert record.representative_name == "Example Representative"
    assert record.representative_role == "Synthetic Role"
    assert (
        annex_a_statement(retained, language)
        in (retained.german if language == "de" else retained.english).content.decode()
    )
    assert service.record_metadata_matches(record, retained)
    assert DepartmentAgreementReview.objects.get(pk=review_id).state == "CONSUMED"
    assert status(case).is_accepted and status(case).acceptance_source == "departmental_web"
    audit = AuditEvent.objects.get(action="legal.department_accepted")
    for secret in (
        record.organization_name,
        record.representative_name,
        record.representative_role,
        "Synthetic Confidential Provider",
    ):
        assert (
            secret not in repr(record) + repr(reviewed) + json.dumps(audit.metadata) + caplog.text
        )
    assert audit.source_ip is None and not audit.user_agent
    history = service.historical_evidence(
        request=case.request,
        department_id=case.department.pk,
        acceptance_id=record.id,
        return_url="/future-department-legal/",
    )
    assert history.agreements == retained


@pytest.mark.parametrize(
    "field,value",
    [
        ("authority_confirmed", False),
        ("annex_a_confirmed", False),
        ("final_confirmed", False),
        ("final_confirmed", "yes"),
        ("authority_confirmed", 1),
        ("annex_a_confirmed", None),
        ("organization_name", ""),
        ("representative_name", "Single"),
        ("representative_role", "x\x1bsecret"),
        ("presentation_language", "fr"),
    ],
)
def test_explicit_consent_and_identity_required(case, field, value):
    review = start(case)
    with pytest.raises(e.EULAError):
        submit(case, review, **{field: value})
    assert not DepartmentAcceptance.objects.exists()
    assert DepartmentAgreementReview.objects.get(pk=review).state == "ACTIVE"


@pytest.mark.parametrize(
    "mutation",
    [
        "anonymous",
        "inactive",
        "suspended",
        "revoked",
        "inactive_department",
        "system_only",
        "station_only",
        "cross_department",
    ],
)
def test_actual_scope_required_and_rechecked(case, mutation):
    review = start(case)
    if mutation == "anonymous":
        case.request.user = AnonymousUser()
    elif mutation == "inactive":
        User.objects.filter(pk=case.actor.pk).update(is_active=False)
    elif mutation in ("suspended", "revoked", "system_only", "station_only"):
        case.membership.status = "SUSPENDED" if mutation == "suspended" else "REVOKED"
        case.membership.revoked_at = timezone.now() if case.membership.status == "REVOKED" else None
        case.membership.revoked_by = case.actor if case.membership.status == "REVOKED" else None
        case.membership.save()
        if mutation == "system_only":
            SystemRole.objects.create(user=case.actor)
        if mutation == "station_only":
            station = Station.objects.create(
                department=case.department, name="Synthetic station", short_code="S"
            )
            StationAdminAssignment.objects.create(
                user=case.actor, station=station, created_by=case.actor
            )
    elif mutation == "inactive_department":
        Department.objects.filter(pk=case.department.pk).update(status="SUSPENDED")
    else:
        case.department = Department.objects.create(
            name="Other", short_code="OTHER", created_by=case.actor
        )
    for operation in (
        lambda: start(case),
        lambda: submit(case, review),
        lambda: service.acceptance_history(request=case.request, department_id=case.department.pk),
        lambda: service.select_agpl_only(
            request=case.request, department_id=case.department.pk, return_url="/safe/"
        ),
    ):
        with pytest.raises(PermissionDenied):
            operation()
    assert not DepartmentAcceptance.objects.exists()


@pytest.mark.parametrize(
    "mutation",
    [
        "expired",
        "cancelled",
        "other_session",
        "other_user",
        "superseded",
        "changed_trust",
        "changed_key",
        "payload",
        "reauth_missing",
        "reauth_stale",
    ],
)
def test_review_binding_expiration_trust_and_reauthentication(case, mutation):
    review = start(case)
    if mutation == "expired":
        DepartmentAgreementReview.objects.filter(pk=review).update(
            expires_at=timezone.now() - timedelta(seconds=1),
            created_at=timezone.now() - timedelta(hours=1),
        )
    elif mutation == "cancelled":
        service.cancel_review(
            request=case.request, department_id=case.department.pk, review_id=review
        )
    elif mutation == "other_session":
        case.request = browser(case.actor)
    elif mutation == "other_user":
        other = User.objects.create_user(email="other@example.test", display_name="Other Account")
        case.membership.status = "REVOKED"
        case.membership.revoked_at = timezone.now() if case.membership.status == "REVOKED" else None
        case.membership.revoked_by = case.actor if case.membership.status == "REVOKED" else None
        case.membership.save()
        DepartmentMembership.objects.create(
            user=other, department=case.department, created_by=case.actor
        )
        case.request = browser(other)
    elif mutation == "superseded":
        start(case)
        assert DepartmentAgreementReview.objects.filter(actor_id=case.actor.id).count() == 1
    elif mutation == "changed_trust":
        case.release.manifest["agreement_revision"] += 1
        case.release.save()
    elif mutation == "changed_key":
        path = case.release.legal / "provider-signing.pub"
        path.write_bytes(path.read_bytes().replace(b"synthetic test key", b"changed synthetic key"))
    elif mutation == "payload":
        DepartmentAgreementReview.objects.filter(pk=review).update(payload=b"tampered")
    else:
        case.request.session["recent_reauthentication_at"] = (
            None if mutation == "reauth_missing" else time.time() - 99999
        )
    with pytest.raises((e.EULAError, ReauthRedirect)):
        submit(case, review)
    assert not DepartmentAcceptance.objects.exists()
    assert "organization_name" not in str(case.request.session.get("pending_reauth", {}))


def test_agpl_only_no_provider_or_tooling_and_preserves_history(case, monkeypatch):
    record_id = submit(case, start(case))

    def forbidden(*args, **kwargs):
        raise AssertionError("No verification for AGPL-only")

    monkeypatch.setattr(service, "verify_document_set", forbidden)
    monkeypatch.setattr(service, "verify_retained_signatures", forbidden)
    service.select_agpl_only(
        request=case.request, department_id=case.department.id, return_url="/safe/"
    )
    decision = DepartmentLegalDecision.objects.get(department=case.department)
    assert decision.mode == "AGPL_ONLY" and decision.current_acceptance_id == record_id
    assert DepartmentAcceptance.objects.filter(pk=record_id).exists()
    projected = status(case)
    assert projected.state == DepartmentAcceptanceState.AGPL_ONLY
    assert projected.acceptance_id == record_id and projected.explicit_agpl_only


def test_missing_cancelled_and_failed_review_are_not_agpl_decisions(case, monkeypatch):
    assert status(case).state == DepartmentAcceptanceState.NOT_ACCEPTED
    review = start(case)
    service.cancel_review(request=case.request, department_id=case.department.pk, review_id=review)
    assert DepartmentLegalDecision.objects.get(department=case.department).mode == "NONE"

    def failure(*args, **kwargs):
        raise e.EULAError("Verification unavailable")

    monkeypatch.setattr(service, "verify_document_set", failure)
    with pytest.raises(e.EULAError):
        start(case)
    assert not DepartmentAcceptance.objects.exists()
    assert status(case).state == DepartmentAcceptanceState.NOT_ACCEPTED


@pytest.mark.parametrize("metadata,value", [("status", "draft"), ("effective_date", "2099-01-01")])
def test_ineligible_agreements_never_start_review(case, metadata, value):
    case.release.manifest[metadata] = value
    case.release.save()
    with pytest.raises(e.EULAError):
        start(case)
    assert not DepartmentAgreementReview.objects.exists()


def test_duplicate_submission_and_audit_failure_rollback(case, monkeypatch):
    review = start(case)
    original = service.record_event

    def fail(**kwargs):
        raise RuntimeError("synthetic audit failure")

    monkeypatch.setattr(service, "record_event", fail)
    with pytest.raises(RuntimeError):
        submit(case, review)
    assert not DepartmentAcceptance.objects.exists()
    assert DepartmentAgreementReview.objects.get(pk=review).state == "ACTIVE"
    monkeypatch.setattr(service, "record_event", original)
    submit(case, review)
    with pytest.raises(e.EULAError):
        submit(case, review)
    assert DepartmentAcceptance.objects.count() == 1


def test_current_independent_acceptance_across_software_updates_and_new_revision(case):
    record_id = submit(case, start(case))
    assert status(case).acceptance_id == record_id
    # Software provenance is not in the canonical agreement identity.
    assert status(case).is_accepted
    case.release.manifest["agreement_revision"] += 1
    case.release.save()
    assert status(case).state == DepartmentAcceptanceState.NEW_REVISION
    new_id = submit(case, start(case), organization_name="New Synthetic Operator")
    assert new_id != record_id and DepartmentAcceptance.objects.count() == 2
    assert status(case).acceptance_id == new_id
    old = service.historical_evidence(
        request=case.request,
        department_id=case.department.pk,
        acceptance_id=record_id,
        return_url="/safe/",
    )
    assert old.agreements.agreement_revision == case.release.manifest["agreement_revision"] - 1


def test_new_and_existing_department_onboarding_and_account_lifecycle(case):
    assert not service.initial_selection_required(
        request=case.request, department_id=case.department.pk
    )
    decision = DepartmentLegalDecision.objects.create(
        department=case.department, onboarding_required=True
    )
    assert service.initial_selection_required(
        request=case.request, department_id=case.department.pk
    )
    record_id = submit(case, start(case))
    decision.refresh_from_db()
    assert decision.onboarding_completed_at is not None
    completed = decision.onboarding_completed_at
    case.release.manifest["agreement_revision"] += 1
    case.release.save()
    assert not service.initial_selection_required(
        request=case.request, department_id=case.department.pk
    )
    decision.refresh_from_db()
    assert decision.onboarding_completed_at == completed
    evidence = DepartmentAcceptance.objects.values().get(pk=record_id)
    original_id, email = case.actor.pk, case.actor.email
    admin = User.objects.create_user("other@example.test", "Other", "password")
    DepartmentMembership.objects.create(
        user=admin, department=case.department, created_by=case.actor
    )
    permanently_remove_administrator(
        actor=admin,
        user=case.actor,
        department=case.department,
        password="password",
        token=_current_token(_confirmed_device(admin)),
    )
    case.actor.refresh_from_db()
    assert case.actor.pk == original_id and case.actor.offboarded_at and not case.actor.is_active
    assert case.actor.display_name == "Deleted administrator"
    assert case.actor.email.startswith("deleted-") and case.actor.email.endswith(
        "@anonymized.invalid"
    )
    assert not User.objects.filter(email=email).exists()
    provision_department_admin(
        actor=admin, department=case.department, email=email.upper(), display_name="Replacement"
    )
    replacement = User.objects.get(email=email)
    assert replacement.pk != original_id
    assert not DepartmentAcceptance.objects.filter(actor_id=replacement.pk).exists()
    assert DepartmentAcceptance.objects.values().get(pk=record_id) == evidence
    record = DepartmentAcceptance.objects.get(pk=record_id)
    assert (
        record.actor_id == case.actor.id and record.representative_name == "Example Representative"
    )


def test_anonymization_requires_offboarding(case):
    with pytest.raises(ValueError, match="Offboarding must be recorded"):
        permanently_deactivate_and_anonymize_user(user=case.actor)


def test_creation_service_marks_only_new_department_and_agpl_completes(case):
    SystemRole.objects.create(user=case.actor)
    new = create_department(actor=case.actor, name="New Synthetic", short_code="NEW")
    assert DepartmentLegalDecision.objects.get(department=new).onboarding_required
    assert not DepartmentLegalDecision.objects.filter(department=case.department).exists()
    DepartmentLegalDecision.objects.create(department=case.department, onboarding_required=True)
    service.select_agpl_only(
        request=case.request, department_id=case.department.pk, return_url="/safe/"
    )
    assert not service.initial_selection_required(
        request=case.request, department_id=case.department.pk
    )


def test_cleanup_only_expired_temporary_state(case):
    record_id = submit(case, start(case))
    new_review = start(case)
    original_expiration = DepartmentAgreementReview.objects.get(pk=new_review).expires_at
    service.get_review(request=case.request, department_id=case.department.pk, review_id=new_review)
    assert DepartmentAgreementReview.objects.get(pk=new_review).expires_at == original_expiration
    DepartmentAgreementReview.objects.filter(pk=new_review).update(
        created_at=timezone.now() - timedelta(hours=2),
        expires_at=timezone.now() - timedelta(hours=1),
    )
    assert service.cleanup_reviews(limit=1) == 1
    assert DepartmentAcceptance.objects.filter(pk=record_id).exists()


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE organizations_departmentacceptance SET method='other'",
        "DELETE FROM organizations_departmentacceptance",
    ],
)
def test_database_immutable_evidence_trigger(case, statement):
    submit(case, start(case))
    with pytest.raises(DatabaseError, match="append-only"), transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(statement)
    assert DepartmentAcceptance.objects.count() == 1


def test_database_payload_bounds_and_scope_history(case):
    review = start(case)
    with pytest.raises(IntegrityError), transaction.atomic():
        DepartmentAgreementReview.objects.filter(pk=review).update(payload=b"")
    record_id = submit(case, review)
    assert list(
        service.acceptance_history(
            request=case.request, department_id=case.department.pk
        ).values_list("id", flat=True)
    ) == [record_id]


@pytest.mark.django_db(transaction=True)
def test_concurrent_submission_consumes_once(case):
    review = start(case)

    def attempt(_):
        try:
            return submit(case, review)
        except e.EULAError:
            return None
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert sum(value is not None for value in results) == 1
    assert DepartmentAcceptance.objects.count() == 1


def infrastructure_fixture(case):
    review_id = start(case)
    agreements = service.get_review(
        request=case.request, department_id=case.department.pk, review_id=review_id
    ).agreements
    projected = ProjectedAcceptance(
        str(uuid4()),
        agreements.agreement_version,
        agreements.agreement_revision,
        agreements.provider_revision,
        agreements.agreement_set_sha256,
        agreements.provenance.manifest_sha256,
        agreements.provenance.public_key_sha256,
        timezone.now().isoformat(),
        timezone.now().isoformat(),
    )
    infrastructure = InfrastructureStatus(
        InfrastructureState.ACCEPTED, OperatingModel.SELF_HOSTED, projected
    )
    association = InfrastructureDepartmentAssociation.objects.create(department=case.department)
    return infrastructure, association


def test_own_coverage_confirmation_onboarding_and_guest_independence(case, monkeypatch):
    from apps.organizations import legal

    infrastructure, association = infrastructure_fixture(case)
    decision = DepartmentLegalDecision.objects.get(department=case.department)
    decision.onboarding_required = True
    decision.save()
    monkeypatch.setattr(legal, "current_infrastructure_status", lambda: infrastructure)
    assert service.initial_selection_required(
        request=case.request, department_id=case.department.id
    )
    assert department_legal_status(case.department, association, infrastructure).can_confirm_scope
    association.confirmed_acceptance_id = infrastructure.applicable_acceptance_id
    association.save()
    assert not service.initial_selection_required(
        request=case.request, department_id=case.department.id
    )
    assert (
        department_legal_status(case.department, association, infrastructure).acceptance_source
        == "infrastructure"
    )
    service.complete_infrastructure_onboarding(
        request=case.request, department_id=case.department.id
    )
    assert not DepartmentAcceptance.objects.exists()
    guest = Department.objects.create(name="Guest", short_code="GUEST", created_by=case.actor)
    assert not department_legal_status(guest, association, infrastructure).is_accepted
    association.department = None
    association.confirmed_acceptance_id = None
    association.save()
    assert not service.initial_selection_required(
        request=case.request, department_id=case.department.id
    )


def test_independent_status_precedence_no_document_loading_or_verification(case, monkeypatch):
    infrastructure, association = infrastructure_fixture(case)
    association.confirmed_acceptance_id = infrastructure.applicable_acceptance_id
    association.save()
    record_id = submit(case, start(case))

    def forbidden(*args, **kwargs):
        raise AssertionError("Ordinary status must not run signature subprocesses")

    monkeypatch.setattr(e.subprocess, "run", forbidden)
    with CaptureQueriesContext(connection) as queries:
        result = department_legal_status(case.department, association, infrastructure)
    assert result.acceptance_id == record_id and result.acceptance_source == "departmental_web"
    sql = " ".join(q["sql"] for q in queries)
    assert (
        '"payload"' not in sql
        and '"representative_name"' not in sql
        and '"organization_name"' not in sql
    )
    assert status(case).is_accepted  # Unrelated infrastructure is unavailable.
    record = DepartmentAcceptance.objects.get(pk=record_id)
    record.agreement_set_sha256 = "0" * 64
    assert _independent_state(record) == DepartmentAcceptanceState.UNAVAILABLE


@pytest.mark.parametrize("dependency", ["curl", "minisign"])
def test_missing_verification_dependencies_fail_closed_without_review(
    case, monkeypatch, dependency
):
    original = e._run

    def run(args, **kwargs):
        if dependency in str(args[0]):
            raise e.EULAError("Missing verification dependency")
        return original(args, **kwargs)

    monkeypatch.setattr(e, "_run", run)
    monkeypatch.setattr(service, "verify_document_set", e.verify_document_set)
    with pytest.raises(e.EULAError, match="dependency"):
        start(case)
    assert (
        not DepartmentAgreementReview.objects.exists() and not DepartmentAcceptance.objects.exists()
    )


def test_changed_template_key_and_retained_metadata_rejected(case):
    review = start(case)
    record_id = submit(case, review)
    record = DepartmentAcceptance.objects.get(pk=record_id)
    agreements = decode_evidence(bytes(record.payload))
    record.german_sha256 = "0" * 64
    assert not service.record_metadata_matches(record, agreements)
    raw = json.loads(bytes(record.payload))
    raw["PROVIDER.de.md"] = "dGFtcGVyZWQ="
    with pytest.raises(e.EULAError):
        decode_evidence(json.dumps(raw).encode())
    review = start(case)
    path = case.release.legal / case.release.manifest["languages"]["de"]["template"]
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(e.EULAError):
        submit(case, review)
    assert DepartmentAcceptance.objects.count() == 1


def test_provider_failure_preserves_agpl_operations_and_get_cannot_start(case, monkeypatch):
    case.request.method = "GET"
    with pytest.raises(e.EULAError, match="POST"):
        start(case)
    case.request.method = "POST"
    with transaction.atomic(), pytest.raises(e.EULAError, match="transaction"):
        start(case)

    # Missing release-local supplementary inputs must not prevent the alternative.
    monkeypatch.setattr(service, "_legal_dir", lambda: case.release.legal / "missing")
    service.select_agpl_only(
        request=case.request, department_id=case.department.id, return_url="/safe/"
    )
    assert DepartmentLegalDecision.objects.get(department=case.department).mode == "AGPL_ONLY"


def test_database_append_only_grants_in_disposable_schema(case):
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname='application_runtime'")
        if cursor.fetchone() is None:
            pytest.skip("Production runtime role absent; CI runs privilege reconciliation probes")
        cursor.execute(
            "SELECT has_table_privilege('application_runtime', "
            "'organizations_departmentacceptance', 'SELECT'), "
            "has_table_privilege('application_runtime', "
            "'organizations_departmentacceptance', 'INSERT'), "
            "has_table_privilege('application_runtime', "
            "'organizations_departmentacceptance', 'UPDATE,DELETE,TRUNCATE')"
        )
        assert cursor.fetchone() == (True, True, False)


@pytest.mark.parametrize(
    "field,value",
    [
        ("organization_name", None),
        ("representative_name", 123),
        ("representative_role", "unsafe\u202e"),
        ("final_confirmed", "true"),
    ],
)
def test_invalid_consent_has_distinct_safe_diagnostics(case, field, value):
    with pytest.raises(service.InvalidConsent):
        submit(case, start(case), **{field: value})
    assert not DepartmentAcceptance.objects.exists()


def test_database_failure_does_not_disclose_identity_or_commit_partial_state(case, monkeypatch):
    import traceback

    review = start(case)
    secret = "Synthetic Confidential Failed Row Identity"

    def failure(**kwargs):
        raise DatabaseError(secret)

    monkeypatch.setattr(DepartmentAcceptance.objects, "create", failure)
    with pytest.raises(e.EULAError, match="persistence failed") as caught:
        submit(case, review)
    assert secret not in "".join(traceback.format_exception(caught.value))
    assert not DepartmentAcceptance.objects.exists()
    assert DepartmentAgreementReview.objects.get(pk=review).state == "ACTIVE"
    assert DepartmentLegalDecision.objects.get(department=case.department).mode == "NONE"


def test_minimal_system_projection_does_not_grant_acceptance_or_history(case):
    other = User.objects.create_user(
        email="system@example.test", display_name="Synthetic System Admin"
    )
    SystemRole.objects.create(user=other)
    request = browser(other)
    projected = service.get_department_status(request=request, department_id=case.department.pk)
    assert projected.state == DepartmentAcceptanceState.NOT_ACCEPTED
    with pytest.raises(PermissionDenied):
        service.acceptance_history(request=request, department_id=case.department.pk)
    with pytest.raises(PermissionDenied):
        service.start_review(request=request, department_id=case.department.pk)


def test_pending_onboarding_and_acceptance_roll_back_when_auditing_fails(case, monkeypatch):
    decision = DepartmentLegalDecision.objects.create(
        department=case.department, onboarding_required=True
    )
    review = start(case)

    def fail(**kwargs):
        raise RuntimeError("Synthetic audit failure")

    monkeypatch.setattr(service, "record_event", fail)
    with pytest.raises(RuntimeError):
        submit(case, review)
    decision.refresh_from_db()
    assert decision.onboarding_completed_at is None and decision.mode == "NONE"
    assert not DepartmentAcceptance.objects.exists()


def test_tampered_retained_signature_is_reverified_before_commit(case):
    import base64

    review_id = start(case)
    review = DepartmentAgreementReview.objects.get(pk=review_id)
    envelope = json.loads(bytes(review.payload))
    envelope["PROVIDER.en.md.minisig"] = base64.b64encode(b"tampered synthetic signature").decode()
    payload = json.dumps(
        envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()
    DepartmentAgreementReview.objects.filter(pk=review_id).update(
        payload=payload, payload_sha256=e.sha256(payload)
    )
    with pytest.raises(e.InvalidSignatureError):
        submit(case, review_id)
    assert not DepartmentAcceptance.objects.exists()


def test_other_administrators_completed_decision_invalidates_stale_review(case):
    stale = start(case)
    other = User.objects.create_user(
        email="another@example.test", display_name="Synthetic Other Admin"
    )
    DepartmentMembership.objects.create(
        user=other, department=case.department, created_by=case.actor
    )
    other_request = browser(other)
    fresh = service.start_review(request=other_request, department_id=case.department.id)
    submit(case, fresh, request=other_request)
    with pytest.raises(service.StaleReview):
        submit(case, stale)
    assert DepartmentAcceptance.objects.count() == 1
