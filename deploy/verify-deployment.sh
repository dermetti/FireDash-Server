#!/usr/bin/env bash
# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# Standalone deployment verification. Exit non-zero if any check fails.
set -Euo pipefail

SELF_DIR=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(CDPATH= cd -- "$SELF_DIR/.." && pwd)

# shellcheck source=lib/common.sh
source "$SELF_DIR/lib/common.sh"
# shellcheck source=lib/postgresql.sh
source "$SELF_DIR/lib/postgresql.sh"
# shellcheck source=lib/secrets.sh
source "$SELF_DIR/lib/secrets.sh"
# shellcheck source=lib/report-transfer.sh
source "$SELF_DIR/lib/report-transfer.sh"
# shellcheck source=lib/verify-report-transfer.sh
source "$SELF_DIR/lib/verify-report-transfer.sh"

FAIL=0
fail() { log_err "FAIL: $*"; FAIL=$((FAIL + 1)); }
ok() { log "OK: $*"; }

require_root
TLS_BACKUP_LOCK_ARGS=()
case "$*" in
    '') ;;
    --installer-lock-fd=9) TLS_BACKUP_LOCK_ARGS=(--installer-lock-fd=9) ;;
    *) die "unsupported deployment verifier arguments" ;;
esac

# -------- derive context --------
HOST=$(hostname_from_url "$(env_value "$INSTALL_CONF" FIREDASH_BASE_URL)")
RELEASE=$(readlink -f "$CURRENT_LINK")
OWNER_PW=$(read_secret "$SECRET_DIR/database-owner-password")
BACKUP_PW=$(read_secret "$SECRET_DIR/backup-role-password")
RUNTIME_PW=$(env_value "$ENV_FILE" POSTGRES_PASSWORD)

# -------- helpers --------
pg_as() { # role password statement...
    local role=$1 pw=$2 stmt=$3
    PGPASSWORD="$pw" psql -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$role" -d fire_backend -tAc "$stmt"
}

# Privileged cluster-level introspection via the postgres OS identity. Used only
# where non-superuser roles (e.g. database_owner) lack catalog visibility.
pg_as_postgres() { # statement...
    runuser -u postgres -- psql -v ON_ERROR_STOP=1 -d postgres -tAc "$1"
}

# shellcheck source=lib/verify-postgresql.sh
source "$SELF_DIR/lib/verify-postgresql.sh"

# -------- host --------
log "=== host ==="
is_debian_13 && ok "Debian 13" || fail "not Debian 13"
is_amd64 && ok "amd64" || fail "not amd64"
is_systemd && ok "systemd PID 1" || fail "systemd is not PID 1"
for b in psql nginx curl openssl restic git nsenter; do
    command -v "$b" >/dev/null 2>&1 && ok "binary $b" || fail "binary $b missing"
done
[[ $(psql --version 2>/dev/null | grep -oE '[0-9]+' | head -n1) == 17 ]] && ok "PostgreSQL 17" || fail "PostgreSQL is not version 17"

# -------- database --------
log "=== database ==="
for r in database_owner application_runtime backup_role; do
    if pg_as database_owner "$OWNER_PW" "SELECT 1 FROM pg_roles WHERE rolname='$r'" | grep -q 1; then
        ok "role $r exists"
    else
        fail "role $r missing"
    fi
done
runtime_attrs=$(pg_as database_owner "$OWNER_PW" "SELECT NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls) FROM pg_roles WHERE rolname='application_runtime'")
[[ $runtime_attrs == t ]] && ok "application_runtime attributes hardened" || fail "application_runtime has unsafe attributes"

database_locale=$(pg_as_postgres "SELECT pg_encoding_to_char(encoding) || '|' || datcollate || '|' || datctype FROM pg_database WHERE datname='fire_backend'")
if firedash_database_locale_supported "$database_locale"; then
    ok "fire_backend UTF8 / C.utf8 database locale"
else
    fail "fire_backend encoding/locale must be $(firedash_database_locale) (got: $database_locale)"
fi

pg_as database_owner "$OWNER_PW" "SELECT 1 FROM pg_extension WHERE extname='postgis'" | grep -q 1 && ok "postgis installed" || fail "postgis missing"
pg_as database_owner "$OWNER_PW" "SELECT 1 FROM pg_extension WHERE extname='btree_gist'" | grep -q 1 && ok "btree_gist installed" || fail "btree_gist missing"

# roles.sql reapplies table privileges only for database_owner-owned FireDash
# relations. The PostGIS compatibility relations must stay extension-owned so
# that reapplying grants does not attempt an invalid ownership-crossing GRANT.
for relation in spatial_ref_sys geometry_columns geography_columns; do
    relation_owner=$(pg_as database_owner "$OWNER_PW" "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = 'public.$relation'::regclass")
    [[ $relation_owner != database_owner && -n $relation_owner ]] \
        && ok "PostGIS relation $relation remains extension-owned" \
        || fail "PostGIS relation $relation unexpectedly owned by database_owner"
done

