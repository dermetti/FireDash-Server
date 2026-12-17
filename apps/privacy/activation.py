# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Explicit, department-scoped member portal transitions."""

from dataclasses import dataclass

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.urls import NoReverseMatch

from apps.accounts.models import User
from apps.accounts.views import published_impressum_url
from apps.audit.services import record_event
from apps.file_library.locking import lock_department_sources
from apps.organizations.models import Department
from apps.outbound_mail.resolution import resolve_department_mail_provider
from apps.outbound_mail.services import get_department_recipient_policy
from apps.privacy.access import canonical_portal_url
from apps.privacy.models import PrivacyPolicy, PrivacyPortalVersion
from apps.privacy.portal_versions import _latest_portal_versions, verify_publication
from apps.privacy.services import _lock_department_admin, _read_policy
from apps.privacy.validators import email_template_errors

SALT = "privacy-portal-activation"


@dataclass(frozen=True)
class Readiness:
    address: str | None
    published: bool
    mail: bool
    problems: list[str]
    domain_conflict: bool


def readiness(
    department: Department, policy: PrivacyPolicy, version: PrivacyPortalVersion | None
) -> Readiness:
    problems = []
    published = False
    if version is None:
        problems.append("Veröffentlichen Sie zuerst ein Formular in der Portal-Konfiguration.")
    else:
        try:
            verify_publication(version)
            published = True
        except ValidationError:
            problems.append(
                "Die Veröffentlichung ist unvollständig oder beschädigt. "
                "Prüfen Sie die Formularversion."
            )
    try:
        address = canonical_portal_url(department.pk)
    except (RuntimeError, ValueError, ValidationError, NoReverseMatch):
        address = None
        problems.append(
            "Lassen Sie die öffentliche HTTPS-Adresse durch die Systemadministration prüfen."
        )
    if address and published and version:
        for key, label in (
            ("invitation_email", "Einladung"),
            ("confirmation_email", "Bestätigung"),
        ):
            template = version.content_snapshot["content"][key]
            if email_template_errors(template["subject"], template["markdown_body"], address):
                problems.append(
                    f"Prüfen Sie die E-Mail-Vorlage für die {label} "
                    "und veröffentlichen Sie vor der Aktivierung eine korrigierte Version."
                )
    if not published_impressum_url():
        problems.append(
            "Lassen Sie die Systemadministration ein gültiges Impressum veröffentlichen."
        )
    mail = resolve_department_mail_provider(department=department).is_usable
    if not mail:
        problems.append(
            "Richten Sie den Versand in den E-Mail-Einstellungen ein und prüfen Sie den Anbieter."
        )
    recipients = get_department_recipient_policy(department=department)
    if recipients.restriction_enabled and not recipients.approved_domains:
        problems.append(
            "Korrigieren Sie die ungültige Domainbeschränkung in den E-Mail-Einstellungen."
        )
    conflict = bool(policy.portal_email_domains) and (
        not recipients.restriction_enabled
        or set(policy.portal_email_domains) != set(recipients.approved_domains)
    )
    return Readiness(address, published, mail, problems, conflict)


@transaction.atomic
def set_portal_activation(
    *, actor: User, department: Department, enabled: bool, confirmation: str | None = None
) -> str | None:
    """Issue a review token or apply its exact transition under the publication locks."""
    lock_department_sources(department.id)
    department = _lock_department_admin(actor, department)
    if (
        not User.objects.filter(pk=actor.pk, is_superuser=False)
        .exclude(system_roles__active=True)
        .exists()
    ):
        raise PermissionDenied
    policy = _read_policy(department, lock=True)
    if type(enabled) is not bool or policy.portal_enabled == enabled:
        raise ValidationError(
            "Der Portalstatus hat sich geändert. Prüfen Sie die Einstellungen erneut."
        )
    version = _latest_portal_versions(department.pk).first()
    address = None
    if enabled:
        status = readiness(department, policy, version)
        if status.problems:
            raise ValidationError(status.problems)
        address = status.address
    state = [
        str(actor.pk),
        str(department.pk),
        enabled,
        policy.portal_enabled,
        str(policy.updated_at),
        str(version.pk) if version else None,
        version.content_digest if version else None,
        address,
    ]
    if confirmation is None:
        return signing.dumps(state, salt=SALT)
    try:
        valid = signing.loads(confirmation, salt=SALT, max_age=600) == state
    except signing.BadSignature:
        valid = False
    if not valid:
        raise ValidationError(
            "Die Bestätigung ist ungültig oder abgelaufen. Prüfen Sie den Portalstatus erneut."
        )
    policy.portal_enabled = enabled
    policy.updated_by_id = actor.pk
    policy.save(update_fields=["portal_enabled", "updated_by", "updated_at"] if policy.pk else None)
    record_event(
        action="privacy.portal_activated" if enabled else "privacy.portal_deactivated",
        actor_user=actor,
        department=department,
        target_type="privacy_policy",
        target_uuid=department.pk,
        metadata={"version_number": version.version_number if version else None},
    )
    return None
