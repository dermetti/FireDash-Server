# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# ruff: noqa: F811
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.organizations.models import Department
from apps.personnel.tests.test_lifecycle import confirmed_offboard
from apps.privacy.identities import (
    consolidate_privacy_subjects,
    get_subject_consolidation_fingerprint,
)
from apps.privacy.models import (
    ConsentEvent,
    DeclarationIdentity,
    OperationalCleanup,
    PrivacyDeclaration,
    PrivacyPortalVersion,
    PrivacySubject,
)
from apps.privacy.retention import (
    _delete_closed_family,
    cleanup_closed_families,
    retain_audit_events,
)
from apps.privacy.services import RetentionConfirmationRequired, update_privacy_policy
from apps.privacy.tests.test_consent_engine import (
    DECLINED,
    GRANTED,
    PERSONNEL,
    _publish,
    _state,
    _submit,
    _version,
    _withdraw,
    tenant,  # noqa: F401
)

pytestmark = pytest.mark.django_db


def _close(client, tenant, years):
    actor, department, subject = tenant
    url = reverse("privacy-subject-offboard", args=(department.id, subject.id))
    now = timezone.now()
    with patch(
        "apps.privacy.offboarding.timezone",
        SimpleNamespace(now=lambda: now - timedelta(days=years * 365 + 2)),
    ):
        assert confirmed_offboard(client, actor, url).status_code == 302


def test_expired_family_has_no_admin_access_and_is_deleted_atomically(client, tenant):
    actor, department, subject = tenant
    predecessor = PrivacySubject.objects.create(department=department, email="former@example.test")
    active = PrivacySubject.objects.create(department=department, email="active@example.test")
    definition = _version(tenant, PERSONNEL)
    portal = _publish(tenant, definition)
    grant = _submit((actor, department, predecessor), portal, {definition.definition_id: GRANTED})
    active_tenant = actor, department, active
    refusal = _submit(active_tenant, portal, {definition.definition_id: DECLINED})
    consolidation = dict(
        actor=actor, department=department, survivor_id=subject.id, source_id=predecessor.id
    )
    consolidate_privacy_subjects(
        **consolidation,
        expected_fingerprint=get_subject_consolidation_fingerprint(**consolidation),
        confirm=True,
    )
    withdrawal = _withdraw(tenant)
    _close(client, tenant, 2)
    wrong = Department.objects.create(name="Other", short_code="OTH", created_by=actor)
    assert not _delete_closed_family(wrong.pk, subject.pk)
    assert not _delete_closed_family(department.pk, predecessor.pk)
    assert not _delete_closed_family(department.pk, subject.pk)
    assert not _delete_closed_family(department.pk, active.pk)
    with pytest.raises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("DELETE FROM privacy_privacysubject WHERE id = %s", [predecessor.pk])

    archive = reverse("privacy-evidence", args=(department.id, subject.id, withdrawal.id))
    assert client.get(archive, {"download": "json"}).status_code == 200
    with pytest.raises(RetentionConfirmationRequired) as preview:
        update_privacy_policy(actor=actor, department=department, closed_evidence_retention_years=1)
    assert preview.value.count == 1
    update_privacy_policy(
        actor=actor,
        department=department,
        closed_evidence_retention_years=1,
        retention_token=preview.value.token,
    )
    assert client.get(archive, {"download": "json"}).status_code == 404
    assert (
        client.get(
            reverse("privacy-compliance", args=(department.id,)),
            {
                "view": "closed",
                "subject": str(subject.pk),
            },
        ).status_code
        == 404
    )

    restriction = OperationalCleanup.objects.create(
        subject=predecessor,
        scope=PERSONNEL,
        target_id=uuid4(),
        target_created_at=timezone.now(),
        retry_at=timezone.now(),
        status="CONFLICT",
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        _delete_closed_family(department.pk, subject.pk)
    assert cleanup_closed_families(1) == (0, 1)
    assert PrivacyDeclaration.objects.filter(pk__in=(grant.pk, withdrawal.pk)).count() == 2

    restriction.delete()
    assert cleanup_closed_families(1) == (1, 0)
    assert cleanup_closed_families(1) == (0, 0)
    assert not PrivacySubject.objects.filter(pk__in=(subject.pk, predecessor.pk)).exists()
    assert not PrivacyDeclaration.objects.filter(pk__in=(grant.pk, withdrawal.pk)).exists()
    assert not ConsentEvent.objects.filter(subject_id__in=(subject.pk, predecessor.pk)).exists()
    assert DeclarationIdentity.objects.filter(declaration=refusal).exists()
    assert PrivacyPortalVersion.objects.filter(pk=portal.pk).exists()
    assert definition.definition.versions.filter(pk=definition.pk).exists()
    assert _state(active_tenant, PERSONNEL) == DECLINED


def test_expiry_uses_utc_calendar_anniversary_and_default_expiry(client, tenant):
    actor, department, subject = tenant
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT public.privacy_evidence_expires_at(%s, %s)",
            [datetime(2024, 2, 29, 13, 30, tzinfo=UTC), 3],
        )
        assert cursor.fetchone()[0] == datetime(2027, 2, 28, 13, 30, tzinfo=UTC)
    _close(client, tenant, 4)
    assert cleanup_closed_families(0) == (0, 0)
    assert cleanup_closed_families(1) == (1, 0)


