# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import csv
import io
import zipfile
from pathlib import Path

import pytest

from apps.ingestion.parsers import ImportValidationError, parse_hydrants, parse_personnel
from apps.ingestion.pdf_packages import manifest_member_name, parse_pdf_package

ROOT = Path(__file__).resolve().parents[1] / "static" / "ingestion" / "templates"
DOCS = Path(__file__).resolve().parents[3] / "docs" / "formats" / "fire-plans-v1.md"


def test_structured_templates_are_utf8_and_parse_with_the_real_importers():
    hydrant_csv = (ROOT / "hydrants-v1.csv").read_bytes()
    hydrant_geojson = (ROOT / "hydrants-v1.geojson").read_bytes()
    personnel_csv = (ROOT / "personnel-v1.csv").read_bytes()
    assert parse_hydrants(payload=hydrant_csv, import_format="csv")
    assert parse_hydrants(payload=hydrant_geojson, import_format="geojson")
    assert parse_personnel(payload=personnel_csv, import_format="csv")


def test_hydrant_address_columns_are_normalized_and_legacy_schema_is_rejected():
    current = parse_hydrants(
        payload=(
            b"external_identifier,longitude,latitude,street,house_number,location,hydrant_type,diameter_mm,status\n"
            b"H-1,10.1,53.5,Strasse,7,Fahrbahn,underground,100,ACTIVE\n"
        ),
        import_format="csv",
    )
    with pytest.raises(ImportValidationError):
        parse_hydrants(
            payload=(
                b"external_identifier,longitude,latitude,hydrant_type,diameter_mm,status\n"
                b"H-2,10.2,53.6,underground,100,ACTIVE\n"
            ),
            import_format="csv",
        )

    assert current[0]["street"] == "Strasse"
    assert current[0]["house_number"] == "7"
    assert current[0]["location"] == "Fahrbahn"


def test_legacy_personnel_four_column_schema_is_rejected():
    with pytest.raises(ImportValidationError):
        parse_personnel(
            payload=(
                b"personnel_number,first_name,last_name,incident_commander_eligible\n"
                b"P-1,Ada,Lovelace,true\n"
            ),
            import_format="csv",
        )


def test_pdf_manifest_templates_have_the_exact_documented_columns():
    fire = (ROOT / "fire-plans-manifest-v1.csv").read_text(encoding="utf-8")
    klgv = (ROOT / "klgv-plans-manifest-v1.csv").read_text(encoding="utf-8")
    assert fire.splitlines()[0] == (
        "external_identifier,filename,object_name,address,postal_code,city,longitude,latitude,"
        "fsd_location,bmz_location,rwa_info,action"
    )
    assert klgv.splitlines()[0] == (
        "external_identifier,filename,object_name,address,postal_code,city,longitude,latitude,action"
    )
    assert not any(".xlsx" in value or ".xls" in value for value in (fire, klgv))
    assert fire.splitlines()[0] in DOCS.read_text(encoding="utf-8")


def test_pdf_manifest_templates_parse_with_the_real_package_importer():
    for name, domain in (
        ("fire-plans-manifest-v1.csv", "fire_plans"),
        ("klgv-plans-manifest-v1.csv", "klgv_plans"),
    ):
        manifest = (ROOT / name).read_bytes()
        rows = list(csv.DictReader(io.StringIO(manifest.decode("utf-8"))))
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr(manifest_member_name(domain), manifest)
            for row in rows:
                archive.writestr(row["filename"], b"test-pdf")
        assert parse_pdf_package(payload=payload.getvalue(), domain=domain)
