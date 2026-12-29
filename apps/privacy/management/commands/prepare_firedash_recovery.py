# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from datetime import timedelta

from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Cast, Greatest, Least
from django.utils import timezone

from apps.accounts.models import AccountSetupToken
from apps.audit.services import record_event
from apps.file_library.models import CapacityReview
from apps.ingestion.maintenance import PREVIEW_STATES, cleanup_expired_staging
from apps.ingestion.models import ImportBatch
from apps.organizations.models import DepartmentAgreementReview
from apps.outbound_mail.models import TabletReportDeliveryRequest
from apps.privacy.cleanup import retry_cleanup_batch
from apps.privacy.delivery import cleanup_transient
from apps.privacy.models import (
    DeliveryState,
    PrivacyAccessGrant,
    PrivacyAccessRequest,
    PrivacyChangeNotification,
    PrivacyConfirmation,
    PrivacyInvitation,
    PrivacyPolicy,
    PrivacyPortalSession,
    PrivacySubject,
)
from apps.privacy.retention import cleanup_closed_families, retain_audit_events
from apps.publications.manifests import invalidate_signed_manifests
from apps.publications.models import DatasetKeyGrant, DocumentGenerationKeyGrant, SignedManifest
from apps.publications.services import recover_stale_jobs
from apps.report_transfer import storage
from apps.report_transfer.deletion import cleanup as cleanup_reports
from apps.report_transfer.models import ReportPortalSession, ReportSubmission, ReportTransfer
from apps.report_transfer.retention import CONTENT_RETENTION
from apps.tablets.models import AdoptionInvitation, AdoptionRequest


@transaction.atomic
def invalidate_restored_credentials():
    """Only run with ingress and all application writers stopped."""
    now = timezone.now()
    PrivacyAccessRequest.objects.all().delete()
    PrivacyPortalSession.objects.filter(revoked_at__isnull=True).update(revoked_at=now)
    PrivacyAccessGrant.objects.filter(revoked_at__isnull=True).update(revoked_at=now)
    PrivacyAccessGrant.objects.filter(delivery=DeliveryState.SENDING).update(
        delivery=DeliveryState.UNKNOWN
    )
    for states, outcome in (
        (["PENDING", "FAILED"], "OBSOLETE"),
        (["SENDING"], DeliveryState.UNKNOWN),
    ):
        PrivacyChangeNotification.objects.filter(delivery__in=states).update(
            delivery=outcome, finished_at=Greatest(F("queued_at"), F("claimed_at"), Value(now))
        )
    for model in (PrivacyInvitation, PrivacyConfirmation):
        for before, after in (
            (DeliveryState.PENDING, DeliveryState.FAILED),
            (DeliveryState.SENDING, DeliveryState.UNKNOWN),
        ):
            attempts = model.objects.filter(delivery=before)
            if model is PrivacyInvitation:
                PrivacySubject.objects.filter(
                    pk__in=attempts.values("subject_id"), closed_at__isnull=True
                ).update(invitation_state=after)
            attempts.update(delivery=after, finished_at=Greatest(F("queued_at"), Value(now)))
    # Resolve interrupted work first. Policy triggers then see no pending attempts.
    disabled = 0
    for policy in (
        PrivacyPolicy.objects.select_for_update(of=("self",))
        .filter(portal_enabled=True)
        .select_related("department")
    ):
        policy.portal_enabled = False
        policy.save(update_fields=["portal_enabled", "updated_at"])
        record_event(
            action="privacy.portal_disabled_by_recovery",
            department=policy.department,
            target_type="privacy_policy",
            target_uuid=policy.department_id,
            metadata={"source": "recovery_takeover"},
        )
        disabled += 1
    ReportPortalSession.objects.all().delete()
    ReportTransfer.objects.filter(revoked_at__isnull=True).update(revoked_at=now)
    ReportTransfer.objects.filter(mail_state="PROCESSING").update(
        mail_state="UNKNOWN", mail_code="recovery_interrupted"
    )
    TabletReportDeliveryRequest.objects.filter(state="PROCESSING").update(
        state="UNKNOWN", completed_at=now, result_code="recovery_interrupted"
    )
    Session.objects.all().delete()
    AccountSetupToken.objects.filter(used_at__isnull=True, expires_at__gt=now).update(
        expires_at=now
    )
    DepartmentAgreementReview.objects.filter(state="ACTIVE").update(state="CANCELLED")
    CapacityReview.objects.all().delete()
    AdoptionInvitation.objects.filter(revoked_at__isnull=True).update(revoked_at=now)
    AdoptionRequest.objects.filter(completion_replay_invalidated_at__isnull=True).update(
        expires_at=Least(F("expires_at"), Value(now)), completion_replay_invalidated_at=now
    )

    ImportBatch.objects.filter(status__in=PREVIEW_STATES).update(
        status=ImportBatch.Status.EXPIRED,
        original_filename="",
        upload_sha256="",
        normalized_intent={},
        baseline={},
        validation_errors=[],
        validation_summary={},
        staging_key=Cast("id", output_field=ImportBatch._meta.get_field("staging_key")),
    )

    # The excluded payload spool cannot establish a receipt or a successful purge.
    # Preserve the submission identity and digest until its original replay deadline.
    lost = ReportSubmission.objects.filter(Q(state="READY") | ~Q(deletion_reason=""))
    ReportTransfer.submissions.through.objects.filter(reportsubmission__in=lost).delete()
    lost.update(
        state="EXPIRED",
        expires_at=Least(F("expires_at"), F("created_at") + CONTENT_RETENTION, Value(now)),
        deletion_reason="",
        payload_key="",
        document_digest="",
        key_version="",
        document_schema_version=None,
        recipient_id=None,
        department_id=None,
        station_id=None,
    )

    # Retain ready grants, which remain subject to current installation and
    # publication authorization. The normal workers recheck interrupted work.
    for grant_model in (DatasetKeyGrant, DocumentGenerationKeyGrant):
        grant_model.objects.filter(status="RUNNING").update(status="PENDING")
    SignedManifest.objects.filter(status=SignedManifest.Status.RUNNING).update(
        status=SignedManifest.Status.PENDING
    )
    invalidate_signed_manifests(reason="Recovery requires a fresh authorized manifest.")
    return disabled


class Command(BaseCommand):
    help = "Prepare a restored FireDash database after stopping public ingress and workers."

    def add_arguments(self, parser):
        parser.add_argument("--quiesced", action="store_true", required=True)

    def handle(self, *args, **options):
        if any(storage.root().iterdir()) or any(settings.INGESTION_STAGING_ROOT.iterdir()):
            raise CommandError("Recovery requires empty report and import staging directories.")
        disabled = invalidate_restored_credentials()
        self.stdout.write(
            f"Member portals disabled: {disabled}. "
            "Department administrators must review and explicitly reactivate them."
        )
        from apps.feedback.worker import takeover

        takeover()
        counts = cleanup_reports()
        cleanup_expired_staging()
        cleanup_transient()
        retry_cleanup_batch(50)
        families, failed = cleanup_closed_families(limit=25)
        retain_audit_events()
        recover_stale_jobs(timeout=timedelta(microseconds=1))
        if failed or counts["failed"]:
            raise CommandError("Recovery retention has unresolved failures.")
        self.stdout.write(
            f"Recovery preparation complete. Expired privacy families removed: {families}."
        )
