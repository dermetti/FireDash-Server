# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Final integration regressions; synthetic identities and mocked signatures only."""

from html import escape

import pytest
from django.test import RequestFactory
from django.urls import reverse

from apps.authorization.models import SystemRole
from apps.organizations import legal_services as services
from apps.organizations.models import (
    DepartmentAcceptance,
    DepartmentAgreementReview,
    DepartmentLegalDecision,
    Station,
)
from apps.portal.tests.test_legal_ui import browser as _browser
from apps.portal.tests.test_legal_ui import case as _case
from apps.portal.tests.test_legal_ui import consent, onboarding_data, start
from apps.portal.tests.test_legal_ui import provider_release as _provider_release

browser = _browser
case = _case
provider_release = _provider_release

pytestmark = pytest.mark.django_db(transaction=True)


def initial(case):
    return reverse("portal-legal-initial", args=(case.department.pk,))


@pytest.mark.safety_onboarding
@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize("target", ["settings", "publications", "station", "files"])
def test_direct_administration_cannot_bypass_initial_selection(browser, case, method, target):
    DepartmentLegalDecision.objects.create(department=case.department, onboarding_required=True)
    station = Station.objects.create(department=case.department, name="Synthetic", short_code="S")
    url = {
        "settings": reverse("portal-department-settings", args=(case.department.pk,)),
        "publications": reverse("publications-list", args=(case.department.pk,)),
        "station": reverse("portal-station-manage", args=(station.pk,)),
        "files": reverse("file-library-index"),
    }[target]
    response = getattr(browser, method)(url)
    assert response.status_code == 302 and response["Location"] == initial(case)
    response = getattr(browser, method)(url, HTTP_HX_REQUEST="true")
    assert response["HX-Redirect"] == initial(case)
    assert "no-store" in response["Cache-Control"]
    assert not DepartmentAcceptance.objects.exists()


@pytest.mark.safety_onboarding
def test_initial_choices_are_prominent_unselected_and_agpl_needs_no_verification(
    browser, case, monkeypatch
):
    decision = DepartmentLegalDecision.objects.create(
        department=case.department, onboarding_required=True
    )
    page = browser.get(initial(case))
    html = page.content.decode()
    assert html.count('type="radio"') == 2 and " checked" not in html
    assert "Acceptance history" not in html and "Legal status</h2>" not in html
    assert browser.post(initial(case), {}).context["form"].errors
    monkeypatch.setattr(
        services, "verify_document_set", lambda *a, **k: pytest.fail("No AGPL provider traffic")
    )
    assert browser.post(initial(case), onboarding_data(page))["Location"] == reverse("dashboard")
    decision.refresh_from_db()
    assert decision.onboarding_completed_at and decision.mode == "AGPL_ONLY"
    assert (
        browser.get(reverse("portal-department-settings", args=(case.department.pk,))).status_code
        == 200
    )


@pytest.mark.safety_onboarding
def test_initial_review_then_accept_completes_selection(browser, case):
    decision = DepartmentLegalDecision.objects.create(
        department=case.department, onboarding_required=True
    )
    response = browser.post(
        initial(case), onboarding_data(browser.get(initial(case)), action="review")
    )
    assert "reviews/" in response["Location"]
    assert browser.post(response["Location"], consent()).status_code == 302
    decision.refresh_from_db()
    assert decision.onboarding_completed_at and decision.mode == "SUPPLEMENTARY"


def test_review_single_complete_language_and_validation_anchor(browser, case):
    url = start(browser, case)
    german = browser.get(url)
    assert b'id="agreement-de"' in german.content and b'id="agreement-en"' not in german.content
    assert b"?language=en" in german.content
    english = browser.get(url + "?language=en")
    assert b'id="agreement-en"' in english.content and b'id="agreement-de"' not in english.content
    assert escape(english.context["english"]) in english.content.decode()
    invalid = browser.post(url + "?language=en", {})
    assert invalid.context["focus_acceptance"]
    assert b"Acceptance was not recorded." in invalid.content
    assert b'action="?language=en#acceptance"' in invalid.content
    assert all(
        "checked" not in str(invalid.context["form"][name])
        for name in ("authority_confirmed", "annex_a_confirmed", "final_confirmed")
    )


