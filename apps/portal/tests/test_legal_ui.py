# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""HTTP integration uses synthetic provider identities and mocked Minisign only."""

import sys
import time
from datetime import timedelta
from html import escape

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
# Live agreement review and acceptance require autocommit at entry.
pytestmark = pytest.mark.django_db


def legal_url(case):
    return reverse("portal-department-legal", args=(case.department.pk,))


@pytest.fixture
def browser(client, case):
    client.force_login(case.actor)
    session = client.session
    session["recent_reauthentication_at"] = time.time()
    session.save()
    return client


def initial_url(case):
    return reverse("portal-legal-initial", args=(case.department.pk,))


def onboarding_data(page, *, action="agpl"):
    form = page.context["form"]
    data = {"identity": form["identity"].value()}
    for name in ("safety_confirmed", "licensing_confirmed"):
        if name in form.fields:
            assert form[name].value() in (None, False)
            data[name] = "on"
    if "action" in form.fields:
        assert not form["action"].value()
        data["action"] = action
    return data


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


@pytest.mark.safety_onboarding
def test_existing_department_and_initial_choice_agpl_without_verification(
    browser, case, monkeypatch
):
    destination = initial_url(case)
    assert browser.get(reverse("dashboard"))["Location"] == destination
    assert browser.get(legal_url(case))["Location"] == destination
    assert not DepartmentLegalDecision.objects.exists()
    monkeypatch.setattr(
        services, "verify_document_set", lambda *a, **k: pytest.fail("No provider traffic for AGPL")
    )
    assert browser.post(destination, onboarding_data(browser.get(destination)))[
        "Location"
    ] == reverse("dashboard")
    decision = DepartmentLegalDecision.objects.get(department=case.department)
    assert decision.mode == "AGPL_ONLY" and decision.decision_identity
    assert decision.licensing_acknowledged_at
    assert not DepartmentAcceptance.objects.exists()
    assert browser.get(reverse("dashboard")).status_code == 200
    legal = browser.get(legal_url(case))
    assert legal.context["safety_date"] and legal.context["licensing_date"]
    assert b"Acceptance history" not in legal.content


@pytest.mark.parametrize("language", ["de", "en"])
@pytest.mark.django_db(transaction=True)
def test_complete_review_acceptance_and_exact_private_downloads(browser, case, language):
    before = browser.get(legal_url(case)).context["safety_date"]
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
    assert before and legal.context["safety_date"] == before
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
@pytest.mark.django_db(transaction=True)
def test_invalid_submissions_never_accept(browser, case, change):
    url = start(browser, case)
    response = browser.post(url, consent() | change)
    assert response.status_code == 200 and response.context["form"].errors
    assert not DepartmentAcceptance.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_cancellation_expiry_and_provider_failure_do_not_record_decisions(
    browser, case, monkeypatch
):
    url = start(browser, case)
    assert browser.post(url, {"action": "cancel"}).status_code == 302
    assert not DepartmentAcceptance.objects.exists()
    assert DepartmentLegalDecision.objects.get().mode == "AGPL_ONLY"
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
    assert failed["Location"] == legal_url(case) and not DepartmentAcceptance.objects.exists()
    page = browser.get(legal_url(case))
    assert (
        b"Agreement verification is unavailable. You may continue using FireDash." in page.content
    )
    assert b"Review agreement" in page.content


@pytest.mark.django_db(transaction=True)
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
@pytest.mark.django_db(transaction=True)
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
    expected_status = {
        "anonymous": 302,
        "inactive": 302,
        "station": 403,
        "system": 403,
        "suspended": 404,
        "unrelated": 404,
    }[role]
    assert client.get(legal_url(case)).status_code == expected_status
    assert client.post(legal_url(case), {"action": "review"}).status_code == expected_status
    assert not DepartmentAgreementReview.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_csrf_gets_and_cross_session_downloads(browser, case):
    page = browser.get(legal_url(case) + "?action=agpl")
    assert page.status_code == 200 and DepartmentLegalDecision.objects.get().mode == "AGPL_ONLY"
    protected = Client(enforce_csrf_checks=True)
    protected.force_login(case.actor)
    assert protected.post(legal_url(case), {"action": "agpl"}).status_code == 403
    assert protected.post(legal_url(case), {"action": "review"}).status_code == 403
    url = start(browser, case)
    assert protected.post(url, consent()).status_code == 403
    assert protected.post(url, {"action": "cancel"}).status_code == 403
    assert protected.get(url + "de/")["Location"] == legal_url(case)
    assert not DepartmentAcceptance.objects.exists()


