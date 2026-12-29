# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Literal installer configuration, narrow schema-1 migration, and runtime render.

No configuration is executed. Diagnostics contain names only, never values.
The frozen baseline is deployment history, not application defaults.
"""

import ipaddress
import json
import os
import re
import stat
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

BASELINE = json.loads(Path(__file__).with_name("legacy-schema-1.json").read_text())
SELECTORS = {
    "PUBLICATION_KEK_VERSION",
    "PUBLICATION_SIGNING_KEY_VERSION",
    "APPLICATION_SECRET_KEK_VERSION",
    "REPORT_TRANSFER_ACTIVE_KEY",
    "FEEDBACK_ACTIVE_KEY",
}
MANAGED = {
    "POSTGRES_DB",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "DJANGO_SECRET_KEY",
    "DJANGO_ALLOWED_HOSTS",
    "DJANGO_CSRF_TRUSTED_ORIGINS",
    "FIREDASH_PUBLIC_ORIGIN",
    "REFERENCE_DATA_ACCEPTED_GROUP",
    "TRUSTED_PROXY_IPS",
    "OUTBOUND_MAIL_HTTPS_PROXY",
    "REPORT_TRANSFER_ROOT",
} | SELECTORS
# Upper bounds keep tuning inside the existing upload/expansion/sandbox envelope.
OVERRIDES: dict[str, tuple[int | Decimal, int, int]] = {
    "MAX_INGEST_UPLOAD_BYTES": (1, 536870912, 268435456),
    "MAX_PDF_PACKAGE_DOCUMENTS": (1, 1000, 250),
    "FILE_LIBRARY_MAX_FILE_BYTES": (1, 104857600, 26214400),
    "REPORT_TRANSFER_MAX_REPORTS": (1, 100, 20),
    "REPORT_TRANSFER_SPOOL_MAX_BYTES": (1, 1024**5, 5 * 1024**3),
    "REPORT_TRANSFER_MIN_FREE_BYTES": (0, 1024**5, 2 * 1024**3),
    "OUTBOUND_MAIL_HTTP_CONNECT_TIMEOUT_SECONDS": (Decimal("0.1"), 120, 5),
    "OUTBOUND_MAIL_HTTP_READ_TIMEOUT_SECONDS": (Decimal("0.1"), 300, 15),
    "OUTBOUND_MAIL_SMTP_TIMEOUT_SECONDS": (Decimal("0.1"), 300, 15),
}
INSTALL_KEYS = {
    "FIREDASH_INSTALL_SCHEMA_VERSION",
    "FIREDASH_BASE_URL",
    "FIREDASH_TLS_CERT_PATH",
    "FIREDASH_TLS_KEY_PATH",
    "FIREDASH_OUTBOUND_MAIL_HTTPS_PROXY",
    "FIREDASH_REQUESTED_REF",
    "FIREDASH_LAST_SUCCESSFUL_SHA",
    "FIREDASH_SUCCESS_HISTORY",
    "FIREDASH_TLS_MODE",
    "FIREDASH_ACME_EMAIL",
    "FIREDASH_ACME_AGREE_TOS",
    "FIREDASH_TLS_WARNING_DAYS",
    "FIREDASH_TLS_CERTBOT_PATH",
    "FIREDASH_TLS_LINEAGE",
    "FIREDASH_TLS_ADOPT_DNS01",
    "FIREDASH_TLS_DNS_CREDENTIALS",
    "FIREDASH_TLS_DNS_BACKEND",
    "FIREDASH_TLS_DNS_PROVIDER",
    "FIREDASH_TLS_DNS_AUTHENTICATOR",
    "FIREDASH_TLS_DNS_PLUGIN_APPROVED",
    "FIREDASH_TLS_DNS_PROPAGATION_SECONDS",
    "FIREDASH_MIGRATION_ID",
    "FIREDASH_PREVIOUS_ORIGIN",
}
MIGRATION_KEYS = {"FIREDASH_MIGRATION_ID", "FIREDASH_PREVIOUS_ORIGIN"}
MIGRATION_JOURNAL = "domain-migration-recovery"
MIGRATION_ANNOUNCEMENT = "domain-transition.json"
KEY = re.compile(r"[A-Z][A-Z0-9_]*")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# Persistent files provisioned by secrets.sh or loaded by backup/restore units.
CREDENTIAL_FILES = {
    "database-owner-password",
    "backup-role-password",
    "publication-kek",
    "publication-signing-key",
    "publication-signing-public-key",
    "publication-signing-public-key-ring.json",
    "application-secret-kek-ring.json",
    "report-transfer-keyring.json",
    "feedback-keyring.json",
    "report-transfer-public-key.json",
    "feedback-public-key.json",
    "backup-pgpass",
    "restic-password",
}


class ConfigurationError(ValueError):
    pass


def fail(key, reason):
    raise ConfigurationError(f"{key}: {reason}")


def parse(text):
    result = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not KEY.fullmatch(key):
            fail(f"line {number}", "expected literal KEY=VALUE")
        if key in result:
            fail(key, "duplicate setting")
        # No quoting, expansion, shell operators, inline comments or whitespace.
        if any(c.isspace() or ord(c) < 32 or ord(c) > 126 for c in value) or any(
            c in value for c in "\"'`$;|&<>\\#(){}"
        ):
            fail(key, "expected literal value; shell syntax is forbidden")
        result[key] = value
    return result


def tls_repository_config(directory):
    remote = directory / "tls-backup.conf"
    local = directory / "domain-tls-backup.conf"
    if os.path.lexists(local):
        if os.path.lexists(remote):
            fail("TLS backup", "conflicting local and remote repositories")
        return local
    return remote


def read(path):
    return parse(path.read_text(encoding="ascii")) if path.exists() else {}


def normalize_origin(origin):
    if not origin.isascii() or any(c.isspace() or ord(c) < 33 for c in origin):
        fail("HTTPS origin", "expected a public DNS hostname")
    try:
        url = urlsplit(origin)
    except ValueError:
        fail("HTTPS origin", "expected a public DNS hostname")
    host = url.hostname or ""
    if (
        url.scheme != "https"
        or url.netloc.lower() != host
        or url.path not in ("", "/")
        or "?" in origin
        or "#" in origin
        or len(host) > 253
        or "." not in host
        or host.split(".")[-1].isdigit()
        or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        )
    ):
        fail("HTTPS origin", "expected a public DNS hostname")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return "https://" + host
    fail("HTTPS origin", "IP addresses are forbidden")


def origins(values):
    return tuple(
        values[key] for key in ("FIREDASH_BASE_URL", "FIREDASH_PREVIOUS_ORIGIN") if key in values
    )


def validate_overrides(values):
    for key, value in values.items():
        if key not in OVERRIDES:
            fail(key, "unknown or forbidden override; remove from overrides.env")
        minimum, maximum, _ = OVERRIDES[key]
        pattern = r"[0-9]+(?:\.[0-9]+)?" if "TIMEOUT" in key else r"[0-9]+"
        if not re.fullmatch(pattern, value):
            fail(key, "invalid numeric type")
        try:
            numeric = Decimal(value)
        except InvalidOperation:
            fail(key, "invalid numeric type")
        if not minimum <= numeric <= maximum:
            fail(key, "outside approved numeric range")
    effective = {k: Decimal(values.get(k, str(v[2]))) for k, v in OVERRIDES.items()}
    if effective["FILE_LIBRARY_MAX_FILE_BYTES"] > effective["MAX_INGEST_UPLOAD_BYTES"]:
        fail("FILE_LIBRARY_MAX_FILE_BYTES", "must not exceed MAX_INGEST_UPLOAD_BYTES")
    if (
        effective["OUTBOUND_MAIL_HTTP_CONNECT_TIMEOUT_SECONDS"]
        > effective["OUTBOUND_MAIL_HTTP_READ_TIMEOUT_SECONDS"]
    ):
        fail("OUTBOUND_MAIL_HTTP_CONNECT_TIMEOUT_SECONDS", "must not exceed read timeout")


def validate_credential_metadata(path, *, directory=False):
    info = path.lstat()
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    mode = 0o700 if directory else 0o600
    if (
        not expected_type(info.st_mode)
        or info.st_uid != 0
        or info.st_gid != 0
        or stat.S_IMODE(info.st_mode) != mode
    ):
        requirement = (
            "a real root:root 0700 directory" if directory else "regular root:root 0600 files"
        )
        fail("credentials", "requires " + requirement)


def validate_signing_key_staging(staging):
    validate_credential_metadata(staging, directory=True)
    for version in staging.iterdir():
        # rotate-publication-signing-key::valid_version accepts positive decimal
        # integers of at most 64 digits. Temporary .prepare trees are not retained
        # version directories and must be reviewed before installer preflight.
        if not re.fullmatch(r"[1-9][0-9]{0,63}", version.name):
            fail("credentials", "unrecognized signing-key staging version")
        validate_credential_metadata(version, directory=True)
        children = list(version.iterdir())
        if {child.name for child in children} != {"private", "public"}:
            fail("credentials", "signing-key staging requires only private and public files")
        for child in children:
            validate_credential_metadata(child)


def validate_files(directory):
    import grp

    if directory.is_symlink():
        fail("configuration directory", "symlinks are forbidden")
    if directory.exists():
        info = directory.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            fail("configuration directory", "requires root ownership and no group/other writes")
    for name in ("install.conf", "install.conf.pending", "overrides.env", "fire-backend.env"):
        path = directory / name
        if not path.exists() and not path.is_symlink():
            continue
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0:
            fail(name, "requires a regular root-owned file")
        expected_group = grp.getgrnam("fire_backend").gr_gid if name == "fire-backend.env" else 0
        if info.st_gid != expected_group or stat.S_IMODE(info.st_mode) != 0o640:
            fail(name, "requires configured owner/group and mode 0640")
    credentials = directory / "credentials"
    if credentials.exists() or credentials.is_symlink():
        validate_credential_metadata(credentials, directory=True)
        for path in credentials.iterdir():
            if path.name == "publication-signing-key-staging":
                validate_signing_key_staging(path)
            elif path.name in CREDENTIAL_FILES:
                validate_credential_metadata(path)
            else:
                fail("credentials", "unrecognized credential entry; review before retrying")


def validate_install(values):
    for key in values:
        if key not in INSTALL_KEYS:
            fail(key, "unknown install.conf setting; review before retrying")
    if values and values.get("FIREDASH_INSTALL_SCHEMA_VERSION") not in {"1", "2"}:
        fail("FIREDASH_INSTALL_SCHEMA_VERSION", "unsupported schema")
    if values.get("FIREDASH_TLS_MODE", "manual") not in {
        "manual",
        "letsencrypt-http01",
        "letsencrypt-dns01",
    }:
        fail("FIREDASH_TLS_MODE", "expected manual, letsencrypt-http01 or letsencrypt-dns01")
    if values.get("FIREDASH_TLS_ADOPT_DNS01", "no") not in {"yes", "no"}:
        fail("FIREDASH_TLS_ADOPT_DNS01", "expected yes or no")
    if (
        values.get("FIREDASH_TLS_ADOPT_DNS01") == "yes"
        and values.get("FIREDASH_TLS_MODE") != "letsencrypt-dns01"
    ):
        fail("FIREDASH_TLS_ADOPT_DNS01", "adoption requires DNS-01 mode")
    backend = values.get("FIREDASH_TLS_DNS_BACKEND", "")
    if backend not in {"", "certbot-multi", "certbot-existing"}:
        fail("FIREDASH_TLS_DNS_BACKEND", "expected certbot-multi or certbot-existing")
    if values.get("FIREDASH_TLS_DNS_PLUGIN_APPROVED", "no") not in {"yes", "no"}:
        fail("FIREDASH_TLS_DNS_PLUGIN_APPROVED", "expected yes or no")
    if backend:
        if values.get("FIREDASH_TLS_MODE") != "letsencrypt-dns01":
            fail("FIREDASH_TLS_DNS_BACKEND", "requires DNS-01 mode")
        if values.get("FIREDASH_TLS_DNS_PLUGIN_APPROVED") != "yes":
            fail(
                "FIREDASH_TLS_DNS_PLUGIN_APPROVED",
                "explicit privileged plugin/provenance approval required",
            )
        if (backend == "certbot-existing") != (values.get("FIREDASH_TLS_ADOPT_DNS01") == "yes"):
            fail(
                "FIREDASH_TLS_DNS_BACKEND",
                "existing requires adoption; multi requires fresh ownership",
            )
        auth = values.get("FIREDASH_TLS_DNS_AUTHENTICATOR", "")
        if backend == "certbot-existing" and not re.fullmatch(r"dns-[a-z][a-z0-9-]{0,48}", auth):
            fail("FIREDASH_TLS_DNS_AUTHENTICATOR", "explicit saved DNS authenticator required")
        provider = values.get("FIREDASH_TLS_DNS_PROVIDER", "")
        if (backend == "certbot-multi" or auth == "dns-multi") and not re.fullmatch(
            r"[a-z][a-z0-9]{0,31}", provider
        ):
            fail("FIREDASH_TLS_DNS_PROVIDER", "lowercase DNS provider identifier required")
    propagation = values.get("FIREDASH_TLS_DNS_PROPAGATION_SECONDS", "900")
    if not re.fullmatch(r"[0-9]{1,4}", propagation) or not 30 <= int(propagation) <= 1800:
        fail("FIREDASH_TLS_DNS_PROPAGATION_SECONDS", "expected 30 through 1800")
    if "FIREDASH_TLS_LINEAGE" in values and not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,252}", values["FIREDASH_TLS_LINEAGE"]
    ):
        fail("FIREDASH_TLS_LINEAGE", "invalid Certbot lineage name")
    warning = values.get("FIREDASH_TLS_WARNING_DAYS", "30")
    if not re.fullmatch(r"[0-9]{1,2}", warning) or not 1 <= int(warning) <= 60:
        fail("FIREDASH_TLS_WARNING_DAYS", "expected integer 1 through 60")
    if values.get("FIREDASH_ACME_AGREE_TOS", "no") not in {"yes", "no"}:
        fail("FIREDASH_ACME_AGREE_TOS", "expected yes or no")
    if (
        values.get("FIREDASH_TLS_MODE", "manual") != "manual"
        and values.get("FIREDASH_TLS_ADOPT_DNS01") != "yes"
    ):
        if not re.fullmatch(
            r"[A-Za-z0-9._+%-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}",
            values.get("FIREDASH_ACME_EMAIL", ""),
        ):
            fail("FIREDASH_ACME_EMAIL", "valid contact email required")
        if values.get("FIREDASH_ACME_AGREE_TOS") != "yes":
            fail("FIREDASH_ACME_AGREE_TOS", "explicit subscriber agreement acceptance required")
    for key in (
        "FIREDASH_TLS_CERT_PATH",
        "FIREDASH_TLS_KEY_PATH",
        "FIREDASH_TLS_CERTBOT_PATH",
        "FIREDASH_TLS_DNS_CREDENTIALS",
    ):
        if key in {"FIREDASH_TLS_CERTBOT_PATH", "FIREDASH_TLS_DNS_CREDENTIALS"} and not values.get(
            key
        ):
            continue
        if key in values and (
            not (values[key].startswith("/") or os.name == "nt" and os.path.isabs(values[key]))
            or not re.fullmatch(r"[A-Za-z0-9_./:-]+", values[key])
        ):
            fail(key, "requires an absolute path without Nginx metacharacters")
    if values:
        for key in (
            "FIREDASH_BASE_URL",
            "FIREDASH_TLS_CERT_PATH",
            "FIREDASH_TLS_KEY_PATH",
            "FIREDASH_REQUESTED_REF",
        ):
            if not values.get(key):
                fail(key, "missing installation identity")
    for key in ("FIREDASH_BASE_URL",):
        if key in values:
            url = urlsplit(values[key])
            if (
                url.scheme != "https"
                or not url.hostname
                or url.netloc != url.hostname
                or "." not in url.hostname
                or url.path
                or url.query
                or url.fragment
            ):
                fail(key, "requires HTTPS public origin")
    if "FIREDASH_LAST_SUCCESSFUL_SHA" in values and not re.fullmatch(
        r"[0-9a-f]{40}", values["FIREDASH_LAST_SUCCESSFUL_SHA"]
    ):
        fail("FIREDASH_LAST_SUCCESSFUL_SHA", "invalid release history")
    successful_releases(values)

    if MIGRATION_KEYS & values.keys():
        if (
            MIGRATION_KEYS - values.keys()
            or values.get("FIREDASH_TLS_MODE") != "letsencrypt-http01"
            or values.get("FIREDASH_TLS_LINEAGE", "firedash") != "firedash"
        ):
            fail("domain migration", "requires complete managed HTTP-01 transition state")
        try:
            if str(UUID(values["FIREDASH_MIGRATION_ID"])) != values["FIREDASH_MIGRATION_ID"]:
                raise ValueError
        except ValueError:
            fail("domain migration", "invalid migration ID")
        canonical, previous = origins(values)
        if canonical == previous or any(
            normalize_origin(origin) != origin for origin in origins(values)
        ):
            fail("domain migration", "requires two distinct normalized HTTPS origins")


def successful_releases(values):
    last = values.get("FIREDASH_LAST_SUCCESSFUL_SHA")
    if "FIREDASH_SUCCESS_HISTORY" not in values:
        return [last] if last else []
    history = values["FIREDASH_SUCCESS_HISTORY"].split(",")
    if (
        history[0] != last
        or len(history) > 3
        or len(set(history)) != len(history)
        or any(not re.fullmatch("[0-9a-f]{40}", sha) for sha in history)
    ):
        fail("FIREDASH_SUCCESS_HISTORY", "invalid or inconsistent deployment history")
    return history


def record_success(values, sha):
    validate_install(values)
    history = list(dict.fromkeys([sha, *successful_releases(values)]))[:3]
    updated = dict(
        values, FIREDASH_LAST_SUCCESSFUL_SHA=sha, FIREDASH_SUCCESS_HISTORY=",".join(history)
    )
    validate_install(updated)
    return updated


def prepare(old, install, overrides, *, host=None, proxy=None, password="", secret=""):
    validate_install(install)
    validate_overrides(overrides)
    previous_host = urlsplit(install.get("FIREDASH_BASE_URL", "")).hostname
    if old and not previous_host:
        fail("FIREDASH_BASE_URL", "existing runtime requires persisted installation identity")
    host = host or previous_host
    if not host:
        fail("FIREDASH_BASE_URL", "hostname unavailable")
    old_proxy = install.get(
        "FIREDASH_OUTBOUND_MAIL_HTTPS_PROXY", old.get("OUTBOUND_MAIL_HTTPS_PROXY", "")
    )
    if proxy is None:
        proxy = old_proxy
    variables = {
        "$outbound_mail_https_proxy": old_proxy,
        "$ingest_upload_bytes": "268435456",
        "$pdf_package_documents": "250",
    }
    configured = origins(install) or ("https://" + host,)
    origin_settings = {
        "DJANGO_ALLOWED_HOSTS": ",".join(urlsplit(origin).netloc for origin in configured),
        "DJANGO_CSRF_TRUSTED_ORIGINS": ",".join(configured),
        "FIREDASH_PUBLIC_ORIGIN": configured[0],
    }
    legacy = "MAX_PDF_INPUT_BYTES" in old
    expected_keys = set(BASELINE) if legacy else MANAGED - {"FEEDBACK_ACTIVE_KEY"}
    if old:
        for key in expected_keys - old.keys():
            fail(key, "missing managed setting; restore configuration before retrying")
    validate_overrides({key: value for key, value in old.items() if key in OVERRIDES})
    for key, value in old.items():
        if key in SELECTORS:
            pattern = (
                r"[A-Za-z0-9._-]{1,64}"
                if key in {"REPORT_TRANSFER_ACTIVE_KEY", "FEEDBACK_ACTIVE_KEY"}
                else VERSION
            )
            if not re.fullmatch(pattern, value):
                fail(key, "invalid protected selector")
        elif key in {"POSTGRES_PASSWORD", "DJANGO_SECRET_KEY"}:
            if not value:
                fail(key, "missing managed secret")
        elif key in OVERRIDES:
            default = str(OVERRIDES[key][2])
            if legacy and value != default and overrides.get(key) != value:
                fail(
                    key, "custom runtime value requires explicit matching approval in overrides.env"
                )
        elif key not in BASELINE or (not legacy and key not in MANAGED):
            fail(key, "unknown runtime setting; review before retrying")
        elif value != origin_settings.get(key, variables.get(BASELINE[key], BASELINE[key])):
            fail(key, "differs from installer baseline; review customization before retrying")
    result = {k: v for k, v in BASELINE.items() if k in MANAGED}
    result.update(
        {
            "POSTGRES_PASSWORD": password or old.get("POSTGRES_PASSWORD", ""),
            "DJANGO_SECRET_KEY": secret or old.get("DJANGO_SECRET_KEY", ""),
            **origin_settings,
            "OUTBOUND_MAIL_HTTPS_PROXY": proxy,
        }
    )
    if previous_host and host != previous_host:
        result.update(
            DJANGO_ALLOWED_HOSTS=host,
            DJANGO_CSRF_TRUSTED_ORIGINS="https://" + host,
            FIREDASH_PUBLIC_ORIGIN="https://" + host,
        )
    for key in SELECTORS:
        result[key] = old.get(key, "feedback-1" if key == "FEEDBACK_ACTIVE_KEY" else "1")
    result.update(overrides)
    # Re-parse the complete candidate to validate CLI/environment inputs as data too.
    parse("\n".join(f"{k}={v}" for k, v in result.items()))
    return result


def choose_install(directory, old, overrides):
    """Recover either side of an interrupted two-file configuration promotion."""
    current = directory / "install.conf"
    pending = directory / "install.conf.pending"
    errors = []
    for path in (current, pending):
        if not path.exists():
            continue
        values = read(path)
        try:
            validate_install(values)
            if old:
                prepare(old, values, overrides)
            return path, values
        except ConfigurationError as error:
            errors.append(error)
    if errors:
        raise errors[0]
    if old:
        fail("install.conf", "missing persisted installation identity")
    return current, {}


def main():
    directory = Path(os.environ.get("FIREDASH_ETC", "/etc/fire-backend"))
    validate_files(directory)
    old = read(directory / "fire-backend.env")
    overrides = read(directory / "overrides.env")
    command = sys.argv[1]
    if command != "check-files" and (
        os.path.lexists(directory / "tls" / MIGRATION_JOURNAL)
        or os.path.lexists(directory / MIGRATION_ANNOUNCEMENT)
    ):
        fail("domain migration", "resolve and finalize with firedash-migrate-domain first")
    # Parse both files even when only one is used for interrupted-run recovery.
    for name in ("install.conf", "install.conf.pending"):
        validate_install(read(directory / name))
    validate_overrides(overrides)
    install_path, install = choose_install(directory, old, overrides)
    if command != "check-files" and MIGRATION_KEYS & install.keys():
        fail("domain migration", "resolve and finalize with firedash-migrate-domain first")
    if command == "record-success":
        if install_path != directory / "install.conf" or not install:
            fail("install.conf", "cannot finalize an incomplete configuration")
        for key, value in record_success(install, os.environ["FIREDASH_RESOLVED_SHA"]).items():
            print(f"{key}={value}")
        return
    if command == "install-source":
        print(install_path.as_posix())
        return
    if command in {"check-files", "check-installer"}:
        if old:
            prepare(old, install, overrides)
        return
    for key in INSTALL_KEYS:
        if key in os.environ:
            parse(f"{key}={os.environ[key]}")
    candidate_install = dict(install)
    for key in (
        "FIREDASH_BASE_URL",
        "FIREDASH_TLS_CERT_PATH",
        "FIREDASH_TLS_KEY_PATH",
        "FIREDASH_REQUESTED_REF",
        "FIREDASH_TLS_MODE",
        "FIREDASH_ACME_EMAIL",
        "FIREDASH_ACME_AGREE_TOS",
        "FIREDASH_TLS_WARNING_DAYS",
        "FIREDASH_TLS_CERTBOT_PATH",
        "FIREDASH_TLS_LINEAGE",
        "FIREDASH_TLS_ADOPT_DNS01",
        "FIREDASH_TLS_DNS_CREDENTIALS",
        "FIREDASH_TLS_DNS_BACKEND",
        "FIREDASH_TLS_DNS_PROVIDER",
        "FIREDASH_TLS_DNS_AUTHENTICATOR",
        "FIREDASH_TLS_DNS_PLUGIN_APPROVED",
        "FIREDASH_TLS_DNS_PROPAGATION_SECONDS",
    ):
        if key in os.environ:
            candidate_install[key] = os.environ[key]
    if candidate_install:
        candidate_install["FIREDASH_INSTALL_SCHEMA_VERSION"] = "2"
        validate_install(candidate_install)
    if install and (
        candidate_install.get("FIREDASH_BASE_URL") != install["FIREDASH_BASE_URL"]
        or os.environ.get("FIREDASH_HOST", install["FIREDASH_BASE_URL"][8:])
        not in ("", install["FIREDASH_BASE_URL"][8:])
    ):
        fail("FIREDASH_BASE_URL", "established hostname changes require firedash-migrate-domain")
    proxy = os.environ.get("FIREDASH_OUTBOUND_MAIL_HTTPS_PROXY")
    if proxy:
        url = urlsplit(proxy)
        if url.scheme not in {"http", "https"} or not url.hostname:
            fail("FIREDASH_OUTBOUND_MAIL_HTTPS_PROXY", "invalid proxy URL")
    result = prepare(
        old,
        install,
        overrides,
        host=os.environ.get("FIREDASH_HOST"),
        proxy=os.environ.get("FIREDASH_OUTBOUND_MAIL_HTTPS_PROXY"),
        password=os.environ.get("FIREDASH_RUNTIME_PASSWORD", ""),
        secret=os.environ.get("FIREDASH_DJANGO_SECRET", ""),
    )
    if command == "render":
        if not result["POSTGRES_PASSWORD"] or not result["DJANGO_SECRET_KEY"]:
            fail("managed secrets", "unavailable")
        sys.stdout.write("".join(f"{k}={v}\n" for k, v in result.items()))
    elif command != "prepare":
        fail("configuration command", "unsupported")


if __name__ == "__main__":
    try:
        main()
    except (ConfigurationError, OSError, UnicodeError, KeyError, ValueError):
        error = sys.exc_info()[1]
        message = (
            str(error)
            if isinstance(error, ConfigurationError)
            else "configuration: cannot validate protected files"
        )
        print("firedash error: " + message, file=sys.stderr)
        sys.exit(1)
