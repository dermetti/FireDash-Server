# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Provider-independent email address helpers."""

from apps.outbound_mail.runtime import MailAddress


def recipient_to_mail_address(email: str) -> MailAddress:
    """Avoid recipient display names; personnel identity is never mail content."""
    return MailAddress(display_name="FireDash recipient", email=email)
