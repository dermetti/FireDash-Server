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
from apps.portal.tests.test_legal_ui import consent, start
from apps.portal.tests.test_legal_ui import provider_release as _provider_release

browser = _browser
case = _case
provider_release = _provider_release

pytestmark = pytest.mark.django_db(transaction=True)


def initial(case):
    return reverse("portal-legal-initial", args=(case.department.pk,))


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
    assert not page.context["legal_reminder"]
    assert browser.post(initial(case), {}).context["form"].errors
    monkeypatch.setattr(
        services, "verify_document_set", lambda *a, **k: pytest.fail("No AGPL provider traffic")
    )
    assert browser.post(initial(case), {"action": "agpl"})["Location"] == reverse("dashboard")
    decision.refresh_from_db()
    assert decision.onboarding_completed_at and decision.mode == "AGPL_ONLY"
    assert (
        browser.get(reverse("portal-department-settings", args=(case.department.pk,))).status_code
        == 200
    )


def test_initial_review_then_accept_completes_selection(browser, case):
    decision = DepartmentLegalDecision.objects.create(
        department=case.department, onboarding_required=True
    )
    response = browser.post(initial(case), {"action": "review"})
    assert "reviews/" in response["Location"]
    assert browser.post(response["Location"], consent()).status_code == 302
    decision.refresh_from_db()
    assert decision.onboarding_completed_at and decision.mode == "SUPPLEMENTARY"


def test_review_single_complete_language_and_validation_anchor(browser, case):
    url = start(browser, case)
    german = browser.get(url)
    assert b'id="agreement-de"' in german.content and b'id="agreement-en"' not in german.content
    assert b"?language=en#agreement-en" in german.content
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
    browser.post(url, {"action": "agpl"})
    page = browser.get(url)
    assert b"Supplementary agreement applicability: Accepted" in page.content
    assert b"without the supplementary EULA, was explicitly selected" in page.content
    assert not page.context["legal_reminder"]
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
    assert not DepartmentLegalDecision.objects.exists()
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


def test_initial_coverage_completion_never_creates_redundant_acceptance(browser, case, monkeypatch):
    from apps.organizations import legal
    from apps.portal import legal_views
    from apps.portal.tests.test_legal_ui import infrastructure_fixture

    infrastructure, association = infrastructure_fixture(case)
    association.confirmed_acceptance_id = infrastructure.applicable_acceptance_id
    association.save()
    decision = DepartmentLegalDecision.objects.get(department=case.department)
    decision.onboarding_required = True
    decision.save()
    for module in (legal, legal_views):
        monkeypatch.setattr(module, "current_infrastructure_status", lambda: infrastructure)
    page = browser.get(initial(case))
    assert page.context["infrastructure_covered"] and b'type="radio"' not in page.content
    assert browser.post(initial(case), {})["Location"] == reverse("dashboard")
    decision.refresh_from_db()
    assert decision.onboarding_completed_at and decision.mode == "NONE"
    assert not DepartmentAcceptance.objects.exists()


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
