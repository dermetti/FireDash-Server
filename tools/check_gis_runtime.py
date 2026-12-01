# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Fail CI early if the minimal runtime packages cannot support GeoDjango."""

from math import isclose

from django.conf import settings


def main() -> None:
    # Load configured native-library paths before importing GDAL (also on Windows).
    _ = settings.INSTALLED_APPS
    from django.contrib.gis.gdal import GDAL_VERSION, CoordTransform, DataSource, SpatialReference
    from django.contrib.gis.geos import Point

    point = Point(13.4, 52.5, srid=4326)
    point.transform(CoordTransform(SpatialReference(4326), SpatialReference(3857)))
    if not isclose(point.x, 1491681.1766, abs_tol=0.01):
        raise RuntimeError("GDAL/PROJ coordinate transformation unavailable")
    point.transform(4326)
    if not isclose(point.y, 52.5, abs_tol=1e-8) or not point.valid:
        raise RuntimeError("GEOS or reverse coordinate transformation unavailable")
    # EPSG lookup exercises PROJ's database; parsing also checks the GeoJSON driver.
    source = DataSource('{"type":"FeatureCollection","features":[]}')
    if len(source) != 1:
        raise RuntimeError("GDAL GeoJSON driver unavailable")
    print(f"GDAL {GDAL_VERSION}: GEOS, EPSG/PROJ data, GeoJSON and transformations available")


if __name__ == "__main__":
    main()
