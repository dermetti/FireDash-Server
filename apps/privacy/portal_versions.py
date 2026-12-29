# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, TypedDict, cast
from uuid import UUID, uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Exists, F, Func, JSONField, OuterRef, QuerySet
from django.urls import NoReverseMatch
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.services import record_event
from apps.authorization.services import require_department_admin
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department
from apps.privacy.access import canonical_portal_url
from apps.privacy.models import ConsentDefinitionVersion, PrivacyPortalVersion
from apps.privacy.services import _lock_department_admin
from apps.privacy.types import ConsentVersionChange, DataScope
from apps.privacy.validators import email_template_errors


@dataclass(frozen=True)
class PortalEmailTemplate:
    subject: str
    markdown_body: str


@dataclass(frozen=True)
class PortalContent:
    title: str
    preamble: str
    controller: str = field(default="", kw_only=True)
    privacy_information_version: str
    privacy_information_content: str
    confirmation: str
    withdrawal: str
    invitation_email: PortalEmailTemplate
    confirmation_email: PortalEmailTemplate


class PortalBlock(TypedDict):
    definition_id: str
    definition_version_id: int
    version_number: int
    purpose_revision: int
    title: str
    markdown_body: str
    accept_label: str
    decline_label: str
    scopes: list[str]
    fingerprint: str
    applicable_since: int


