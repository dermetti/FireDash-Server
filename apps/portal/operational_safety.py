# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import re
from datetime import date
from hashlib import sha256
from zoneinfo import ZoneInfo

from django import forms
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.audit.services import record_event
from apps.authorization.models import SystemRole
from apps.organizations.legal_services import _authorize
from apps.organizations.models import Department

ACKNOWLEDGED = "safety.notice_acknowledged"
APPROVAL_RECORDED = "safety.internal_approval_recorded"
APPROVAL_ENDED = "safety.internal_approval_no_longer_current"


def notice_bytes(language: str) -> bytes:
    return (settings.BASE_DIR / "legal" / f"SAFETY-NOTICE.{language}.md").read_bytes()


def notice_identity() -> dict[str, str] | None:
    identity = {}
    revisions = set()
    try:
        for language in ("de", "en"):
            content = notice_bytes(language)
            match = re.search(r"^\*\*Revision:\*\* ([1-9][0-9]*)\r?$", content.decode(), re.M)
            if not match:
                return None
            revisions.add(match[1])
            identity[f"sha256_{language}"] = sha256(content).hexdigest()
    except (OSError, UnicodeError):
        return None
    if len(revisions) != 1:
        return None
    return {"revision": revisions.pop(), **identity}


class AcknowledgmentForm(forms.Form):
    notice = forms.CharField(widget=forms.HiddenInput, max_length=160)
    confirmed = forms.BooleanField(widget=forms.CheckboxInput(attrs={"class": "form-check-input"}))

    def clean_confirmed(self) -> bool:
        if self.data.get("confirmed") != "on":
            raise forms.ValidationError("Explicit confirmation is required.")
        return True


class ApprovalForm(forms.Form):
    approval_date = forms.DateField(
        label="Date of internal approval",
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
    )
    reference = forms.CharField(
        label="Internal documentation reference",
        max_length=200,
        widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "off"}),
        help_text="Use a short identifier for the testing, approval and fallback documentation.",
    )
    review_date = forms.DateField(
        label="Next planned review date (optional)",
        required=False,
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
    )

    def __init__(self, *args, today: date, **kwargs):
        super().__init__(*args, **kwargs)
        self.today = today

    def clean(self):
        cleaned = super().clean() or {}
        approval_date = cleaned.get("approval_date")
        review_date = cleaned.get("review_date")
        if approval_date and approval_date > self.today:
            self.add_error("approval_date", "Enter the date of an approval already given.")
        if approval_date and review_date and review_date < approval_date:
            self.add_error("review_date", "Enter a review date on or after the approval date.")
        return cleaned


def acknowledgment_context(
    request: HttpRequest, department: Department | None = None
) -> dict[str, object]:
    actor = request.user
    if not isinstance(actor, User):
        raise PermissionDenied("Active authenticated account required.")
    submitting = request.method == "POST" and request.POST.get("action") == "safety_acknowledge"
    identity = notice_identity()
    fingerprint = ":".join(identity.values()) if identity else ""
    form = AcknowledgmentForm(request.POST if submitting else None, initial={"notice": fingerprint})
    if submitting and form.is_valid():
        if not identity or form.cleaned_data["notice"] != fingerprint:
            form.add_error(None, "The current notice changed or is unavailable. Reload this page.")
        else:
            with transaction.atomic():
                if department is None:
                    active_actor = (
                        User.objects.select_for_update().filter(pk=actor.pk, is_active=True).first()
                    )
                    if (
                        active_actor is None
                        or not (
                            SystemRole.objects.select_for_update().filter(
                                user=active_actor, active=True
                            )
                        ).exists()
                    ):
                        raise PermissionDenied("System administrator role is required.")
                else:
                    _authorize(request, department.pk, lock=True)
                record_event(
                    action=ACKNOWLEDGED,
                    actor_user=actor,
                    department=department,
                    target_type="safety_notice",
                    metadata={**identity},
                )
            return {"safety_saved": True}
    acknowledgment = None
    if identity:
        acknowledgment = (
            AuditEvent.objects.filter(
                department=department,
                actor_user=actor,
                action=ACKNOWLEDGED,
                metadata=identity,
            )
            .order_by("-timestamp", "-id")
            .first()
        )
    return {
        "safety_form": form,
        "safety_revision": identity["revision"] if identity else None,
        "safety_acknowledgment": acknowledgment,
    }


def _latest_approval(department: Department) -> AuditEvent | None:
    return (
        AuditEvent.objects.filter(
            department=department, action__in=(APPROVAL_RECORDED, APPROVAL_ENDED)
        )
        .select_related("actor_user")
        .order_by("-timestamp", "-id")
        .first()
    )


def approval_context(request: HttpRequest, department: Department) -> dict[str, object]:
    action = request.POST.get("action") if request.method == "POST" else None
    today = timezone.localdate(timezone=ZoneInfo(department.timezone))
    form = ApprovalForm(request.POST if action == "safety_approval_record" else None, today=today)
    end_error = ""
    if action == "safety_approval_end" or (form.is_bound and form.is_valid()):
        with transaction.atomic():
            department = _authorize(request, department.pk, lock=True)
            metadata: dict[str, str | int | bool | None] = {}
            if action == "safety_approval_end":
                latest = _latest_approval(department)
                if (
                    latest is None
                    or latest.action != APPROVAL_RECORDED
                    or str(latest.pk) != request.POST.get("approval_id")
                ):
                    end_error = "The approval changed. Review the current record before continuing."
                else:
                    metadata["approval_id"] = str(latest.pk)
            else:
                review_date = form.cleaned_data["review_date"]
                metadata = {
                    "approval_date": form.cleaned_data["approval_date"].isoformat(),
                    "reference": form.cleaned_data["reference"],
                    "review_date": review_date.isoformat() if review_date else None,
                }
            if not end_error:
                record_event(
                    action=APPROVAL_ENDED if action == "safety_approval_end" else APPROVAL_RECORDED,
                    actor_user=request.user,
                    department=department,
                    target_type="internal_operational_approval",
                    metadata=metadata,
                )
                return {"approval_saved": True}
    approval = _latest_approval(department)
    current = approval is not None and approval.action == APPROVAL_RECORDED
    details = approval.metadata if current and approval else {}
    review_date = date.fromisoformat(details["review_date"]) if details.get("review_date") else None
    return {
        "approval_form": form,
        "approval_end_error": end_error,
        "approval_event": approval,
        "approval_current": current,
        "approval_date": date.fromisoformat(details["approval_date"]) if current else None,
        "approval_reference": details.get("reference"),
        "approval_review_date": review_date,
        "approval_review_reached": review_date is not None and review_date <= today,
    }