runtime_data_access=$(pg_as database_owner "$OWNER_PW" "SELECT has_table_privilege('application_runtime', 'public.organizations_department', 'SELECT') AND has_table_privilege('application_runtime', 'public.organizations_department', 'INSERT') AND has_table_privilege('application_runtime', 'public.organizations_department', 'UPDATE') AND has_table_privilege('application_runtime', 'public.organizations_department', 'DELETE')")
[[ $runtime_data_access == t ]] && ok "runtime retains application-table DML" || fail "runtime lost application-table DML"
backup_data_access=$(pg_as database_owner "$OWNER_PW" "SELECT has_table_privilege('backup_role', 'public.organizations_department', 'SELECT')")
[[ $backup_data_access == t ]] && ok "backup retains application-table SELECT" || fail "backup lost application-table SELECT"

# HBA verification needs cluster-level visibility (pg_hba_file_rules), which
# database_owner lacks by design. Use the postgres OS identity, and report an
# introspection failure distinctly from a bad-auth failure.
if ! hba_rows=$(pg_as_postgres "SELECT user_name[1] || '|' || database[1] || '|' || coalesce(address,'') || '|' || coalesce(netmask,'') || '|' || coalesce(auth_method,'') || '|' || coalesce(error,'') || '|' || line_number FROM pg_hba_file_rules WHERE user_name && ARRAY['database_owner','application_runtime','backup_role'] ORDER BY line_number"); then
    fail "unable to inspect pg_hba_file_rules"
else
    for r in database_owner application_runtime backup_role; do
        row=$(printf '%s\n' "$hba_rows" | grep "^$r|" || true)
        if [[ -z $row ]]; then
            fail "HBA $r: FireDash rule missing"
            continue
        fi
        IFS='|' read -r _u db addr mask auth err ln <<<"$row"
        if [[ $db == fire_backend && $addr == 127.0.0.1 && $mask == 255.255.255.255 && $auth == scram-sha-256 && -z $err ]]; then
            ok "HBA $r: fire_backend 127.0.0.1/32 scram-sha-256"
        else
            fail "HBA $r: unexpected rule (db=$db addr=$addr mask=$mask auth=$auth err=$err)"
        fi
    done

    fire_max=$(printf '%s\n' "$hba_rows" | awk -F'|' '{print $NF}' | sort -n | tail -n1)
    broad_min=$(pg_as_postgres "SELECT min(line_number) FROM pg_hba_file_rules WHERE type='host' AND user_name @> ARRAY['all'] AND database @> ARRAY['all'] AND address='127.0.0.1'")
    if [[ -n $fire_max && ( -z $broad_min || $fire_max -lt $broad_min ) ]]; then
        ok "FireDash HBA rules precede broader host rules"
    else
        fail "FireDash HBA rules do not precede broader host rules"
    fi
fi

# login checks
pg_as application_runtime "$RUNTIME_PW" "SELECT 1" >/dev/null && ok "runtime login" || fail "runtime login failed"
pg_as database_owner "$OWNER_PW" "SELECT 1" >/dev/null && ok "database_owner login" || fail "database_owner login failed"
pg_as backup_role "$BACKUP_PW" "SELECT 1" >/dev/null && ok "backup_role login" || fail "backup_role login failed"

# -------- audit immutability --------
log "=== audit immutability ==="
trigger_func=$(pg_as database_owner "$OWNER_PW" "SELECT p.proname FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid WHERE t.tgname='audit_event_immutable' AND t.tgrelid='audit_event'::regclass")
trigger_enabled=$(pg_as database_owner "$OWNER_PW" "SELECT tgenabled FROM pg_trigger WHERE tgname='audit_event_immutable' AND tgrelid='audit_event'::regclass")
[[ $trigger_func == reject_audit_event_mutation ]] && ok "audit_event_immutable trigger attached to reject_audit_event_mutation" || fail "audit trigger function mismatch (got: $trigger_func)"
[[ $trigger_enabled == O || $trigger_enabled == A ]] && ok "audit_event_immutable trigger enabled" || fail "audit trigger missing/disabled (got: $trigger_enabled)"

# Check effective grants without attempting operational table mutations.
if PGPASSWORD="$OWNER_PW" psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 \
    -U database_owner -d fire_backend -f "$SELF_DIR/postgresql/verify-privileges.sql"; then
    ok "effective runtime and backup privilege boundaries"
else
    fail "effective database privileges unsafe or could not be inspected"
fi

# The audit trigger is statement-level: no row scan or row mutation is needed.
expect_sqlstate database_owner "$OWNER_PW" P0001 "DELETE FROM public.audit_event WHERE false"

# -------- backup --------
log "=== backup ==="
dump=$(mktemp /var/lib/fire-backend/backup-staging/verify-dump.XXXXXX)
chmod 600 "$dump"
if PGPASSWORD="$BACKUP_PW" pg_dump --format=custom --file="$dump" --host=127.0.0.1 --username=backup_role fire_backend >/dev/null 2>&1; then
    ok "backup_role pg_dump (with data)"
else
    fail "backup_role pg_dump failed"
fi
if pg_restore --list "$dump" >/dev/null 2>&1; then
    ok "pg_restore --list"
else
    fail "pg_restore --list failed"
fi
rm -f "$dump"

