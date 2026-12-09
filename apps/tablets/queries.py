# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Read-only tablet query composition for the management UI and future dashboards.

These helpers never mutate state; mutations live in ``apps.tablets.services`` and
``apps.assignments.services``.
"""

from datetime import datetime

from django.db.models import Count, Exists, OuterRef, Prefetch, QuerySet

from apps.assignments.models import (
    TabletVehicleAssignment,
    effective_tablet_assignment_at,
    station_tablet_assignments,
)
from apps.organizations.models import Department, Station, Vehicle
from apps.tablets.models import AppInstallation, Tablet


def tablet_management_queries(department: Department, station: Station | None, at: datetime):
    tablets = Tablet.objects.filter(department=department)
    if station is None:
        return tablets, None
    assignments = station_tablet_assignments(station, at)
    conflicting_assignment = TabletVehicleAssignment.objects.filter(
        effective_tablet_assignment_at(at), tablet=OuterRef("pk")
    ).exclude(vehicle__station=station, vehicle__department=department)
    tablets = tablets.filter(
        Exists(assignments.filter(tablet=OuterRef("pk"))),
        ~Exists(conflicting_assignment),
    )
    return tablets, assignments


def tablet_status_counts(tablets: QuerySet[Tablet]) -> dict[str, int]:
    """Return asset-state counts for the authorized tablet queryset."""
    rows = tablets.values("status").annotate(total=Count("id"))
    counts = {row["status"]: row["total"] for row in rows}
    active = counts.get(Tablet.Status.ACTIVE, 0)
    inactive = counts.get(Tablet.Status.INACTIVE, 0)
    lost = counts.get(Tablet.Status.LOST, 0)
    retired = counts.get(Tablet.Status.RETIRED, 0)
    return {
        "total": sum(counts.values()),
        "operational": active + inactive + lost,
        "active": active,
        "inactive": inactive,
        "lost": lost,
        "retired": retired,
    }


def _open_operational_assignments():
    return TabletVehicleAssignment.objects.filter(
        valid_until__isnull=True,
        ended_at__isnull=True,
        vehicle__active=True,
        vehicle__station__active=True,
    )


def current_vehicle(tablet: Tablet, *, assignments=None) -> Vehicle | None:
    """Return the tablet's current vehicle within the supplied assignment scope."""
    if assignments is None:
        assignments = _open_operational_assignments()
    assignment = assignments.filter(tablet=tablet).select_related("vehicle__station").first()
    return assignment.vehicle if assignment is not None else None


def operationally_unassigned_tablets(department: Department):
    """Physical Tablet assets needing a valid operational Vehicle assignment."""
    operational_assignment = TabletVehicleAssignment.objects.filter(
        tablet=OuterRef("pk"),
        valid_until__isnull=True,
        ended_at__isnull=True,
        vehicle__active=True,
        vehicle__station__active=True,
        vehicle__department_id=department.id,
    )
    return (
        Tablet.objects.filter(
            department=department,
            status__in=(Tablet.Status.ACTIVE, Tablet.Status.INACTIVE),
        )
        .annotate(has_operational_assignment=Exists(operational_assignment))
        .filter(has_operational_assignment=False)
    )


def tablet_adoption_ready(tablet: Tablet) -> bool:
    """Presentation-only eligibility hint for the management UI.

    Mirrors the read-only prerequisites of ``_require_operational_tablet`` (the
    mutating service remains authoritative). This helper is NOT an authorization or
    integrity boundary: the service re-validates every rule before issuing an
    invitation, so a stale/racy "ready" hint can never bypass service validation.
    """
    if tablet.department.status != Department.Status.ACTIVE or not tablet.active:
        return False
    if tablet.status not in (Tablet.Status.INACTIVE, Tablet.Status.ACTIVE):
        return False
    return tablet.vehicle_assignments.filter(
        ended_at__isnull=True,
        valid_until__isnull=True,
        vehicle__active=True,
        vehicle__station__active=True,
        vehicle__department_id=tablet.department_id,
    ).exists()


def tablets_with_current_state(queryset, *, assignments=None):
    """Attach the current installation and open vehicle assignment for list rendering."""
    if assignments is None:
        assignments = _open_operational_assignments()
    return queryset.prefetch_related(
        Prefetch(
            "installations",
            queryset=AppInstallation.objects.filter(
                status__in=(AppInstallation.Status.ACTIVE, AppInstallation.Status.STALE)
            ),
            to_attr="current_installations",
        ),
        Prefetch(
            "vehicle_assignments",
            queryset=assignments.select_related("vehicle__station"),
            to_attr="current_assignment",
        ),
    )
