# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Stage 2.1 Re-provision FireDash regression tests (wording + invariants)."""

import uuid

from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.publications.hpke import HPKE_CIPHERSUITE
from apps.tablets.history import installation_history
from apps.tablets.models import AppInstallation, Tablet
from apps.tablets.services import (
    check_in,
    complete_adoption,
    create_adoption_request,
    initiate_installation_replacement,
)

from .conftest import _adopt, _p256_public_key  # noqa: E402


def _reprovision(user, tablet, token):
    challenge = create_adoption_request(
        token=token,
        installation_uuid=uuid.uuid4(),
        app_version="2.0.0",
        app_build=17,
        hpke_public_key=_p256_public_key(),
        hpke_ciphersuite=HPKE_CIPHERSUITE,
    )
    return complete_adoption(
        request_id=challenge.request.id,
        challenge_response=challenge.request.expected_hmac_digest,
        confirmed=True,
    )


def test_reprovision_keeps_tablet_identity_and_assignment(operational_tablet):
    user, tablet = operational_tablet
    previous, credential = _adopt(user, tablet)
    check_in(
        installation=previous,
        credential=credential,
        app_version="1.0.0",
        app_build=8,
        build_supplied=True,
    )
    assignment_before = tablet.vehicle_assignments.filter(
        valid_until__isnull=True, ended_at__isnull=True
    ).first()

    invitation, token = initiate_installation_replacement(actor=user, tablet=tablet)
    assert invitation.tablet_id == tablet.id
    previous.refresh_from_db()
    assert previous.status == AppInstallation.Status.ACTIVE
    with CaptureQueriesContext(connection) as pending:
        history = installation_history(tablet, None)
    assert [label for _, label in history] == [
        "Re-provisioning initiated",
        "App build detected · 1.0.0 (8)",
        "FireDash adopted · 1.0.0",
    ]
    new_installation, new_credential = _reprovision(user, tablet, token)
    check_in(
        installation=new_installation,
        credential=new_credential,
        app_version="2.0.0",
        app_build=18,
        build_supplied=True,
    )
    with CaptureQueriesContext(connection) as completed:
        history = installation_history(tablet, None)
    assert len(completed) == len(pending) == 3
    assert [label for _, label in history] == [
        "New app build detected · 2.0.0 (17) → 2.0.0 (18)",
        "FireDash re-provisioned · 2.0.0 (17)",
        "Re-provisioning initiated",
        "App build detected · 1.0.0 (8)",
        "FireDash adopted · 1.0.0",
    ]

    tablet.refresh_from_db()
    previous.refresh_from_db()
    # Logical tablet identity and assignment are preserved (no new Tablet asset).
    assert Tablet.objects.filter(department=tablet.department).count() == 1
    assert Tablet.objects.filter(pk=tablet.pk).count() == 1
    assert AppInstallation.objects.filter(tablet=tablet).count() == 2
    assignment_after = tablet.vehicle_assignments.filter(
        valid_until__isnull=True, ended_at__isnull=True
    ).first()
    assert assignment_before.vehicle_id == assignment_after.vehicle_id
    assert previous.status == AppInstallation.Status.REPLACED
    assert new_installation.status == AppInstallation.Status.ACTIVE
    assert (
        AppInstallation.objects.filter(tablet=tablet, status=AppInstallation.Status.ACTIVE).count()
        == 1
    )
