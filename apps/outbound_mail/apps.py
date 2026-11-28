# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.apps import AppConfig


class OutboundMailConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.outbound_mail"
    label = "outbound_mail"

    def ready(self) -> None:
        # Register built-in factories only; construction/decryption remains lazy.
        from apps.outbound_mail import brevo, smtp  # noqa: F401
