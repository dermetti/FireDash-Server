# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Final integration regressions; synthetic identities and mocked signatures only."""

import sys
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
from deploy.tests.test_eula_evidence import etc_base as _etc_base
from deploy.tests.test_eula_evidence import store as _store
from deploy.tests.test_eula_installer import projection_directory as _projection_directory
from deploy.tests.test_eula_installer import status_directory as _status_directory

etc_base = _etc_base
store = _store
projection_directory = _projection_directory
status_directory = _status_directory
browser = _browser
case = _case
provider_release = _provider_release

# Live agreement review and acceptance require autocommit at entry.
pytestmark = pytest.mark.django_db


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
    assert "Acceptance history" not in html and 'id="legal-status-heading"' not in html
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
@pytest.mark.django_db(transaction=True)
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


@pytest.mark.django_db(transaction=True)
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


@pytest.mark.django_db(transaction=True)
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


@pytest.mark.django_db(transaction=True)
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
    assert b'id="acceptance"' not in preview.content
    assert b"Accept supplementary agreement" not in preview.content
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
    assert page.context["legal_status"].eula_state.value == "not_accepted"
    assert page.context["department"] == case.department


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
@pytest.mark.django_db(transaction=True)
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


@pytest.mark.skipif(sys.platform != "linux", reason="Linux protected projection support")
@pytest.mark.django_db(transaction=True)
def test_accepted_infrastructure_documents_are_local_scoped_and_exact(
    browser, case, monkeypatch, projection_directory, store, etc_base
):
    from functools import partial

    from apps.accounts.models import User
    from apps.authorization.models import DepartmentMembership
    from apps.organizations import legal
    from apps.organizations.models import Department
    from apps.portal import legal_views
    from apps.portal.tests.test_legal_ui import infrastructure_fixture
    from deploy.lib import eula, eula_evidence, eula_status
    from deploy.tests.test_eula_acceptance import affirmative, dialogue

    _, association = infrastructure_fixture(case)
    agreements = services.get_review(
        request=case.request,
        department_id=case.department.pk,
        review_id=services.start_review(request=case.request, department_id=case.department.pk),
    ).agreements
    outcome, _ = dialogue(agreements, affirmative())
    store.persist(outcome, eula_evidence.SoftwareRelease("1" * 40))
    assert outcome.acceptance is not None
    acceptance = eula_status.ProjectedAcceptance.from_verified(outcome.acceptance)
    projection = eula_status.InfrastructureProjection(
        eula_status.OperatingModel.SELF_HOSTED, acceptance
    )
    eula_status.publish_accepted_evidence(
        acceptance, etc_base, case.release.legal, projection_directory
    )
    eula_status.publish_projection(projection, projection_directory)
    monkeypatch.setattr(
        legal,
        "current_infrastructure_status",
        lambda: eula_status.infrastructure_status(
            case.release.legal, directory=projection_directory
        ),
    )
    monkeypatch.setattr(
        legal_views,
        "read_accepted_documents",
        partial(eula_status.read_accepted_documents, directory=projection_directory),
    )

    def offline(*args, **kwargs):
        pytest.fail("Accepted document endpoint attempted provider or signature access")

    monkeypatch.setattr(legal_views, "verify_document_set", offline)
    monkeypatch.setattr(eula, "CurlTransport", offline)
    monkeypatch.setattr(eula, "_run", offline)
    operator = User.objects.create_user(email="operator@example.test", display_name="Operator")
    SystemRole.objects.create(user=operator)
    browser.force_login(operator)
    url = reverse("portal-system-accepted-agreement", args=(acceptance.acceptance_id,))
    system_legal = reverse("portal-system-legal")
    for language, key, exact in (
        ("de", "german", agreements.german.content),
        ("en", "english", agreements.english.content),
    ):
        page = browser.get(url, {"language": language})
        assert page.status_code == 200 and page.context["return_url"] == system_legal
        assert page.context[key].encode() == exact
        assert "no-store" in page["Cache-Control"]
        download = browser.get(url, {"language": language, "download": "1"})
        assert download.content == exact
        assert download["Content-Type"] == "text/markdown; charset=utf-8"
        assert download["Content-Disposition"] == f'attachment; filename="EULA.{language}.md"'
        assert "no-store" in download["Cache-Control"]

    department_url = reverse(
        "portal-department-accepted-infrastructure",
        args=(case.department.pk, acceptance.acceptance_id),
    )
    browser.force_login(case.actor)
    assert browser.get(department_url).status_code == 404
    association.confirmed_acceptance_id = acceptance.acceptance_id
    association.save()
    assert browser.get(department_url).status_code == 200
    assert (
        browser.get(department_url, {"language": "en", "download": "1"}).content
        == agreements.english.content
    )

    guest = User.objects.create_user(email="guest@example.test", display_name="Guest")
    guest_department = Department.objects.create(name="Guest", short_code="G", created_by=operator)
    DepartmentMembership.objects.create(
        user=guest, department=guest_department, created_by=operator
    )
    browser.force_login(guest)
    assert browser.get(department_url).status_code == 404
    assert (
        browser.get(
            reverse(
                "portal-department-accepted-infrastructure",
                args=(guest_department.pk, acceptance.acceptance_id),
            )
        ).status_code
        == 404
    )

    browser.force_login(operator)
    path = projection_directory / eula_status.DOCUMENTS_FILE
    path.write_bytes(path.read_bytes()[:-1] + b"X")
    unavailable = browser.get(url, {"download": "1"})
    assert unavailable.status_code == 503
    assert unavailable.context["return_url"] == system_legal
    assert agreements.german.content not in unavailable.content
    assert b"exact accepted agreement is unavailable" in unavailable.content
    eula_status.publish_projection(
        eula_status.InfrastructureProjection(projection.operating_model), projection_directory
    )
    assert browser.get(url).status_code == 404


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


