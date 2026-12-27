# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Restrict collection at the destination namespace boundary, including prefixed sources."""

from django.contrib.staticfiles.finders import AppDirectoriesFinder, FileSystemFinder

EXCLUDED = ("rest_framework", "drf_spectacular_sidecar")


def allowed(entries):
    for path, storage in entries:
        destination = getattr(storage, "prefix", None) or path
        if destination.split("/", 1)[0] not in EXCLUDED:
            yield path, storage


class ProductionFiles(FileSystemFinder):
    def list(self, ignore_patterns):
        return allowed(super().list(ignore_patterns))


class ProductionApps(AppDirectoriesFinder):
    def list(self, ignore_patterns):
        return allowed(super().list(ignore_patterns))
