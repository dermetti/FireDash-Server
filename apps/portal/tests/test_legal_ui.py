# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""HTTP integration uses synthetic provider identities and mocked Minisign only."""

import sys
import time
from datetime import timedelta
from html import escape
from zoneinfo import ZoneInfo

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.views.debug import SafeExceptionReporterFilter

from apps.accounts.models import User
from apps.accounts.security import CredentialExceptionFilter
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.organizations import legal_services as services
from apps.organizations.models import (
    Department,
    DepartmentAcceptance,
    DepartmentAgreementReview,
    DepartmentLegalDecision,
    Station,
)
from apps.organizations.tests.test_legal_services import case as _legal_case
from apps.organizations.tests.test_legal_services import infrastructure_fixture
from apps.portal import operational_safety as safety
from deploy.lib.eula import EULAError
from deploy.lib.eula_acceptance import annex_a_statement
from deploy.tests.test_eula import release as _release_fixture

provider_release = _release_fixture
case = _legal_case
pytestmark = pytest.mark.django_db(transaction=True)


def legal_url(case):
    return reverse("portal-department-legal", args=(case.department.pk,))


@pytest.fixture
def browser(client, case):
    client.force_login(case.actor)
    session = client.session
    session["recent_reauthentication_at"] = time.time()
    session.save()
    return client


def start(browser, case):
    response = browser.post(legal_url(case), {"action": "review"})
    assert response.status_code == 302
    return response["Location"]


def consent():
    return {
        "organization_name": "Synthetic Operating Organization",
        "representative_name": "Example Representative",
        "representative_role": "Synthetic Role",
        "authority_confirmed": "on",
        "annex_a_confirmed": "on",
        "final_confirmed": "on",
    }


def test_existing_department_and_initial_choice_agpl_without_verification(
    browser, case, monkeypatch
):
    assert browser.get(reverse("dashboard")).status_code == 200
    decision = DepartmentLegalDecision.objects.create(
        department=case.department, onboarding_required=True
    )
    assert browser.get(reverse("dashboard"))["Location"] == reverse(
        "portal-legal-initial", args=(case.department.pk,)
    )
    page = browser.get(legal_url(case))
    assert page.context["onboarding_pending"]
    assert DepartmentAcceptance.objects.count() == 0
    monkeypatch.setattr(
        services, "verify_document_set", lambda *a, **k: pytest.fail("No provider traffic for AGPL")
    )
    monkeypatch.setattr(services, "_legal_dir", lambda: case.release.legal / "missing")
    assert browser.post(legal_url(case), {"action": "agpl"}).status_code == 302
    decision.refresh_from_db()
    assert decision.mode == "AGPL_ONLY" and decision.onboarding_completed_at is not None
    assert browser.get(reverse("dashboard")).status_code == 200
    assert not browser.get(legal_url(case)).context["onboarding_pending"]


@pytest.mark.parametrize("language", ["de", "en"])
def test_complete_review_acceptance_and_exact_private_downloads(
    browser, case, language, notice_files
):
    url = start(browser, case)
    page = browser.get(url + "?language=" + language)
    assert page.status_code == 200
    agreements = page.context["agreements"]
    assert page.context["statement"] == annex_a_statement(agreements, language)
    assert page.context["german"].encode() == agreements.german.content
    assert page.context["english"].encode() == agreements.english.content
    assert not page.context["form"].is_bound
    for lang, document in (("de", agreements.german), ("en", agreements.english)):
        download = browser.get(url + lang + "/")
        assert download.content == document.content
        assert "no-store" in download["Cache-Control"]
        assert download["Content-Disposition"] == f'attachment; filename="EULA.{lang}.md"'
    assert "no-store" in page["Cache-Control"]
    assert b'hx-history="false"' in page.content
    assert browser.post(url + "?language=" + language, consent()).status_code == 302
    record = DepartmentAcceptance.objects.get()
    assert record.presentation_language == language and record.method == "web"
    history = reverse("portal-legal-evidence", args=(case.department.pk, record.pk))
    assert browser.get(history).context["german"].encode() == agreements.german.content
    for lang, document in (("de", agreements.german), ("en", agreements.english)):
        response = browser.get(history + lang + "/")
        assert response.content == document.content and "no-store" in response["Cache-Control"]
    assert browser.post(url, consent()).status_code == 302
    assert DepartmentAcceptance.objects.count() == 1
    legal = browser.get(legal_url(case))
    assert legal.context["safety_revision"] == "1"
    assert legal.context["safety_acknowledgment"] is None
    assert browser.get(reverse("portal-legal-safety", args=(language,))).status_code == 200


