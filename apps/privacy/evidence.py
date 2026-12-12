# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from typing import Any

from django.core.exceptions import ValidationError
from django.db.models import Q, QuerySet
from django.http import HttpResponse

from apps.privacy.models import PrivacyDeclaration, PrivacySubject
from apps.privacy.portal_versions import _digest, canonical_portal_bytes, verified_portal_snapshot
from apps.privacy.templatetags.privacy_display import privacy_label
from apps.privacy.types import ConsentEventKind


def family_declarations(subject: PrivacySubject) -> QuerySet[PrivacyDeclaration]:
    return PrivacyDeclaration.objects.filter(department_id=subject.department_id).filter(
        Q(subject=subject) | Q(subject__merged_into=subject)
    )


def verified_evidence(declaration: PrivacyDeclaration) -> dict[str, Any]:
    snapshot = declaration.evidence_snapshot
    identity = {
        "id": str(declaration.id),
        "subject_id": str(declaration.subject_id),
        "department_id": str(declaration.department_id),
        "kind": declaration.kind,
        "authentication": declaration.authentication_method,
        "previous_id": str(declaration.previous_id) if declaration.previous_id else None,
        "sequence": declaration.sequence,
        "request_digest": declaration.request_digest,
    }
    portal = declaration.portal_version
    if (
        not isinstance(snapshot, dict)
        or _digest(snapshot) != declaration.evidence_digest
        or any(snapshot.get(key) != value for key, value in identity.items())
        or snapshot.get("portal")
        != (
            {"snapshot": verified_portal_snapshot(portal), "digest": portal.content_digest}
            if portal
            else None
        )
    ):
        raise ValidationError("Der gespeicherte Erklärungsnachweis konnte nicht geprüft werden.")
    return snapshot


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
) -> HttpResponse:
    if download == "json":
        return attachment(canonical_portal_bytes(snapshot), "application/json", filename + ".json")
    return attachment(
        _evidence_text(snapshot, declaration.evidence_digest, decisions),
        "text/plain; charset=utf-8",
        filename + ".txt",
    )


def _evidence_text(snapshot: dict[str, Any], digest: str, decisions: list[dict[str, Any]]) -> str:
    identity = snapshot["identity"]
    parts = [
        f"Datenschutzerklärung {snapshot['id']}",
        f"SHA-256 des Nachweises {digest}",
        f"Dienststelle {snapshot['department_id']}",
        f"Aufgezeichnet am {snapshot['recorded_at']} · {privacy_label(snapshot['kind'])}",
        f"Ursprüngliche Identität {identity['first_name']} {identity['last_name']} · "
        f"{identity['email']}",
        f"ID der ursprünglichen Identität {snapshot['subject_id']}",
        f"Authentifizierung {privacy_label(snapshot['authentication'])}",
    ]
    if station := snapshot["station"]:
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
            ("privacy_contact", "Datenschutzkontakt"),
            ("privacy_information_version", "Version der Datenschutzinformationen"),
            ("privacy_information_content", "Datenschutzinformationen"),
            ("confirmation", "Bestätigung"),
            ("withdrawal", "Widerruf"),
        ):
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
