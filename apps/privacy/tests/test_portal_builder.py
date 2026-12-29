# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


import hashlib
import json
from dataclasses import replace
from html.parser import HTMLParser
from time import time
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.organizations.models import Department, Station
from apps.privacy.builder import (
    get_builder_draft,
    get_portal_publication,
    list_portal_publications,
    publish_builder_draft,
    save_builder_draft,
)
from apps.privacy.builder_forms import builder_forms
from apps.privacy.models import (
    ConsentDefinition,
    ConsentDefinitionVersion,
    ConsentEvent,
    PrivacyDeclaration,
    PrivacyPolicy,
    PrivacyPortalDraft,
    PrivacyPortalVersion,
    PrivacySubject,
)
from apps.privacy.portal_versions import _digest, _portal_identity, publish_privacy_portal_version
from apps.privacy.services import append_consent_definition_version, update_privacy_policy
from apps.privacy.types import ConsentVersionChange, DataScope
from apps.privacy.validators import email_template_errors

pytestmark = pytest.mark.django_db

VALUES = {
    "title": "Member privacy form",
    "preamble": "Welcome.\nPlease read.\n\nSecond paragraph.",
    "privacy_information_content": "  Complete privacy information.\r\n\r\nGrüße\r\n",
    "confirmation": "Confirm your decisions.",
    "withdrawal": "Contact the privacy office.",
    "invitation_email_subject": "Example invitation",
    "invitation_email_markdown_body": "  Exact invitation.\n",
    "confirmation_email_subject": "Example confirmation",
    "confirmation_email_markdown_body": "Exact confirmation.\n\nDetails.",
}


def _tenant(code):
    actor = User.objects.create_user(f"builder-{code.lower()}@example.test", f"Admin {code}")
    department = Department.objects.create(
        name=f"Builder {code}", short_code=code, created_by=actor
    )
    DepartmentMembership.objects.create(user=actor, department=department, created_by=actor)
    return actor, department


@pytest.fixture
def scope(client):
    actor, department = _tenant("ONE")
    client.force_login(actor)
    return actor, department


def _url(department, path="builder", *args):
    return reverse(f"privacy-portal-{path}", args=(department.id, *args))


def _reauth(client):
    session = client.session
    session["recent_reauthentication_at"] = time()
    session.save()


def _payload(scope):
    actor, department = scope
    draft = get_builder_draft(actor=actor, department=department)
    form, formset = builder_forms(draft)
    data = {field.name: field.value() for field in form if field.name != "controller_transferred"}
    data.update({field.html_name: field.value() for field in formset.management_form})
    data.update({field.html_name: field.value() for block in formset.forms for field in block})
    return data


def _post(client, scope, fields=None, **actions):
    return client.post(_url(scope[1]), {**_payload(scope), **(fields or {}), **actions})


def _add(client, scope, fields=None):
    response = _post(client, scope, fields, add_block="")
    assert response.status_code == 302
    assert response.url.endswith("?section=blocks#builder-blocks")
    return response


def _block(index, *, title, body="Explain the purpose.", scopes=()):
    return {
        f"blocks-{index}-title": title,
        f"blocks-{index}-markdown_body": body,
        f"blocks-{index}-scopes": list(scopes),
    }


def _prepare(client, scope, fields=None):
    response = _post(client, scope, fields, action="prepare-publish")
    assert response.status_code == 302
    assert response.url.startswith(_url(scope[1], "publish") + "?draft=")
    return response.url


def _confirm(client, scope, url, **changes):
    digest = get_builder_draft(actor=scope[0], department=scope[1]).digest
    return client.post(url, {"action": "publish", "expected_digest": digest, **changes})


class Markup(HTMLParser):
    """Inspect native HTML controls without requiring a browser dependency."""

    def __init__(self, response):
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def find(self, tag, **attrs):
        return [
            attributes
            for name, attributes in self.tags
            if tag == name and all(attributes.get(key) == value for key, value in attrs.items())
        ]


def test_read_only_builder_navigation_and_sections(client, scope):
    actor, department = scope
    response = client.get(_url(department))
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    assert not PrivacyPortalDraft.objects.exists()
    assert not PrivacyPolicy.objects.exists()
    assert not ConsentDefinition.objects.exists()
    assert not PrivacyPortalVersion.objects.exists()
    assert not AuditEvent.objects.filter(action="privacy.portal_draft_saved").exists()
    markup = Markup(response)
    assert len(markup.find("h1")) == 1
    assert len(markup.find("form", id="portal-builder-form")) == 1
    assert [attrs["id"] for attrs in markup.find("details")] == [
        "builder-general",
        "builder-information",
        "builder-blocks",
        "builder-confirmation",
        "builder-email",
    ]
    assert len(markup.find("summary")) == 5
    assert all("tabindex" not in tag and "onclick" not in tag for tag in markup.find("summary"))
    assert any(
        "table-responsive" in (tag["class"] or "") for tag in markup.find("div", role="region")
    )
    assert markup.find("label", **{"for": "id_privacy_information_content"})
    assert not markup.find("textarea", name="privacy_contact")
    assert not markup.find("textarea", name="controller")
    assert b"Klartext" in response.content
    assert _post(client, scope, {"controller": "injected"}, action="save").status_code == 400
    assert markup.find(
        "textarea",
        **{
            "id": "id_privacy_information_content",
            "aria-describedby": "id_privacy_information_content_helptext",
        },
    )
    assert all(item["label"] != "Datenschutz" for item in response.context["nav_sections"])
    assert client.get(_url(department, "preview")).status_code == 404
    assert not get_builder_draft(actor=actor, department=department).saved


