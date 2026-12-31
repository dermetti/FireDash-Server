# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Exists
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.accounts.handoff import SETUP, Confirmation
from apps.accounts.managers import validate_login_domain
from apps.accounts.models import AccountSetupToken, AuthenticationThrottle


@transaction.atomic
def enrollment_device(user):
    """Serialize creation against confirmation, using the existing account row."""
    version = user.security_version
    user = get_user_model().objects.select_for_update().get(pk=user.pk)
    if version != user.security_version or not user.is_active or user.mfa_enabled:
        return None
    if TOTPDevice.objects.filter(user=user, confirmed=True).exists():
        return None
    device, _ = TOTPDevice.objects.get_or_create(
        user=user, name="default", defaults={"confirmed": False}
    )
    return device


@transaction.atomic(durable=True)
def verify_totp(*, user, token: str, enrollment: bool = False) -> bool:
    """Commit django-otp replay/throttle state before publishing authentication."""
    version = user.security_version
    user = get_user_model().objects.select_for_update().get(pk=user.pk)
    if version != user.security_version or not user.is_active or user.mfa_enabled == enrollment:
        return False
    devices = TOTPDevice.objects.select_for_update().filter(user=user, confirmed=not enrollment)
    if enrollment:
        devices = devices.filter(name="default")
    device = devices.order_by("pk").first()
    if enrollment and TOTPDevice.objects.filter(user=user, confirmed=True).exists():
        return False
    if device is None or not device.verify_token(token):
        return False
    if enrollment:
        device.confirmed = True
        device.save(update_fields=("confirmed",))
        user.mfa_enabled = True
        user.save(update_fields=("mfa_enabled",))
    return True


class DuplicateEmailError(ValueError):
    def __init__(self) -> None:
        super().__init__("An account with this email address already exists.")


def validate_new_account_email(email: str) -> str:
    validate_login_domain(email)
    user_model = get_user_model()
    email = user_model.objects.normalize_email(email).casefold()
    if user_model.objects.filter(email=email).exists():
        raise DuplicateEmailError
    return email


def permanently_deactivate_and_anonymize_user(*, user) -> None:
    """Retain an audited identity while removing reusable personal/account data."""
    if not user.offboarded_at:
        raise ValueError("Offboarding must be recorded before anonymization.")
    TOTPDevice.objects.filter(user=user).delete()
    user.email = f"deleted-{secrets.token_hex(16)}@anonymized.invalid"
    user.display_name = "Deleted administrator"
    user.is_active = False
    user.mfa_enabled = False
    user.set_unusable_password()
    user.save(
        update_fields=(
            "email",
            "display_name",
            "is_active",
            "mfa_enabled",
            "password",
            "offboarded_at",
            "security_version",
        )
    )


def _hash(value: str) -> str:
    return salted_hmac("fire-backend-auth", value).hexdigest()


def has_only_revoked_tenant_history(user):
    """Called under the account lock. First provisioning precedes authority creation."""
    if user.is_staff or user.is_superuser or user.system_roles.exists():
        return False
    authorities = (user.department_memberships, user.station_admin_assignments)
    return not any(rows.exclude(status="REVOKED").exists() for rows in authorities) and any(
        rows.exists() for rows in authorities
    )


def _setup_blocked(user):
    return (
        user.is_active
        or user.suspended_at
        or user.offboarded_at
        or user.has_usable_password()
        or has_only_revoked_tenant_history(user)
    )


@transaction.atomic
def create_setup_token_for_user(*, user, actor) -> tuple[AccountSetupToken, str]:
    user = get_user_model().objects.select_for_update().get(pk=user.pk)
    if _setup_blocked(user):
        raise ValueError("Account is ineligible for setup.")
    raw_token = secrets.token_urlsafe(32)
    token = AccountSetupToken.objects.create(
        user=user,
        token_hash=_hash(raw_token),
        expires_at=timezone.now() + timedelta(hours=24),
        created_by=actor,
    )
    return token, raw_token


def create_setup_token(*, actor, email: str, display_name: str) -> tuple[AccountSetupToken, str]:
    user_model = get_user_model()
    email = validate_new_account_email(email)
    try:
        with transaction.atomic():
            user = user_model.objects.create_user(email, display_name)
            user.set_unusable_password()
            user.is_active = False
            user.save(update_fields=("password", "is_active"))
            token, raw_token = create_setup_token_for_user(user=user, actor=actor)
    except IntegrityError as error:
        # A competing insert can win after validation. Roll back the savepoint
        # before translating only the email uniqueness violation.
        if getattr(getattr(error.__cause__, "diag", None), "constraint_name", None) == (
            "accounts_user_email_key"
        ):
            raise DuplicateEmailError from error
        raise
    return token, raw_token


def setup_candidate(raw_token: str):
    token_hash = _hash(raw_token)
    # Honor outstanding pre-handoff lockouts without forwarding the old throttle key.
    locked = AuthenticationThrottle.objects.filter(
        scope=AuthenticationThrottle.Scope.SETUP,
        subject_hash=_hash(raw_token.casefold()),
        locked_until__gt=timezone.now(),
    )
    row = AccountSetupToken.objects.filter(~Exists(locked), token_hash=token_hash).first()
    if row and constant_time_compare(row.token_hash, token_hash) and row.is_usable(timezone.now()):
        return row
    return None


