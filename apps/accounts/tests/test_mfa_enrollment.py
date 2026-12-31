# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import pytest
from django.test import Client
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.accounts.models import User


@pytest.mark.django_db
def test_mfa_enrollment_creates_pending_device_without_authenticating() -> None:
    user = User.objects.create_user("admin@example.test", "Admin User", "safe-password")
    client = Client()
    session = client.session
    session["pending_mfa_version"] = user.security_version
    session["pending_mfa_user_id"] = str(user.id)
    session["pending_mfa_started_at"] = timezone.now().timestamp()
    session.save()

    restore = client.get("/accounts/mfa/enroll/", HTTP_HX_HISTORY_RESTORE_REQUEST="true")
    assert restore.status_code == 302 and not TOTPDevice.objects.exists()
    response = client.get("/accounts/mfa/enroll/", HTTP_HOST="localhost")
    assert response["Cache-Control"] == "private, no-store"
    assert (
        b'hx-history="false"' in response.content and b"data:image/png;base64," in response.content
    )
    assert b"one-time-display.js" in response.content

    assert response.status_code == 200
    device = TOTPDevice.objects.get(user=user)
    assert device.confirmed is False
    user.refresh_from_db()
    assert user.mfa_enabled is False
    assert response.wsgi_request.user.is_anonymous
    assert "_auth_user_id" not in client.session
    assert client.session["pending_mfa_user_id"] == str(user.pk)
