# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Department-bound member credential lifecycle."""

import hashlib
import hmac
import re
import secrets
from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.accounts.handoff import PRIVACY, Confirmation
from apps.audit.services import record_event
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department
from apps.outbound_mail.services import (
    DepartmentRecipientPolicyState,
    get_department_recipient_policy,
)
from apps.privacy.models import (
    DeliveryState,
    PrivacyAccessGrant,
    PrivacyAccessRequest,
    PrivacyPolicy,
    PrivacyPortalSession,
    PrivacyRateBucket,
    PrivacySubject,
)
from apps.privacy.services import _read_policy
from apps.privacy.validators import normalize_portal_url
from apps.report_transfer.transfers import digest
from config.settings.base import validate_public_origin

IDLE = timedelta(minutes=30)
GRANT_LIFETIME = timedelta(minutes=60)
REQUEST_LIFETIME = timedelta(minutes=10)
CREDENTIAL = re.compile(r"[A-Za-z0-9_-]{43}\Z")
COOKIE = "__Secure-firedash_privacy_session"


def fingerprint(purpose: str, *parts: str) -> str:
    return hmac.new(
        settings.SECRET_KEY.encode(),
        "\0".join(("firedash-privacy-v1", purpose, *parts)).encode(),
        hashlib.sha256,
    ).hexdigest()


def address_digest(department_id: UUID, email: str) -> str:
    return fingerprint("access-address", str(department_id), email)


def portal_origin(origin: str) -> str:
    validate_public_origin(origin)
    return normalize_portal_url(origin).rstrip("/")


def canonical_origin() -> str:
    return portal_origin(settings.FIREDASH_PUBLIC_ORIGIN)


def portal_url_at(origin: str, department_id: UUID) -> str:
    return origin + reverse("privacy-public", args=(department_id,))


def canonical_portal_url(department_id: UUID) -> str:
    return portal_url_at(canonical_origin(), department_id)


def portal_available(department: Department, policy: PrivacyPolicy) -> bool:
    if (
        policy.department_id != department.id
        or department.status != Department.Status.ACTIVE
        or not policy.portal_enabled
    ):
        return False
    try:
        canonical_portal_url(department.id)
        return True
    except (RuntimeError, ValueError, ValidationError):
        return False


def invalidate_excluded_access(
    department: Department, policy: DepartmentRecipientPolicyState
) -> None:
    # Stored subject addresses already use canonical ASCII domains. Advancing
    # the epoch invokes the existing credential and invitation revocation trigger.
    from django.db.models import Case, CharField, Exists, F, Func, OuterRef, Value, When

    from apps.privacy.models import PrivacyInvitation

    subjects = PrivacySubject.objects.filter(
        department=department,
        admitted_at__isnull=False,
        closed_at__isnull=True,
        merged_into__isnull=True,
        access_revoked_at__isnull=True,
    )
    subjects.alias(
        domain=Func("email", Value("@"), Value(-1), function="split_part", output_field=CharField())
    ).exclude(domain__in=policy.approved_domains).update(
        access_changed_at=timezone.now(),
        invitation_state=Case(
            When(
                Exists(
                    PrivacyInvitation.objects.filter(
                        department=department,
                        subject_id=OuterRef("pk"),
                        delivery=DeliveryState.PENDING,
                    )
                ),
                then=Value(DeliveryState.FAILED),
            ),
            default=F("invitation_state"),
        ),
    )


def eligible(
    subject: PrivacySubject,
    department: Department,
    policy: PrivacyPolicy,
    *,
    recipients: DepartmentRecipientPolicyState | None = None,
) -> bool:
    return bool(
        subject.department_id == department.id
        and subject.merged_into_id is None
        and subject.closed_at is None
        and subject.admitted_at
        and not subject.access_revoked_at
        and subject.email
        and (recipients or get_department_recipient_policy(department=department)).allows(
            subject.email
        )
        and subject.access_email_digest
        and hmac.compare_digest(
            subject.access_email_digest, address_digest(department.id, subject.email)
        )
        and portal_available(department, policy)
    )


def lock_access_department(department_id: UUID) -> Department | None:
    lock_department_sources(department_id)
    return Department.objects.select_for_update(no_key=True).filter(pk=department_id).first()


def touch_family_access(department: Department, subject_ids: list[UUID]) -> None:
    # Updating the epoch also permanently revokes credentials and queued work
    # in the database, including for a surviving identity with unchanged email.
    PrivacySubject.objects.filter(department=department, id__in=subject_ids).update(
        access_changed_at=timezone.now()
    )


@transaction.atomic
def take_rate_limit(key: str, windows: tuple[tuple[timedelta, int], ...]) -> bool:
    """One bounded sliding history per keyed identifier, serialized across workers."""
    now = timezone.now()
    longest = max(window for window, _ in windows)
    bucket, _ = PrivacyRateBucket.objects.select_for_update().get_or_create(
        pk=key, defaults={"timestamps": [], "expires_at": now + longest}
    )
    now = timezone.now()
    recent = [item for item in bucket.timestamps if item > now - longest]
    if any(sum(item > now - window for item in recent) >= limit for window, limit in windows):
        return False
    bucket.timestamps = [*recent, now]
    bucket.expires_at = now + longest
    bucket.save(update_fields=("timestamps", "expires_at"))
    return True