def test_incomplete_draft_and_structure_preserve_other_fields(client, scope):
    _, department = scope
    first = _add(client, scope, {"title": "Unfinished", "withdrawal": "Draft instructions"})
    response = client.get(first.url)
    assert "open" in Markup(response).find("details", id="builder-blocks")[0]
    draft = PrivacyPortalDraft.objects.get(pk=department.id)
    first_id = draft.document["blocks"][0]["block_id"]
    assert draft.document["blocks"][0]["accept_label"] == "Ich willige ein."
    _add(client, scope, _block(0, title="First"))
    second_id = PrivacyPortalDraft.objects.get().document["blocks"][1]["block_id"]
    assert _post(client, scope, _block(1, title="Second"), move_up=second_id).status_code == 302
    draft.refresh_from_db()
    assert [block["block_id"] for block in draft.document["blocks"]] == [second_id, first_id]
    assert [block["title"] for block in draft.document["blocks"]] == ["Second", "First"]
    assert (
        _post(
            client, scope, {"invitation_email_subject": "Edited"}, remove_block=first_id
        ).status_code
        == 302
    )
    draft.refresh_from_db()
    assert [block["block_id"] for block in draft.document["blocks"]] == [second_id]
    assert draft.document["content"]["title"] == "Unfinished"
    assert draft.document["content"]["withdrawal"] == "Draft instructions"
    assert draft.document["content"]["invitation_email"]["subject"] == "Edited"
    assert not ConsentDefinitionVersion.objects.exists()
    invalid = _post(client, scope, {"title": "Kept on screen"}, action="prepare-publish")
    assert invalid.status_code == 400
    assert invalid.context["draft_form"]["title"].value() == "Kept on screen"
    assert (
        "Füllen Sie dieses Feld vor der Veröffentlichung aus."
        in invalid.context["draft_form"]["preamble"].errors
    )
    assert "open" in Markup(invalid).find("details", id="builder-information")[0]
    assert "open" not in Markup(invalid).find("details", id="builder-blocks")[0]
    draft.refresh_from_db()
    assert draft.document["content"]["title"] == "Unfinished"
    duplicate = _post(
        client,
        scope,
        {**VALUES, "blocks-0-decline_label": " Ich willige ein. "},
        action="prepare-publish",
    )
    assert duplicate.status_code == 400
    assert (
        "Die beiden Einwilligungsantworten müssen sich unterscheiden.".encode() in duplicate.content
    )
    assert not ConsentDefinitionVersion.objects.exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"blocks-TOTAL_FORMS": "500000"},
        {"blocks-INITIAL_FORMS": "-1"},
        {"blocks-TOTAL_FORMS": "0"},
        {"blocks-0-block_id": str(uuid4())},
        {"blocks-0-definition_id": str(uuid4())},
        {"blocks-0-block_id": [str(uuid4()), str(uuid4())]},
        {"blocks-0-scopes": ["UNSUPPORTED"]},
        {"blocks-0-scopes": ["PERSONNEL", "PERSONNEL"]},
        {"move_up": str(uuid4())},
        {"portal_enabled": "true"},
    ],
)
def test_manipulated_formsets_and_actions_cannot_write(client, scope, changes):
    _add(client, scope)
    draft = PrivacyPortalDraft.objects.get()
    response = _post(client, scope, changes, action="save")
    assert response.status_code == 400
    assert PrivacyPortalDraft.objects.get().updated_at == draft.updated_at
    assert PrivacyPortalDraft.objects.get().document == draft.document


def test_publication_classifies_real_changes_and_reuses_unchanged_versions(client, scope):
    actor, department = scope
    update_privacy_policy(actor=actor, department=department, expect_report_recipient_consent=True)
    _add(client, scope)
    _add(client, scope, _block(0, title="Personnel use", scopes=(DataScope.PERSONNEL,)))
    url = _prepare(client, scope, {**VALUES, **_block(1, title="Independent purpose")})
    response = client.get(url)
    assert response.status_code == 200
    assert (
        "Neue oder geänderte Zwecke erfordern eine neue Einwilligung.".encode() in response.content
    )
    assert "Berichtsempfänger".encode() in response.content
    assert b"Der Aktivierungsstatus bleibt" in response.content
    assert not PrivacyPortalVersion.objects.exists()
    _reauth(client)
    assert _confirm(client, scope, url).status_code == 302
    first = PrivacyPortalVersion.objects.get()
    assert first.content_snapshot["content"]["controller"] == ""
    history = _url(department, "version", first.pk)
    assert b"Verantwortliche Stelle" not in client.get(history + "?download=txt").content
    first_blocks = first.content_snapshot["blocks"]
    assert first_blocks[1]["scopes"] == []
    assert (
        first.content_snapshot["content"]["privacy_information_content"]
        == VALUES["privacy_information_content"]
    )
    assert not PrivacyPolicy.objects.get().portal_enabled
    assert not PrivacyDeclaration.objects.exists()
    assert not ConsentEvent.objects.exists()
    assert not PrivacySubject.objects.exists()
    assert PrivacyPortalDraft.objects.get().base_version_id == first.id
    assert (
        "Veröffentlichte Formularversion: 1".encode()
        in client.get(reverse("portal-department-privacy", args=(department.id,))).content
    )
    assert (
        "Veröffentlichte Formularversion: 1".encode()
        in client.get(reverse("portal-department-settings", args=(department.id,))).content
    )

    response = _post(client, scope, action="prepare-publish")
    assert response.status_code == 400
    assert (
        "Der Entwurf entspricht bereits dem veröffentlichten Formular.".encode() in response.content
    )
    response = _post(
        client, scope, {"blocks-0-title": "Personnel amended"}, action="prepare-publish"
    )
    assert response.status_code == 400
    assert (
        "Kennzeichnen Sie die Änderung als redaktionell oder inhaltlich.".encode()
        in response.content
    )
    markup = Markup(response)
    assert "open" in markup.find("details", id="builder-blocks")[0]
    assert "open" in markup.find("details")[3]
    assert markup.find("fieldset", id="id_blocks-0-change")[0]["aria-invalid"] == "true"

    # An independently appended editorial version is not the published baseline.
    first_def = ConsentDefinitionVersion.objects.get(pk=first_blocks[0]["definition_version_id"])
    detached = append_consent_definition_version(
        actor=actor,
        department=department,
        definition_id=first_def.definition_id,
        change=ConsentVersionChange.EDITORIAL,
        title="Independent append",
        markdown_body="Unpublished editorial change",
        accept_label="Accept",
        decline_label="Decline",
        scopes=(DataScope.PERSONNEL,),
    )
    url = _prepare(
        client,
        scope,
        {
            "blocks-0-title": "Personnel amended",
            "blocks-0-change": ConsentVersionChange.EDITORIAL,
            # Textarea round-tripping must preserve the exact historical line endings.
            "privacy_information_content": VALUES["privacy_information_content"].replace(
                "\r\n", "\n"
            ),
        },
    )
    assert _confirm(client, scope, url).status_code == 302
    second = PrivacyPortalVersion.objects.get(version_number=2)
    second_blocks = second.content_snapshot["blocks"]
    assert second_blocks[0]["version_number"] == detached.version_number + 1
    assert second_blocks[0]["purpose_revision"] == first_blocks[0]["purpose_revision"]
    assert second_blocks[0]["applicable_since"] == 1
    assert second_blocks[1] == first_blocks[1]
    assert second.content_snapshot["content"] == first.content_snapshot["content"]
    assert PrivacyPortalVersion.objects.get(pk=first.pk).content_snapshot == first.content_snapshot

    unpublished = append_consent_definition_version(
        actor=actor,
        department=department,
        definition_id=first_def.definition_id,
        change=ConsentVersionChange.SEMANTIC,
        title="Unpublished different purpose",
        markdown_body="Unpublished semantic change",
        accept_label="Accept",
        decline_label="Decline",
        scopes=(DataScope.PHONEBOOK,),
    )
    response = _post(
        client,
        scope,
        {"blocks-0-title": "New edit", "blocks-0-change": ConsentVersionChange.EDITORIAL},
        action="prepare-publish",
    )
    assert response.status_code == 400
    assert (
        "Eine spätere unveröffentlichte Zweckrevision verhindert eine redaktionelle Änderung."
    ).encode() in response.content
    assert PrivacyPortalVersion.objects.count() == 2

    response = _post(
        client,
        scope,
        {
            "blocks-0-scopes": [DataScope.PHONEBOOK],
            "blocks-0-change": ConsentVersionChange.EDITORIAL,
            "blocks-1-scopes": [DataScope.PHONEBOOK],
        },
        action="prepare-publish",
    )
    assert response.status_code == 400
    assert (
        "Eine geänderte Zuordnung von Datenbereichen ist eine inhaltliche Änderung.".encode()
        in response.content
    )
    assert (
        b"Jeder Datenbereich darf nur einem Einwilligungsblock zugeordnet sein." in response.content
    )
    url = _prepare(client, scope, {"blocks-0-scopes": [DataScope.PHONEBOOK]})
    assert _confirm(client, scope, url).status_code == 302
    third_blocks = PrivacyPortalVersion.objects.get(version_number=3).content_snapshot["blocks"]
    assert third_blocks[0]["purpose_revision"] == unpublished.purpose_revision + 1
    assert third_blocks[0]["applicable_since"] == 3
    assert third_blocks[1] == first_blocks[1]
    assert AuditEvent.objects.filter(action="privacy.portal_version_published").count() == 3
    assert (
        AuditEvent.objects.filter(action="privacy.consent_definition_version_created").count() == 6
    )


