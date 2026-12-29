# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields, replace
from typing import Any, Literal
from uuid import UUID, uuid4

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import QuerySet
from django.db.models.fields.json import KT

from apps.accounts.models import User
from apps.audit.services import record_event
from apps.authorization.services import require_department_admin
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department
from apps.privacy.models import ConsentDefinitionVersion, PrivacyPortalDraft, PrivacyPortalVersion
from apps.privacy.portal_versions import (
    CLASSIFY,
    PortalBlock,
    PortalContent,
    PortalEmailTemplate,
    _digest,
    _latest_portal_versions,
    _normalize_lines,
    _verified_blocks,
    information_revision,
    publication_email_errors,
    publish_privacy_portal_version,
    validate_report_scope_assignment,
    verified_portal_snapshot,
)
from apps.privacy.services import _lock_department_admin, append_consent_definition_version
from apps.privacy.types import ConsentVersionChange, DataScope
from apps.privacy.validators import MAX_TEXT, normalize_consent_scopes

MAX_BLOCKS = 24
DRAFT_FORMAT = "firedash-privacy-portal-draft-v1"
StructureAction = Literal["add_block", "move_up", "move_down", "remove_block"]


@dataclass(frozen=True)
class DraftBlock:
    block_id: str
    title: str = ""
    markdown_body: str = ""
    accept_label: str = "Ich willige ein."
    decline_label: str = "Ich lehne ab."
    scopes: tuple[DataScope, ...] = ()
    change: str = ""
    definition_id: str | None = None

    def authored_content(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "markdown_body": self.markdown_body,
            "accept_label": self.accept_label,
            "decline_label": self.decline_label,
            "scopes": list(self.scopes),
        }

    def against(self, prior: Mapping[str, Any] | None) -> "DraftBlock":
        """Restore exact published line endings and discard obsolete choices."""
        if prior is None:
            return replace(self, change="")
        authored: dict[str, Any] = {
            name: _original(getattr(self, name), prior[name])
            for name in ("title", "markdown_body", "accept_label", "decline_label")
        }
        block = replace(self, **authored)
        return replace(block, change="") if block.matches(prior) else block

    def forced(self, prior: Mapping[str, Any] | None) -> bool:
        return prior is not None and list(self.scopes) != prior["scopes"]

    def matches(self, published: Mapping[str, object]) -> bool:
        return all(published[field] == value for field, value in self.authored_content().items())


@dataclass(frozen=True)
class BuilderDraft:
    department_id: UUID
    content: PortalContent
    blocks: tuple[DraftBlock, ...]
    base: PrivacyPortalVersion | None
    latest: PrivacyPortalVersion | None
    saved: PrivacyPortalDraft | None
    information_change: str = ""

    @property
    def stale_base(self) -> bool:
        return getattr(self.base, "id", None) != getattr(self.latest, "id", None)

    @property
    def matches_publication(self) -> bool:
        if not self.saved or not self.base or self.stale_base:
            return False
        snapshot = self.base.content_snapshot
        published = snapshot["blocks"]
        return (
            snapshot["content"] == asdict(self.content)
            and len(self.blocks) == len(published)
            and all(
                block.definition_id == past["definition_id"] and block.matches(past)
                for block, past in zip(self.blocks, published, strict=True)
            )
        )

    @property
    def digest(self) -> str:
        return _digest(
            {
                "department_id": str(self.department_id),
                "base": str(self.base.id) if self.base else None,
                "latest": str(self.latest.id) if self.latest else None,
                "updated_at": self.saved.updated_at.isoformat() if self.saved else None,
                "draft": _document(self.content, self.blocks, self.information_change),
            }
        )


def _document(
    content: PortalContent, blocks: tuple[DraftBlock, ...], change: str
) -> dict[str, Any]:
    return {
        "format": DRAFT_FORMAT,
        "information_change": change,
        "content": asdict(content),
        "blocks": [
            {
                **block.authored_content(),
                "block_id": block.block_id,
                "definition_id": block.definition_id,
                "change": block.change,
            }
            for block in blocks
        ],
    }


