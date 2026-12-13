# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from dataclasses import dataclass
from datetime import datetime
from typing import cast

from django import forms
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpRequest

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.audit.services import record_event
from apps.authorization.models import StationAdminAssignment, SystemRole
from apps.authorization.scopes import (
    effective_department_admin_memberships,
    station_admin_station,
)
from apps.organizations.legal import DepartmentLegalStatus, request_infrastructure_status
from apps.organizations.models import Department, DepartmentLegalDecision, Station
from deploy.lib.eula import EULAError
from deploy.lib.safety_notice import (
    notice_fingerprint,
    read_licensing_information,
    read_safety_notices,
    supplementary_decision_identity,
)

ACKNOWLEDGED = "safety.notice_acknowledged"


@dataclass(frozen=True)
class SafetyScope:
    department: Department | None = None
    station: Station | None = None


def safety_scope(user: User | AnonymousUser, *, lock: bool = False) -> SafetyScope | None:
    """Resolve the same primary effective administration role as the web shell."""
    if not isinstance(user, User) or not user.is_active:
        return None
    if lock and not User.objects.select_for_update().filter(pk=user.pk, is_active=True).first():
        return None
    system_roles = SystemRole.objects.filter(user=user, active=True)
    memberships = (
        effective_department_admin_memberships().filter(user=user).select_related("department")
    )
    if not lock:
        memberships = memberships.select_related("department__privacy_policy")
    if lock:
        system_roles = system_roles.select_for_update()
        memberships = memberships.select_for_update()
    if system_roles.exists():
        return SafetyScope()
    membership = memberships.first()
    if membership is not None:
        return SafetyScope(department=membership.department)
    station = station_admin_station(user)
    if station is None:
        return None
    if lock and not (
        StationAdminAssignment.objects.select_related("station__department")
        .select_for_update()
        .filter(
            user=user,
            status=StationAdminAssignment.Status.ACTIVE,
            station=station,
            station__active=True,
            station__department__status=Department.Status.ACTIVE,
        )
        .first()
    ):
        return None
    return SafetyScope(department=station.department, station=station)


def request_safety_scope(request: HttpRequest) -> SafetyScope | None:
    key = "_firedash_safety_scope"
    if key not in request.__dict__:
        request.__dict__[key] = safety_scope(request.user)
    return cast(SafetyScope | None, request.__dict__[key])


def notice_bundle() -> tuple[dict[str, bytes], dict[str, str]] | None:
    try:
        return read_safety_notices(settings.BASE_DIR / "legal")
    except (EULAError, UnicodeError):
        return None


def current_acknowledgment(
    actor: User, scope: SafetyScope, identity: dict[str, str]
) -> AuditEvent | None:
    return (
        AuditEvent.objects.filter(
            department=scope.department,
            station=scope.station,
            actor_user=actor,
            action=ACKNOWLEDGED,
            metadata=identity,
        )
        .order_by("-timestamp", "-id")
        .first()
    )


class AcknowledgmentForm(forms.Form):
    notice = forms.CharField(widget=forms.HiddenInput, max_length=160)
    scope = forms.CharField(widget=forms.HiddenInput, max_length=100)
    confirmed = forms.BooleanField(widget=forms.CheckboxInput(attrs={"class": "form-check-input"}))

    def clean_confirmed(self) -> bool:
        if self.data.get("confirmed") != "on":
            raise forms.ValidationError("Explicit confirmation is required.")
        return True