def test_stale_digest_and_reauthentication_require_fresh_confirmation(client, scope):
    _, department = scope
    url = _prepare(client, scope, VALUES)
    response = _confirm(client, scope, url)
    assert response.status_code == 302 and "reauthenticate" in response.url
    assert not PrivacyPortalVersion.objects.exists()
    original = _payload(scope)
    assert _post(client, scope, {"preamble": "New draft"}, action="save").status_code == 302
    assert client.post(_url(department), {**original, "action": "save"}).status_code == 400
    assert client.get(url).status_code == 409
    _reauth(client)
    assert _confirm(client, scope, url).status_code == 409
    url = _prepare(client, scope)
    assert _confirm(client, scope, url, action="save").status_code == 400
    assert not PrivacyPortalVersion.objects.exists()
    assert _confirm(client, scope, url).status_code == 302


def test_publication_failure_rolls_back_immutable_records_and_audit(client, scope):
    actor, department = scope
    _add(client, scope)
    _prepare(client, scope, {**VALUES, **_block(0, title="New purpose")})
    stored = PrivacyPortalDraft.objects.get()
    original_audit = set(AuditEvent.objects.values_list("pk", flat=True))
    digest = get_builder_draft(actor=actor, department=department).digest
    with (
        patch("apps.privacy.builder._persist", side_effect=RuntimeError("Synthetic failure")),
        pytest.raises(RuntimeError, match="Synthetic failure"),
    ):
        publish_builder_draft(actor=actor, department=department, expected_digest=digest)
    assert not PrivacyPortalVersion.objects.exists()
    assert not ConsentDefinitionVersion.objects.exists()
    assert not ConsentDefinition.objects.exists()
    assert set(AuditEvent.objects.values_list("pk", flat=True)) == original_audit
    assert PrivacyPortalDraft.objects.get().document == stored.document
    assert PrivacyPortalDraft.objects.get().updated_at == stored.updated_at


def test_preview_is_escaped_interactive_and_uses_saved_draft(client, scope):
    _, department = scope
    hostile = '<img src="https://example.invalid/x">\n<script>alert(1)</script>'
    _add(client, scope, {**VALUES, "privacy_information_content": hostile})
    _post(client, scope, _block(0, title="<b>Consent</b>", body=hostile), action="save")
    response = client.get(_url(department, "preview"))
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    assert (
        "Administrationsvorschau – es werden keine Daten übermittelt." in response.content.decode()
    )
    assert b">alex.example@example.invalid</dd>" in response.content
    assert response.content.count(b"member-personal") == 1
    assert response.content.count(b"bg-body-tertiary border rounded-3 p-3 p-md-4") == 3
    assert response.content.count(b'class="form-label') == 4
    assert b'href="#purpose-1"' in response.content
    assert b'fw-bold text-success">Ja</span>' in response.content
    assert b'fw-bold text-danger">Nein</span>' in response.content
    assert b'fw-bold text-warning-emphasis">Antwort fehlt</span>' in response.content
    assert response.content.count(b"form-control-plaintext") == 2
    assert b">Beispielwache (B01)</dd>" in response.content
    assert b"id_station" not in response.content
    assert b"<p>Welcome.<br>Please read.</p>" in response.content
    assert b"<p>Second paragraph.</p>" in response.content
    assert b"&lt;img" in response.content and b"&lt;script&gt;" in response.content
    assert b"<img src=" not in response.content and b"<script>alert(1)" not in response.content
    assert b"&lt;b&gt;Consent&lt;/b&gt;" in response.content
    assert b"alex.example@example.invalid" in response.content
    markup = Markup(response)
    assert not markup.find("button", name="edit_name")
    for name in ("Alex", "Example"):
        assert "readonly" in markup.find("input", value=name)[0]
    radios = markup.find("input", type="radio")
    assert len(radios) == 2 and all(
        "checked" not in radio and "disabled" not in radio and radio["x-model"] == "a1"
        for radio in radios
    )
    assert all(markup.find("label", **{"for": radio["id"]}) for radio in radios)
    assert not markup.find("form", method="post", id="portal-builder-form")
    assert "disabled" in markup.find("button", id="preview-submit")[0]
    assert not markup.find("input", name="presentation")
    assert markup.find("progress")[0]["max"] == "1"
    assert b"csp.min.js" not in response.content
    assert client.post(_url(department, "preview"), {"answer": "GRANTED"}).status_code == 405
    assert not PrivacySubject.objects.exists()
    assert not PrivacyDeclaration.objects.exists()