def _content(data: dict[str, Any]) -> PortalContent:
    return PortalContent(
        **{
            **{field.name: data[field.name] for field in fields(PortalContent)},
            "invitation_email": PortalEmailTemplate(**data["invitation_email"]),
            "confirmation_email": PortalEmailTemplate(**data["confirmation_email"]),
        }
    )


def _initial(
    department_id: UUID,
    latest: PrivacyPortalVersion | None,
    saved: PrivacyPortalDraft | None = None,
) -> BuilderDraft:
    if latest is None:
        blank = PortalEmailTemplate("", "")
        return BuilderDraft(
            department_id,
            PortalContent("", "", "", "", "", "", blank, blank),
            (),
            None,
            None,
            saved,
        )
    snapshot = verified_portal_snapshot(latest)
    blocks = tuple(
        DraftBlock(
            block_id=block["definition_id"],
            definition_id=block["definition_id"],
            title=block["title"],
            markdown_body=block["markdown_body"],
            accept_label=block["accept_label"],
            decline_label=block["decline_label"],
            scopes=tuple(normalize_consent_scopes(block["scopes"])),
        )
        for block in snapshot["blocks"]
    )
    return BuilderDraft(department_id, _content(snapshot["content"]), blocks, latest, latest, saved)


def _with_information(draft: BuilderDraft, change: str) -> BuilderDraft:
    text = draft.content.privacy_information_content
    revision = information_revision(draft.base, text, change)
    if revision and revision.change == "UNCHANGED" and draft.base:
        text = draft.base.content_snapshot["content"]["privacy_information_content"]
    return replace(
        draft,
        content=replace(
            draft.content,
            privacy_information_content=text,
            privacy_information_version=revision.display if revision else "",
        ),
        information_change=change
        if revision and revision.change in ConsentVersionChange.values
        else "",
    )


def _read(department: Department) -> BuilderDraft:
    saved = (
        PrivacyPortalDraft.objects.select_related("base_version")
        .filter(department=department)
        .first()
    )
    latest = _latest_portal_versions(department.id).first()
    if saved is None:
        return _initial(department.id, latest)
    doc = saved.document
    if doc.get("format") != DRAFT_FORMAT:
        raise ValidationError("Ungültiges Entwurfsformat.")
    blocks = tuple(
        DraftBlock(**{**block, "scopes": tuple(normalize_consent_scopes(block["scopes"]))})
        for block in doc["blocks"]
    )
    if latest and saved.base_version_id != latest.id:
        verified_portal_snapshot(latest)
    if saved.base_version and saved.base_version.department_id != department.id:
        raise ValidationError("Ungültige Entwurfsbasis.")
    draft = BuilderDraft(
        department.id, _content(doc["content"]), blocks, saved.base_version, latest, saved
    )
    return _with_information(draft, doc.get("information_change", ""))


def get_builder_draft(*, actor: User | AnonymousUser, department: Department) -> BuilderDraft:
    require_department_admin(actor, department)
    return _read(department)


def list_portal_publications(
    *, actor: User, department: Department
) -> QuerySet[PrivacyPortalVersion]:
    require_department_admin(actor, department)
    return (
        _latest_portal_versions(department.id)
        .select_related("published_by")
        .annotate(information_version=KT("content_snapshot__content__privacy_information_version"))
        .defer("content_snapshot")
    )


def get_portal_publication(
    *, actor: User, department: Department, version_id: UUID
) -> PrivacyPortalVersion | None:
    require_department_admin(actor, department)
    return (
        _latest_portal_versions(department.id)
        .select_related("published_by")
        .filter(pk=version_id)
        .first()
    )


def _lock_current(actor: User, department: Department, expected_digest: str) -> BuilderDraft:
    require_department_admin(actor, department)
    lock_department_sources(department.id)
    current = _read(_lock_department_admin(actor, department))
    if current.digest != expected_digest:
        raise ValidationError(
            "Der Entwurf oder die Veröffentlichung hat sich geändert. Laden Sie die Seite neu."
        )
    return current