def acknowledgment_context(
    request: HttpRequest, scope: SafetyScope, bundle: tuple[dict[str, bytes], dict[str, str]]
) -> dict[str, object]:
    notices, identity = bundle
    actor = request.user
    if not isinstance(actor, User):
        raise PermissionDenied("Active authenticated account required.")
    fingerprint = notice_fingerprint(identity)
    if scope.station is not None:
        scope_key = f"station:{scope.station.pk}"
    elif scope.department is not None:
        scope_key = f"department:{scope.department.pk}"
    else:
        scope_key = "system"
    scope_key = f"{scope_key}:{actor.pk}"
    form = AcknowledgmentForm(
        request.POST if request.method == "POST" else None,
        initial={"notice": fingerprint, "scope": scope_key},
    )
    if form.is_bound and form.is_valid():
        if form.cleaned_data["notice"] != fingerprint or form.cleaned_data["scope"] != scope_key:
            form.add_error(
                None, "The notice or your administration scope changed. Reload this page."
            )
        else:
            with transaction.atomic():
                if safety_scope(actor, lock=True) != scope:
                    raise PermissionDenied("Your administration scope changed.")
                if not current_acknowledgment(actor, scope, identity):
                    record_event(
                        action=ACKNOWLEDGED,
                        actor_user=actor,
                        department=scope.department,
                        station=scope.station,
                        target_type="safety_notice",
                        metadata={**identity},
                    )
            return {"safety_saved": True}
    return {
        "safety_form": form,
        "safety_revision": identity["revision"],
        "safety_documents": {lang: content.decode() for lang, content in notices.items()},
    }


def acknowledgment_status(request: HttpRequest, scope: SafetyScope) -> dict[str, object]:
    key = "_firedash_safety_status"
    cache: dict[tuple[object, object], dict[str, object]] = request.__dict__.setdefault(key, {})
    scope_key = (getattr(scope.department, "pk", None), getattr(scope.station, "pk", None))
    if scope_key in cache:
        return cache[scope_key].copy()
    actor = request.user
    if not isinstance(actor, User):
        return {}
    bundle = notice_bundle()
    if bundle is None:
        return {}
    identity = bundle[1]
    status: dict[str, object] = {
        "safety_revision": identity["revision"],
        "safety_acknowledgment": current_acknowledgment(actor, scope, identity),
    }
    cache[scope_key] = status
    return status.copy()


def licensing_bundle() -> tuple[dict[str, bytes], dict[str, str], str] | None:
    try:
        return read_licensing_information(settings.BASE_DIR / "legal")
    except (OSError, ValueError):
        return None


def licensing_identity() -> dict[str, str] | None:
    bundle = licensing_bundle()
    return bundle[1] if bundle else None


def infrastructure_acknowledgments(request: HttpRequest) -> dict[str, datetime | str | None]:
    key = "_firedash_infrastructure_acknowledgments"
    if key not in request.__dict__:
        projection = request_infrastructure_status(request).projection
        bundle = notice_bundle()
        notice = bundle[1] if bundle else None
        safety = projection.safety if projection else None
        licensing = projection.licensing if projection else None
        license_info = licensing_bundle()
        request.__dict__[key] = {
            "safety_revision": notice["revision"] if notice else None,
            "safety_date": (
                datetime.fromisoformat(safety.acknowledged_at)
                if safety and safety.identity == notice
                else None
            ),
            "licensing_revision": license_info[2] if license_info else None,
            "licensing_date": (
                datetime.fromisoformat(licensing.acknowledged_at)
                if licensing and license_info and licensing.identity == license_info[1]
                else None
            ),
        }
    return cast(dict[str, datetime | str | None], request.__dict__[key])


def current_agreement_key(request: HttpRequest) -> str:
    key = "_firedash_agreement_input_identity"
    if key not in request.__dict__:
        request.__dict__[key] = (
            supplementary_decision_identity(settings.BASE_DIR / "legal") or "unavailable"
        )
    return cast(str, request.__dict__[key])