def test_audit_minimizes_old_personal_fields_and_preserves_live_security_evidence(tenant):
    actor, department, subject = tenant
    now = timezone.now()
    with patch("django.utils.timezone.now", return_value=now - timedelta(days=91)):
        events = [
            AuditEvent.objects.create(
                action=action,
                actor_user=actor,
                department=department,
                target_uuid=subject.pk,
                target_type="privacy_subject",
                request_id=uuid4(),
                source_ip="192.0.2.1",
                user_agent="example browser",
                metadata={"person": str(subject.pk)},
            )
            for action in ("privacy.offboarded", "safety.notice_acknowledged")
        ]
    recent = AuditEvent.objects.create(
        action="privacy.offboarded", target_uuid=subject.pk, request_id=uuid4()
    )
    assert retain_audit_events() == 2
    assert retain_audit_events() == 0
    events[0].refresh_from_db()
    events[1].refresh_from_db()
    assert events[0].action == "privacy.offboarded" and events[0].department_id == department.pk
    assert events[0].target_uuid is None and events[0].actor_user_id is None
    assert events[0].source_ip is None and events[0].user_agent == "" and events[0].metadata == {}
    assert events[0].request_id == events[0].id
    assert events[1].target_uuid == subject.pk and events[1].actor_user_id == actor.pk
    assert events[1].source_ip is None and events[1].user_agent == ""
    assert events[1].metadata == {"person": str(subject.pk)}
    assert AuditEvent.objects.get(pk=recent.pk).target_uuid == subject.pk
    with pytest.raises(DatabaseError), transaction.atomic():
        AuditEvent.objects.filter(pk=recent.pk).update(metadata={})


@pytest.mark.django_db(transaction=True)
def test_overlapping_workers_delete_a_closed_family_once(tenant):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import close_old_connections

    _, department, subject = tenant
    PrivacySubject.objects.filter(pk=subject.pk).update(
        closed_at=timezone.now() - timedelta(days=1600),
        email=None,
        first_name="",
        last_name="",
        station=None,
    )

    def delete_family():
        try:
            return _delete_closed_family(department.pk, subject.pk)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(delete_family) for _ in range(2)]
        assert sorted(result.result(timeout=10) for result in results) == [False, True]
    assert not PrivacySubject.objects.filter(pk=subject.pk).exists()