def test_history_downloads_and_tenant_boundaries(client, scope):
    actor, department = scope
    other_actor, other = _tenant("TWO")
    _add(client, scope)
    source = "\n\nExact **text** \r\n<script>plain</script>\n"
    url = _prepare(client, scope, {**VALUES, **_block(0, title="Evidence", body=source)})
    _reauth(client)
    assert _confirm(client, scope, url).status_code == 302
    first = PrivacyPortalVersion.objects.get()
    first_definition = ConsentDefinitionVersion.objects.get()
    immutable_url = _url(department, "version", first.id)
    draft_block = PrivacyPortalDraft.objects.get().document["blocks"][0]
    assert _post(client, scope, remove_block=draft_block["block_id"]).status_code == 302
    url = _prepare(client, scope, {"preamble": "New form"})
    assert _confirm(client, scope, url).status_code == 302
    assert b"Historisch" in client.get(_url(department)).content

    detail = client.get(immutable_url)
    assert detail.status_code == 200 and b"&lt;script&gt;plain&lt;/script&gt;" in detail.content
    assert b"New form" not in detail.content
    assert first.content_digest.encode() in detail.content
    text_download = client.get(immutable_url + "?download=txt")
    json_download = client.get(immutable_url + "?download=json")
    for download in (text_download, json_download):
        assert download.status_code == 200
        assert download.headers["Content-Disposition"].startswith("attachment; ")
        assert download.headers["X-Content-Type-Options"] == "nosniff"
        assert "no-store" in download.headers["Cache-Control"]
    assert source.encode() in text_download.content
    assert first.content_digest.encode() in text_download.content
    assert json.loads(json_download.content) == first.content_snapshot
    assert hashlib.sha256(json_download.content).hexdigest() == first.content_digest
    assert not json_download.content.endswith(b"\n")
    assert json_download.headers["Content-Digest"].startswith("sha-256=:")
    with pytest.raises(IntegrityError), transaction.atomic():
        PrivacyPortalDraft.objects.create(
            department=other, updated_by=other_actor, base_version=first, document={}
        )
    with pytest.raises(ValidationError, match="immutable"):
        first.save()
    with pytest.raises(ValidationError, match="immutable"):
        first_definition.save()

    client.force_login(other_actor)
    assert client.get(immutable_url + "?download=json").status_code == 404
    assert client.get(_url(other, "version", first.id)).status_code == 404
    assert client.get(_url(department, "preview")).status_code == 404
    assert client.post(_url(department), {}).status_code == 404
    assert client.post(url, {}).status_code == 404
    with pytest.raises(PermissionDenied):
        get_portal_publication(actor=other_actor, department=department, version_id=first.id)
    with pytest.raises(PermissionDenied):
        list_portal_publications(actor=other_actor, department=department)
    with pytest.raises(PermissionDenied):
        publish_builder_draft(actor=other_actor, department=department, expected_digest="")
    assert list_portal_publications(actor=other_actor, department=other).count() == 0
    assert list_portal_publications(actor=actor, department=department).count() == 2


def test_obsolete_contact_is_dropped_from_authoring_but_not_immutable_json(client, scope):
    actor, department = scope
    assert (
        _post(
            client, scope, {**VALUES, "privacy_contact": "obsolete input"}, action="save"
        ).status_code
        == 400
    )
    url = _prepare(client, scope, VALUES)
    _reauth(client)
    assert _confirm(client, scope, url).status_code == 302
    first = PrivacyPortalVersion.objects.get()
    assert "privacy_contact" not in first.content_snapshot["content"]

    retired_value = "separately-authored-contact@example.test"
    old_content = {**first.content_snapshot["content"], "privacy_contact": retired_value}
    old = PrivacyPortalVersion(
        department=department, published_by=actor, published_at=timezone.now(), version_number=2
    )
    old.content_snapshot = {
        **first.content_snapshot,
        **_portal_identity(old),
        "content": old_content,
    }
    old.content_snapshot.pop("information_revision")
    old.content_digest = _digest(old.content_snapshot)
    old.save()
    draft = PrivacyPortalDraft.objects.get(pk=department.id)
    draft.document.pop("information_change")
    draft.document["content"] = old_content
    draft.base_version = old
    draft.save(update_fields=["document", "base_version"])

    for path in (
        _url(department),
        _url(department, "preview"),
        _url(department, "version", old.id),
    ):
        page = client.get(path)
        assert page.status_code == 200 and retired_value.encode() not in page.content
        assert b"Datenschutzkontakt" not in page.content and b"privacy_contact" not in page.content
    history = _url(department, "version", old.id)
    assert retired_value.encode() not in client.get(history + "?download=txt").content
    exact = client.get(history + "?download=json")
    assert hashlib.sha256(exact.content).hexdigest() == old.content_digest
    assert json.loads(exact.content)["content"] == old_content

    url = _prepare(client, scope)
    draft.refresh_from_db()
    assert "privacy_contact" not in draft.document["content"]
    assert _confirm(client, scope, url).status_code == 302
    latest = PrivacyPortalVersion.objects.get(version_number=3)
    assert latest.content_snapshot["content"] == first.content_snapshot["content"]
    old.refresh_from_db()
    assert old.content_snapshot["content"] == old_content