@pytest.mark.django_db(transaction=True)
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
    destination = initial_url(case)
    response = browser.post(destination, onboarding_data(browser.get(destination), action="review"))
    page = browser.get(response["Location"])
    assert escape(marker) in page.content.decode()
    assert marker not in page.content.decode()
    assert "Synthetic Confidential Provider" not in str(dict(browser.session))


@pytest.mark.django_db(transaction=True)
def test_reminders_are_nonblocking_and_revision_aware(browser, case):
    dashboard = reverse("dashboard")
    assert b"Supplementary EULA not accepted" in browser.get(dashboard).content
    browser.post(start(browser, case), consent())
    assert b"Supplementary EULA not accepted" not in browser.get(dashboard).content
    earlier = DepartmentAcceptance.objects.get()
    case.release.manifest["agreement_revision"] += 1
    case.release.save()
    destination = initial_url(case)
    assert browser.get(dashboard)["Location"] == destination
    page = browser.get(destination)
    assert "safety_confirmed" not in page.context["form"].fields
    assert "licensing_confirmed" not in page.context["form"].fields
    assert browser.post(destination, onboarding_data(page))["Location"] == dashboard
    overview = browser.get(dashboard)
    assert overview.status_code == 200
    assert b"New supplementary agreement revision available" in overview.content
    assert DepartmentAcceptance.objects.get() == earlier
    assert browser.get(start(browser, case)).status_code == 200


@pytest.mark.parametrize("agpl", [False, True])
@pytest.mark.django_db(transaction=True)
def test_actual_web_source_and_independent_infrastructure_scope_controls(
    browser, case, monkeypatch, agpl
):
    from apps.organizations import legal
    from apps.portal import views

    infrastructure, association = infrastructure_fixture(case)
    for module in (legal, views):
        monkeypatch.setattr(module, "current_infrastructure_status", lambda: infrastructure)
    url = start(browser, case)
    browser.post(url, consent())
    if agpl:
        services.select_agpl_only(
            request=case.request, department_id=case.department.pk, return_url=legal_url(case)
        )
    SystemRole.objects.create(user=case.actor)
    browser.force_login(case.actor)
    detail = browser.get(reverse("portal-system-department", args=(case.department.pk,)))
    assert detail.context["legal_status"].acceptance_source == "departmental_web"
    assert detail.context["can_confirm_infrastructure_scope"]
    assert "Independent departmental web acceptance" in detail.content.decode()
    assert "· Infrastructure acceptance" not in detail.content.decode()
    overview = browser.get(reverse("portal-system-legal"))
    assert overview.context["eula"]["accepted"]
    eula = overview.context["eula"]
    assert f"Version {eula['version']} · Revision {eula['revision']}".encode() in overview.content
    assert b"Operating model:" not in overview.content


@pytest.mark.safety_onboarding
@pytest.mark.django_db(transaction=True)
def test_confirmed_infrastructure_avoids_redundant_acceptance(browser, case, monkeypatch):
    from apps.organizations import legal

    infrastructure, association = infrastructure_fixture(case)
    association.confirmed_acceptance_id = infrastructure.applicable_acceptance_id
    association.save()
    monkeypatch.setattr(legal, "current_infrastructure_status", lambda: infrastructure)
    destination = initial_url(case)
    assert browser.get(reverse("dashboard"))["Location"] == destination
    page = browser.get(destination)
    assert b'type="radio"' not in page.content
    assert browser.post(destination, onboarding_data(page))["Location"] == reverse("dashboard")
    assert b"Covered by confirmed infrastructure acceptance" in browser.get(legal_url(case)).content
    assert not DepartmentAcceptance.objects.exists()
    association.department = None
    association.confirmed_acceptance_id = None
    association.save()
    assert browser.get(reverse("dashboard"))["Location"] == destination