def _persist(actor: User, draft: BuilderDraft, *, audit: bool) -> BuilderDraft:
    document = _document(draft.content, draft.blocks, draft.information_change)
    base_id = draft.base.id if draft.base else None
    row = draft.saved or PrivacyPortalDraft(department_id=draft.department_id)
    if row.base_version_id == base_id and row.document == document:
        return draft
    row.document = document
    row.base_version_id = base_id
    row.updated_by = actor
    # An explicit insert keeps the singleton key protected; existing writes
    # are serialized by the department source lock.
    row.save(force_insert=draft.saved is None)
    if audit:
        record_event(
            action="privacy.portal_draft_saved",
            actor_user=actor,
            department=row.department,
            target_type="privacy_portal_draft",
            target_uuid=draft.department_id,
            metadata={"block_count": len(draft.blocks)},
        )
    return replace(draft, saved=row)


def _original(value: str, prior: str) -> str:
    # Browsers normalize textarea line endings during form submission. An
    # untouched value must reuse the exact original evidence representation.
    return prior if _normalize_lines(value) == _normalize_lines(prior) else value


def _preserve_content(content: PortalContent, prior: PortalContent) -> PortalContent:
    current, previous = asdict(content), asdict(prior)
    for field, value in current.items():
        if isinstance(value, dict):
            current[field] = {
                name: _original(text, previous[field][name]) for name, text in value.items()
            }
        else:
            current[field] = _original(value, previous[field])
    return _content(current)


def _check_text(value: str, limit: int) -> None:
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ValidationError("Ungültiger oder zu langer Entwurfstext.")


@transaction.atomic
def save_builder_draft(
    *,
    actor: User,
    department: Department,
    expected_digest: str,
    content: PortalContent,
    blocks: tuple[DraftBlock, ...],
    structure: tuple[StructureAction, str] | None = None,
    prepare_publish: bool = False,
    controller_transferred: bool = False,
    information_change: str = "",
    information_text_digest: str = "",
) -> BuilderDraft:
    current = _lock_current(actor, department, expected_digest)
    if current.stale_base:
        raise ValidationError(
            "Ersetzen Sie den veralteten Entwurf vor dem Bearbeiten oder Veröffentlichen."
        )
    if len(blocks) > MAX_BLOCKS or [b.block_id for b in blocks] != [
        b.block_id for b in current.blocks
    ]:
        raise ValidationError("Die Einwilligungsblöcke wurden geändert. Laden Sie die Seite neu.")
    content = _preserve_content(
        replace(content, controller="", privacy_information_version=""), current.content
    )
    if (
        current.content.controller
        and controller_transferred is not True
        and _normalize_lines(current.content.controller)
        not in _normalize_lines(content.privacy_information_content)
    ):
        raise ValidationError(
            "Übertragen Sie die bisherigen Angaben zur verantwortlichen Stelle "
            "in die Datenschutzinformationen."
        )
    for name, value in asdict(content).items():
        if isinstance(value, dict):
            _check_text(value["subject"], 255)
            _check_text(value["markdown_body"], MAX_TEXT)
        else:
            _check_text(
                value, 255 if name in {"title", "privacy_information_version"} else MAX_TEXT
            )
    previous = (
        {b["definition_id"]: b for b in current.base.content_snapshot["blocks"]}
        if current.base
        else {}
    )
    updated: list[DraftBlock] = []
    for block, original in zip(blocks, current.blocks, strict=True):
        if block.change and block.change not in ConsentVersionChange.values:
            raise ValidationError("Wählen Sie eine gültige Änderungsart.")
        authored = {}
        for name in ("title", "markdown_body", "accept_label", "decline_label"):
            value = getattr(block, name)
            _check_text(value, MAX_TEXT if name == "markdown_body" else 255)
            authored[name] = _original(value, getattr(original, name))
        updated.append(
            replace(
                original,
                **authored,
                change=block.change,
                scopes=tuple(normalize_consent_scopes(block.scopes)),
            ).against(previous.get(original.definition_id))
        )
    if structure is not None:
        action, block_id = structure
        if action == "add_block":
            if block_id or len(updated) >= MAX_BLOCKS:
                raise ValidationError(
                    f"Ein Entwurf darf höchstens {MAX_BLOCKS} Einwilligungsblöcke enthalten."
                )
            updated.append(DraftBlock(str(uuid4())))
        else:
            indexes = {block.block_id: index for index, block in enumerate(updated)}
            if block_id not in indexes or action not in {"move_up", "move_down", "remove_block"}:
                raise ValidationError(
                    "Wählen Sie eine gültige Aktion für den Einwilligungsblock aus."
                )
            index = indexes[block_id]
            if action == "remove_block":
                updated.pop(index)
            else:
                target = index + (-1 if action == "move_up" else 1)
                if not 0 <= target < len(updated):
                    raise ValidationError("Dieser Block kann nicht weiter verschoben werden.")
                updated[index], updated[target] = updated[target], updated[index]
    draft = replace(current, content=content, blocks=tuple(updated))
    if information_change and information_change not in ConsentVersionChange.values:
        raise ValidationError({"information_change": CLASSIFY})
    # A checked radio button survives edits in a native HTML form. Bind it
    # only to the text shown with that choice, never to the version itself.
    if information_change and information_text_digest != _digest(
        _normalize_lines(content.privacy_information_content)
    ):
        information_change = ""
    draft = _with_information(draft, information_change)
    if prepare_publish:
        _publication_plan(draft)
    # Scope changes are derived, never persist them as an explicit choice.
    return _persist(
        actor,
        replace(
            draft,
            blocks=tuple(
                replace(b, change="") if b.forced(previous.get(b.definition_id)) else b
                for b in draft.blocks
            ),
        ),
        audit=True,
    )


