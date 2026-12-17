# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Frozen predicate for accounts.0003 and authorization.0008."""


def redundant_department(user, db):
    if (
        not user.is_active
        or not user.password
        or user.password.startswith("!")
        or user.is_staff
        or user.is_superuser
        or user.system
        or user.suspended_at
        or user.offboarded_at
        or user.email.lower().endswith("@anonymized.invalid")
    ):
        return None
    departments = list(
        user.department_memberships.using(db)
        .exclude(status="REVOKED")
        .values_list("department_id", "status")[:2]
    )
    if len(departments) != 1 or departments[0][1] != "ACTIVE":
        return None
    department_id = departments[0][0]
    # Called only for multiple current authorities, so at least one station remains.
    if (
        user.station_admin_assignments.using(db)
        .exclude(status="REVOKED")
        .exclude(station__department_id=department_id, status="ACTIVE")
        .exists()
    ):
        return None
    return department_id
