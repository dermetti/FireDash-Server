# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from typing import Any
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db.models import Q, QuerySet
from django.http import HttpResponse

from apps.privacy.models import (
    ConsentEvent,
    DeclarationIdentity,
    PrivacyDeclaration,
    PrivacySubject,
)
from apps.privacy.portal_versions import (
    _digest,
    _utc_timestamp,
    canonical_portal_bytes,
    verified_portal_snapshot,
)
from apps.privacy.templatetags.privacy_display import privacy_label
from apps.privacy.types import ConsentEventKind

INVALID_EVIDENCE = "Der gespeicherte Erklärungsnachweis konnte nicht geprüft werden."


def family_declarations(subject: PrivacySubject) -> QuerySet[PrivacyDeclaration]:
    return PrivacyDeclaration.objects.filter(department_id=subject.department_id).filter(
        Q(subject=subject) | Q(subject__merged_into=subject)
    )


def verified_evidence(declaration: PrivacyDeclaration) -> dict[str, Any]:
    snapshot = declaration.evidence_snapshot
    identity = {
        "format": "firedash-privacy-declaration-v2",
        "id": str(declaration.id),
        "subject_id": str(declaration.subject_id),
        "department_id": str(declaration.department_id),
        "kind": declaration.kind,
        "authentication": declaration.authentication_method,
        "previous_id": str(declaration.previous_id) if declaration.previous_id else None,
        "sequence": declaration.sequence,
        "recorded_at": _utc_timestamp(declaration.recorded_at),
    }
    portal = declaration.portal_version
    if (
        not isinstance(snapshot, dict)
        or _digest(snapshot) != declaration.evidence_digest
        or any(snapshot.get(key) != value for key, value in identity.items())
        or not isinstance(snapshot.get("email"), str)
        or not isinstance(snapshot.get("decisions"), list)
        or snapshot.get("portal")
        != (
            {"snapshot": verified_portal_snapshot(portal), "digest": portal.content_digest}
            if portal
            else None
        )
    ):
        raise ValidationError(INVALID_EVIDENCE)
    return snapshot


def verified_identity(declaration: PrivacyDeclaration) -> DeclarationIdentity:
    try:
        identity = declaration.supplement
    except DeclarationIdentity.DoesNotExist:
        raise ValidationError(INVALID_EVIDENCE) from None
    snapshot = identity.snapshot
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("format") != "firedash-privacy-declaration-identity-v1"
        or snapshot.get("declaration_id") != str(declaration.id)
        or _digest(snapshot) != identity.digest
        or not isinstance(snapshot.get("first_name"), str)
        or not isinstance(snapshot.get("last_name"), str)
        or "station" not in snapshot
    ):
        raise ValidationError(INVALID_EVIDENCE)
    return identity


def display_identity(declaration: PrivacyDeclaration) -> DeclarationIdentity | None:
    if declaration.subject.closed_at is not None:
        if hasattr(declaration, "supplement"):
            raise ValidationError(INVALID_EVIDENCE)
        return None
    return verified_identity(declaration)


def evidence_decisions(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            **decision,
            "answer": decision.get("answer_label")
            or (
                decision["block"]["accept_label"]
                if decision["event_kind"] == ConsentEventKind.CONSENT_GRANTED
                else decision["block"]["decline_label"]
                if decision["event_kind"] == ConsentEventKind.CONSENT_DECLINED
                else "Einwilligung widerrufen"
            ),
            "label": privacy_label(ConsentEventKind(decision["event_kind"])),
        }
        for decision in snapshot["decisions"]
    ]


def applicable_information(
    declaration: PrivacyDeclaration,
    snapshot: dict[str, Any],
    decisions: list[dict[str, Any]],
    *,
    family_subject_ids: tuple[UUID, ...] | None = None,
) -> list[tuple[str, str]]:
    """Resolve the immutable information applicable to each recorded decision."""
    try:
        references = [
            decision["original_grant"] for decision in decisions if decision.get("original_grant")
        ]
        event_ids = {reference["event_id"] for reference in references}
        if any(type(event_id) is not int for event_id in event_ids):
            raise ValueError
    except (TypeError, KeyError, ValueError):
        raise ValidationError(INVALID_EVIDENCE) from None
    family = (
        family_declarations(declaration.subject.merged_into or declaration.subject)
        if family_subject_ids is None
        else PrivacyDeclaration.objects.filter(
            department_id=declaration.department_id, subject_id__in=family_subject_ids
        )
    )
    originals = (
        ConsentEvent.objects.filter(
            declaration__in=family,
            kind=ConsentEventKind.CONSENT_GRANTED,
        )
        .select_related("declaration__portal_version")
        .in_bulk(event_ids)
    )
    information: dict[tuple[str, str], None] = {}
    for decision in decisions:
        portal = snapshot["portal"]
        if reference := decision.get("original_grant"):
            event = originals.get(reference["event_id"])
            if (
                event is None
                or str(event.declaration_id) != reference.get("declaration_id")
                or event.declaration.evidence_digest != reference.get("evidence_digest")
                or str(event.definition_id) != decision["block"]["definition_id"]
                or event.purpose_revision != decision["block"]["purpose_revision"]
                or event.scopes != decision["block"]["scopes"]
                or event.declaration.recorded_at > declaration.recorded_at
            ):
                raise ValidationError(INVALID_EVIDENCE)
            original = verified_evidence(event.declaration)
            portal = original["portal"]
            if (
                portal is None
                or portal["digest"] != reference.get("portal_digest")
                or portal["snapshot"]["id"] != reference.get("portal_version_id")
                or portal["snapshot"]["content"]["withdrawal"] != reference.get("withdrawal_text")
                or not 1 <= event.position <= len(original["decisions"])
                or original["decisions"][event.position - 1]["event_kind"] != event.kind
            ):
                raise ValidationError(INVALID_EVIDENCE)
            decision["original_information"] = portal["snapshot"]["content"]
        if portal is None:
            raise ValidationError(INVALID_EVIDENCE)
        content = portal["snapshot"]["content"]
        information[
            content["privacy_information_version"], content["privacy_information_content"]
        ] = None
    if not decisions and (portal := snapshot["portal"]):
        content = portal["snapshot"]["content"]
        information[
            content["privacy_information_version"], content["privacy_information_content"]
        ] = None
    return list(information)