@transaction.atomic
def replace_stale_draft(*, actor: User, department: Department, expected_digest: str) -> None:
    draft = _lock_current(actor, department, expected_digest)
    if not draft.stale_base:
        raise ValidationError("Der Entwurf basiert bereits auf der aktuellen Veröffentlichung.")
    replacement = _initial(department.id, draft.latest, draft.saved)
    # Replacing a stale base discards submitted edits. Keep the pending transfer
    # for the next ordinary save, even if the new publication has no controller.
    if draft.content.controller:
        replacement = replace(
            replacement, content=replace(replacement.content, controller=draft.content.controller)
        )
    _persist(actor, replacement, audit=True)


@dataclass(frozen=True)
class PlannedBlock:
    block: DraftBlock
    prior: PortalBlock | None
    change: ConsentVersionChange | None


def _publication_plan(draft: BuilderDraft) -> tuple[PlannedBlock, ...]:
    if draft.stale_base:
        raise ValidationError(
            "Das veröffentlichte Formular hat sich geändert. Ersetzen Sie den veralteten Entwurf."
        )
    prior_blocks = _verified_blocks(draft.base) if draft.base else []
    previous = {block["definition_id"]: block for block in prior_blocks}
    errors: dict[str, str] = {}
    content = asdict(draft.content)
    if not draft.content.privacy_information_version:
        errors["information_change"] = CLASSIFY
    if draft.content.controller:
        raise ValidationError(
            "Prüfen und speichern Sie die Datenschutzinformationen vor der Veröffentlichung."
        )
    errors.update(publication_email_errors(content, draft.department_id))
    for field, value in content.items():
        if (
            field
            not in {
                "privacy_information_version",
                "controller",
                "invitation_email",
                "confirmation_email",
            }
            and not value.strip()
        ):
            errors[field] = "Füllen Sie dieses Feld vor der Veröffentlichung aus."
    plan = []
    assigned: set[DataScope] = set()
    seen_definitions: set[str] = set()
    for block in draft.blocks:
        key = f"block.{block.block_id}."
        prior = previous.get(block.definition_id) if block.definition_id else None
        if block.definition_id and (prior is None or block.definition_id in seen_definitions):
            raise ValidationError(
                "Ein Einwilligungsblock gehört nicht mehr zur aktuellen Veröffentlichung."
            )
        if block.definition_id:
            seen_definitions.add(block.definition_id)
        authored = block.authored_content()
        for field in ("title", "markdown_body", "accept_label", "decline_label"):
            if not authored[field].strip():
                errors[key + field] = "Füllen Sie dieses Feld vor der Veröffentlichung aus."
        if block.accept_label.strip() and block.accept_label.strip() == block.decline_label.strip():
            errors[key + "decline_label"] = (
                "Die beiden Einwilligungsantworten müssen sich unterscheiden."
            )
        if assigned.intersection(block.scopes):
            errors[key + "scopes"] = (
                "Jeder Datenbereich darf nur einem Einwilligungsblock zugeordnet sein."
            )
        assigned.update(block.scopes)
        change = None
        if prior is None:
            change = ConsentVersionChange.SEMANTIC
        elif not block.matches(prior):
            if block.forced(prior):
                change = ConsentVersionChange.SEMANTIC
                if block.change == ConsentVersionChange.EDITORIAL:
                    errors[key + "change"] = (
                        "Eine geänderte Zuordnung von Datenbereichen ist eine inhaltliche Änderung."
                    )
            elif block.change:
                change = ConsentVersionChange(block.change)
            else:
                errors[key + "change"] = (
                    "Kennzeichnen Sie die Änderung als redaktionell oder inhaltlich."
                )
        plan.append(PlannedBlock(block, prior, change))
    editorial = {
        UUID(item.prior["definition_id"]): (item.block.block_id, item.prior["purpose_revision"])
        for item in plan
        if item.prior and item.change == ConsentVersionChange.EDITORIAL
    }
    if editorial:
        appended = (
            ConsentDefinitionVersion.objects.filter(
                definition_id__in=editorial, definition__department_id=draft.department_id
            )
            .order_by("definition_id", "-version_number")
            .distinct("definition_id")
            .values_list("definition_id", "purpose_revision")
        )
        for definition_id, revision in appended:
            block_id, published_revision = editorial[definition_id]
            if revision != published_revision:
                errors[f"block.{block_id}.change"] = (
                    "Eine spätere unveröffentlichte Zweckrevision verhindert eine "
                    "redaktionelle Änderung. "
                    "Behalten Sie den Block bei oder prüfen Sie die Änderung als neuen Zweck."
                )
    if errors:
        raise ValidationError(errors)
    if (
        draft.base
        and content == draft.base.content_snapshot["content"]
        and not any(item.change for item in plan)
        and [item.prior for item in plan] == prior_blocks
    ):
        raise ValidationError("Der Entwurf entspricht bereits dem veröffentlichten Formular.")
    validate_report_scope_assignment(assigned)
    return tuple(plan)