def test_portal_history_is_paginated_and_stale_base_can_be_replaced(client, scope):
    actor, department = scope
    _prepare(client, scope, VALUES)
    old = get_builder_draft(actor=actor, department=department)
    for version in range(1, 12):
        publish_privacy_portal_version(
            actor=actor,
            department=department,
            content=replace(old.content, title=f"Independent version {version}"),
            definition_version_ids=(),
        )
    page = client.get(_url(department))
    assert page.status_code == 200
    assert len(page.context["page"]) == 10
    assert page.context["page"][0].version_number == 11
    assert client.get(_url(department) + "?page=2").context["page"][0].version_number == 1
    assert "Entwurf prüfen".encode() in page.content
    assert _post(client, scope, action="save").status_code == 400
    assert _post(client, scope, action="replace-stale").status_code == 302
    draft = get_builder_draft(actor=actor, department=department)
    assert draft.content.title == "Independent version 11" and not draft.stale_base
    assert draft.base is not None and draft.base.version_number == 11


def test_csrf_required_for_draft_and_confirmation(scope):
    actor, department = scope
    browser = Client(enforce_csrf_checks=True)
    browser.force_login(actor)
    assert browser.get(_url(department)).status_code == 200
    token = browser.cookies["csrftoken"].value
    payload = {**_payload(scope), **VALUES, "action": "prepare-publish"}
    assert browser.post(_url(department), payload).status_code == 403
    prepared = browser.post(_url(department), {**payload, "csrfmiddlewaretoken": token})
    assert prepared.status_code == 302
    _reauth(browser)
    assert _confirm(browser, scope, prepared.headers["Location"]).status_code == 403
    assert (
        _confirm(
            browser, scope, prepared.headers["Location"], csrfmiddlewaretoken=token
        ).status_code
        == 302
    )


def test_non_department_roles_and_persisted_inactive_accounts_are_denied(client, scope):
    actor, department = scope
    station = Station.objects.create(
        department=department, name="Synthetic station", short_code="STA"
    )
    station_admin = User.objects.create_user("station-builder@example.test", "Station admin")
    StationAdminAssignment.objects.create(user=station_admin, station=station, created_by=actor)
    system_admin = User.objects.create_user("system-builder@example.test", "System admin")
    SystemRole.objects.create(user=system_admin)
    draft = get_builder_draft(actor=actor, department=department)
    for user in (station_admin, system_admin):
        client.force_login(user)
        assert client.get(_url(department)).status_code == 403
        assert client.get(_url(department, "preview")).status_code == 403
        assert client.post(_url(department, "publish"), {}).status_code == 403
        assert client.post(_url(department, "section", "information"), {}).status_code == 403
        assert b"Portal-Konfiguration" not in client.get(reverse("dashboard")).content
    client.logout()
    assert client.get(_url(department)).status_code == 302
    with pytest.raises(PermissionDenied):
        get_builder_draft(actor=AnonymousUser(), department=department)
    User.objects.filter(pk=actor.pk).update(is_active=False)
    with pytest.raises(PermissionDenied):
        save_builder_draft(
            actor=actor,
            department=department,
            expected_digest=draft.digest,
            content=draft.content,
            blocks=draft.blocks,
        )
    client.force_login(actor)
    assert client.get(_url(department)).status_code == 302
    assert not PrivacyPortalDraft.objects.exists()


def test_legacy_draft_requires_review_and_plain_text_transfer(client, scope):
    assert _post(client, scope, VALUES, action="save").status_code == 302
    draft = PrivacyPortalDraft.objects.get()
    draft.document["content"]["controller"] = "Ältere Stelle"
    draft.save()
    assert "Ältere Stelle" in client.get(_url(scope[1])).content.decode()
    assert _post(client, scope, action="save").status_code == 400
    draft.refresh_from_db()
    assert draft.document["content"]["controller"] == "Ältere Stelle"
    text = "Ältere Stelle\n\n**Kontakt** <script>test</script>"
    assert (
        _post(client, scope, {"privacy_information_content": text}, action="save").status_code
        == 302
    )
    preview = client.get(_url(scope[1], "preview")).content.decode()
    assert "Verantwortliche Stelle" not in preview
    assert "**Kontakt** &lt;script&gt;test&lt;/script&gt;" in preview
    draft.refresh_from_db()
    assert draft.document["content"]["controller"] == ""
    assert draft.document["content"]["privacy_information_content"] == text


@pytest.mark.parametrize(
    "action", [{"action": "save"}, {"action": "prepare-publish"}, {"add_block": ""}]
)
def test_legacy_transfer_is_explicit_and_digest_bound(client, scope, action):
    actor, department = scope
    assert _post(client, scope, VALUES, action="save").status_code == 302
    draft = PrivacyPortalDraft.objects.get()
    draft.document["content"]["controller"] = "Alte Stelle"
    draft.save()
    old = _payload(scope)
    for field, value in (
        ("title", "Neuer Titel"),
        ("privacy_information_content", VALUES["privacy_information_content"] + "!"),
    ):
        response = _post(client, scope, {field: value}, **action)
        assert response.status_code == 400
        assert b'name="controller_transferred"' in response.content
        assert response.context["draft_form"][field].value() == value
        assert PrivacyPortalDraft.objects.get().document == draft.document
    draft.document["content"]["controller"] = "Neue Stelle"
    draft.save()
    transfer = {
        "privacy_information_content": "Zuständig ist die neue Organisation.",
        "controller_transferred": "on",
    }
    assert client.post(_url(department), {**old, **transfer, **action}).status_code == 400
    assert PrivacyPortalDraft.objects.get().document == draft.document
    assert _post(client, scope, transfer, **action).status_code == 302
    current = get_builder_draft(actor=actor, department=department)
    assert current.content.controller == ""
    assert current.content.privacy_information_content == transfer["privacy_information_content"]
    assert "controller_transferred" not in builder_forms(current)[0].fields
    assert _post(client, scope, {"title": "Weitere Änderung"}, action="save").status_code == 302


def test_stale_replacement_keeps_pending_transfer_and_accepts_browser_lines(client, scope):
    actor, department = scope
    _prepare(client, scope, VALUES)
    original = get_builder_draft(actor=actor, department=department)
    row = PrivacyPortalDraft.objects.get()
    row.document["content"]["controller"] = "Stelle\r\nAnschrift"
    row.save()
    publication = publish_privacy_portal_version(
        actor=actor, department=department, content=original.content, definition_version_ids=()
    )
    assert _post(client, scope, action="replace-stale").status_code == 302
    assert _post(client, scope, action="save").status_code == 400
    text = "Kontakt\nStelle\nAnschrift"
    assert (
        _post(client, scope, {"privacy_information_content": text}, action="save").status_code
        == 302
    )
    row.refresh_from_db()
    assert row.document["content"]["privacy_information_content"] == text
    assert row.document["content"]["controller"] == ""
    assert PrivacyPortalVersion.objects.get().content_digest == publication.content_digest