@pytest.mark.parametrize(
    "change",
    [
        {"authority_confirmed": ""},
        {"annex_a_confirmed": "true"},
        {"final_confirmed": "1"},
        {"representative_name": "Single"},
        {"organization_name": "\x1bUnsafe"},
    ],
)
def test_invalid_submissions_never_accept(browser, case, change):
    url = start(browser, case)
    response = browser.post(url, consent() | change)
    assert response.status_code == 200 and response.context["form"].errors
    assert not DepartmentAcceptance.objects.exists()


def test_cancellation_expiry_and_provider_failure_do_not_record_decisions(
    browser, case, monkeypatch
):
    url = start(browser, case)
    assert browser.post(url, {"action": "cancel"}).status_code == 302
    assert not DepartmentAcceptance.objects.exists()
    assert DepartmentLegalDecision.objects.get().mode == "NONE"
    url = start(browser, case)
    review = DepartmentAgreementReview.objects.get(state="ACTIVE")
    DepartmentAgreementReview.objects.filter(pk=review.pk).update(
        created_at=timezone.now() - timedelta(hours=2),
        expires_at=timezone.now() - timedelta(hours=1),
    )
    assert browser.get(url)["Location"] == legal_url(case)
    assert browser.post(url, consent())["Location"] == legal_url(case)

    def unavailable(*args, **kwargs):
        raise EULAError("Verification unavailable; check optional prerequisites")

    monkeypatch.setattr(services, "verify_document_set", unavailable)
    failed = browser.post(legal_url(case), {"action": "review"})
    assert failed.status_code == 200 and not DepartmentAcceptance.objects.exists()
    assert browser.post(legal_url(case), {"action": "agpl"}).status_code == 302


def test_reauthentication_returns_to_blank_review_without_replaying_post(
    browser, case, monkeypatch
):
    url = start(browser, case)
    session = browser.session
    session.pop("recent_reauthentication_at")
    session.save()
    response = browser.post(url + "?language=en", consent())
    assert response["Location"].startswith(reverse("accounts-reauthenticate"))
    pending = browser.session["pending_reauth"]
    assert pending["return_url"] == url + "?language=en#acceptance"
    assert all(
        value not in str(pending)
        for value in (
            "Example Representative",
            "Synthetic Role",
            "Synthetic Operating Organization",
            "authority_confirmed",
        )
    )
    assert not DepartmentAcceptance.objects.exists()
    monkeypatch.setattr("apps.accounts.views.verify_totp", lambda **kwargs: True)
    returned = browser.post(response["Location"], {"token": "123456"})
    assert returned["Location"] == url + "?language=en#acceptance"
    form = browser.get(returned["Location"]).context["form"]
    assert not form.is_bound and not form.initial
    assert not DepartmentAcceptance.objects.exists()