def review_builder_publication(
    *, actor: User, department: Department, expected_digest: str | None
) -> tuple[BuilderDraft, tuple[PlannedBlock, ...]]:
    draft = get_builder_draft(actor=actor, department=department)
    if draft.saved is None or expected_digest != draft.digest:
        raise ValidationError(
            "Der geprüfte Entwurf hat sich geändert. "
            "Prüfen Sie ihn erneut in der Portal-Konfiguration."
        )
    return draft, _publication_plan(draft)


@transaction.atomic
def publish_builder_draft(
    *, actor: User, department: Department, expected_digest: str
) -> PrivacyPortalVersion:
    draft = _lock_current(actor, department, expected_digest)
    if draft.saved is None:
        raise ValidationError("Speichern Sie den Entwurf vor der Veröffentlichung.")
    plan = _publication_plan(draft)
    version_ids = []
    new_blocks = []
    for item in plan:
        block = item.block
        if item.change is None:
            if item.prior is None:
                raise ValidationError(
                    "Für den unveränderten Einwilligungsblock fehlt eine veröffentlichte Version."
                )
            version_ids.append(item.prior["definition_version_id"])
        else:
            version = append_consent_definition_version(
                actor=actor,
                department=department,
                definition_id=UUID(block.definition_id) if block.definition_id else None,
                change=item.change,
                title=block.title,
                markdown_body=block.markdown_body,
                accept_label=block.accept_label,
                decline_label=block.decline_label,
                scopes=block.scopes,
            )
            block = replace(block, definition_id=str(version.definition_id))
            version_ids.append(version.id)
        new_blocks.append(replace(block, change=""))
    portal = publish_privacy_portal_version(
        actor=actor,
        department=department,
        content=draft.content,
        information_change=draft.information_change,
        definition_version_ids=tuple(version_ids),
    )
    _persist(
        actor,
        replace(draft, information_change="", base=portal, latest=portal, blocks=tuple(new_blocks)),
        audit=False,
    )
    return portal
