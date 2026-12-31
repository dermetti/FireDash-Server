# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from pathlib import Path

import pytest
from django.conf import settings
from django.urls import reverse


def test_openapi_schema_route_remains_public_and_valid(client):
    assert client.get("/api/v1/docs/").status_code == 404
    response = client.get(reverse("openapi-schema"), HTTP_ACCEPT="application/vnd.oai.openapi+json")
    assert response.status_code == 200
    schema = response.json()
    assert schema["openapi"] == "3.1.0"
    assert schema["paths"]
    assert schema["info"]["title"] == "FireDash Provisioning API"


@pytest.mark.parametrize("profile", ["development", "production"])
def test_interfaces_in_fresh_interpreter(profile):
    # DRF binds renderer defaults at class import. Never reuse pytest's URL resolver.
    import subprocess
    import sys

    subprocess.run(
        [sys.executable, "-m", "config.tests.test_api_documentation"],
        env={
            "DJANGO_SETTINGS_MODULE": f"config.settings.{profile}",
            "DJANGO_DEBUG": "false",
            "DJANGO_SECRET_KEY": "synthetic-only",
            "DJANGO_ALLOWED_HOSTS": "api.example.org",
            "FIREDASH_PUBLIC_ORIGIN": "https://api.example.org",
            "POSTGRES_DB": "unused",
            "POSTGRES_USER": "unused",
            "POSTGRES_PASSWORD": "unused",
            "POSTGRES_HOST": "unused.invalid",
        },
        check=True,
        timeout=30,
    )


if __name__ == "__main__":
    import django

    settings.DATABASES = {"default": {"ENGINE": "django.db.backends.dummy"}}
    django.setup()
    from tempfile import TemporaryDirectory

    from django.core.management import call_command
    from django.test import Client, override_settings
    from django.urls import NoReverseMatch
    from drf_spectacular.generators import SchemaGenerator
    from drf_spectacular.validation import validate_schema
    from rest_framework.renderers import BaseRenderer, JSONRenderer

    from apps.tablets.api import OctetStreamRenderer
    from apps.tablets.api_urls import urlpatterns

    production = settings.SETTINGS_MODULE == "config.settings.production"
    assert "drf_spectacular_sidecar" not in settings.INSTALLED_APPS
    with TemporaryDirectory() as scratch:
        root = Path(scratch) / "output"
        extra = Path(scratch) / "input"
        for name in (
            "rest_framework",
            "drf_spectacular_sidecar",
            "nested/rest_framework",
            "rest_framework_other",
        ):
            (extra / name).mkdir(parents=True)
            (extra / name / "fixture").touch()
        with override_settings(
            STATIC_ROOT=str(root), STATICFILES_DIRS=[*settings.STATICFILES_DIRS, extra]
        ):
            call_command("collectstatic", interactive=False, verbosity=0)
        for path in (
            "admin/css/base.css",
            "gis/js/OLMapWidget.js",
            "vendor/bootstrap/bootstrap.min.css",
            "portal/consolidation.css",
            "nested/rest_framework/fixture",
            "rest_framework_other/fixture",
        ):
            assert (root / path).is_file(), path
        for name in ("rest_framework", "drf_spectacular_sidecar"):
            assert (root / name).exists() != production
        if not production:
            assert (root / "rest_framework/js/bootstrap.min.js").is_file()
    assert not settings.DEBUG
    client = Client(HTTP_HOST="api.example.org" if production else "localhost")
    if not production:
        test_openapi_schema_route_remains_public_and_valid(client)
    for route in ("docs", "schema") if production else ("docs",):
        try:
            reverse("openapi-" + route)
        except NoReverseMatch:
            pass
        else:
            raise AssertionError(route)
        for query in ("", "?format=json"):
            assert client.get("/api/v1/" + route + "/" + query, secure=True).status_code == 404

    assert len(urlpatterns) == 17
    for pattern in urlpatterns:
        expected: list[type[BaseRenderer]] = [JSONRenderer]
        if pattern.name in ("api-dataset-download", "api-document-artifact-download"):
            expected.append(OctetStreamRenderer)
        view = getattr(pattern.callback, "cls", None)
        assert view and list(view.renderer_classes) == expected
    schema = SchemaGenerator().get_schema(public=True)
    validate_schema(schema)
    assert schema["openapi"] == "3.1.0" and len(schema["paths"]) == 17
    for endpoint in ("report-submissions", "feedback-submissions"):
        path = "/api/v1/tablet/" + endpoint
        for accept, status in (("text/html", 406), ("application/json", 403)):
            response = client.post(path, secure=True, HTTP_ACCEPT=accept)
            assert response.status_code == status, (endpoint, response.status_code)
            assert response["Content-Type"] == "application/problem+json"
    response = client.post(
        "/api/v1/adoption/preview", {}, content_type="application/json", secure=True
    )
    assert response.status_code == 400
    assert response.json()["code"] == "invalid"