@pytest.mark.parametrize("template", ["invitation_email", "confirmation_email"])
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("subject", "A\rB"),
        ("subject", "A\nB"),
        ("markdown_body", "https://external.test/"),
        ("markdown_body", "  "),
    ],
)
def test_invalid_mail_stays_draft_without_publication_side_effects(
    client, scope, template, key, value
):
    actor, department = scope
    field = f"{template}_{key}"
    _add(client, scope, VALUES)
    edits = {field: value, **_block(0, title="Beispiel", scopes=[DataScope.PERSONNEL])}
    response = _post(client, scope, edits, action="prepare-publish")
    assert response.status_code == 400
    form = response.context["draft_form"]
    assert form[field].errors and form[field].value() == value
    assert _post(client, scope, edits, action="save").status_code == 302
    draft = get_builder_draft(actor=actor, department=department)
    with pytest.raises(ValidationError) as error:
        publish_builder_draft(actor=actor, department=department, expected_digest=draft.digest)
    assert field in error.value.message_dict
    assert not ConsentDefinition.objects.exists()
    assert not ConsentDefinitionVersion.objects.exists()
    assert not PrivacyPortalVersion.objects.exists()


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        42,
        "",
        "  ",
        "www.example.test",
        "WwW.example.test",
        "custom+scheme://external.test",
        "/reports/access/example/",
        "/privacy/example/access/example/",
        "%2Freports%2Faccess%2Fexample%2F",
        "https%3A%2F%2Fexternal.test",
    ],
)
def test_template_validation_without_queries(invalid, django_assert_num_queries):
    url = "https://portal.test/privacy/example/"
    with django_assert_num_queries(0):
        assert not email_template_errors("Betreff", url + ".", url)
        assert "subject" in email_template_errors(invalid, "Text", url)
        assert "markdown_body" in email_template_errors("Betreff", invalid, url)
        assert not email_template_errors("a" * 255, "a" * 50000, url)
        assert "subject" in email_template_errors("a" * 256, "Text", url)
        assert "markdown_body" in email_template_errors("Betreff", "a" * 50001, url)


@pytest.mark.parametrize("combined", [False, True])
def test_preview_scope_interactions_without_publication(client, scope, combined):
    actor, department = scope
    _add(client, scope, VALUES)
    if combined:
        values = _block(0, title="Beides", scopes=(DataScope.PERSONNEL, DataScope.REPORT_RECIPIENT))
    else:
        _add(client, scope, _block(0, title="Berichte", scopes=(DataScope.REPORT_RECIPIENT,)))
        values = _block(1, title="Personal", scopes=(DataScope.PERSONNEL,))
    assert _post(client, scope, values, action="save").status_code == 302
    before = get_builder_draft(actor=actor, department=department).digest
    events = AuditEvent.objects.count()
    response = client.get(_url(department, "preview"))
    markup = Markup(response)
    grant = markup.find("input", type="radio")[0]
    if combined:
        assert "x-bind:disabled" not in grant
    else:
        assert grant["x-bind:disabled"] == "a2 != 'GRANTED'"
    assert markup.find("progress")[0]["max"] == ("1" if combined else "2")
    assert b"declaration-errors" not in response.content
    assert not markup.find("input", name="presentation")
    assert get_builder_draft(actor=actor, department=department).digest == before
    assert AuditEvent.objects.count() == events
    assert not ConsentEvent.objects.exists() and not PrivacyPortalVersion.objects.exists()


def test_automatic_information_builder(client, scope):
    actor, department = scope
    _reauth(client)
    assert not Markup(client.get(_url(department))).find(
        "input", name="privacy_information_version"
    )
    assert (
        _post(client, scope, {"privacy_information_version": "99.9"}, action="save").status_code
        == 400
    )
    assert _confirm(client, scope, _prepare(client, scope, VALUES)).status_code == 302
    first = PrivacyPortalVersion.objects.get()
    assert first.content_snapshot["content"]["privacy_information_version"] == "1.0"
    assert first.content_snapshot["information_revision"]["change"] == "INITIAL"
    changes = {"privacy_information_content": " New text.\n"}
    invalid = _post(client, scope, changes, action="prepare-publish")
    assert invalid.status_code == 400
    assert invalid.context["draft_form"]["information_change"].errors
    assert len(Markup(invalid).find("input", name="information_change")) == 2
    assert _post(client, scope, changes, action="save").status_code == 302
    assert "Art der Änderung" in client.get(_url(department, "preview")).content.decode()
    fields = {"information_text_digest": _digest(" New text.\n"), "information_change": "EDITORIAL"}
    assert (
        _post(client, scope, {**fields, "information_change": "UNKNOWN"}, action="save").status_code
        == 400
    )
    for _ in range(2):
        assert _post(client, scope, fields, action="save").status_code == 302
        preview = client.get(_url(department, "preview"))
        assert preview.context["content"].privacy_information_version == "1.1"
        assert PrivacyPortalVersion.objects.count() == 1
    assert (
        _post(
            client, scope, {**fields, "privacy_information_content": "New text.\n"}, action="save"
        ).status_code
        == 302
    )
    assert not get_builder_draft(actor=actor, department=department).information_change
    assert _post(client, scope, VALUES, action="save").status_code == 302
    assert get_builder_draft(actor=actor, department=department).matches_publication
    url = _prepare(client, scope, {**changes, **fields})
    assert _confirm(client, scope, url).status_code == 302
    assert _confirm(client, scope, url).status_code == 409
    draft = get_builder_draft(actor=actor, department=department)
    assert draft.matches_publication and not draft.information_change
    assert draft.content.privacy_information_version == "1.1"
    assert _post(client, scope, action="prepare-publish").status_code == 400


