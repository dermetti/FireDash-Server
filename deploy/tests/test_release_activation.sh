#!/usr/bin/env bash
# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# Isolated control-flow checks; no database, service, or host configuration touched.
set -Eeuo pipefail
ROOT=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
umask 022
TMP=$(mktemp -d)
trap 'rm -rf -- "$TMP"' EXIT
diagnose() {
    printf 'FAIL: activation regression line %s (stage %s)\n' "$1" "${FAIL_STAGE:-switch}" >&2
    if [[ -f $TMP/output ]]; then
        grep -Ex '(preflight|switch): (protected mount|malformed mountinfo|unreadable mountinfo|missing root mount|invalid attachment|unsafe layout or recovery|filesystem error)' "$TMP/output" >&2 || :
    fi
}
trap 'diagnose "$LINENO"' ERR
export FIREDASH_ETC="$TMP/etc" FIREDASH_CURRENT_LINK="$TMP/current"
export FIREDASH_RELEASE="$TMP/release" FIREDASH_REPO_ROOT="$TMP/repo"
export HELPER_ROOT="$ROOT" FIXTURE="$TMP"
mkdir -p "$TMP/static/rest_framework" "$TMP/static/drf_spectacular_sidecar"
touch "$TMP/static/rest_framework/obsolete" "$TMP/static/drf_spectacular_sidecar/old" "$TMP/static/vendor"
export TRACE="$TMP/trace" FAIL_STAGE=""
mkdir -p "$FIREDASH_ETC" "$FIREDASH_RELEASE/venv/bin" "$FIREDASH_REPO_ROOT/deploy/scripts" "$TMP/bin"
: > "$FIREDASH_ETC/fire-backend.env"
printf 'previous release\n' > "$FIREDASH_CURRENT_LINK"
cat > "$FIREDASH_REPO_ROOT/deploy/scripts/create-service-users.sh" <<'EOF'
#!/usr/bin/env bash
echo users >> "$TRACE"
EOF
cat > "$FIREDASH_RELEASE/venv/bin/python" <<'EOF'
#!/usr/bin/env bash
if [[ $1 == -I ]]; then
    cd "$HELPER_ROOT"
    exec python3 - "$4" "$FIXTURE" <<'PYTHON'
import os, sys
from pathlib import Path
from deploy.lib import static_activation as helper
root = Path(sys.argv[2]) / "static"
args = (root, str(root), ("rest_framework", "drf_spectacular_sidecar"), os.getuid())
phase = sys.argv[1]
if os.environ["FAIL_STAGE"] == "mount":
    from unittest.mock import mock_open, patch
    evidence = b"1 0 8:1 / / rw - ext4 disk rw\n2 1 0:4 net:[123] " + os.fsencode(root) + b" rw - nsfs nsfs rw\n"
    patch.object(Path, "open", mock_open(read_data=evidence)).start()
try:
    if phase == "preflight":
        helper.validate(*args, root.parent / "release")
    else:
        helper.activate(*args, root.parent / "current", root.parent / "release")
except helper.UnsafeMount as error:
    sys.exit(f"{phase}: {error}")
except ValueError:
    sys.exit(f"{phase}: unsafe layout or recovery")
except OSError:
    sys.exit(f"{phase}: filesystem error")
PYTHON
fi
stage=$2
[[ $stage != migrate || ${3:-} != --check ]] || stage=migration-check
[[ $stage != check ]] || stage=deployment-check
echo "$stage" >> "$TRACE"
[[ $stage != "$FAIL_STAGE" ]]
EOF
printf '#!%s/venv/bin/python\n' "$FIREDASH_RELEASE" > "$FIREDASH_RELEASE/venv/bin/gunicorn"
cat > "$TMP/bin/psql" <<'EOF'
#!/usr/bin/env bash
echo grants >> "$TRACE"
[[ $FAIL_STAGE != grants ]]
EOF
chmod +x "$FIREDASH_REPO_ROOT/deploy/scripts/create-service-users.sh" "$FIREDASH_RELEASE/venv/bin/"* "$TMP/bin/psql"
export PATH="$TMP/bin:$PATH"

attempt() {
    bash -Eeuo pipefail -c '
        source "$1/deploy/lib/release.sh"
        read_secret() { printf "fixture-password"; }
        activate_release
    ' bash "$ROOT" > "$TMP/output" 2>&1
}
expect_failure() {
    if attempt; then echo "FAIL: activation unexpectedly succeeded ($FAIL_STAGE)" >&2; exit 1; fi
    [[ $(cat "$FIREDASH_CURRENT_LINK") == 'previous release' ]]
    [[ ! -e "$FIREDASH_CURRENT_LINK.new" ]]
    [[ -f $TMP/static/rest_framework/obsolete && -f $TMP/static/drf_spectacular_sidecar/old ]]
}

# Incomplete and conflicting markers must be rejected before mutable work.
expect_failure
[[ ! -e $TRACE ]]
touch "$FIREDASH_RELEASE/.firedash-release-complete" "$FIREDASH_RELEASE/.firedash-release-building"
expect_failure
[[ ! -e $TRACE ]]
rm "$FIREDASH_RELEASE/.firedash-release-building"
mv "$FIREDASH_RELEASE/venv/bin/gunicorn" "$TMP/gunicorn"
expect_failure
[[ ! -e $TRACE ]]
mv "$TMP/gunicorn" "$FIREDASH_RELEASE/venv/bin/gunicorn"

FAIL_STAGE=mount
expect_failure
[[ ! -e $TRACE ]]
echo "unrestricted output must stay private" >> "$TMP/output"
diagnose 0 2>"$TMP/diagnostic"
[[ $(cat "$TMP/diagnostic") == $'FAIL: activation regression line 0 (stage mount)\npreflight: protected mount' ]]

for FAIL_STAGE in migrate grants collectstatic deployment-check migration-check; do
    export FAIL_STAGE
    : > "$TRACE"
    expect_failure
    [[ $(tail -n1 "$TRACE") == "$FAIL_STAGE" ]]
done

# Exercise the real atomic symlink switch only when supported by this host.
FAIL_STAGE=""
if ln -s "$FIREDASH_RELEASE" "$TMP/probe" && [[ -L $TMP/probe ]]; then
    : > "$TRACE"
    attempt
    [[ $(readlink "$FIREDASH_CURRENT_LINK") == "$FIREDASH_RELEASE" ]]
    [[ $(cat "$TRACE") == $'users\nmigrate\ngrants\ncollectstatic\ndeployment-check\nmigration-check' ]]
    [[ ! -e $TMP/static/rest_framework && ! -e $TMP/static/drf_spectacular_sidecar && -f $TMP/static/vendor ]]
    attempt
    [[ -f $TMP/static/vendor && ! -e $TMP/.static-activation-release ]]
    echo 'ok: successful prerequisites precede the atomic release switch'
else
    echo 'SKIP: real activation symlink check requires native Unix symlinks'
fi
echo 'ok: incomplete releases and failed activation prerequisites preserve current'