@pytest.mark.django_db(transaction=True)
def test_system_legal_attention_clears_after_acceptance(browser, case, monkeypatch):
    from dataclasses import replace

    from apps.organizations import legal
    from apps.portal.tests.test_legal_ui import infrastructure_fixture
    from deploy.lib.eula_status import InfrastructureState

    accepted, association = infrastructure_fixture(case)
    association.confirmed_acceptance_id = accepted.applicable_acceptance_id
    association.save()
    status = replace(accepted, state=InfrastructureState.NOT_ACCEPTED, acceptance=None)
    monkeypatch.setattr(legal, "current_infrastructure_status", lambda: status)
    SystemRole.objects.create(user=case.actor)
    browser.force_login(case.actor)
    dashboard = reverse("dashboard")
    first = browser.get(dashboard)
    assert first.content.count(b"Supplementary EULA not accepted") == 1
    assert b"Acceptance is recommended but voluntary." in first.content
    assert b"Run the installer interactively to acknowledge" in first.content
    assert first.context["nav_attention_total"]() == sum(
        item.count for item in first.context["attention"]
    )
    status = accepted
    later = browser.get(dashboard)
    assert b"Supplementary EULA not accepted" not in later.content
    assert later.context["nav_attention_total"]() == first.context["nav_attention_total"]() - 1


@pytest.mark.safety_onboarding
@pytest.mark.django_db(transaction=True)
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


@pytest.mark.django_db(transaction=True)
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


@pytest.mark.parametrize("role", ["system", "department"])
def test_local_documents_return_to_scoped_legal_and_show_section_7_revision(browser, case, role):
    if role == "system":
        SystemRole.objects.create(user=case.actor)
        browser.force_login(case.actor)
        destination = reverse("portal-system-legal")
        scope = {}
    else:
        destination = reverse("portal-department-legal", args=(case.department.pk,))
        scope = {"department": case.department.pk}
    status = browser.get(destination)
    assert status.context["licensing_revision"] == "1"
    assert b"Additional terms revision 1" in status.content
    assert b"Version 3" not in status.content
    assert f"Revision {status.context['safety_revision']}".encode() in status.content
    if role == "department":
        assert status.context["licensing_date"]
    for route, keys in (
        ("portal-legal-safety", ("de", "en")),
        ("portal-license-document", ("agpl", "de", "en")),
    ):
        for key in keys:
            document = browser.get(reverse(route, args=(key,)), scope)
            assert document.context["return_url"] == destination
            if route == "portal-license-document" and key in ("de", "en"):
                assert document.context["licensing_revision"] == "1"
            assert document.content.count(b"Return to Legal") == 2


@pytest.mark.safety_onboarding
def test_document_return_keeps_pending_legal_onboarding(browser, case):
    start_url = initial(case)
    for route, key in (("portal-legal-safety", "en"), ("portal-license-document", "de")):
        document = browser.get(reverse(route, args=(key,)), {"department": case.department.pk})
        assert document.context["return_url"] == start_url
        assert document.context["return_label"] == "Return to legal onboarding"
        assert browser.get(document.context["return_url"]).context["form"]
    assert browser.get(reverse("dashboard"))["Location"] == start_url
    assert not DepartmentLegalDecision.objects.exists()


