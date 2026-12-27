# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from config.settings.base import *  # noqa: F403
from config.settings.env import get_typed_env

DEBUG = False
# Trust only Gunicorn requests accepted on the protected deployment socket.
TRUSTED_PROXY_UNIX_SOCKET = "/run/fire-backend/gunicorn.sock"

if not SECRET_KEY:  # noqa: F405
    raise RuntimeError("DJANGO_SECRET_KEY must be set in production.")

if not ALLOWED_HOSTS:  # noqa: F405
    raise RuntimeError("DJANGO_ALLOWED_HOSTS must be set in production.")

if not FIREDASH_PUBLIC_ORIGIN:  # noqa: F405
    raise RuntimeError("FIREDASH_PUBLIC_ORIGIN must be set in production.")
validate_public_origin(FIREDASH_PUBLIC_ORIGIN)  # noqa: F405

DATABASES = {
    "default": {
        "ENGINE": "django.contrib.gis.db.backends.postgis",
        "NAME": get_env("POSTGRES_DB", required=True),  # noqa: F405
        "USER": get_env("POSTGRES_USER", required=True),  # noqa: F405
        "PASSWORD": get_env("POSTGRES_PASSWORD", required=True),  # noqa: F405
        "HOST": get_env("POSTGRES_HOST", required=True),  # noqa: F405
        "PORT": get_typed_env("POSTGRES_PORT", int, default=5432),
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
    }
}

SECURE_SSL_REDIRECT = True
SECURE_HSTS_SECONDS = 31_536_000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True

STATICFILES_FINDERS = [
    "config.staticfiles.ProductionFiles",
    "config.staticfiles.ProductionApps",
]