def consume_setup_token(*, raw_token: str | Confirmation, password: str):
    if isinstance(raw_token, Confirmation):
        if not raw_token.valid(SETUP.purpose):
            return None
        lookup = {"pk": raw_token.reference}
    else:
        lookup = {"token_hash": _hash(raw_token)}
    with transaction.atomic():
        user_id = (
            AccountSetupToken.objects.filter(**lookup).values_list("user_id", flat=True).first()
        )
        if user_id is None:
            return None
        user = get_user_model().objects.select_for_update().get(pk=user_id)
        if _setup_blocked(user):
            return None
        token = AccountSetupToken.objects.select_for_update().filter(user=user, **lookup).first()
        if (
            token is None
            or (
                isinstance(raw_token, str)
                and not constant_time_compare(token.token_hash, lookup["token_hash"])
            )
            or (isinstance(raw_token, Confirmation) and not raw_token.valid(SETUP.purpose))
            or not token.is_usable(timezone.now())
        ):
            return None
        user.set_password(password)
        user.is_active = True
        user.save(update_fields=("password", "is_active"))
        user.setup_tokens.filter(used_at=None).update(used_at=timezone.now())
        return user


def is_throttled(*, scope: str, account: str, source_ip: str | None) -> bool:
    now = timezone.now()
    hashes = [_hash(account.casefold())]
    if source_ip:
        hashes.append(_hash(source_ip))
    return AuthenticationThrottle.objects.filter(
        scope=scope,
        subject_hash__in=hashes,
        locked_until__gt=now,
    ).exists()


def record_auth_failure(*, scope: str, account: str, source_ip: str | None) -> None:
    subjects = [(AuthenticationThrottle.Subject.ACCOUNT, account.casefold())]
    if source_ip:
        subjects.append((AuthenticationThrottle.Subject.IP, source_ip))
    now = timezone.now()
    for subject, value in subjects:
        with transaction.atomic():
            throttle, _ = AuthenticationThrottle.objects.select_for_update().get_or_create(
                scope=scope,
                subject=subject,
                subject_hash=_hash(value),
                defaults={"window_started_at": now},
            )
            if (
                throttle.window_started_at
                + timedelta(seconds=settings.AUTH_THROTTLE_WINDOW_SECONDS)
                <= now
            ):
                throttle.failure_count = 0
                throttle.window_started_at = now
                throttle.locked_until = None
            throttle.failure_count += 1
            if throttle.failure_count >= settings.AUTH_THROTTLE_MAX_FAILURES:
                throttle.locked_until = now + timedelta(
                    seconds=settings.AUTH_THROTTLE_LOCKOUT_SECONDS
                )
            throttle.save(
                update_fields=("failure_count", "window_started_at", "locked_until", "updated_at")
            )


def clear_pre_mfa_session(session) -> None:
    for key in ("pending_mfa_user_id", "pending_mfa_started_at", "pending_mfa_version"):
        session.pop(key, None)


def pending_mfa_user(session):
    user_id = session.get("pending_mfa_user_id")
    started_at = session.get("pending_mfa_started_at")
    if (
        not user_id
        or not started_at
        or timezone.now().timestamp() - started_at > settings.PRE_MFA_SESSION_MAX_AGE_SECONDS
    ):
        clear_pre_mfa_session(session)
        return None
    user = (
        get_user_model()
        .objects.filter(
            id=user_id, is_active=True, security_version=session.get("pending_mfa_version")
        )
        .first()
    )
    if user is None:
        clear_pre_mfa_session(session)
    return user


def verify_sensitive_action(*, actor, password, token, source_ip=None):
    """Persist failures and OTP consumption before opening a business transaction."""
    from apps.audit.services import record_event

    user = get_user_model().objects.get(pk=actor.pk)
    if not user.is_active or user.get_session_auth_hash() != actor.get_session_auth_hash():
        raise ValueError("Sign in again.")
    for scope, account in (
        (AuthenticationThrottle.Scope.PASSWORD, user.email),
        (AuthenticationThrottle.Scope.MFA, str(user.pk)),
    ):
        if is_throttled(scope=scope, account=account, source_ip=source_ip):
            raise ValueError("Authentication is temporarily unavailable.")
        valid = (
            user.check_password(password)
            if scope == AuthenticationThrottle.Scope.PASSWORD
            else verify_totp(user=user, token=token)
        )
        if not valid:
            record_auth_failure(scope=scope, account=account, source_ip=source_ip)
            record_event(
                action="authentication.reauthentication_failed",
                actor_user=user,
                target_type="user",
                target_uuid=user.pk,
            )
            raise ValueError("Invalid credentials.")
    record_event(
        action="authentication.reauthenticated",
        actor_user=user,
        target_type="user",
        target_uuid=user.pk,
    )
    return user
