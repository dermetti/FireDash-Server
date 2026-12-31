# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.views import AUTH_PAGE_CSP
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, SystemRole
from apps.organizations.impressum import IMPRESSUM_EXAMPLE
from apps.organizations.models import Department, SystemImpressum
from apps.portal.forms import ImpressumForm

EXTERNAL_URL = "https://gemeinde.example/impressum"
LOCAL_CONTENT = "Betreiber\nGemeinde Beispiel\n\nKontakt\nTelefon: 0123"
CONTACT_EMAIL = "kontakt+impressum@gemeinde.example"
AUDIT_ACTION = "authorization.system_impressum_changed"


@pytest.fixture
def admin():
    user = User.objects.create_user("impressum-admin@example.test", "Operator", "synthetic")
    SystemRole.objects.create(user=user)
    return user


def _reauthenticated_login(client, user):
    client.force_login(user)
    session = client.session
    session["recent_reauthentication_at"] = timezone.now().timestamp()
    session.save()


def _submit(client, mode, **fields):
    return client.post(
        reverse("portal-system-settings"), {"action": "impressum", "mode": mode, **fields}
    )


@pytest.mark.django_db
def test_default_and_publication_lifecycle(client, admin):
    _reauthenticated_login(client, admin)
    public = Client()
    login_url = reverse("accounts-login")
    local_url = reverse("accounts-impressum")
    settings_url = reverse("portal-system-settings")
    initial = client.get(settings_url)
    assert initial.context["impressum_mode_display"] == "Not configured"
    assert initial.context["impressum_form"]["content"].value() == IMPRESSUM_EXAMPLE
    assert not SystemImpressum.objects.exists()
    unconfigured_login = public.get(login_url)
    assert unconfigured_login.context["impressum_url"] is None
    assert b">Impressum</a>" not in unconfigured_login.content
    assert public.get(local_url).status_code == 404

    response = _submit(client, "external", external_url=EXTERNAL_URL, contact_email="invalid")
    assert response.status_code == 302
    login = public.get(login_url)
    assert login.context["impressum_url"] == EXTERNAL_URL
    assert f'href="{EXTERNAL_URL}" rel="noreferrer"'.encode() in login.content
    assert public.get(local_url).status_code == 404
    assert SystemImpressum.objects.get().content == ""

    response = _submit(
        client, "local", content=LOCAL_CONTENT, contact_email=CONTACT_EMAIL, external_url="invalid"
    )
    assert response.status_code == 302
    assert public.get(login_url).context["impressum_url"] == local_url
    page = public.get(local_url)
    assert page.status_code == 200
    assert page.context["impressum"].content == LOCAL_CONTENT
    assert page.context["impressum_mailto"] == "mailto:kontakt%2Bimpressum@gemeinde.example"
    assert page["Content-Security-Policy"] == AUTH_PAGE_CSP
    assert page["Referrer-Policy"] == "origin"
    assert "no-store" in page["Cache-Control"]
    assert b"<p>Betreiber<br>Gemeinde Beispiel</p>" in page.content
    assert b"<p>Kontakt<br>Telefon: 0123</p>" in page.content
    assert b">Impressum</a>" not in client.get(settings_url).content
    assert (
        b">Impressum</a>"
        not in public.get(reverse("accounts-setup", args=["example"]), follow=True).content
    )
    mfa_entry = public.post(login_url, {"email": admin.email, "password": "synthetic"})
    assert mfa_entry["Location"] == reverse("accounts-mfa-enroll")
    mfa_page = public.get(mfa_entry["Location"])
    assert mfa_page.status_code == 200
    assert b">Impressum</a>" not in mfa_page.content

    assert (
        _submit(client, "none", external_url="invalid", contact_email="invalid").status_code == 302
    )
    assert public.get(login_url).context["impressum_url"] is None
    assert public.get(local_url).status_code == 404
    saved = SystemImpressum.objects.get()
    assert (saved.external_url, saved.content, saved.contact_email) == (
        EXTERNAL_URL,
        LOCAL_CONTENT,
        CONTACT_EMAIL,
    )
    events = AuditEvent.objects.filter(action=AUDIT_ACTION, actor_user=admin)
    assert events.count() == 3
    for old_mode, new_mode in (("none", "external"), ("external", "local"), ("local", "none")):
        assert events.get(metadata__new_mode=new_mode).metadata == {
            "old_mode": old_mode,
            "new_mode": new_mode,
        }


