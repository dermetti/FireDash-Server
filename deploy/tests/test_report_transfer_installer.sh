#!/usr/bin/env bash
# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# Execute only the installer's actual phase sequence with disposable stubs.
set -Eeuo pipefail
ROOT=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
TMP=$(mktemp -d)
trap 'rm -rf -- "$TMP"' EXIT
export TRACE="$TMP/trace" REJECT=""
mkdir -p "$TMP/repo/deploy"
for script in bootstrap-lxc deploy-release initialize-firedash; do
    cat > "$TMP/repo/deploy/$script.sh" <<'EOF'
#!/usr/bin/env bash
printf '%s %s\n' "${0##*/}" "${1:-}" >> "$TRACE"
[[ -z $REJECT || ${1:-} != "$REJECT" ]]
EOF
    chmod +x "$TMP/repo/deploy/$script.sh"
done
awk '/^# ============================== phases/ { copying=1; next }
     copying && /^FIREDASH_PHASE=start-socket/ { exit }
     copying { print }' "$ROOT/deploy/install-local.sh" > "$TMP/phases"
# Use the production logging/run_step helpers, stubbing only host-side effects.
mkdir -p "$TMP/repo/deploy/lib" "$TMP/etc"
cat > "$TMP/repo/deploy/lib/secrets.sh" <<'EOF'
effective_outbound_mail_https_proxy() { :; }
validate_outbound_mail_https_proxy() { [[ $REJECT != proxy ]]; }
validate_premaintenance_secrets() { [[ $REJECT != premaintenance ]]; }
EOF
cat > "$TMP/attempt" <<'EOF'
set -Eeuo pipefail
source "$HELPERS"
SELF_DIR="$ROOT/deploy"
FIREDASH_STATE=ESTABLISHED
FIREDASH_TLS_MODE=manual
FIREDASH_RELEASE="$ROOT/release"
LEGAL_STATUS_STAGE=""
python3() { [[ $REJECT != configuration ]]; }
persist_install_conf() { : > "${INSTALL_CONF}.pending"; }
install_file_atomic() { cp -- "$1" "$2"; }
quiesce() { echo quiesce >> "$TRACE"; [[ $REJECT != quiesce ]]; }
postgres_bootstrap() { echo postgres >> "$TRACE"; }
install_nginx() { echo nginx >> "$TRACE"; }
source "$PHASES"
EOF
export HELPERS="$ROOT/deploy/lib/common.sh" PHASES="$TMP/phases"
export FIREDASH_ETC="$TMP/etc"
: > "$TRACE"
ROOT="$TMP/repo" bash "$TMP/attempt"
[[ $(cat "$TRACE") == $'bootstrap-lxc.sh \ndeploy-release.sh build\nquiesce\ninitialize-firedash.sh secrets\npostgres\nnginx\ndeploy-release.sh activate' ]]
for REJECT in configuration proxy premaintenance quiesce secrets; do
    : > "$TRACE"
    # A new bash retains errexit even when observed by a parent failure check.
    if ROOT="$TMP/repo" bash "$TMP/attempt"; then
        echo "FAIL: installer ignored $REJECT" >&2; exit 1
    fi
    ! grep -q '^postgres\|^nginx\|activate$' "$TRACE"
done
echo 'ok: report writers quiesce before secrets; failed prerequisites prevent migrations and activation'

# The real secrets entrypoint must include RSA provisioning for both paths.
(
    export FIREDASH_ETC="$TMP/etc"
    source "$ROOT/deploy/lib/secrets.sh"
    export FIREDASH_RELEASE="$TMP/release" FIREDASH_HOST=fire.example.test
    export ENV_FILE="$TMP/absent-env"
    effective_outbound_mail_https_proxy() { :; }
    validate_outbound_mail_https_proxy() { :; }
    generate_and_commit_secrets() { echo generate >> "$TRACE"; }
    validate_established_secrets() { echo preserve >> "$TRACE"; }
    render_env() { :; }
    ensure_report_transfer_keyring() { echo report-keyring >> "$TRACE"; }
    ensure_feedback_keyring() { echo feedback-keyring >> "$TRACE"; }
    for FIREDASH_STATE in PRISTINE ESTABLISHED; do
        : > "$TRACE"
        secrets_ensure
        expected=generate
        if [[ $FIREDASH_STATE == ESTABLISHED ]]; then expected=preserve; fi
        [[ $(cat "$TRACE") == "$expected"$'\nreport-keyring\nfeedback-keyring' ]]
    done
)
echo 'ok: fresh and established standard secret initialization both ensure Report Transfer and feedback credentials'