@dataclass(frozen=True)
class DepartmentOnboarding:
    decision: DepartmentLegalDecision
    legal_status: DepartmentLegalStatus
    safety: dict[str, object]
    licensing: dict[str, str] | None
    agreement: str

    @property
    def safety_required(self) -> bool:
        return not self.safety.get("safety_acknowledgment")

    @property
    def licensing_required(self) -> bool:
        return (
            self.licensing is None
            or self.decision.licensing_identity != self.licensing
            or not self.decision.licensing_acknowledged_at
        )

    @property
    def choice_required(self) -> bool:
        if self.legal_status.is_accepted:
            return False
        has_explicit_alternative = bool(
            self.decision.mode == DepartmentLegalDecision.Mode.AGPL_ONLY
            and self.decision.decided_at
            and self.decision.decision_identity
        )
        if self.agreement == "unavailable":
            # A missing or future-effective agreement cannot require a renewed decision.
            return not (has_explicit_alternative or self.decision.current_acceptance_id)
        return not (has_explicit_alternative and self.decision.decision_identity == self.agreement)

    @property
    def pending(self) -> bool:
        return self.safety_required or self.licensing_required or self.choice_required

    def claims(self, actor: User, notice: dict[str, str]) -> dict[str, object]:
        return {
            "actor": str(actor.pk),
            "department": str(self.decision.department_id),
            "notice": notice,
            "licensing": self.licensing,
            "agreement": self.agreement,
            "generation": self.decision.generation,
            "required": [self.safety_required, self.licensing_required, self.choice_required],
        }


def department_onboarding(request: HttpRequest, department: Department) -> DepartmentOnboarding:
    cache: dict[object, DepartmentOnboarding] = request.__dict__.setdefault(
        "_firedash_department_onboarding", {}
    )
    if department.pk not in cache:
        decision = DepartmentLegalDecision.objects.filter(
            department=department
        ).first() or DepartmentLegalDecision(department=department)
        from apps.portal.views import _legal_status_context

        status = _legal_status_context(request, department, decision=decision)
        cache[department.pk] = DepartmentOnboarding(
            decision,
            status,
            acknowledgment_status(request, SafetyScope(department)),
            licensing_identity(),
            current_agreement_key(request),
        )
    return cache[department.pk]


def record_department_facts(
    request: HttpRequest,
    department: Department,
    *,
    token: str,
    notice: dict[str, str],
    safety_confirmed: bool,
    licensing_confirmed: bool,
    select_without_eula: bool,
) -> None:
    from apps.organizations import legal_services as services

    actor = services._actor(request)
    with transaction.atomic():
        department = services._authorize(request, department.pk, lock=True)
        request.__dict__.pop("_firedash_department_onboarding", None)
        request.__dict__.pop("_firedash_department_legal_status", None)
        request.__dict__.pop("_firedash_safety_status", None)
        request.__dict__.pop("_firedash_infrastructure_status", None)
        request.__dict__.pop("_firedash_agreement_input_identity", None)
        current = department_onboarding(request, department)
        bundle = notice_bundle()
        try:
            submitted = signing.loads(token, salt="department-legal-onboarding", max_age=3600)
        except signing.BadSignature:
            submitted = None
        if bundle is None or bundle[1] != notice or submitted != current.claims(actor, notice):
            raise EULAError(
                "Your legal information or administration scope changed. Reload this page."
            )
        if current.safety_required:
            if not safety_confirmed:
                raise EULAError("Explicit safety acknowledgment is required.")
            record_event(
                action=ACKNOWLEDGED,
                actor_user=actor,
                department=department,
                target_type="safety_notice",
                metadata={**notice},
            )
        if current.licensing_required:
            if not licensing_confirmed or current.licensing is None:
                raise EULAError("Explicit licensing information acknowledgment is required.")
            decision = services._decision(department)
            decision.licensing_identity = current.licensing
            decision.licensing_acknowledged_at = services._now()
            decision.save(update_fields=("licensing_identity", "licensing_acknowledged_at"))
            record_event(
                action="legal.department_licensing_acknowledged",
                actor_user=actor,
                department=department,
                target_type="department",
                target_uuid=department.pk,
                metadata={**current.licensing},
            )
        if select_without_eula and current.choice_required:
            services.select_agpl_only(
                request=request,
                department_id=department.pk,
                return_url=request.path,
                expected_identity=current.agreement,
            )