@pytest.mark.django_db
def test_authorization_csrf_and_recent_reauthentication(admin):
    url = reverse("portal-system-settings")
    client = Client(enforce_csrf_checks=True)
    assert _submit(client, "none").status_code == 403
    assert _submit(Client(), "none").status_code == 302
    client.force_login(admin)
    client.get(url)
    csrf = client.cookies["csrftoken"].value
    assert _submit(client, "external", external_url=EXTERNAL_URL).status_code == 403
    response = _submit(client, "external", external_url=EXTERNAL_URL, csrfmiddlewaretoken=csrf)
    assert response.status_code == 302
    assert response["Location"].startswith(reverse("accounts-reauthenticate"))
    assert EXTERNAL_URL not in str(client.session["pending_reauth"])

    department = Department.objects.create(name="Example", short_code="EX", created_by=admin)
    user = User.objects.create_user("impressum-department@example.test", "Department Administrator")
    DepartmentMembership.objects.create(user=user, department=department, created_by=admin)
    department_client = Client()
    _reauthenticated_login(department_client, user)
    assert department_client.get(url).status_code == 403
    assert _submit(department_client, "external", external_url=EXTERNAL_URL).status_code == 403
    assert not SystemImpressum.objects.exists()
    assert not AuditEvent.objects.filter(action=AUDIT_ACTION).exists()


@pytest.mark.parametrize(
    "url",
    [
        "",
        "/impressum/",
        "http://gemeinde.example/impressum",
        "ftp://gemeinde.example/impressum",
        "https://operator@gemeinde.example/impressum",
        "https://gemeinde.example:65536/impressum",
        "https://gemeinde.example/\t",
        "https://gemeinde.example/%0A",
        "https://gemeinde.example/%ZZ",
        "https://gemeinde.example\\impressum",
    ],
)
def test_external_mode_rejects_invalid_urls(url):
    form = ImpressumForm({"mode": "external", "external_url": url})
    assert set(form.errors) == {"external_url"}
    assert form["external_url"].value() == url


@pytest.mark.parametrize("content", ["", " \n  ", IMPRESSUM_EXAMPLE, "Kontakt: [telefonnummer]"])
def test_local_mode_rejects_missing_content_and_known_placeholders(content):
    form = ImpressumForm({"mode": "local", "content": content, "contact_email": CONTACT_EMAIL})
    assert set(form.errors) == {"content"}


@pytest.mark.django_db
def test_invalid_persisted_configuration_is_hidden(client):
    SystemImpressum.objects.create(
        mode="local", content=IMPRESSUM_EXAMPLE, contact_email=CONTACT_EMAIL
    )
    assert client.get(reverse("accounts-login")).context["impressum_url"] is None
    assert client.get(reverse("accounts-impressum")).status_code == 404


@pytest.mark.django_db
def test_invalid_local_submission_preserves_input_and_public_rendering_escapes_text(client, admin):
    _reauthenticated_login(client, admin)
    content = '<strong title="example">Markierung</strong>\nGemeinde Beispiel'
    invalid_email = "first@example.test,second@example.test"
    response = _submit(client, "local", content=content, contact_email=invalid_email)
    assert response.status_code == 200
    form = response.context["impressum_form"]
    assert set(form.errors) == {"contact_email"}
    assert form["mode"].value() == "local"
    assert form["content"].value() == content
    assert form["contact_email"].value() == invalid_email
    assert not SystemImpressum.objects.exists()

    email = "kontakt?team&gruppe@example.test"
    assert _submit(client, "local", content=content, contact_email=email).status_code == 302
    page = Client().get(reverse("accounts-impressum"))
    assert b"<strong title=" not in page.content
    assert b"&lt;strong title=&quot;example&quot;&gt;Markierung&lt;/strong&gt;" in page.content
    assert b'href="mailto:kontakt%3Fteam%26gruppe@example.test"' in page.content
