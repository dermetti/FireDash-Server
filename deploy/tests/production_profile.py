# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Run with the isolated locked production interpreter, without pytest or database access."""

import os
import sys
from importlib import metadata, util
from pathlib import Path
from tempfile import TemporaryDirectory

import django
from django.conf import settings
from django.core.management import call_command
from django.urls import NoReverseMatch, reverse

if __name__ == "__main__":
    assert sys.flags.isolated and sys.prefix != sys.base_prefix
    assert util.find_spec("drf_spectacular_sidecar") is None
    try:
        metadata.distribution("drf-spectacular-sidecar")
    except metadata.PackageNotFoundError:
        pass
    else:
        raise AssertionError("Unexpected production sidecar")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.update(
        DJANGO_SETTINGS_MODULE="config.settings.production",
        DJANGO_SECRET_KEY="synthetic-only",
        DJANGO_ALLOWED_HOSTS="api.example.org",
        FIREDASH_PUBLIC_ORIGIN="https://api.example.org",
        POSTGRES_DB="unused",
        POSTGRES_USER="unused",
        POSTGRES_PASSWORD="unused",
        POSTGRES_HOST="unused.invalid",
    )
    settings.DATABASES = {"default": {"ENGINE": "django.db.backends.dummy"}}
    with TemporaryDirectory() as root:
        settings.STATIC_ROOT = root
        django.setup()
        from drf_spectacular.generators import SchemaGenerator
        from drf_spectacular.validation import validate_schema

        for name in ("openapi-schema", "openapi-docs"):
            try:
                reverse(name)
            except NoReverseMatch:
                pass
            else:
                raise AssertionError(name)
        schema = SchemaGenerator().get_schema(public=True)
        validate_schema(schema)
        assert len(schema["paths"]) == 17
        call_command("collectstatic", interactive=False, verbosity=0)
        assert (Path(root) / "vendor/bootstrap/bootstrap.min.css").is_file()
        assert not {"rest_framework", "drf_spectacular_sidecar"} & set(os.listdir(root))
