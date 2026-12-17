# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.utils import timezone

from apps.organizations.models import SystemImpressum
from apps.outbound_mail.models import DepartmentMailConfiguration
from apps.outbound_mail.runtime import VerificationOutcome
from apps.privacy.activation import set_portal_activation


def configure_portal(department):
    SystemImpressum.objects.get_or_create(
        mode=SystemImpressum.Mode.EXTERNAL, external_url="https://example.test/legal"
    )
    DepartmentMailConfiguration.objects.create(
        department=department,
        delivery_mode="CUSTOM_SMTP",
        smtp_host="smtp.department.test",
        smtp_port=587,
        smtp_tls_mode="STARTTLS",
        smtp_sender_name="Department",
        smtp_sender_email="sender@department.test",
        last_smtp_verification_outcome=VerificationOutcome.SUCCESS,
        last_smtp_verified_at=timezone.now(),
    )


def transition(tenant, enabled, token=None):
    return set_portal_activation(
        actor=tenant[0], department=tenant[1], enabled=enabled, confirmation=token
    )


def apply_state(tenant, enabled):
    token = transition(tenant, enabled)
    assert token and transition(tenant, enabled, token) is None


def activate(tenant):
    configure_portal(tenant[1])
    apply_state(tenant, True)
