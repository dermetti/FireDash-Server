# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Shared tablet configuration serialization for the API and signed manifests."""

from apps.report_transfer.contract import configuration as report_transfer_configuration
from apps.tablets.models import AppInstallation


def tablet_configuration(*, installation: AppInstallation, vehicle) -> dict[str, object]:
    """Serialize an already authorized control-plane context."""
    from apps.feedback.services import configuration as feedback_configuration

    return {
        "installation_id": str(installation.id),
        "tablet_id": str(installation.tablet_id),
        "department_id": str(installation.tablet.department_id),
        "station_id": str(vehicle.station_id) if vehicle is not None else None,
        "vehicle_id": str(vehicle.id) if vehicle is not None else None,
        "report_transfer": report_transfer_configuration(),
        **(feedback_configuration(installation.tablet.department) if vehicle else {}),
    }