@pytest.mark.parametrize(
    "replacement",
    [b"**Revision:** 2", b"**Revision:** invalid", b"**Revision:** 1\n**Revision:** invalid"],
)
def test_invalid_bilingual_terms_revision_is_unavailable_without_changing_acknowledgment(
    browser, case, replacement
):
    from apps.portal import operational_safety

    legal_url = reverse("portal-department-legal", args=(case.department.pk,))
    original_status = browser.get(legal_url)
    assert original_status.context["licensing_date"]
    decision = DepartmentLegalDecision.objects.get(department=case.department)
    file = case.release.legal / "AGPL-ADDITIONAL-TERMS.en.md"
    original = file.read_bytes()
    file.write_bytes(original.replace(b"**Revision:** 1", replacement))
    assert operational_safety.licensing_bundle() is None
    unavailable = browser.get(reverse("portal-license-document", args=("de",)))
    assert unavailable.status_code == 503
    assert unavailable.context["return_url"] == initial(case)
    file.write_bytes(original)
    assert (
        browser.get(legal_url).context["licensing_date"]
        == original_status.context["licensing_date"]
    )
    decision.refresh_from_db()
    assert decision.licensing_acknowledged_at == original_status.context["licensing_date"]


@pytest.mark.django_db(transaction=True)
def test_infrastructure_scope_attention_counts_once_and_follows_confirmation(
    browser, case, monkeypatch
):
    from uuid import uuid4

    from apps.organizations import legal
    from apps.portal.overview import attention_total
    from apps.portal.tests.test_legal_ui import infrastructure_fixture

    infrastructure, association = infrastructure_fixture(case)
    monkeypatch.setattr(legal, "current_infrastructure_status", lambda: infrastructure)
    SystemRole.objects.create(user=case.actor)
    browser.force_login(case.actor)

    def verify(expected):
        page = browser.get(reverse("dashboard"))
        items = page.context["nav_attention"]()
        coverage = [
            item
            for item in items
            if item.text == "Infrastructure department coverage requires confirmation"
        ]
        assert page.context["attention"] == items
        assert page.context["nav_attention_total"]() == attention_total(items)
        assert len(coverage) == expected
        if coverage:
            assert coverage[0].count == 1
            assert coverage[0].url == reverse(
                "portal-system-department", args=(case.department.pk,)
            )
        assert not any(item.text == "Supplementary EULA not accepted" for item in items)

    verify(1)
    association.confirmed_acceptance_id = infrastructure.applicable_acceptance_id
    association.save()
    verify(0)
    association.confirmed_acceptance_id = uuid4()
    association.save()
    verify(1)
    association.delete()
    verify(0)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux protected projection support")