def test_agpl_choice_and_prior_applicable_acceptance_are_separate(browser, case):
    browser.post(start(browser, case), consent())
    url = reverse("portal-department-legal", args=(case.department.pk,))
    services.select_agpl_only(
        request=case.request, department_id=case.department.pk, return_url=url
    )
    page = browser.get(url)
    assert page.context["eula"]["accepted"]
    assert b"View accepted agreement" in page.content
    assert DepartmentAcceptance.objects.count() == 1


def test_system_preview_explicit_authorized_live_and_no_persistence(browser, case, monkeypatch):
    from apps.portal import legal_views

    url = reverse("portal-system-legal-preview")
    assert browser.post(url).status_code == 403
    SystemRole.objects.create(user=case.actor)
    case.membership.delete()  # Global read-only preview needs no departmental authority.
    browser.force_login(case.actor)
    assert browser.get(url).status_code == 405
    calls = []

    def verified(*a, **k):
        calls.append(k)
        return services.verify_document_set(*a, **k)

    monkeypatch.setattr(legal_views, "verify_document_set", verified)
    preview = browser.post(url)
    assert preview.status_code == 200 and b'id="agreement-de"' in preview.content
    assert b"Accept supplementary agreement</button>" not in preview.content
    agreements = preview.context["agreements"]
    english = browser.post(url, {"language": "en"})
    assert b'id="agreement-en"' in english.content
    for language, doc in (("de", agreements.german), ("en", agreements.english)):
        response = browser.post(url, {"action": language})
        assert response.content == doc.content
        assert "no-store" in response["Cache-Control"]
    assert calls == [{"request_context": True}] * 4
    assert not DepartmentAgreementReview.objects.exists()
    assert not DepartmentAcceptance.objects.exists()
    assert DepartmentLegalDecision.objects.get(department=case.department).mode == "AGPL_ONLY"
    assert "Synthetic Confidential Provider" not in str(dict(browser.session))


def test_reminder_and_navigation_are_resolved_once_per_request(
    browser, case, monkeypatch, django_assert_num_queries
):
    from apps.portal import context_processors

    request = RequestFactory().get(reverse("dashboard"))
    request.user = case.actor
    calls = []
    original = context_processors.navigation
    # Warm this request, then forbid any further projection/database access.
    first = original(request)
    assert first["nav_department"] == case.department

    def forbidden(*args, **kwargs):
        calls.append(True)
        pytest.fail("Repeated status calculation in one request")

    with monkeypatch.context() as patch:
        patch.setattr("apps.portal.views.department_legal_status", forbidden)
        with django_assert_num_queries(0):
            assert original(request) == first and not calls
    # A new request must resolve persisted state again, never use a global cache.
    next_request = RequestFactory().get(reverse("dashboard"))
    next_request.user = case.actor
    assert original(next_request)["nav_department"] == case.department


def test_settings_and_reminder_share_one_readonly_projection(browser, case, monkeypatch):
    from apps.portal import views

    projection = views.department_legal_status
    calls = []

    def counted(*args, **kwargs):
        calls.append(True)
        return projection(*args, **kwargs)

    monkeypatch.setattr(views, "department_legal_status", counted)
    page = browser.get(reverse("portal-department-settings", args=(case.department.pk,)))
    assert page.status_code == 200 and calls == [True]


