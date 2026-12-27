# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import os

from config.settings.base import *  # noqa: F403
from config.settings.base import BASE_DIR
from config.settings.base import INSTALLED_APPS as BASE_APPS
from config.settings.base import REST_FRAMEWORK as BASE_REST_FRAMEWORK
from config.settings.base import SPECTACULAR_SETTINGS as BASE_SCHEMA
from config.settings.env import get_bool, get_env, get_typed_env

INSTALLED_APPS = [*BASE_APPS, "drf_spectacular_sidecar"]
SPECTACULAR_SETTINGS = {
    **BASE_SCHEMA,
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
}
API_DOCUMENTATION_ENABLED = True
REST_FRAMEWORK = {
    **BASE_REST_FRAMEWORK,
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
        "rest_framework.renderers.BrowsableAPIRenderer",
    ],
}

DEBUG = get_bool("DJANGO_DEBUG", default=True)
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"]
SECRET_KEY = get_env("DJANGO_SECRET_KEY", default="development-only-not-for-production")
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
STATIC_ROOT = str(BASE_DIR / "staticfiles")

DATABASES = {
    "default": {
        "ENGINE": "django.contrib.gis.db.backends.postgis",
        "NAME": get_env("POSTGRES_DB", default="fire_backend"),
        "USER": get_env("POSTGRES_USER", default="application_runtime"),
        "PASSWORD": get_env("POSTGRES_PASSWORD", default="fire_backend_dev"),
        "HOST": get_env("POSTGRES_HOST", default="127.0.0.1"),
        "PORT": get_typed_env("POSTGRES_PORT", int, default=5432),
    }
}

REFERENCE_DATA_QUARANTINE_ROOT = BASE_DIR / ".private" / "quarantine"
REFERENCE_DATA_SANITIZER_OUTPUT_ROOT = BASE_DIR / ".private" / "sanitizer-output"
REFERENCE_DATA_ACCEPTED_ROOT = BASE_DIR / ".private" / "fire-plans"

GDAL_LIBRARY_PATH = os.getenv("GDAL_LIBRARY_PATH")
GEOS_LIBRARY_PATH = os.getenv("GEOS_LIBRARY_PATH")