@pytest.mark.parametrize(
    "role", ["anonymous", "system", "station", "unrelated", "inactive", "suspended"]
)
def test_scope_and_roles_cannot_review_accept_or_read_evidence(client, case, role):
    actor = case.actor
    if role in ("system", "station", "unrelated"):
        actor = User.objects.create_user(email="other@example.test", display_name="Other")
        if role == "system":
            SystemRole.objects.create(user=actor, created_by=case.actor)
        elif role == "station":
            station = Station.objects.create(
                department=case.department, name="Station", short_code="STA"
            )
            StationAdminAssignment.objects.create(
                user=actor, station=station, created_by=case.actor
            )
        else:
            other = Department.objects.create(name="Other", short_code="OTHER", created_by=actor)
            DepartmentMembership.objects.create(user=actor, department=other, created_by=actor)
    elif role == "inactive":
        actor.is_active = False
        actor.save(update_fields=("is_active",))
    elif role == "suspended":
        case.membership.status = "SUSPENDED"
        case.membership.save(update_fields=("status",))
    if role != "anonymous":
        client.force_login(actor)
    response = client.get(legal_url(case))
    assert response.status_code in (302, 403)
    assert client.post(legal_url(case), {"action": "review"}).status_code in (302, 403)
    assert not DepartmentAgreementReview.objects.exists()


def test_csrf_gets_and_cross_session_downloads(browser, case):
    page = browser.get(legal_url(case) + "?action=agpl")
    assert page.status_code == 200 and not DepartmentLegalDecision.objects.exists()
    protected = Client(enforce_csrf_checks=True)
    protected.force_login(case.actor)
    assert protected.post(legal_url(case), {"action": "agpl"}).status_code == 403
    assert protected.post(legal_url(case), {"action": "review"}).status_code == 403
    url = start(browser, case)
    assert protected.post(url, consent()).status_code == 403
    assert protected.post(url, {"action": "cancel"}).status_code == 403
    assert protected.get(url + "de/")["Location"] == legal_url(case)
    assert not DepartmentAcceptance.objects.exists()


def test_review_escapes_provider_html_and_documents_are_not_in_session(browser, case):
    marker = '<script>alert("synthetic")</script><img src="https://remote.invalid/tracker">'
    for item in case.release.manifest["languages"].values():
        data = case.release.payloads[item["provider_url"]] + marker.encode() + b"\n"
        from deploy.lib.eula import sha256

        item["provider_sha256"] = sha256(data)
        case.release.payloads[item["provider_url"]] = data
        case.release.authentic.add(
            (data, case.release.payloads[item["signature_url"]], case.release.key)
        )
    case.release.save()
    page = browser.get(start(browser, case))
    assert escape(marker) in page.content.decode()
    assert marker not in page.content.decode()
    assert "Synthetic Confidential Provider" not in str(dict(browser.session))


def test_reminders_are_nonblocking_and_revision_aware(browser, case):
    url = start(browser, case)
    browser.post(url, consent())
    case.release.manifest["agreement_revision"] += 1
    case.release.save()
    response = browser.get(reverse("dashboard"))
    assert response.status_code == 200
    assert response.context["legal_reminder"] == "New revision available."
    browser.post(legal_url(case), {"action": "agpl"})
    response = browser.get(reverse("dashboard"))
    assert (
        response.status_code == 200
        and "AGPL-only is selected" in response.context["legal_reminder"]
    )


@pytest.mark.parametrize("agpl", [False, True])
def test_actual_web_source_and_independent_infrastructure_scope_controls(
    browser, case, monkeypatch, agpl
):
    from apps.organizations import legal
    from apps.portal import legal_views, views

    infrastructure, association = infrastructure_fixture(case)
    for module in (legal, legal_views, views):
        monkeypatch.setattr(module, "current_infrastructure_status", lambda: infrastructure)
    url = start(browser, case)
    browser.post(url, consent())
    if agpl:
        browser.post(legal_url(case), {"action": "agpl"})
    SystemRole.objects.create(user=case.actor)
    detail = browser.get(reverse("portal-system-department", args=(case.department.pk,)))
    assert detail.context["legal_status"].acceptance_source == "departmental_web"
    assert detail.context["can_confirm_infrastructure_scope"]
    assert "Independent departmental web acceptance" in detail.content.decode()
    assert "· Infrastructure acceptance</div>" not in detail.content.decode()
    assert "scope needs confirmation" in detail.context["legal_reminder"]
    assert browser.get(reverse("portal-system-legal")).context["association"] == association