def test_changed_terms_acknowledgment_does_not_repeat_the_safety_or_eula_steps(browser, case):
    from apps.audit.models import AuditEvent
    from apps.portal.operational_safety import ACKNOWLEDGED

    path = case.release.legal / "AGPL-ADDITIONAL-TERMS.en.md"
    path.write_bytes(path.read_bytes() + b"\nSynthetic change.\n")
    destination = initial(case)
    assert browser.get(reverse("dashboard"))["Location"] == destination
    page = browser.get(destination)
    assert set(page.context["form"].fields) == {"identity", "licensing_confirmed"}
    before = DepartmentLegalDecision.objects.get(department=case.department)
    safety_count = AuditEvent.objects.filter(action=ACKNOWLEDGED).count()
    assert browser.post(destination, onboarding_data(page))["Location"] == reverse("dashboard")
    after = DepartmentLegalDecision.objects.get(department=case.department)
    assert before.licensing_identity != after.licensing_identity
    assert after.decision_identity == before.decision_identity
    assert AuditEvent.objects.filter(action=ACKNOWLEDGED).count() == safety_count
    assert browser.get(reverse("dashboard")).status_code == 200


@pytest.mark.parametrize(
    "module",
    [
        "apps.accounts.views",
        "apps.tablets.api",
        "apps.report_transfer.portal",
        "apps.health.views",
    ],
)
def test_initial_gate_never_intercepts_authentication_api_or_emergency(case, module):
    from apps.portal.middleware import InitialLegalChoiceMiddleware

    DepartmentLegalDecision.objects.create(department=case.department, onboarding_required=True)
    request = RequestFactory().post("/synthetic/")
    request.user = case.actor

    def view(request):
        pass

    view.__module__ = module
    assert InitialLegalChoiceMiddleware(view).process_view(request, view, (), {}) is None


@pytest.mark.safety_onboarding
def test_new_department_administrator_acknowledges_safety_without_reaccepting(browser, case):
    from apps.accounts.models import User
    from apps.authorization.models import DepartmentMembership

    destination = initial(case)
    review = browser.post(destination, onboarding_data(browser.get(destination), action="review"))
    browser.post(review["Location"], consent())
    earlier = DepartmentAcceptance.objects.get()
    new_admin = User.objects.create_user(email="second@example.test", display_name="Second Admin")
    DepartmentMembership.objects.create(
        user=new_admin, department=case.department, created_by=case.actor
    )
    browser.force_login(new_admin)
    page = browser.get(destination)
    assert set(page.context["form"].fields) == {"identity", "safety_confirmed"}
    assert browser.post(destination, onboarding_data(page))["Location"] == reverse("dashboard")
    assert DepartmentAcceptance.objects.get() == earlier


def test_system_accepted_document_fails_closed_when_verified_text_differs(
    browser, case, monkeypatch
):
    from dataclasses import replace

    from apps.organizations import legal
    from apps.portal import legal_views
    from apps.portal.tests.test_legal_ui import infrastructure_fixture

    infrastructure, _ = infrastructure_fixture(case)
    agreements = services.get_review(
        request=case.request,
        department_id=case.department.pk,
        review_id=services.start_review(request=case.request, department_id=case.department.pk),
    ).agreements
    assert infrastructure.acceptance is not None
    accepted = replace(
        infrastructure.acceptance,
        agreement_set_sha256=agreements.agreement_set_sha256,
        manifest_sha256=agreements.provenance.manifest_sha256,
        public_key_sha256=agreements.provenance.public_key_sha256,
    )
    status = replace(infrastructure, acceptance=accepted)
    monkeypatch.setattr(legal, "current_infrastructure_status", lambda: status)
    monkeypatch.setattr(legal_views, "verify_document_set", services.verify_document_set)
    SystemRole.objects.create(user=case.actor)
    browser.force_login(case.actor)
    url = reverse("portal-system-accepted-agreement", args=(accepted.acceptance_id,))
    assert (
        browser.get(url, {"language": "en", "download": "1"}).content == agreements.english.content
    )
    status = replace(infrastructure, acceptance=replace(accepted, agreement_set_sha256="0" * 64))
    response = browser.get(url, {"download": "1"})
    assert response.status_code == 503
    assert agreements.german.content not in response.content
    assert b"exact accepted agreement is unavailable" in response.content