@pytest.mark.django_db(transaction=True)
def test_scope_confirmation_uses_private_local_identity_and_fails_closed(
    browser, case, monkeypatch, projection_directory, store, etc_base, caplog
):
    from functools import partial

    from django.test import Client

    from apps.accounts.models import User
    from apps.accounts.security import CredentialExceptionReporter
    from apps.audit.models import AuditEvent
    from apps.authorization import services as authorization
    from apps.authorization.models import StationAdminAssignment
    from apps.organizations import legal
    from apps.organizations.models import Department
    from apps.portal import views
    from apps.portal.tests.test_legal_ui import infrastructure_fixture
    from apps.portal.tests.test_stage5_system_administration import _reauthenticate
    from deploy.lib import eula, eula_evidence, eula_status
    from deploy.tests.test_eula_acceptance import affirmative, dialogue

    agreement_url = start(browser, case)
    review = browser.get(agreement_url)
    agreements = services.get_review(
        request=review.wsgi_request,
        department_id=case.department.pk,
        review_id=review.context["review_id"],
    ).agreements
    browser.post(agreement_url, consent())
    independent = DepartmentAcceptance.objects.get()

    _, association = infrastructure_fixture(case)
    names = ("<Synthetic> Infrastructure", "Example <Representative>", "Chief & Operator")
    lines = affirmative("en")
    lines[2:5] = names
    outcome, _ = dialogue(agreements, lines)
    store.persist(outcome, eula_evidence.SoftwareRelease("1" * 40))
    record = outcome.acceptance
    assert record is not None
    acceptance = eula_status.ProjectedAcceptance.from_verified(record)
    projection = eula_status.InfrastructureProjection(
        eula_status.OperatingModel.SELF_HOSTED, acceptance
    )
    eula_status.publish_accepted_evidence(
        acceptance, etc_base, case.release.legal, projection_directory
    )
    eula_status.publish_projection(projection, projection_directory)
    local_status = partial(
        eula_status.infrastructure_status, case.release.legal, directory=projection_directory
    )
    for module in (legal, views, authorization):
        monkeypatch.setattr(module, "current_infrastructure_status", local_status)

    def unexpected(*args, **kwargs):
        pytest.fail("Unexpected identity, provider or signature read")

    monkeypatch.setattr(eula, "CurlTransport", unexpected)
    monkeypatch.setattr(eula, "_run", unexpected)
    for module in (views, authorization):
        monkeypatch.setattr(module, "read_acceptance_identity", unexpected)
    operator = User.objects.create_user(email="operator@example.test", display_name="Operator")
    SystemRole.objects.create(user=operator)
    station_user = User.objects.create_user(email="station@example.test", display_name="Station")
    station = Station.objects.create(
        department=case.department, name="Synthetic station", short_code="STA"
    )
    StationAdminAssignment.objects.create(user=station_user, station=station, created_by=operator)
    url = reverse("portal-system-own-department-association", args=(case.department.pk, "confirm"))
    for user in (None, case.actor, station_user):
        browser.logout()
        if user:
            browser.force_login(user)
        assert browser.get(url).status_code == (403 if user else 302)
        assert browser.post(url, {"confirmation": "on"}).status_code == (403 if user else 302)
    browser.force_login(operator)
    guest = Department.objects.create(name="Synthetic guest", short_code="G", created_by=operator)
    guest_url = reverse("portal-system-own-department-association", args=(guest.pk, "confirm"))
    assert browser.get(guest_url).status_code == 302
    detail_url = reverse("portal-system-department", args=(case.department.pk,))
    for route in (reverse("dashboard"), reverse("portal-system-legal"), detail_url):
        page = browser.get(route)
        assert page.status_code == 200
        assert all(escape(value) not in page.content.decode() for value in names)
    assert all(value not in repr(local_status()) for value in names)

    reader = partial(eula_status.read_acceptance_identity, directory=projection_directory)
    for module in (views, authorization):
        monkeypatch.setattr(module, "read_acceptance_identity", reader)
    response = browser.get(url)
    assert "no-store" in response["Cache-Control"]
    assert response.context["acceptance_identity"] == eula_status.ProjectedAcceptanceIdentity(
        *names
    )
    assert response.context["accepted_at"] == record.accepted_at
    assert response.context["acceptance"].acceptance_id == record.acceptance_id
    assert not response.context["form"]["confirmation"].value()
    html = response.content.decode()
    assert all(escape(value) in html and value not in html for value in names)
    assert record.acceptance_id in html

    def broken_render(request, template, context):
        try:
            raise RuntimeError("Synthetic render failure")
        except RuntimeError as error:
            report = CredentialExceptionReporter(
                request, type(error), error, error.__traceback__, is_email=True
            )
            assert all(
                value not in report.get_traceback_text() for value in (*names, *map(escape, names))
            )
        return response

    with monkeypatch.context() as render_context:
        render_context.setattr(views, "render", broken_render)
        assert browser.get(url).status_code == 200

    payload = {"confirmation": "on", "acceptance_id": record.acceptance_id}
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(operator)
    assert csrf_client.post(url, payload).status_code == 403
    assert browser.post(url, payload)["Location"].startswith(
        reverse("accounts-reauthenticate") + "?"
    )
    _reauthenticate(browser)
    identity_file = projection_directory / eula_status.IDENTITY_FILE
    original = identity_file.read_bytes()
    identity_file.unlink()
    for repair in (
        None,
        b"{}",
        original.replace(record.representative_role.encode(), b"Different"),
    ):
        if repair is not None:
            identity_file.write_bytes(repair)
            identity_file.chmod(0o640)
        page = browser.get(url)
        assert page.context["acceptance_identity"] is None
        assert not page.context["can_submit"]
        assert b"Infrastructure acceptance identity unavailable" in page.content
        assert b'name="confirmation"' not in page.content
        rejected = browser.post(url, payload)
        assert not rejected.context["can_submit"]
        association.refresh_from_db()
        assert association.confirmed_acceptance_id is None

    identity_file.write_bytes(original)
    identity_file.chmod(0o640)
    assert browser.post(url, payload).status_code == 302
    association.refresh_from_db()
    assert str(association.confirmed_acceptance_id) == record.acceptance_id
    audit = AuditEvent.objects.get(action="organization.own_department_acceptance_scope_confirmed")
    assert audit.metadata == {"acceptance_id": record.acceptance_id}
    assert all(value not in caplog.text for value in names)
    identity_file.unlink()
    assert browser.get(url)["Location"] == detail_url
    assert browser.get(detail_url).context["legal_status"].is_own_department
    association.refresh_from_db()
    assert str(association.confirmed_acceptance_id) == record.acceptance_id
    assert DepartmentAcceptance.objects.get() == independent