# -------- application --------
log "=== application ==="
[[ -L $CURRENT_LINK ]] && ok "current symlink exists" || fail "current symlink missing"
[[ -n $RELEASE && $RELEASE == /srv/firedash/releases/* ]] && ok "current resolves to $RELEASE" || fail "current resolves unexpectedly"
[[ -x "$RELEASE/venv/bin/python" ]] && ok "release venv python" || fail "release venv python missing"
[[ -e "$RELEASE/.firedash-release-complete" ]] && ok "release completion marker" || fail "release completion marker missing"

# gunicorn console script: must be executable and its shebang interpreter must resolve.
gunicorn_bin="$RELEASE/venv/bin/gunicorn"
if [[ -x $gunicorn_bin ]]; then
    ok "gunicorn executable"
    gunicorn_shebang=$(head -n1 "$gunicorn_bin" 2>/dev/null)
    gunicorn_interp="${gunicorn_shebang#\#!}"
    gunicorn_interp="${gunicorn_interp%% *}"
    if [[ -n $gunicorn_interp && -e $gunicorn_interp ]]; then
        ok "gunicorn shebang interpreter resolves ($gunicorn_interp)"
    else
        fail "gunicorn shebang interpreter does not resolve ($gunicorn_interp)"
    fi
else
    fail "gunicorn missing or not executable"
fi

# exact deployed SHA
EXPECTED_SHA=${FIREDASH_RESOLVED_SHA:-}
[[ -n $EXPECTED_SHA ]] || EXPECTED_SHA=$(env_value "$INSTALL_CONF" FIREDASH_LAST_SUCCESSFUL_SHA)
if [[ -n $EXPECTED_SHA ]]; then
    if [[ $RELEASE == /srv/firedash/releases/$EXPECTED_SHA ]]; then
        ok "current points to expected SHA $EXPECTED_SHA"
    else
        fail "current points to $RELEASE, expected /srv/firedash/releases/$EXPECTED_SHA"
    fi
else
    log_warn "exact-SHA verification unavailable (no FIREDASH_RESOLVED_SHA or FIREDASH_LAST_SUCCESSFUL_SHA)"
fi

(
    FAIL=0
    export DJANGO_SETTINGS_MODULE=config.settings.production
    load_env_file "$ENV_FILE" || exit 1
    if "$RELEASE/venv/bin/python" "$RELEASE/manage.py" check --deploy >/dev/null 2>&1; then
        ok "check --deploy"
    else
        fail "check --deploy failed"
    fi
    if "$RELEASE/venv/bin/python" "$RELEASE/manage.py" migrate --check >/dev/null 2>&1; then
        ok "migrate --check"
    else
        fail "migrate --check failed"
    fi
    if runuser -u fire_backend -- "$RELEASE/venv/bin/python" "$RELEASE/manage.py" verify_library_pdf_sanitizer; then
        ok "native PDF pipeline smoke check"
    else
        fail "native PDF pipeline smoke check failed"
    fi
    # fail() updates a subshell-local counter; propagate it to the parent.
    [[ $FAIL -eq 0 ]]
) || fail "Django deployment checks failed"

# -------- systemd --------
log "=== systemd ==="
for unit in fire-backend.socket fire-backend.service fire-publication-delivery.service fire-publication-build.service fire-publication-build.socket fire-publication-build.timer fire-publication-maintenance.service fire-publication-maintenance.timer fire-import-staging-maintenance.service fire-import-staging-maintenance.timer fire-temporary-assignment-expiry.service fire-temporary-assignment-expiry.timer fire-stale-installation.service fire-stale-installation.timer fire-pdf-sanitizer@.service fire-pdf-sanitizer-broker.socket fire-pdf-sanitizer-broker@.service fire-backup.service fire-backup.timer fire-backup-prune.service fire-backup-prune.timer fire-restore.service; do
    [[ -f /etc/systemd/system/$unit ]] && ok "unit $unit installed" || fail "unit $unit missing"
done
[[ $(systemctl is-enabled fire-backend.socket 2>/dev/null) == enabled ]] && ok "fire-backend.socket enabled" || fail "fire-backend.socket not enabled"
[[ $(systemctl is-enabled fire-pdf-sanitizer-broker.socket 2>/dev/null) == enabled ]] && ok "fire-pdf-sanitizer-broker.socket enabled" || fail "fire-pdf-sanitizer-broker.socket not enabled"
[[ $(systemctl is-active fire-pdf-sanitizer-broker.socket 2>/dev/null) == active ]] && ok "fire-pdf-sanitizer-broker.socket active" || fail "fire-pdf-sanitizer-broker.socket not active"
[[ $(systemctl is-enabled fire-backend.service 2>/dev/null) != enabled ]] && ok "fire-backend.service not directly enabled" || fail "fire-backend.service should not be enabled"
for t in fire-publication-build.timer fire-publication-maintenance.timer fire-import-staging-maintenance.timer fire-temporary-assignment-expiry.timer fire-stale-installation.timer; do
    [[ $(systemctl is-enabled "$t" 2>/dev/null) == enabled ]] && ok "$t enabled" || fail "$t not enabled"
done
[[ $(systemctl is-enabled fire-publication-delivery.service 2>/dev/null) == enabled ]] && ok "fire-publication-delivery.service enabled" || fail "fire-publication-delivery.service not enabled"
[[ $(systemctl is-active fire-publication-delivery.service 2>/dev/null) == active ]] && ok "fire-publication-delivery.service active" || fail "fire-publication-delivery.service not active"
[[ $(systemctl is-enabled fire-publication-build.socket 2>/dev/null) == enabled ]] && ok "fire-publication-build.socket enabled" || fail "fire-publication-build.socket not enabled"
[[ $(systemctl is-active fire-publication-build.socket 2>/dev/null) == active ]] && ok "fire-publication-build.socket active" || fail "fire-publication-build.socket not active"
if systemctl cat fire-publication-build.socket 2>/dev/null | grep -q '^SocketGroup=fire_backend' \
    && systemctl cat fire-publication-build.socket 2>/dev/null | grep -q '^SocketMode=0660' \
    && systemctl cat fire-publication-build.socket 2>/dev/null | grep -q '^FileDescriptorName=publication-build-wake'; then
    ok "publication build wake socket is limited to fire_backend"
else
    fail "publication build wake socket permissions unexpected"
fi
if systemctl cat fire-publication-build.timer 2>/dev/null | grep -q '^OnCalendar=\*-\*-\* 00:05:00'; then
    ok "publication build timer is scheduled nightly at 00:05"
else
    fail "publication build timer schedule unexpected"
fi
if [[ $(stat -c '%U:%G:%a' /run/fire-backend/publication-build.sock 2>/dev/null) == "root:fire_backend:660" ]]; then
    ok "publication build wake socket owner/group/mode is constrained"
else
    fail "publication build wake socket owner/group/mode unexpected"
fi
if systemctl is-enabled fire-publication-worker.timer 2>/dev/null | grep -q enabled; then
    fail "obsolete fire-publication-worker.timer is enabled"
else
    ok "obsolete fire-publication-worker.timer retired"
fi
if systemctl is-active --quiet fire-publication-worker.service; then
    fail "obsolete fire-publication-worker.service is active"
else
    ok "obsolete fire-publication-worker.service is inactive"
fi

# Read manager-effective values, including overrides, without emitting secrets.
if python3 "$SELF_DIR/lib/verify_systemd.py"; then
    ok "effective service identities, isolation, credentials, limits and sockets"
else
    fail "unsafe or uninspectable effective systemd security configuration"
fi
# Command checks remain separate from the principal effective security checks.
if systemctl cat fire-publication-delivery.service 2>/dev/null | grep -q -- '--delivery --forever --poll-seconds 2'; then
    ok "publication delivery command configured"
else
    fail "publication delivery command unexpected"
fi
if systemctl cat fire-publication-build.service 2>/dev/null | grep -q -- 'process_publication_jobs --build'; then
    ok "publication build command configured"
else
    fail "publication build command unexpected"
fi
if [[ $(systemctl show --property=User --value fire-import-staging-maintenance.service 2>/dev/null) == fire_backend ]] \
    && [[ $(systemctl show --property=Group --value fire-import-staging-maintenance.service 2>/dev/null) == fire_backend ]] \
    && systemctl cat fire-import-staging-maintenance.service 2>/dev/null | grep -qx 'ExecStart=/srv/firedash/current/venv/bin/python manage.py cleanup_import_staging' \
    && systemctl cat fire-import-staging-maintenance.service 2>/dev/null | grep -qx 'ReadWritePaths=/var/lib/fire-backend/import-staging'; then
    ok "import staging maintenance runs as fire_backend with narrow staging access"
else
    fail "import staging maintenance identity or staging access unexpected"
fi
if systemctl cat fire-publication-maintenance.service 2>/dev/null | grep -Eq 'cleanup_import_staging|ReadWritePaths=/var/lib/fire-backend/import-staging'; then
    fail "publication maintenance claims import staging access"
else
    ok "publication maintenance has no import staging access"
fi
if runuser -u fire_backend -- sudo -n -l >/dev/null 2>&1; then
    fail "fire_backend has passwordless sudo privileges"
else
    ok "fire_backend has no passwordless sudo privilege"
fi

# obsolete sudo handoff must be absent; the socket broker must be present.
if [[ -S /run/fire-backend/gunicorn.sock ]] \
    && [[ $(stat -c '%U:%G:%a' /run/fire-backend/gunicorn.sock) == "fire_backend:www-data:660" ]]; then
    ok "Gunicorn socket fire_backend:www-data 0660"
else
    fail "Gunicorn socket missing or ownership/mode unexpected"
fi
[[ ! -e /etc/sudoers.d/fire-pdf-sanitizer ]] && ok "obsolete sudoers rule removed" || fail "obsolete sudoers rule still installed"
[[ ! -e /usr/local/lib/fire-backend/fire-pdf-sanitize ]] && ok "obsolete sudo wrapper removed" || fail "obsolete sudo wrapper still installed"
if [[ -x /usr/local/lib/fire-backend/fire-pdf-sanitizer-broker ]]; then
    ok "sanitizer broker executable present"
else
    fail "sanitizer broker executable missing"
fi
[[ $(stat -c '%U:%G:%a' /usr/local/lib/fire-backend/fire-pdf-sanitizer-broker) == "root:root:755" ]] && ok "sanitizer broker root:root 0755" || fail "sanitizer broker ownership/mode unexpected"
if [[ -S /run/fire-pdf-sanitizer-broker/broker.sock ]]; then
    [[ $(stat -c '%U:%G:%a' /run/fire-pdf-sanitizer-broker/broker.sock) == "root:fire_backend:660" ]] && ok "sanitizer broker socket root:fire_backend 0660" || fail "sanitizer broker socket ownership/mode unexpected"
else
    fail "sanitizer broker socket not present"
fi

# The worker receives no application environment, configuration or virtualenv.
for helper in pdf_worker.py pdf_validation.py; do
    [[ $(stat -c '%U:%G:%a' "/usr/local/lib/fire-backend/pdf/$helper") == "root:root:644" ]] \
        && ok "PDF helper $helper root:root 0644" || fail "PDF helper $helper ownership/mode unexpected"
done
[[ $(stat -c '%U:%G:%a' /usr/local/lib/fire-backend/pdf) == "root:root:755" ]] \
    && ok "PDF helper directory root:root 0755" || fail "PDF helper directory ownership/mode unexpected"
if /usr/bin/python3 -I -c 'import pikepdf, magic; assert callable(magic.from_file)'; then
    ok "system Python PDF dependencies available"
else
    fail "system Python PDF dependencies unavailable"
fi
if systemctl cat fire-pdf-sanitizer@.service | grep -q '^ExecStart=/usr/bin/python3 -I /usr/local/lib/fire-backend/pdf/pdf_worker.py$'; then
    ok "isolated PDF worker configured"
else
    fail "isolated PDF worker missing"
fi
# -------- filesystem / credentials --------
log "=== filesystem / credentials ==="
[[ $(stat -c '%U:%G:%a' /var/lib/fire-backend) == "root:root:711" ]] \
    && ok "mutable parent remains root:root 0711" || fail "mutable parent ownership/mode unexpected"
for service_user in fire_backend fire_publication fire_pdf_sanitizer; do
    if runuser -u "$service_user" -- test -w /var/lib/fire-backend; then
        fail "$service_user can modify the mutable parent"
    else
        ok "$service_user cannot modify the mutable parent"
    fi
done
[[ $(stat -c '%a' "$SECRET_DIR") == 700 ]] && ok "credentials dir 0700" || fail "credentials dir mode $(stat -c '%a' "$SECRET_DIR")"
for f in database-owner-password backup-role-password publication-kek publication-signing-key publication-signing-public-key publication-signing-public-key-ring.json application-secret-kek-ring.json; do
    [[ $(stat -c '%U:%G:%a' "$SECRET_DIR/$f") == "root:root:600" ]] && ok "$f root:root 0600" || fail "$f has unexpected ownership/mode"
done
if "$RELEASE/venv/bin/python" - "$SECRET_DIR/publication-signing-key" \
    "$SECRET_DIR/publication-signing-public-key" \
    "$SECRET_DIR/publication-signing-public-key-ring.json" \
    "$(env_value "$ENV_FILE" PUBLICATION_SIGNING_KEY_VERSION)" <<'PY'
import base64
import json
import re
import sys
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

private_path, public_path, ring_path, active_version = (
    Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4] or "1"
)
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", active_version):
    raise SystemExit(1)
document = json.loads(ring_path.read_text(encoding="ascii"))
keys = document.get("keys") if isinstance(document, dict) and set(document) == {"keys"} else None
if not isinstance(keys, dict):
    raise SystemExit(1)
key = keys.get(active_version)
if not isinstance(key, str):
    raise SystemExit(1)
public_key = public_path.read_bytes()
private_key = private_path.read_bytes()
if len(private_key) != 32 or Ed25519PrivateKey.from_private_bytes(private_key).public_key().public_bytes_raw() != public_key:
    raise SystemExit(1)
if base64.b64decode(key.encode("ascii"), validate=True) != public_key:
    raise SystemExit(1)
PY
then
    ok "active publication private/public pair matches the retained public-key ring"
else
    fail "publication public-key ring is invalid or omits the active key"
fi
[[ $(stat -c '%U:%G:%a' "$ENV_FILE") == "root:fire_backend:640" ]] && ok "fire-backend.env root:fire_backend 0640" || fail "fire-backend.env ownership/mode unexpected"
[[ $(stat -c '%U:%G:%a' /var/lib/fire-backend/publications) == "fire_publication:fire_nginx:2750" ]] && ok "publications 2750" || fail "publications ownership/mode unexpected"
[[ $(stat -c '%U:%G:%a' /var/lib/fire-backend/publications/.tmp) == "fire_publication:fire_publication:700" ]] && ok "publications/.tmp 0700" || fail "publications/.tmp ownership/mode unexpected"
[[ $(stat -c '%U:%G:%a' /var/lib/fire-backend/fire-plans) == "fire_backend:fire_document_readers:2750" ]] && ok "accepted document root 2750" || fail "accepted document root ownership/mode unexpected"
[[ $(stat -c '%U:%G:%a' /var/lib/fire-backend/fire-plans/plans) == "fire_backend:fire_document_readers:2750" ]] && ok "accepted KLGV directory 2750" || fail "accepted KLGV directory ownership/mode unexpected"
[[ $(stat -c '%U:%G:%a' /var/lib/fire-backend/import-staging) == "fire_backend:fire_backend:750" ]] && ok "import staging 0750" || fail "import staging ownership/mode unexpected"
monitoring_dir=/var/lib/fire-backend/monitoring
if [[ ! -L $monitoring_dir && -d $monitoring_dir &&
      $(readlink -f "$monitoring_dir") == "$monitoring_dir" &&
      $(stat -c '%U:%G:%a' "$monitoring_dir") == fire_backend:fire_backend:700 ]]; then
    ok "monitoring state directory is private"
else
    fail "monitoring state directory ownership/mode unexpected"
fi
for monitoring_file in token.json .manage.lock .evaluate.lock; do
    monitoring_path="$monitoring_dir/$monitoring_file"
    if [[ -e $monitoring_path || -L $monitoring_path ]]; then
        if [[ -L $monitoring_path || ! -f $monitoring_path ||
              $(stat -c '%U:%G:%a:%h' "$monitoring_path") != fire_backend:fire_backend:600:1 ]]; then
            fail "unsafe monitoring state or lock file"
        fi
    fi
done

if id -nG fire_backend | tr ' ' '\n' | grep -qx fire_document_readers; then
    ok "fire_backend belongs to accepted-document reader group"
else
    fail "fire_backend is missing accepted-document reader group"
fi
if id -nG fire_publication | tr ' ' '\n' | grep -qx fire_document_readers; then
    ok "fire_publication belongs to accepted-document reader group"
else
    fail "fire_publication is missing accepted-document reader group"
fi
if id -nG fire_publication | tr ' ' '\n' | grep -qx fire_backend; then
    fail "fire_publication still belongs to broad fire_backend group"
else
    ok "fire_publication is outside broad fire_backend group"
fi

staging_probe=/var/lib/fire-backend/import-staging/.publication-permission-probe-$$
if runuser -u fire_publication -- sh -c 'printf probe > "$1"' sh "$staging_probe" 2>/dev/null; then
    fail "fire_publication can modify import staging"
    rm -f -- "$staging_probe"
else
    ok "fire_publication cannot modify import staging"
fi

accepted_bad=$(find /var/lib/fire-backend/fire-plans -xdev -type f -name '*.pdf' \
    \( ! -user fire_backend -o ! -group fire_document_readers -o ! -perm 0640 \) \
    -print -quit)
if [[ -z $accepted_bad ]]; then
    ok "existing accepted PDFs have narrow reader-group permissions"
else
    fail "accepted PDF ownership/mode unexpected: $accepted_bad"
fi

# Exercise setgid inheritance with a throwaway accepted-source document. It is
# created by the backend identity and never grants publication write/delete.
accepted_probe=/var/lib/fire-backend/fire-plans/.permission-probe-$$
if runuser -u fire_backend -- sh -c '
    umask 027
    mkdir -m 750 "$1"
    printf "probe" > "$1/new.pdf"
    chmod 640 "$1/new.pdf"
' sh "$accepted_probe"; then
    if [[ $(stat -c '%U:%G:%a' "$accepted_probe") == "fire_backend:fire_document_readers:2750" \
        && $(stat -c '%U:%G:%a' "$accepted_probe/new.pdf") == "fire_backend:fire_document_readers:640" ]]; then
        ok "new accepted documents inherit reader group and narrow modes"
    else
        fail "new accepted document inheritance is unexpected"
    fi
    runuser -u fire_backend -- test -r "$accepted_probe/new.pdf" \
        && ok "fire_backend can read accepted source" \
        || fail "fire_backend cannot read accepted source"
    runuser -u fire_publication -- test -r "$accepted_probe/new.pdf" \
        && ok "fire_publication can read accepted source" \
        || fail "fire_publication cannot read accepted source"
    if runuser -u fire_publication -- test -w "$accepted_probe/new.pdf" 2>/dev/null \
        || runuser -u fire_publication -- rm -f -- "$accepted_probe/new.pdf" </dev/null 2>/dev/null; then
        fail "fire_publication can modify accepted source"
    else
        ok "fire_publication cannot modify/delete accepted source"
    fi
    if runuser -u www-data -- test -r "$accepted_probe/new.pdf" 2>/dev/null; then
        fail "www-data can read accepted source"
    else
        ok "www-data cannot read accepted source"
    fi
else
    fail "fire_backend could not create accepted-source permission probe"
fi
rm -rf -- "$accepted_probe"

neg_read() { # user path description
    local user=$1 path=$2 desc=$3
    if runuser -u "$user" -- test -r "$path" 2>/dev/null; then
        fail "$desc: $user can read $path"
    else
        ok "$desc: $user cannot read $path"
    fi
}

# Publication artifacts are served by Nginx workers. This deployment intentionally
# relies on the Debian default www-data worker user: the repo does not override the
# `user` directive, and create-service-users.sh grants www-data the fire_nginx group
# for final-artifact (0640/2750) access. Resolve the effective worker identity so the
# negative-access checks below target the identity that actually serves files.
nginx_user=www-data
if [[ -f /etc/nginx/nginx.conf ]]; then
    configured=$(awk '$1 == "user" {print $2; exit}' /etc/nginx/nginx.conf | tr -d ';')
    if [[ -n $configured ]]; then
        nginx_user=$configured
    fi
fi
if [[ $nginx_user != www-data ]]; then
    fail "Nginx worker user is '$nginx_user'; expected www-data"
else
    ok "Nginx worker user is www-data"
fi

# The protected artifact location must remain an internal X-Accel target and retain
# Django's cryptographic ETag instead of generating an mtime/size static-file ETag.
nginx_site=/etc/nginx/sites-available/fire-backend
if [[ ! -f $nginx_site ]]; then
    fail "Nginx FireDash site missing"
else
    protected_dataset_location=$(awk '
        $1 == "location" && $2 == "/internal-protected-datasets/" && $3 == "{" {
            in_location = 1
            next
        }
        in_location && $1 == "}" { exit }
        in_location { print }
    ' "$nginx_site")
    if [[ -z $protected_dataset_location ]]; then
        fail "Nginx protected dataset location missing"
    else
        grep -Eq '^[[:space:]]*internal;[[:space:]]*$' <<<"$protected_dataset_location" \
            && ok "Nginx protected dataset location is internal" \
            || fail "Nginx protected dataset location is not internal"
        grep -Eq '^[[:space:]]*alias[[:space:]]+/var/lib/fire-backend/publications/;[[:space:]]*$' \
            <<<"$protected_dataset_location" \
            && ok "Nginx protected dataset alias is canonical" \
            || fail "Nginx protected dataset alias is not canonical"
        grep -Eq '^[[:space:]]*etag[[:space:]]+off;[[:space:]]*$' <<<"$protected_dataset_location" \
            && ok "Nginx protected dataset static ETag disabled" \
            || fail "Nginx protected dataset static ETag must be disabled"
        grep -Eq '^[[:space:]]*add_header[[:space:]]+ETag[[:space:]]+\$upstream_http_etag[[:space:]]+always;[[:space:]]*$' \
            <<<"$protected_dataset_location" \
            && ok "Nginx protected dataset preserves upstream ETag" \
            || fail "Nginx protected dataset does not preserve upstream ETag"
    fi
fi

# The outer request-size boundary must sit above the application's aggregate
# upload ceiling (MAX_INGEST_UPLOAD_BYTES = 256 MiB), never equal to or below it,
# so multipart framing overhead cannot clip a near-limit upload.
grep -Eq '^[[:space:]]*client_max_body_size[[:space:]]+3m;[[:space:]]*$' "$nginx_site" \
    && ok "Nginx ordinary form boundary is 3m" \
    || fail "Nginx ordinary form boundary is missing"
grep -Eq '^[[:space:]]*client_max_body_size[[:space:]]+64k;[[:space:]]*$' "$nginx_site" \
    && ok "Nginx control-plane boundary is 64k" \
    || fail "Nginx control-plane boundary is missing"
grep -Eq '^[[:space:]]*client_max_body_size[[:space:]]+96m;[[:space:]]*$' "$nginx_site" \
    && ok "Nginx report boundary is 96m" \
    || fail "Nginx report boundary is missing"
upload_bytes=$(env_value "$ENV_FILE" MAX_INGEST_UPLOAD_BYTES)
upload_bytes=${upload_bytes:-268435456}
if [[ $upload_bytes =~ ^[0-9]+$ ]] && ((upload_bytes >= 1 && upload_bytes <= 536870912)); then
    upload_mib=$(((upload_bytes * 300 + 268435455) / 268435456))
    ((upload_mib >= 300)) || upload_mib=300
    grep -Eq "^[[:space:]]*client_max_body_size[[:space:]]+${upload_mib}m;[[:space:]]*$" "$nginx_site" \
        && ok "Nginx administrative upload boundary matches configuration" \
        || fail "Nginx administrative upload boundary does not match configuration"
else
    fail "Invalid aggregate upload configuration"
fi
grep -Eq '^[[:space:]]*limit_req_status[[:space:]]+429;' "$nginx_site" \
    && ok "Nginx anonymous entry rate rejection is 429" \
    || fail "Nginx anonymous entry rate protection is missing"
for directive in \
    'map $uri $fire_privacy_entry {' \
    '~^/privacy/ $binary_remote_addr;' \
    'limit_req_zone $fire_privacy_entry zone=fire_privacy_entry:10m rate=120r/m;' \
    'limit_req zone=fire_privacy_entry burst=60 nodelay;'; do
    grep -Fq "$directive" "$nginx_site" || fail "Nginx privacy rate protection missing $directive"
done
monitoring_location=$(awk '
    $1 == "location" && $2 == "=" && $3 == "/health/application" { active = 1; block = ""; next }
    active && $1 == "}" {
        if (block ~ /proxy_pass/) print block
        active = 0
    }
    active { block = block $0 "\n" }
' "$nginx_site")
for directive in \
    'limit_req zone=fire_monitoring_ip burst=2 nodelay;' \
    'limit_req zone=fire_monitoring_global burst=2 nodelay;' \
    'limit_req_status 429;' \
    'limit_conn fire_monitoring_concurrency 1;' \
    'limit_conn_status 429;' \
    'proxy_pass http://fire_backend/health/application;' \
    'proxy_read_timeout 9s;'; do
    grep -Fq "$directive" <<<"$monitoring_location" || fail "Nginx monitoring location missing $directive"
done
for directive in \
    'map $uri $fire_monitoring_global_key {' \
    '/health/application monitoring;' \
    'limit_req_zone $binary_remote_addr zone=fire_monitoring_ip:1m rate=6r/m;' \
    'limit_req_zone $fire_monitoring_global_key zone=fire_monitoring_global:1m rate=12r/m;' \
    'limit_conn_zone $fire_monitoring_global_key zone=fire_monitoring_concurrency:1m;'; do
    grep -Fq "$directive" "$nginx_site" || fail "Nginx monitoring zones missing $directive"
done
grep -Eq '^[[:space:]]*proxy_read_timeout[[:space:]]+95s;[[:space:]]*$' "$nginx_site" \
    && ok "Nginx proxy_read_timeout is 95s (above the 90s Gunicorn timeout)" \
    || fail "Nginx proxy_read_timeout is not 95s"

neg_read fire_backend "$SECRET_DIR/publication-kek" "publication KEK"
neg_read fire_backend "$SECRET_DIR/publication-signing-key" "private signing key"
neg_read www-data "$SECRET_DIR/publication-kek" "credential file"
neg_read www-data "$ENV_FILE" "runtime env"
neg_read www-data /var/lib/fire-backend/fire-plans "fire-plan source"
neg_read www-data /var/lib/fire-backend/publications/.tmp "publication temp (nginx worker)"
neg_read fire_pdf_sanitizer "$ENV_FILE" "runtime env"

# release tree must not be writable by service users
if runuser -u fire_backend -- test -w "$RELEASE" 2>/dev/null; then
    fail "fire_backend can write release tree"
else
    ok "fire_backend cannot write release tree"
fi
if runuser -u fire_publication -- test -w "$RELEASE" 2>/dev/null; then
    fail "fire_publication can write release tree"
else
    ok "fire_publication cannot write release tree"
fi

# env must not contain forbidden credential material
if grep -Eq '^(DATABASE_OWNER_PASSWORD|BACKUP_ROLE_PASSWORD|PUBLICATION_KEK|PUBLICATION_SIGNING_KEY)=' "$ENV_FILE"; then
    fail "fire-backend.env contains forbidden secret variable names"
else
    ok "fire-backend.env has no forbidden secret variable names"
fi

# -------- certificate lifecycle (no application or database mutations) --------
if python3 "$SELF_DIR/lib/tls.py" verify; then
    ok "TLS certificate lifecycle"
else
    fail "TLS certificate lifecycle; renew through the configured certificate owner"
fi
if [[ $(env_value "$INSTALL_CONF" FIREDASH_TLS_MODE 2>/dev/null || true) == letsencrypt-* ]]; then
    if [[ -e $FIREDASH_ETC/domain-tls-backup.conf || -L $FIREDASH_ETC/domain-tls-backup.conf ]]; then
        python3 "$SELF_DIR/lib/tls_backup.py" "${TLS_BACKUP_LOCK_ARGS[@]}" summary \
            || log_warn "optional local TLS backup unavailable; review firedash domain status"
    elif [[ -e $FIREDASH_ETC/tls-backup.conf || -L $FIREDASH_ETC/tls-backup.conf ]]; then
        if python3 "$SELF_DIR/lib/tls_backup.py" "${TLS_BACKUP_LOCK_ARGS[@]}" verify; then
            ok "optional encrypted TLS/ACME backup coverage (scheduled HTTPS REST)"
        else
            log_warn "optional TLS backup coverage missing, stale or invalid; inspect fire-tls-backup.service privately"
        fi
    elif [[ -e $FIREDASH_ETC/tls-backup || -L $FIREDASH_ETC/tls-backup ]]; then
        log_warn "optional TLS backup setup incomplete; review protected TLS files"
    else
        log_warn "optional encrypted TLS backups are not configured; certificate renewal remains independent"
    fi
fi

# -------- HTTP (local --resolve) --------
log "=== HTTP ==="
if curl -fsS --resolve "$HOST:443:127.0.0.1" "https://$HOST/health/live" >/dev/null 2>&1; then
    ok "HTTPS liveness (/health/live)"
else
    fail "HTTPS liveness failed"
fi
if curl -fsS --resolve "$HOST:443:127.0.0.1" "https://$HOST/health/ready" >/dev/null 2>&1; then
    ok "HTTPS readiness (/health/ready)"
else
    fail "HTTPS readiness failed"
fi

# -------- Report Transfer --------
log "=== Report Transfer ==="
verify_report_transfer

# -------- Privacy mail --------
if systemctl is-enabled --quiet fire-privacy-delivery.timer \
    && systemctl is-active --quiet fire-privacy-delivery.timer \
    && systemctl cat fire-privacy-delivery.service 2>/dev/null \
        | grep -qx 'ExecStart=/srv/firedash/current/venv/bin/python manage.py deliver_privacy_mail'; then
    ok "privacy delivery timer and bounded worker configured"
else
    fail "privacy delivery timer or worker unexpected"
fi

if systemctl is-enabled --quiet fire-feedback.timer \
    && systemctl is-active --quiet fire-feedback.timer \
    && systemctl cat fire-feedback.service 2>/dev/null \
        | grep -qx 'ExecStart=/srv/firedash/current/venv/bin/python manage.py process_feedback'; then
    ok "feedback timer and bounded worker configured"
else
    fail "feedback timer or worker unexpected"
fi
# -------- summary --------
echo
if [[ $FAIL -eq 0 ]]; then
    log "verification passed"
else
    log_err "verification FAILED with $FAIL error(s)"
    exit 1
fi