@transaction.atomic
@sensitive_variables()
def enqueue_magic_request(department_id: UUID, email: str | None, ip: str | None) -> None:
    lock_department_sources(department_id, shared=True)
    department = Department.objects.select_for_update(no_key=True).filter(pk=department_id).first()
    if department is None or not portal_available(department, _read_policy(department, lock=True)):
        return
    minute = timedelta(minutes=1)
    hour = timedelta(hours=1)
    # This HTTP path never looks up an identity. Work represents validly
    # formatted addresses uniformly and is capped independently of delivery.
    if not take_rate_limit(
        fingerprint("request-ip", ip or "unavailable"),
        ((minute, settings.PRIVACY_MAGIC_IP_MINUTE),),
    ):
        return
    if not email:
        return
    with transaction.atomic():
        # Bound creation of new address buckets even when requests arrive from
        # many IPs. Rejected email requests keep their IP charge but take no
        # pending slot from this Department.
        if not take_rate_limit(
            fingerprint("request-capacity", str(department_id)), ((REQUEST_LIFETIME, 2000),)
        ) or not take_rate_limit(
            fingerprint("request-address", str(department_id), email),
            (
                (minute, settings.PRIVACY_MAGIC_EMAIL_MINUTE),
                (hour, settings.PRIVACY_MAGIC_EMAIL_HOUR),
            ),
        ):
            transaction.set_rollback(True)
            return
        now = timezone.now()
        PrivacyAccessRequest.objects.create(
            department_id=department_id,
            email_digest=address_digest(department_id, email),
            requested_at=now,
            expires_at=now + REQUEST_LIFETIME,
        )


def _subject_grant(
    department_id: UUID, grant_id: int, subject_id: UUID, *, lock: bool = True
) -> tuple[PrivacySubject, PrivacyAccessGrant] | None:
    departments = Department.objects.filter(pk=department_id)
    subjects = PrivacySubject.objects.all()
    grants = PrivacyAccessGrant.objects.all()
    if lock:
        department = lock_access_department(department_id)
        subjects = subjects.select_for_update()
        grants = grants.select_for_update()
    else:
        department = departments.first()
    if department is None:
        return None
    policy = _read_policy(department, lock=lock)
    subject = subjects.filter(pk=subject_id, department=department).first()
    if subject is None or not eligible(subject, department, policy):
        return None
    grant = grants.filter(
        pk=grant_id,
        department=department,
        subject=subject,
        revoked_at__isnull=True,
        delivery=DeliveryState.SENT,
        email_digest=subject.access_email_digest,
    ).first()
    subject.department = department
    return (subject, grant) if grant else None


@transaction.atomic
@sensitive_variables()
def redeem(department_id: UUID, token: str | Confirmation) -> str | None:
    if isinstance(token, Confirmation):
        if not token.valid(PRIVACY.purpose) or token.department != str(department_id):
            return None
        lookup = {"pk": token.reference}
    else:
        if not CREDENTIAL.fullmatch(token):
            return None
        lookup = {"token_digest": digest(token)}
    candidate = (
        PrivacyAccessGrant.objects.filter(department_id=department_id, **lookup)
        .values_list("pk", "subject_id")
        .first()
    )
    if candidate is None or (binding := _subject_grant(department_id, *candidate)) is None:
        return None
    subject, grant = binding
    now = timezone.now()
    if isinstance(token, Confirmation) and not token.valid(PRIVACY.purpose):
        return None
    if grant.consumed_at is not None or grant.expires_at <= now:
        return None
    session_key = secrets.token_urlsafe(32)
    grant.consumed_at = now
    grant.save(update_fields=("consumed_at",))
    PrivacyPortalSession.objects.create(
        department_id=department_id,
        subject=subject,
        grant=grant,
        session_digest=digest(session_key),
        last_seen_at=now,
    )
    record_event(
        action="privacy.portal_login",
        department=subject.department,
        target_type="privacy_subject",
        target_uuid=subject.id,
    )
    return session_key


@transaction.atomic
@sensitive_variables()
def authenticated_member(
    request: HttpRequest, department_id: UUID, *, logout: bool = False
) -> tuple[PrivacySubject, PrivacyPortalSession] | None:
    key = request.COOKIES.get(COOKIE, "")
    if not CREDENTIAL.fullmatch(key):
        return None
    candidate = (
        PrivacyPortalSession.objects.filter(department_id=department_id, session_digest=digest(key))
        .values_list("pk", "grant_id", "subject_id")
        .first()
    )
    if candidate is None:
        return None
    session_id, grant_id, subject_id = candidate
    binding = _subject_grant(
        department_id, grant_id, subject_id, lock=logout or request.method == "POST"
    )
    if binding is None:
        return None
    subject, grant = binding
    session = (
        PrivacyPortalSession.objects.select_for_update()
        .filter(pk=session_id, department_id=department_id, subject=subject, grant=grant)
        .first()
    )
    now = timezone.now()
    if (
        session is None
        or session.revoked_at
        or not grant.consumed_at
        or session.last_seen_at <= now - IDLE
    ):
        return None
    if logout:
        session.revoked_at = now
        session.save(update_fields=("revoked_at",))
    elif request.method != "HEAD":
        session.last_seen_at = now
        session.save(update_fields=("last_seen_at",))
    return subject, session


def member_context(
    request: HttpRequest, department_id: UUID, *, logout: bool = False
) -> PrivacySubject | None:
    binding = authenticated_member(request, department_id, logout=logout)
    return binding[0] if binding else None