@pytest.mark.parametrize(
    ("label", "editorial", "semantic"),
    [
        ("Stand 2026-01", "1.1", "2.0"),
        ("3.14", "3.15", "4.0"),
        ("0.8", "0.9", "1.0"),
        ("01.02", "1.1", "2.0"),
    ],
)
def test_legacy_information_transition(
    client, scope, label, editorial, semantic, django_assert_num_queries
):
    from dataclasses import asdict

    from apps.privacy.portal_versions import information_revision, verify_publication
    from apps.privacy.tests.test_consent_engine import CONTENT

    actor, department = scope
    content = replace(CONTENT, privacy_information_version=label)
    old = PrivacyPortalVersion(
        department=department, published_by=actor, published_at=timezone.now(), version_number=1
    )
    old.content_snapshot = {**_portal_identity(old), "content": asdict(content), "blocks": []}
    digest = old.content_digest = _digest(old.content_snapshot)
    old.save()
    verify_publication(old)
    carried = publish_privacy_portal_version(
        actor=actor,
        department=department,
        content=replace(content, title="Unrelated", privacy_information_version="fake"),
        definition_version_ids=(),
    )
    verify_publication(carried)
    assert carried.content_snapshot["content"]["privacy_information_version"] == label
    with django_assert_num_queries(0):
        for base in (old, carried):
            for change, expected in [("EDITORIAL", editorial), ("SEMANTIC", semantic)]:
                revision = information_revision(base, "Changed", change)
                assert revision and revision.display == expected and revision.from_legacy
    transitioned = publish_privacy_portal_version(
        actor=actor,
        department=department,
        content=replace(content, privacy_information_content="Changed"),
        definition_version_ids=(),
        information_change="EDITORIAL",
    )
    verify_publication(transitioned)
    assert transitioned.content_snapshot["information_revision"]["from_legacy"] is True
    assert transitioned.content_snapshot["content"]["privacy_information_version"] == editorial
    versions = list_portal_publications(actor=actor, department=department)
    with django_assert_num_queries(1):
        assert [getattr(row, "information_version", None) for row in versions] == [
            editorial,
            label,
            label,
        ]
    history = client.get(_url(department))
    assert (
        b"Formularversion" in history.content
        and b"Version der Datenschutzinformationen" in history.content
    )
    assert [(row.version_number, row.information_version) for row in history.context["page"]] == [
        (3, editorial),
        (2, label),
        (1, label),
    ]
    old.refresh_from_db()
    assert old.content_digest == digest == _digest(old.content_snapshot)


def test_information_sequence_and_verification(scope):
    from apps.privacy.portal_versions import verify_publication
    from apps.privacy.tests.test_consent_engine import CONTENT

    def publish(tenant, content, classification=""):
        return publish_privacy_portal_version(
            actor=tenant[0],
            department=tenant[1],
            content=content,
            definition_version_ids=(),
            information_change=classification,
        )

    publish(scope, CONTENT)
    for invalid in ("", "unknown"):
        with pytest.raises(ValidationError):
            publish(scope, replace(CONTENT, privacy_information_content="Changed"), invalid)
    for index, (change, expected) in enumerate(
        [
            ("EDITORIAL", "1.1"),
            ("EDITORIAL", "1.2"),
            ("SEMANTIC", "2.0"),
            ("EDITORIAL", "2.1"),
            ("SEMANTIC", "3.0"),
            ("SEMANTIC", "4.0"),
        ]
    ):
        content = replace(CONTENT, privacy_information_content=f"Text {index % 2}")
        portal = publish(scope, content, change)
        assert portal.version_number == index + 2
        assert portal.content_snapshot["content"]["privacy_information_version"] == expected
        assert portal.content_snapshot["information_revision"]["change"] == change
        verify_publication(portal)
    carried = publish(
        scope,
        replace(
            content,
            invitation_email=replace(content.invitation_email, subject="Invitation revised"),
        ),
        "SEMANTIC",
    )
    assert carried.content_snapshot["information_revision"]["change"] == "UNCHANGED"
    assert carried.content_snapshot["content"]["privacy_information_version"] == "4.0"
    assert (
        publish(_tenant("TWO"), content).content_snapshot["content"]["privacy_information_version"]
        == "1.0"
    )
    carried.content_snapshot["content"]["privacy_information_version"] = "99.9"
    carried.content_digest = _digest(carried.content_snapshot)
    with pytest.raises(ValidationError):
        verify_publication(carried)
    carried.content_snapshot["content"]["privacy_information_version"] = "4.0"
    snapshot = carried.content_snapshot.copy()
    for bad in (
        None,
        {},
        {"major": True},
        {"minor": False},
        {"change": "SEMANTIC"},
        {"previous": "3.0"},
        {"from_legacy": 1},
    ):
        if bad is None:
            carried.content_snapshot.pop("information_revision")
        else:
            carried.content_snapshot["information_revision"] = (
                {**snapshot["information_revision"], **bad} if bad else {}
            )
        carried.content_digest = _digest(carried.content_snapshot)
        with pytest.raises(ValidationError):
            verify_publication(carried)


@pytest.mark.django_db(transaction=True)
def test_concurrent_information_publication_consumes_one_revision(client, scope):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections

    actor, department = scope
    _reauth(client)
    assert _confirm(client, scope, _prepare(client, scope, VALUES)).status_code == 302
    _prepare(
        client,
        scope,
        {
            "privacy_information_content": "Revised",
            "information_change": "SEMANTIC",
            "information_text_digest": _digest("Revised"),
        },
    )
    digest = get_builder_draft(actor=actor, department=department).digest
    start = Barrier(2)

    def publish():
        try:
            start.wait(timeout=10)
            return publish_builder_draft(actor=actor, department=department, expected_digest=digest)
        except ValidationError as error:
            assert "geändert" in str(error)
            return None
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(publish) for _ in range(2)]
        results = [future.result() for future in futures]
    assert results.count(None) == 1
    assert PrivacyPortalVersion.objects.count() == 2
    latest = PrivacyPortalVersion.objects.get(version_number=2)
    assert latest.content_snapshot["content"]["privacy_information_version"] == "2.0"