def canonical_portal_bytes(document: object) -> bytes:
    return json.dumps(
        document, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _digest(document: object) -> str:
    return hashlib.sha256(canonical_portal_bytes(document)).hexdigest()


def _utc_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _department_versions(department_id: UUID) -> QuerySet[ConsentDefinitionVersion]:
    # Validate both foreign keys with the batch, including definition ownership.
    return ConsentDefinitionVersion.objects.filter(
        Exists(User.objects.filter(pk=OuterRef("created_by_id"))),
        definition__department_id=department_id,
    )


def _block(version: ConsentDefinitionVersion, applicable_since: int) -> PortalBlock:
    # Both callers resolve versions through _department_versions.
    version.full_clean(
        exclude={"definition", "created_by"}, validate_unique=False, validate_constraints=False
    )
    fingerprint = hashlib.sha256(version.canonical_content()).hexdigest()
    if fingerprint != version.content_fingerprint:
        raise ValidationError("Consent definition fingerprint is invalid.")
    return {
        "definition_id": str(version.definition_id),
        "definition_version_id": version.id,
        "version_number": version.version_number,
        "purpose_revision": version.purpose_revision,
        "title": version.title,
        "markdown_body": version.markdown_body,
        "accept_label": version.accept_label,
        "decline_label": version.decline_label,
        "scopes": version.scopes,
        "fingerprint": fingerprint,
        "applicable_since": applicable_since,
    }


def _latest_portal_versions(department_id: UUID) -> QuerySet[PrivacyPortalVersion]:
    return PrivacyPortalVersion.objects.filter(department_id=department_id).order_by(
        "-version_number"
    )


class BlockMetadata(Func):
    """Project only the publication fields needed for grant applicability."""

    output_field = JSONField()
    template = """(SELECT COALESCE(jsonb_agg(jsonb_build_object(
        'definition_id', block->'definition_id', 'purpose_revision', block->'purpose_revision',
        'applicable_since', block->'applicable_since', 'scopes', block->'scopes' %(titles)s
    )), '[]'::jsonb) FROM jsonb_array_elements(%(expressions)s) AS block)"""


def _latest_scope_metadata(department_id: UUID, *, include_titles: bool = False):
    return (
        _latest_portal_versions(department_id)
        .annotate(
            overview_blocks=BlockMetadata(
                F("content_snapshot__blocks"),
                titles=", 'title', block->'title'" if include_titles else "",
            )
        )
        .only("id", "version_number")
        .first()
    )


def get_latest_privacy_portal_version(
    *, actor: User, department: Department
) -> PrivacyPortalVersion | None:
    require_department_admin(actor, department)
    return _latest_portal_versions(department.id).first()


V1 = "firedash-privacy-portal-v1"
V2 = "firedash-privacy-portal-v2"
CLASSIFY = "Wählen Sie die Art der Änderung der Datenschutzinformationen."


def _normalize_lines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclass(frozen=True)
class InformationRevision:
    major: int
    minor: int
    change: str
    previous: str | None
    from_legacy: bool

    @property
    def display(self) -> str:
        if self.change == "UNCHANGED" and self.previous is not None:
            return self.previous
        return f"{self.major}.{self.minor}"

    @property
    def legacy(self) -> bool:
        return self.from_legacy and self.change == "UNCHANGED"

    @property
    def label(self) -> str:
        return {
            "INITIAL": "Erstveröffentlichung",
            "UNCHANGED": "Unverändert",
            "EDITORIAL": "Redaktionelle Änderung",
            "SEMANTIC": "Inhaltliche Änderung",
        }[self.change]


def _numbers(display: str) -> tuple[int, int]:
    # Only canonical, bounded decimal labels have numeric continuity.
    if re.fullmatch(r"(?:0|[1-9][0-9]{0,254})\.(?:0|[1-9][0-9]{0,254})", display):
        major, minor = display.split(".")
        return int(major), int(minor)
    return 1, 0


def _advance(major: int, minor: int, change: str) -> tuple[int, int]:
    if change == ConsentVersionChange.EDITORIAL:
        return major, minor + 1
    if change == ConsentVersionChange.SEMANTIC:
        return major + 1, 0
    return major, minor


def _verify_information(snapshot: dict[str, Any]) -> None:
    if snapshot["format"] == V1 and "information_revision" not in snapshot:
        return
    try:
        revision = InformationRevision(**snapshot["information_revision"])
        previous = revision.previous
        if snapshot["version_number"] == 1:
            valid = revision == InformationRevision(1, 0, "INITIAL", None, False)
        else:
            valid = (
                isinstance(previous, str)
                and bool(previous.strip())
                and revision.change in ("UNCHANGED", "EDITORIAL", "SEMANTIC")
                and (revision.from_legacy or previous == "{}.{}".format(*_numbers(previous)))
                and _advance(*_numbers(previous), revision.change)
                == (revision.major, revision.minor)
            )
        if (
            snapshot["format"] == V2
            and valid
            and type(revision.major) is int
            and type(revision.minor) is int
            and type(revision.from_legacy) is bool
            and snapshot["content"]["privacy_information_version"] == revision.display
            and snapshot["content"]["controller"] == ""
        ):
            return
    except (KeyError, TypeError, ValueError):
        pass
    raise ValidationError("Ungültige Version der Datenschutzinformationen.")


def information_revision(
    base: PrivacyPortalVersion | None, text: str, classification: str
) -> InformationRevision | None:
    """None denotes an edited draft awaiting explicit classification."""
    if classification not in ("", ConsentVersionChange.EDITORIAL, ConsentVersionChange.SEMANTIC):
        raise ValidationError({"information_change": CLASSIFY})
    if base is None:
        return InformationRevision(1, 0, "INITIAL", None, False)
    snapshot = verified_portal_snapshot(base)
    content = snapshot["content"]
    previous = content["privacy_information_version"]
    if _normalize_lines(text) == _normalize_lines(content["privacy_information_content"]):
        classification = "UNCHANGED"
    elif not classification:
        return None
    if snapshot["format"] == V1:
        numbers = _numbers(previous)
        legacy = True
    else:
        prior = InformationRevision(**snapshot["information_revision"])
        numbers = prior.major, prior.minor
        legacy = prior.legacy
    return InformationRevision(
        *_advance(*numbers, classification), classification, previous, legacy
    )


def verified_portal_snapshot(portal: PrivacyPortalVersion) -> dict[str, Any]:
    """Read the exact immutable publication without rebuilding it from other records."""
    snapshot = portal.content_snapshot
    if (
        not isinstance(snapshot, dict)
        or _digest(snapshot) != portal.content_digest
        or snapshot.get("format") not in (V1, V2)
        or type(snapshot.get("version_number")) is not int
        or any(
            snapshot.get(field) != value
            for field, value in _portal_identity(portal, snapshot_format=snapshot["format"]).items()
        )
    ):
        raise ValidationError("Portal version digest or identity is invalid.")
    _verify_information(snapshot)
    return snapshot


def _verified_blocks(portal: PrivacyPortalVersion) -> list[PortalBlock]:
    raw_blocks = verified_portal_snapshot(portal).get("blocks")
    if not isinstance(raw_blocks, list) or not all(
        isinstance(block, dict)
        and type(block.get("definition_version_id")) is int
        and type(block.get("applicable_since")) is int
        and 1 <= block["applicable_since"] <= portal.version_number
        for block in raw_blocks
    ):
        raise ValidationError("Portal version contains invalid consent content.")
    blocks = cast(list[PortalBlock], raw_blocks)
    versions = _department_versions(portal.department_id).in_bulk(
        block["definition_version_id"] for block in blocks
    )
    for block in blocks:
        version = versions.get(block["definition_version_id"])
        if version is None or block != _block(version, block["applicable_since"]):
            raise ValidationError("Portal version contains invalid consent content.")
    _validate_block_assignment(blocks)
    return blocks


def _validate_block_assignment(blocks: list[PortalBlock]) -> None:
    definitions = {block["definition_id"] for block in blocks}
    scopes = [scope for block in blocks for scope in block["scopes"]]
    if len(definitions) != len(blocks) or len(set(scopes)) != len(scopes):
        raise ValidationError(
            "Each definition and technical scope may occur only once per portal version."
        )


def validate_report_scope_assignment(scopes) -> None:
    if DataScope.REPORT_RECIPIENT in scopes and DataScope.PERSONNEL not in scopes:
        raise ValidationError(
            "Ordnen Sie der Berichtsfunktion auch einen Zweck für die Personaldatenverarbeitung zu."
        )


def _portal_identity(
    portal: PrivacyPortalVersion, *, snapshot_format: str = V1
) -> dict[str, str | int]:
    return {
        "format": snapshot_format,
        "id": str(portal.id),
        "department_id": str(portal.department_id),
        "version_number": portal.version_number,
        "published_by_id": str(portal.published_by_id),
        "published_at": _utc_timestamp(portal.published_at),
    }


def publication_email_errors(content: dict[str, Any], department_id: UUID) -> dict[str, str]:
    try:
        url = canonical_portal_url(department_id)
    except (RuntimeError, ValueError, ValidationError, NoReverseMatch):
        raise ValidationError(
            "Lassen Sie die öffentliche HTTPS-Adresse durch die Systemadministration prüfen."
        ) from None
    errors = {}
    for name in ("invitation_email", "confirmation_email"):
        template = content[name]
        if not isinstance(template, dict) or set(template) != {"subject", "markdown_body"}:
            raise ValidationError("Prüfen Sie die E-Mail-Vorlagen.")
        for field_name, message in email_template_errors(
            template["subject"], template["markdown_body"], url
        ).items():
            errors[f"{name}_{field_name}"] = message
    return errors


@transaction.atomic
def publish_privacy_portal_version(
    *,
    actor: User,
    department: Department,
    content: PortalContent,
    definition_version_ids: tuple[int, ...],
    information_change: str = "",
) -> PrivacyPortalVersion:
    """Publish without changing portal activation."""
    require_department_admin(actor, department)
    lock_department_sources(department.id)
    department = _lock_department_admin(actor, department)
    if content.controller:
        raise ValidationError("Die verantwortliche Stelle gehört in die Datenschutzinformationen.")
    fields = asdict(content)
    if errors := publication_email_errors(fields, department.id):
        raise ValidationError(errors)
    for text in (
        content.title,
        content.preamble,
        content.privacy_information_content,
        content.confirmation,
        content.withdrawal,
    ):
        if not text.strip():
            raise ValidationError(
                "Portal title, preamble, privacy information, confirmation and withdrawal "
                "text are required."
            )
    versions = _department_versions(department.id).in_bulk(definition_version_ids)
    if len(versions) != len(set(definition_version_ids)):
        raise PermissionDenied("Consent definition version is unavailable in this department.")

    previous = _latest_portal_versions(department.id).first()
    previous_blocks = (
        {block["definition_id"]: block for block in _verified_blocks(previous)} if previous else {}
    )
    revision = information_revision(
        previous, content.privacy_information_content, information_change
    )
    if revision is None:
        raise ValidationError({"information_change": CLASSIFY})
    fields["privacy_information_version"] = revision.display
    if previous and revision.change == "UNCHANGED":
        fields["privacy_information_content"] = previous.content_snapshot["content"][
            "privacy_information_content"
        ]
    number = previous.version_number + 1 if previous else 1
    blocks = []
    for version_id in definition_version_ids:
        block = _block(versions[version_id], number)
        prior = previous_blocks.get(block["definition_id"])
        if prior and (prior["purpose_revision"], prior["scopes"]) == (
            block["purpose_revision"],
            block["scopes"],
        ):
            block["applicable_since"] = prior["applicable_since"]
        blocks.append(block)
    _validate_block_assignment(blocks)

    scopes = {scope for block in blocks for scope in block["scopes"]}
    validate_report_scope_assignment(scopes)

    portal = PrivacyPortalVersion(
        id=uuid4(),
        department=department,
        version_number=number,
        published_by=actor,
        published_at=timezone.now(),
    )
    portal.content_snapshot = {
        **_portal_identity(portal, snapshot_format=V2),
        "information_revision": asdict(revision),
        "content": fields,
        "blocks": blocks,
    }
    _verify_information(portal.content_snapshot)
    portal.content_digest = _digest(portal.content_snapshot)
    # Ordinary positive applicability changes still permit processing. Only
    # D-40 can make the applicable portal version change publication content.
    from apps.privacy.decisions import _report_reauthorization_required
    from apps.privacy.operations import (
        OperationalConsent,
        invalidate_publication_targets,
        remove_invalid_commander_eligibility,
    )

    before = _report_reauthorization_required(department.id, tuple(previous_blocks.values()))
    from apps.privacy.notifications import save_and_schedule

    scheduled = save_and_schedule(portal, previous_blocks)
    gate = OperationalConsent(department, prepare_reviews=True)
    invalidate_publication_targets(
        department,
        (
            target
            for subject_id in before ^ gate.report_reapproval
            for target in gate.related_targets(subject_id)
        ),
        scopes=(DataScope.REPORT_RECIPIENT,),
    )
    remove_invalid_commander_eligibility(department, gate=gate)
    record_event(
        action="privacy.portal_version_published",
        actor_user=actor,
        department=department,
        target_type="privacy_portal_version",
        target_uuid=portal.id,
        metadata={
            "version_number": number,
            "block_count": len(blocks),
            "information_change": revision.change,
            "information_major": revision.major,
            "information_minor": revision.minor,
            "notifications": scheduled,
        },
    )
    return portal


def verify_publication(portal: PrivacyPortalVersion) -> None:
    """Verify durable content and tenant-bound references, even during offline recovery."""
    try:
        blocks = _verified_blocks(portal)
        validate_report_scope_assignment({scope for block in blocks for scope in block["scopes"]})
        raw = portal.content_snapshot["content"]
        if not isinstance(raw, dict) or "controller" not in raw:
            raise ValueError
        data = raw.copy()
        data.pop("privacy_contact", None)
        PortalContent(**data)
        values: tuple[str, ...]
        for name, value in data.items():
            if name in ("invitation_email", "confirmation_email"):
                template = PortalEmailTemplate(**value)
                if "\r" in template.subject or "\n" in template.subject:
                    raise ValueError
                values = (template.subject, template.markdown_body)
            else:
                values = (value,)
            for text in values:
                if not isinstance(text, str) or (name != "controller" and not text.strip()):
                    raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ValidationError("Ungültige Formularversion.") from error