def attachment(content: str | bytes, content_type: str, filename: str) -> HttpResponse:
    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "no-store"
    return response


def evidence_download(
    declaration: PrivacyDeclaration,
    snapshot: dict[str, Any],
    decisions: list[dict[str, Any]],
    download: str,
    *,
    filename: str,
    identity: DeclarationIdentity | None,
) -> HttpResponse:
    if download == "json":
        evidence = {
            "core": snapshot,
            "core_digest": declaration.evidence_digest,
            "identity": (
                {"snapshot": identity.snapshot, "digest": identity.digest} if identity else None
            ),
            "identity_status": "retained" if identity else "removed",
        }
        return attachment(canonical_portal_bytes(evidence), "application/json", filename + ".json")
    return attachment(
        _evidence_text(snapshot, declaration.evidence_digest, decisions, identity),
        "text/plain; charset=utf-8",
        filename + ".txt",
    )


def _evidence_text(
    snapshot: dict[str, Any],
    digest: str,
    decisions: list[dict[str, Any]],
    identity: DeclarationIdentity | None,
) -> str:
    parts = [
        f"Datenschutzerklärung {snapshot['id']}",
        f"SHA-256 des Kernnachweises {digest}",
        f"Dienststelle {snapshot['department_id']}",
        f"Aufgezeichnet am {snapshot['recorded_at']} · {privacy_label(snapshot['kind'])}",
        f"Ursprüngliche E-Mail-Adresse {snapshot['email']}",
        f"ID der ursprünglichen Identität {snapshot['subject_id']}",
        f"Authentifizierung {privacy_label(snapshot['authentication'])}",
    ]
    if identity is None:
        parts.append("Name und Wache wurden entfernt.")
    else:
        details = identity.snapshot
        parts.extend(
            (
                f"Ursprüngliche Identität {details['first_name']} {details['last_name']}",
                f"SHA-256 der ergänzenden Identitätsdaten {identity.digest}",
            )
        )
        if station := details["station"]:
            parts.append(f"Ursprüngliche Wache {station['name']} · {station['short_code']}")
    if previous := snapshot["previous_id"]:
        parts.append(f"Vorherige Erklärung {previous}")
    if portal := snapshot["portal"]:
        form = portal["snapshot"]
        parts.extend(
            (
                f"Ursprüngliche Formularversion {form['version_number']} · {form['id']}",
                f"SHA-256 des Formulars {portal['digest']}",
            )
        )
        content = form["content"]
        for key, label in (
            ("title", "Formulartitel"),
            ("preamble", "Einleitung"),
            ("controller", "Verantwortliche Stelle"),
            ("privacy_information_version", "Version der Datenschutzinformationen"),
            ("privacy_information_content", "Datenschutzinformationen"),
            ("confirmation", "Bestätigung"),
            ("withdrawal", "Widerruf"),
        ):
            if key != "controller" or content[key]:
                parts.extend(("", label, content[key]))
    for decision in decisions:
        block = decision["block"]
        parts.extend(
            (
                "",
                block["title"],
                block["markdown_body"],
                f"Textversion {block['version_number']} · "
                f"Zweckrevision {block['purpose_revision']}",
                f"SHA-256 der Einwilligungsdefinition {block['fingerprint']}",
                "Technische Datenbereiche "
                + (", ".join(block["scopes"]) or "Kein technischer Datenbereich"),
                f"Antwort für Zustimmung {block['accept_label']}",
                f"Antwort für Ablehnung {block['decline_label']}",
                f"Erfasste Antwort {decision['answer']} · {decision['label']}",
            )
        )
        if grant := decision.get("original_grant"):
            parts.extend(
                (
                    f"Ursprüngliche Einwilligung · Erklärung {grant['declaration_id']}",
                    f"Ursprüngliches Formular {grant['portal_version_id']} · "
                    f"SHA-256 {grant['portal_digest']}",
                    "Ursprüngliche Hinweise zum Widerruf",
                    grant["withdrawal_text"],
                )
            )
            if information := decision.get("original_information"):
                parts.extend(
                    (
                        "Maßgebliche Datenschutzinformationen · "
                        + information["privacy_information_version"],
                        information["privacy_information_content"],
                    )
                )
    return "\n".join(parts) + "\n"