@pytest.mark.parametrize("role", ["department", "superuser", "system", "station"])
def test_legal_navigation_and_reminders_only_for_appropriate_administrators(browser, case, role):
    if role == "superuser":
        case.actor.is_superuser = True
        case.actor.save(update_fields=["is_superuser"])
    elif role == "system":
        SystemRole.objects.create(user=case.actor)
    elif role == "station":
        case.membership.delete()
        station = Station.objects.create(
            department=case.department, name="Station", short_code="STA"
        )
        StationAdminAssignment.objects.create(
            user=case.actor, station=station, created_by=case.actor
        )
    browser.force_login(case.actor)
    page = browser.get(reverse("dashboard"))
    feedback_links = [
        item
        for section in page.context["nav_sections"]
        for item in section.get("children", [])
        if item["label"] == "Feedback / Tickets"
    ]
    assert bool(feedback_links) is (role == "department")
    legal_links = [
        item
        for section in page.context["nav_sections"]
        for item in section.get("children", [])
        if item["label"] == "Legal"
    ]
    if role != "station":
        group_label = "System Administration" if role == "system" else "Administration"
        group = next(
            section for section in page.context["nav_sections"] if section["label"] == group_label
        )
        assert group["children"][-1] == legal_links[0]
        if role == "department":
            assert group["children"][-3] == feedback_links[0]
            assert group["children"][-2]["label"] == "Audit Logs"
            assert feedback_links[0]["url"] == reverse("feedback", args=(case.department.pk,))
    assert bool(legal_links) is (role != "station")
    assert any("Supplementary" in item.text for item in page.context["nav_attention"]()) is (
        role != "station"
    )


@pytest.mark.django_db(transaction=True)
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
    return {lang: case.release.legal / f"SAFETY-NOTICE.{lang}.md" for lang in ("de", "en")}


def acknowledgment_submission(browser):
    page = browser.get(reverse("portal-safety-acknowledgment"))
    form = page.context["safety_form"]
    assert form["confirmed"].value() in (None, False)
    return page, {
        "notice": form["notice"].value(),
        "scope": form["scope"].value(),
        "confirmed": "on",
    }


@pytest.mark.safety_onboarding
def test_complete_local_legal_documents_are_available_before_acknowledgment(
    browser, case, notice_files
):
    from apps.organizations.tests.test_legal_services import ROOT

    page = browser.get(initial_url(case))
    assert b"serious injury or death" in page.content
    for language, path in notice_files.items():
        original = path.read_bytes()
        url = reverse("portal-legal-safety", args=(language,))
        assert browser.get(url).context["notice"].encode() == original
        download = browser.get(url, {"download": "1"})
        assert download.content == original
        assert f'filename="{path.name}"' in download["Content-Disposition"]
        assert "no-store" in download["Cache-Control"]

    legal_files = {"agpl": "LICENSE"}
    for language in ("de", "en"):
        legal_files[language] = f"legal/AGPL-ADDITIONAL-TERMS.{language}.md"
    for key, filename in legal_files.items():
        path = ROOT / filename
        (case.release.legal.parent / filename).write_bytes(path.read_bytes())
        url = reverse("portal-license-document", args=(key,))
        assert browser.get(url).context["notice"].encode() == path.read_bytes()
        assert browser.get(url, {"download": "1"}).content == path.read_bytes()


@pytest.mark.safety_onboarding
@pytest.mark.parametrize("role", ["system", "department", "station"])
def test_initial_use_requires_individual_acknowledgment_in_applicable_scope(browser, case, role):
    dashboard = reverse("dashboard")
    destination = initial_url(case)
    station = None
    if role != "department":
        case.membership.delete()
        if role == "system":
            SystemRole.objects.create(user=case.actor)
        else:
            station = Station.objects.create(
                department=case.department, name="Synthetic station", short_code="STA"
            )
            StationAdminAssignment.objects.create(
                user=case.actor, station=station, created_by=case.actor
            )
    if role == "system":
        assert browser.get(dashboard).status_code == 200
        assert browser.get(reverse("portal-system-legal")).status_code == 200
        assert browser.get(reverse("portal-safety-acknowledgment"))["Location"] == reverse(
            "portal-system-legal"
        )
        assert not AuditEvent.objects.filter(action=safety.ACKNOWLEDGED).exists()
        return
    if role == "station":
        destination = reverse("portal-safety-acknowledgment")
    assert browser.get(dashboard)["Location"] == destination
    assert browser.get(dashboard, HTTP_HX_REQUEST="true")["HX-Redirect"] == destination
    if role == "station":
        page, submission = acknowledgment_submission(browser)
        assert b'type="radio"' not in page.content
    else:
        page = browser.get(destination)
        submission = onboarding_data(page)
        assert b'type="radio"' in page.content
    assert browser.post(destination, submission)["Location"] == dashboard
    record = AuditEvent.objects.get(action=safety.ACKNOWLEDGED)
    assert record.actor_user == case.actor and record.station == station
    assert record.department == case.department
    assert not DepartmentAcceptance.objects.exists()
    browser.logout()
    browser.force_login(case.actor)
    assert browser.get(dashboard).status_code == 200
    assert AuditEvent.objects.filter(action=safety.ACKNOWLEDGED).count() == 1
    other = User.objects.create_user(email="other@example.test", display_name="Other Admin")
    DepartmentMembership.objects.create(
        user=other, department=case.department, created_by=case.actor
    )
    browser.force_login(other)
    assert browser.get(dashboard)["Location"] == initial_url(case)