def test_confirmed_infrastructure_durably_completes_onboarding(browser, case, monkeypatch):
    from apps.organizations import legal
    from apps.portal import legal_views

    infrastructure, association = infrastructure_fixture(case)
    association.confirmed_acceptance_id = infrastructure.applicable_acceptance_id
    association.save()
    decision = DepartmentLegalDecision.objects.get(department=case.department)
    decision.onboarding_required = True
    decision.save()
    for module in (legal, legal_views):
        monkeypatch.setattr(module, "current_infrastructure_status", lambda: infrastructure)
    assert browser.get(reverse("dashboard"))["Location"] == reverse(
        "portal-legal-initial", args=(case.department.pk,)
    )
    assert browser.get(legal_url(case)).context["infrastructure_covered"]
    assert browser.post(legal_url(case), {"action": "infrastructure"}).status_code == 302
    decision.refresh_from_db()
    assert decision.onboarding_completed_at is not None and decision.mode == "NONE"
    assert not DepartmentAcceptance.objects.exists()
    association.department = None
    association.confirmed_acceptance_id = None
    association.save()
    assert browser.get(reverse("dashboard")).status_code == 200


@pytest.mark.parametrize("role", ["department", "system", "station"])
def test_legal_navigation_and_reminders_only_for_appropriate_administrators(browser, case, role):
    if role == "system":
        SystemRole.objects.create(user=case.actor)
    elif role == "station":
        case.membership.delete()
        station = Station.objects.create(
            department=case.department, name="Station", short_code="STA"
        )
        StationAdminAssignment.objects.create(
            user=case.actor, station=station, created_by=case.actor
        )
    page = browser.get(reverse("dashboard"))
    legal_links = [
        item
        for section in page.context["nav_sections"]
        for item in section.get("children", [])
        if item["label"] == "Legal"
    ]
    assert bool(legal_links) is (role != "station")
    assert bool(page.context["legal_reminder"]) is (role != "station")


def test_evidence_and_review_downloads_reject_unrelated_department_and_global_role(browser, case):
    url = start(browser, case)
    browser.post(url, consent())
    record = DepartmentAcceptance.objects.get()
    history = reverse("portal-legal-evidence", args=(case.department.pk, record.pk))
    other = User.objects.create_user(email="global@example.test", display_name="Global")
    SystemRole.objects.create(user=other)
    browser.force_login(other)
    assert browser.get(url + "de/").status_code == 403
    assert browser.get(history).status_code == 403
    assert browser.get(history + "en/").status_code == 403


@pytest.fixture
def notice_files(case):
    from apps.organizations.tests.test_legal_services import ROOT

    files = {}
    for language in ("de", "en"):
        filename = f"SAFETY-NOTICE.{language}.md"
        files[language] = case.release.legal / filename
        files[language].write_bytes((ROOT / "legal" / filename).read_bytes())
    return files


def test_safety_notices_are_complete_private_and_scoped(browser, case, notice_files):
    for language, path in notice_files.items():
        original = path.read_bytes()
        url = reverse("portal-legal-safety", args=(language,))
        page = browser.get(url)
        assert page.status_code == 200 and page.context["notice"].encode() == original
        assert "no-store" in page["Cache-Control"]
        download = browser.get(url, {"download": "1"})
        assert download.content == original
        assert f'filename="{path.name}"' in download["Content-Disposition"]
        assert "no-store" in download["Cache-Control"]
    case.membership.delete()
    assert browser.get(reverse("portal-legal-safety", args=("de",))).status_code == 403
    station = Station.objects.create(
        department=case.department,
        name="Synthetic station",
        short_code="STA",
    )
    assignment = StationAdminAssignment.objects.create(
        user=case.actor, station=station, created_by=case.actor
    )
    assert browser.get(reverse("dashboard")).status_code == 200
    assert browser.get(reverse("portal-legal-safety", args=("de",))).status_code == 200
    assert browser.post(legal_url(case), {"action": "safety_acknowledge"}).status_code == 403
    assert browser.post(legal_url(case), {"action": "safety_approval_record"}).status_code == 403
    assignment.delete()
    assert browser.get(reverse("portal-legal-safety", args=("en",))).status_code == 403