def test_restricted_retention_sql_preserves_append_only_runtime_access():
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT prosecdef, proconfig, has_function_privilege(
                'application_runtime', oid, 'EXECUTE'
            ), NOT EXISTS (
                SELECT FROM aclexplode(proacl) WHERE grantee = 0 AND privilege_type = 'EXECUTE'
            )
            FROM pg_proc WHERE oid IN (
                'public.privacy_delete_expired_family(uuid, uuid)'::regprocedure,
                'public.retain_audit_events()'::regprocedure
            )
        """)
        assert cursor.fetchall() == [(True, ["search_path=pg_catalog, pg_temp"], True, True)] * 2
        cursor.execute("""
            SELECT has_table_privilege('application_runtime', name, 'UPDATE,DELETE,TRUNCATE')
            FROM (VALUES
                ('public.audit_event'),
                ('public.privacy_privacydeclaration'),
                ('public.privacy_declarationidentity'),
                ('public.privacy_consentevent')
            ) AS protected(name)
        """)
        assert cursor.fetchall() == [(False,)] * 4


@pytest.mark.parametrize(
    ("action", "metadata", "expected"),
    [
        (
            "report_transfer.content_purged",
            {"reason": "retention_expiry", "digest": "example", "status": "FAILED"},
            {"reason": "retention_expiry"},
        ),
        ("report_transfer.content_purged", {"reason": ["retention_expiry"]}, {}),
        ("report_transfer.content_purged", {"reason": "custom detail"}, {}),
        (
            "report_transfer.link_issued",
            {"result": "UNKNOWN", "code": "arbitrary"},
            {"result": "UNKNOWN"},
        ),
        ("privacy.offboarded", {"personnel": 1, "phonebook": "2"}, {"personnel": 1}),
        ("privacy.offboarded", {"personnel": True, "phonebook": -1}, {}),
        ("privacy.offboarded", {"personnel": 1.5, "phonebook": 0}, {"phonebook": 0}),
    ],
)
def test_audit_minimizes_to_action_specific_technical_values(action, metadata, expected):
    with patch("django.utils.timezone.now", return_value=timezone.now() - timedelta(days=91)):
        event = AuditEvent.objects.create(action=action, request_id=uuid4(), metadata=metadata)
    assert retain_audit_events() == 1
    event.refresh_from_db()
    assert event.metadata == expected
    assert retain_audit_events() == 0


def test_recovery_keeps_refusals_and_retires_restored_privacy_work(tenant):
    from apps.ingestion.models import ImportBatch
    from apps.privacy.management.commands.prepare_firedash_recovery import (
        invalidate_restored_credentials,
    )
    from apps.privacy.models import (
        PrivacyAccessGrant,
        PrivacyAccessRequest,
        PrivacyConfirmation,
        PrivacyInvitation,
        PrivacyPortalSession,
    )

    actor, department, subject = tenant
    definition = _version(tenant, PERSONNEL)
    portal = _publish(tenant, definition)
    refusal = _submit(tenant, portal, {definition.definition_id: DECLINED})
    now = timezone.now()
    existing = {"department": department, "subject": subject}
    request = PrivacyAccessRequest.objects.create(
        department=department,
        email_digest="a" * 64,
        requested_at=now,
        expires_at=now + timedelta(minutes=5),
    )
    grant = PrivacyAccessGrant.objects.create(
        **existing,
        request_sequence=request.pk,
        email_digest="a" * 64,
        token_digest="b" * 64,
        issued_at=now,
        expires_at=now + timedelta(hours=1),
        delivery="SENT",
        consumed_at=now,
    )
    session = PrivacyPortalSession.objects.create(
        **existing, grant=grant, last_seen_at=now, session_digest="c" * 64
    )
    invitation = PrivacyInvitation.objects.create(
        **existing,
        actor=actor,
        requested_version=portal,
        queued_at=now,
        batch_id=uuid4(),
        delivery="SENDING",
    )
    confirmation = PrivacyConfirmation.objects.create(
        **existing, template_version=portal, declaration=refusal, grant=grant, queued_at=now
    )
    preview = ImportBatch.objects.create(
        department=department,
        actor=actor,
        domain="personnel",
        import_format="csv",
        import_mode="merge",
        staging_key="unavailable",
        original_filename="personal.csv",
        normalized_intent={"rows": [{"name": "Preview"}]},
        status="PREVIEW_READY",
    )
    for _ in range(2):
        invalidate_restored_credentials()
        grant.refresh_from_db()
        session.refresh_from_db()
        invitation.refresh_from_db()
        confirmation.refresh_from_db()
        preview.refresh_from_db()
        assert grant.revoked_at is not None and session.revoked_at is not None
        assert invitation.delivery == "UNKNOWN" and confirmation.delivery == "FAILED"
        assert not PrivacyAccessRequest.objects.exists()
        assert preview.status == "EXPIRED" and preview.normalized_intent == {}
        assert preview.staging_key == str(preview.pk) and preview.original_filename == ""
        assert _state(tenant, PERSONNEL) == DECLINED
        assert DeclarationIdentity.objects.filter(declaration=refusal).exists()


def test_preview_excludes_due_and_rechecks_count(client, tenant, django_assert_num_queries):
    from django.core.exceptions import ValidationError

    from apps.privacy.retention import newly_due_families

    actor, department, subject = tenant
    _close(client, tenant, 4)
    another = PrivacySubject.objects.create(department=department, email="additional@example.test")
    with pytest.raises(RetentionConfirmationRequired) as preview:
        update_privacy_policy(actor=actor, department=department, closed_evidence_retention_years=1)
    assert preview.value.count == 0
    _close(client, (actor, department, another), 2)
    with django_assert_num_queries(1):
        assert newly_due_families(department.id, 3, 1) == 1
    with pytest.raises(ValidationError, match="ungültig"):
        update_privacy_policy(
            actor=actor,
            department=department,
            closed_evidence_retention_years=1,
            retention_token=preview.value.token,
        )
    assert PrivacySubject.objects.filter(pk__in=[subject.id, another.id]).count() == 2