@pytest.mark.safety_onboarding
@pytest.mark.parametrize("change", ["revision", "content"])
def test_acknowledgment_is_csrf_protected_explicit_and_versioned(
    browser, case, notice_files, change
):
    from hashlib import sha256

    url = initial_url(case)
    submission = onboarding_data(browser.get(url))
    assert browser.post(url, submission | {"safety_confirmed": ""}).context["form"].errors
    assert browser.post(url, submission | {"safety_confirmed": "off"}).context["form"].errors
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(case.actor)
    assert csrf_client.post(url, submission).status_code == 403
    assert not AuditEvent.objects.filter(action=safety.ACKNOWLEDGED).exists()
    assert browser.post(url, submission).status_code == 302
    record = AuditEvent.objects.get(action=safety.ACKNOWLEDGED)
    assert record.timestamp.utcoffset() == timedelta(0)
    assert record.source_ip is None and not record.user_agent
    assert record.metadata == {
        "revision": "1",
        **{
            f"sha256_{lang}": sha256(path.read_bytes()).hexdigest()
            for lang, path in notice_files.items()
        },
    }
    assert browser.get(legal_url(case)).context["safety_date"] == record.timestamp
    if change == "revision":
        for path in notice_files.values():
            path.write_bytes(path.read_bytes().replace(b"**Revision:** 1", b"**Revision:** 2"))
    else:
        path = notice_files["en"]
        path.write_bytes(path.read_bytes() + b"\nSynthetic change.\n")
    assert browser.get(reverse("dashboard"))["Location"] == url
    assert browser.post(url, submission).context["form"].non_field_errors()
    current = onboarding_data(browser.get(url))
    assert browser.post(url, current).status_code == 302
    assert AuditEvent.objects.filter(action=safety.ACKNOWLEDGED).count() == 2
    assert AuditEvent.objects.get(pk=record.pk).metadata == record.metadata
    assert not DepartmentAcceptance.objects.exists()


@pytest.mark.safety_onboarding
def test_revoked_scope_cannot_acknowledge_and_approval_actions_are_removed(browser, case):
    url = initial_url(case)
    submission = onboarding_data(browser.get(url))
    assert browser.post(url, {**submission, "identity": "invalid"}).context["form"].errors
    case.membership.delete()
    assert browser.post(url, submission).status_code == 404
    assert browser.get(reverse("portal-legal-safety", args=("de",))).status_code == 403
    assert not AuditEvent.objects.filter(action=safety.ACKNOWLEDGED).exists()

    DepartmentMembership.objects.create(
        user=case.actor, department=case.department, created_by=case.actor
    )
    assert browser.post(url, submission).status_code == 302
    historical = AuditEvent.objects.create(
        action="safety.internal_approval_recorded",
        actor_user=case.actor,
        department=case.department,
        target_type="internal_operational_approval",
        request_id=AuditEvent.objects.get(action=safety.ACKNOWLEDGED).request_id,
        metadata={"reference": "synthetic historical reference"},
    )
    assert b"Internal operational approval" not in browser.get(legal_url(case)).content
    assert browser.post(legal_url(case), {"action": "safety_approval_record"}).status_code == 400
    assert browser.post(legal_url(case), {"action": "safety_approval_end"}).status_code == 400
    historical.refresh_from_db()
    assert historical.metadata == {"reference": "synthetic historical reference"}


@pytest.mark.django_db(transaction=True)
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


@pytest.mark.django_db(transaction=True)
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
