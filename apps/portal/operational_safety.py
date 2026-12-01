# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from dataclasses import dataclass
from typing import cast

from django import forms
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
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
from apps.organizations.models import Department, Station
from deploy.lib.eula import EULAError
from deploy.lib.safety_notice import notice_fingerprint, read_safety_notices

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
    scope = forms.CharField(widget=forms.HiddenInput, max_length=80)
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
    cached: tuple[SafetyScope, dict[str, object]] | None = request.__dict__.get(key)
    if cached is not None and cached[0] == scope:
        return cached[1].copy()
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
    request.__dict__[key] = (scope, status)
    return status.copy()
