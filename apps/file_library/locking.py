# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Department serialization for library quotas, source edits and publications."""

import hashlib

from django.db import connection

FILE_DATASETS = {"department_files", "station_files"}


def department_for(library):
    return library.department if library.department_id else library.station.department


def lock_library_department(library):
    lock_department_sources(department_for(library).id)


def lock_department_sources(department_id, *, shared: bool = False):
    """Acquire inside atomic(), before scope/library or lifecycle row locks.

    Keep the historical advisory key so existing source writers serialize with
    upgraded workers during deployment. Shared readers can run concurrently
    while excluding changes to operational scope.
    """
    key = int.from_bytes(
        hashlib.sha256(f"library-capacity:{department_id}".encode()).digest()[:8],
        "big",
        signed=True,
    )
    with connection.cursor() as cursor:
        if shared:
            cursor.execute("SELECT pg_advisory_xact_lock_shared(%s)", [key])
        else:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [key])


def lock_file_scope(*, department, dataset_type_code):
    if dataset_type_code in FILE_DATASETS:
        lock_department_sources(department.id)