@pytest.mark.parametrize("change", ["revision", "content"])
def test_acknowledgment_is_explicit_and_versioned(browser, case, notice_files, monkeypatch, change):
    from hashlib import sha256

    url = legal_url(case)
    monkeypatch.setattr(
        services, "verify_document_set", lambda *a, **k: pytest.fail("Provider used")
    )
    assert browser.post(url, {"action": "agpl"}).status_code == 302
    initial = browser.get(url).context["safety_form"]
    assert initial["confirmed"].value() in (None, False)
    submission = {"action": "safety_acknowledge", "notice": initial["notice"].value()}
    assert browser.post(url, submission).context["safety_form"].errors
    assert not AuditEvent.objects.filter(action=safety.ACKNOWLEDGED).exists()
    submission["confirmed"] = "on"
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(case.actor)
    assert csrf_client.post(url, submission).status_code == 403
    assert browser.post(url, submission).status_code == 302
    record = AuditEvent.objects.get(action=safety.ACKNOWLEDGED)
    assert record.actor_user == case.actor and record.department == case.department
    assert record.timestamp.utcoffset() == timedelta(0)
    assert record.source_ip is None and not record.user_agent
    assert record.metadata == {
        "revision": "1",
        **{
            f"sha256_{lang}": sha256(path.read_bytes()).hexdigest()
            for lang, path in notice_files.items()
        },
    }
    assert browser.get(url).context["safety_acknowledgment"] == record
    if change == "revision":
        for path in notice_files.values():
            path.write_bytes(path.read_bytes().replace(b"**Revision:** 1", b"**Revision:** 2"))
    else:
        path = notice_files["en"]
        path.write_bytes(path.read_bytes() + b"\nSynthetic change.\n")
    assert browser.post(url, submission).context["safety_form"].non_field_errors()
    page = browser.get(url)
    assert page.context["safety_acknowledgment"] is None
    submission["notice"] = page.context["safety_form"]["notice"].value()
    assert browser.post(url, submission).status_code == 302
    assert AuditEvent.objects.filter(action=safety.ACKNOWLEDGED).count() == 2
    assert AuditEvent.objects.get(pk=record.pk).metadata == record.metadata
    assert not DepartmentAcceptance.objects.exists()


def test_infrastructure_acknowledgment_has_no_department_authority(browser, case, notice_files):
    url = reverse("portal-system-legal")
    assert browser.post(url, {"action": "safety_acknowledge"}).status_code == 403
    system_admin = User.objects.create_user(email="ops@example.test", display_name="System admin")
    SystemRole.objects.create(user=system_admin)
    browser.force_login(system_admin)
    form = browser.get(url).context["safety_form"]
    assert (
        browser.post(
            url,
            {
                "action": "safety_acknowledge",
                "notice": form["notice"].value(),
                "confirmed": "on",
            },
        ).status_code
        == 302
    )
    record = AuditEvent.objects.get(action=safety.ACKNOWLEDGED)
    assert record.actor_user == system_admin and record.department is None
    assert browser.post(legal_url(case), {"action": "safety_approval_record"}).status_code == 403
    assert browser.post(url, {"action": "safety_approval_record"}).status_code == 400