def test_information_section_projection_and_continued_edit(client, scope):
    actor, department = scope
    _reauth(client)
    url = _url(department, "section", "information")
    name = "privacy_information_content"
    assert (
        client.post(
            url, {"expected_digest": _payload(scope)["expected_digest"], name: "first"}
        ).status_code
        == 409
    )
    assert _confirm(client, scope, _prepare(client, scope, VALUES)).status_code == 302
    page = Markup(client.get(_url(department)))
    preview = client.get(_url(department, "preview"))
    assert b"Aktuelle Formularversion <strong>1</strong>" in preview.content
    section = page.find("div", id="edit-information")[0]
    assert section["hx-post"] == url and "delay:400ms" in section["hx-trigger"]
    assert section["hx-sync"] == "this:replace"
    assert set(section["hx-params"].split(",")) == {
        "expected_digest",
        "csrfmiddlewaretoken",
        name,
        "information_change",
    }
    assert not page.find("input", name="information_change")
    original = _payload(scope)
    digest = {"expected_digest": original["expected_digest"]}
    events = AuditEvent.objects.count()

    def compare(text, choice=""):
        response = client.post(url, {**digest, name: text, "information_change": choice})
        assert response.status_code == 200 and "no-store" in response.headers["Cache-Control"]
        assert not Markup(response).find("textarea")
        return response

    for choice, version in (("EDITORIAL", "1.1"), ("SEMANTIC", "2.0")):
        result = compare("New", choice)
        assert result.context["revision"].display == version
        assert "checked" in Markup(result).find("input", value=choice)[0]
        reverted = compare(VALUES[name].replace("\r\n", "\n"), choice)
        assert not Markup(reverted).find("input")
        assert (
            b"Aktuelle Version der Datenschutzinformationen <strong>1.0</strong>"
            in reverted.content
        )
        pending = compare("Changed again")
        assert pending.context["revision"] is None
        radios = Markup(pending).find("input", name="information_change")
        assert len(radios) == 2 and all("checked" not in tag for tag in radios)
    reset = client.post(url, {**digest, "reset": "1"})
    assert VALUES[name].encode() in reset.content
    assert not Markup(reset).find("input", name="information_change")
    assert not Markup(reset).find("input", name="title")
    assert _payload(scope) == original and AuditEvent.objects.count() == events
    token = Markup(result).find("input", name="information_text_digest")[0]["value"]
    fields = {
        name: "Further edit",
        "information_change": "SEMANTIC",
        "information_text_digest": token,
        "title": "Other edit",
    }
    assert (
        _post(
            client, scope, {**fields, "information_text_digest": token + "x"}, action="save"
        ).status_code
        == 400
    )
    assert _post(client, scope, fields, action="save").status_code == 302
    draft = get_builder_draft(actor=actor, department=department)
    assert (
        draft.content.title == "Other edit" and draft.content.privacy_information_version == "2.0"
    )
    assert "checked" in Markup(client.get(_url(department))).find("input", value="SEMANTIC")[0]
    assert client.post(url, {**digest, "reset": "1"}).status_code == 409
    reopened = Markup(client.get(_url(department)))
    renewed = reopened.find("input", name="information_text_digest")[0]["value"]
    assert _prepare(client, scope, {"information_text_digest": renewed})
    assert PrivacyPortalVersion.objects.count() == 1
    assert client.get(url).status_code == 405
    browser = Client(enforce_csrf_checks=True)
    browser.force_login(actor)
    assert browser.post(url, digest).status_code == 403
    other, tenant = _tenant("OTHER")
    assert client.post(_url(tenant, "section", "information"), digest).status_code == 404
    client.force_login(other)
    assert client.post(url, digest).status_code == 404


def test_block_section_comparison_and_reset(client, scope):
    _, department = scope
    _reauth(client)
    _add(client, scope)
    assert not Markup(client.get(_url(department))).find("input", name="blocks-0-change")
    fields = _block(0, title="Original", body="A\r\nB", scopes=(DataScope.PERSONNEL,))
    assert _confirm(client, scope, _prepare(client, scope, {**VALUES, **fields})).status_code == 302
    url = _url(department, "section", "blocks-0")
    original = _payload(scope)
    events = AuditEvent.objects.count()
    data = {
        k: v for k, v in original.items() if k.startswith("blocks-0-") or k == "expected_digest"
    }
    page = Markup(client.get(_url(department)))
    assert not page.find("input", name="blocks-0-change")
    assert page.find("div", id="edit-blocks-0")[0]["hx-target"] == "#projection-blocks-0"
    assert page.find("button", **{"hx-target": "#edit-blocks-0"})[0]["hx-swap"] == "outerHTML"

    def project(**changes):
        response = client.post(url, {**data, **{"blocks-0-" + k: v for k, v in changes.items()}})
        assert response.status_code == 200
        return response

    assert not Markup(project(markdown_body="A\nB", change="EDITORIAL")).find("input")
    for field in ("title", "markdown_body", "accept_label", "decline_label"):
        response = project(**{field: "Changed"})
        assert len(Markup(response).find("input", name="blocks-0-change")) == 2
        assert not Markup(response).find("textarea")
    forced = project(scopes=[], change="EDITORIAL")
    assert not Markup(forced).find("input") and b"Datenbereiche" in forced.content
    assert all("checked" not in item for item in Markup(project(title="Changed")).find("input"))
    assert not Markup(project()).find("input")
    assert client.post(url, {**data, "blocks-0-block_id": str(uuid4())}).status_code == 400
    assert client.post(url, {**data, "blocks-0-change": "INVALID"}).status_code == 400
    reset = client.post(url, {**data, "reset": "1", "blocks-0-title": "Forged"})
    markup = Markup(reset)
    assert markup.find("input", name="blocks-0-title")[0]["value"] == "Original"
    assert (
        markup.find("input", name="blocks-0-accept_label")[0]["value"]
        == data["blocks-0-accept_label"]
    )
    assert "checked" in markup.find("input", value="PERSONNEL")[0]
    assert not markup.find("input", name="blocks-0-change")
    assert not markup.find("textarea", name="privacy_information_content")
    assert original == _payload(scope) and AuditEvent.objects.count() == events
    assert (
        _post(
            client, scope, {"blocks-0-scopes": [], "blocks-0-change": "SEMANTIC"}, action="save"
        ).status_code
        == 302
    )
    assert not _payload(scope)["blocks-0-change"]
    # Native HTML omits hidden classifications and unchecked radios.
    payload = _payload(scope)
    del payload["blocks-0-change"], payload["information_change"]
    payload.update(fields)
    payload["blocks-0-title"] = "Text only"
    payload["action"] = "prepare-publish"
    invalid = client.post(_url(department), payload)
    assert invalid.status_code == 400
    assert len(Markup(invalid).find("input", name="blocks-0-change")) == 2
    assert (
        _post(client, scope, {**fields, "blocks-0-change": "EDITORIAL"}, action="save").status_code
        == 302
    )
    assert not _payload(scope)["blocks-0-change"]