@pytest.mark.safety_onboarding
def test_department_reassignment_rejects_stale_form_and_gates_station_post(browser, case):
    from apps.authorization.models import DepartmentMembership
    from apps.organizations.models import Department

    first = initial(case)
    first_data = onboarding_data(browser.get(first))
    assert browser.post(first, first_data).status_code == 302
    other = Department.objects.create(
        name="Second department", short_code="SECOND", created_by=case.actor
    )
    case.membership.status = DepartmentMembership.Status.SUSPENDED
    case.membership.save(update_fields=("status",))
    DepartmentMembership.objects.create(user=case.actor, department=other, created_by=case.actor)
    station = Station.objects.create(department=other, name="Second station", short_code="S2")
    url = reverse("portal-station-edit", args=(station.pk,))
    destination = reverse("portal-legal-initial", args=(other.pk,))
    assert browser.post(url, HTTP_HX_REQUEST="true")["HX-Redirect"] == destination
    stale = browser.post(destination, first_data)
    assert stale.context["form"].non_field_errors()
    assert not DepartmentLegalDecision.objects.filter(department=other).exists()


def test_system_legal_attention_clears_after_acceptance(browser, case, monkeypatch):
    from dataclasses import replace

    from apps.organizations import legal
    from apps.portal.tests.test_legal_ui import infrastructure_fixture
    from deploy.lib.eula_status import InfrastructureState

    accepted, _ = infrastructure_fixture(case)
    status = replace(accepted, state=InfrastructureState.NOT_ACCEPTED, acceptance=None)
    monkeypatch.setattr(legal, "current_infrastructure_status", lambda: status)
    SystemRole.objects.create(user=case.actor)
    browser.force_login(case.actor)
    dashboard = reverse("dashboard")
    first = browser.get(dashboard)
    assert first.content.count(b"Supplementary EULA not accepted") == 1
    assert b"Acceptance is recommended but voluntary." in first.content
    assert b"Run the installer interactively to acknowledge" in first.content
    assert first.context["nav_attention_total"] == sum(
        item.count for item in first.context["attention"]
    )
    status = accepted
    later = browser.get(dashboard)
    assert b"Supplementary EULA not accepted" not in later.content
    assert later.context["nav_attention_total"] == first.context["nav_attention_total"] - 1


@pytest.mark.safety_onboarding
def test_provider_failure_preserves_facts_and_leaves_the_voluntary_choice_open(
    browser, case, monkeypatch
):
    from apps.audit.models import AuditEvent
    from apps.portal.operational_safety import ACKNOWLEDGED
    from deploy.lib.eula import EULAError

    def unavailable(*args, **kwargs):
        assert AuditEvent.objects.filter(action=ACKNOWLEDGED, actor_user=case.actor).exists()
        assert DepartmentLegalDecision.objects.get(
            department=case.department
        ).licensing_acknowledged_at
        raise EULAError("Synthetic provider outage")

    monkeypatch.setattr(services, "verify_document_set", unavailable)
    destination = initial(case)
    review = browser.post(destination, onboarding_data(browser.get(destination), action="review"))
    assert review["Location"] == destination
    page = browser.get(destination)
    assert b"Try again or continue" in page.content
    assert set(page.context["form"].fields) == {"identity", "action"}
    assert browser.post(destination, onboarding_data(page))["Location"] == reverse("dashboard")
    assert browser.get(reverse("dashboard")).status_code == 200
    assert not DepartmentAcceptance.objects.exists()


def test_legal_overview_uses_one_current_metadata_lookup_and_no_history(browser, case):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.portal.tests.test_legal_ui import legal_url

    browser.post(start(browser, case), consent())
    with CaptureQueriesContext(connection) as captured:
        page = browser.get(legal_url(case))
    evidence_queries = [
        item["sql"]
        for item in captured.captured_queries
        if 'FROM "organizations_departmentacceptance"' in item["sql"]
    ]
    assert len(evidence_queries) == 1
    assert '"payload"' not in evidence_queries[0]
    assert b"View accepted agreement" in page.content
    assert b"Acceptance history" not in page.content
    assert b"Review agreement" not in page.content