def test_optional_approval_history_and_tenant_isolation(browser, case, notice_files):
    url = legal_url(case)
    today = timezone.localdate(timezone=ZoneInfo(case.department.timezone))
    submission = {
        "action": "safety_approval_record",
        "approval_date": today.isoformat(),
        "reference": "SYN-OPS-01",
    }
    assert browser.get(url).context["approval_event"] is None
    assert browser.post(url, {**submission, "reference": "x" * 201}).context["approval_form"].errors
    assert browser.post(url, submission).status_code == 302
    original = AuditEvent.objects.get(action=safety.APPROVAL_RECORDED)
    assert original.metadata["review_date"] is None
    assert original.actor_user == case.actor
    assert browser.get(url).context["approval_current"]
    assert browser.post(url, {**submission, "review_date": today.isoformat()}).status_code == 302
    page = browser.get(url)
    current = page.context["approval_event"]
    assert page.context["approval_review_reached"]
    assert b"Planned review date reached" in page.content
    assert browser.get(reverse("dashboard")).status_code == 200
    end = {"action": "safety_approval_end", "approval_id": str(current.pk)}
    assert browser.post(url, {**end, "approval_id": str(original.pk)}).context["approval_end_error"]
    foreign = Department.objects.create(name="Foreign", short_code="FOR", created_by=case.actor)
    foreign_url = reverse("portal-department-legal", args=(foreign.pk,))
    assert browser.get(foreign_url).status_code == 403
    assert browser.post(foreign_url, end).status_code == 403
    foreign_admin = User.objects.create_user(
        email="foreign@example.test", display_name="Foreign department admin"
    )
    DepartmentMembership.objects.create(
        user=foreign_admin, department=foreign, created_by=case.actor
    )
    browser.force_login(foreign_admin)
    assert browser.get(foreign_url).context["approval_event"] is None
    assert browser.post(foreign_url, end).context["approval_end_error"]
    browser.force_login(case.actor)
    assert browser.post(url, end).status_code == 302
    page = browser.get(url)
    assert not page.context["approval_current"]
    assert b"Earlier approval marked no longer current." in page.content
    assert AuditEvent.objects.get(action=safety.APPROVAL_ENDED).metadata == {
        "approval_id": str(current.pk),
    }
    assert AuditEvent.objects.filter(action=safety.APPROVAL_RECORDED).count() == 2
    assert browser.get(reverse("dashboard")).status_code == 200
    assert not AuditEvent.objects.filter(action=safety.ACKNOWLEDGED).exists()


def test_acceptance_post_is_redacted_from_exception_reports(browser, case, monkeypatch):
    url = start(browser, case)

    def reject(**kwargs):
        request = kwargs["request"]
        assert request.sensitive_post_parameters == "__ALL__"
        filtered = SafeExceptionReporterFilter().get_post_parameters(request)
        assert all(value == "********************" for value in filtered.values())
        raise services.InvalidConsent("Synthetic safe validation failure")

    monkeypatch.setattr(services, "accept_review", reject)
    response = browser.post(url, consent())
    assert response.status_code == 200 and response.context["form"].errors
    assert not DepartmentAcceptance.objects.exists()


def test_department_settings_retains_minimal_legal_projection(browser, case):
    response = browser.get(reverse("portal-department-settings", args=(case.department.pk,)))
    assert response.status_code == 200
    assert response.context["legal_status"].state.value == "not_accepted"
    assert response.context["department"] == case.department


def test_legal_get_exception_reports_redact_nested_document_context(browser, case, monkeypatch):
    from apps.portal import legal_views

    original = legal_views.render

    def checked_render(request, template, context):
        confidential = context["german"]
        try:
            raise RuntimeError("Synthetic rendering failure")
        except RuntimeError:
            traceback = sys.exc_info()[2]
            assert traceback is not None
            filtered = CredentialExceptionFilter().get_traceback_frame_variables(
                request, traceback.tb_frame
            )
            assert filtered and all(value == "[redacted]" for _, value in filtered)
            assert confidential not in str(filtered)
        return original(request, template, context)

    monkeypatch.setattr(legal_views, "render", checked_render)
    assert browser.get(start(browser, case)).status_code == 200
