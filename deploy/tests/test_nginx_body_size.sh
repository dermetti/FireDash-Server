#!/usr/bin/env bash
# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# Regression test: Nginx's outer request-size boundary must sit modestly above
# the application's aggregate upload ceiling (MAX_INGEST_UPLOAD_BYTES = 256 MiB)
# so multipart framing overhead cannot clip a near-limit upload, and must never
# be tied to the individual PDF limit (MAX_PDF_INPUT_BYTES = 100 MiB).
set -Euo pipefail

SELF_DIR=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SELF_DIR/../.." && pwd)
TEMPLATE="$REPO_ROOT/deploy/nginx/fire-backend.conf"
VERIFY="$REPO_ROOT/deploy/verify-deployment.sh"

failures=0
fail() { echo "FAIL: $*" >&2; failures=$((failures + 1)); }

grep -Eq '^[[:space:]]*client_max_body_size[[:space:]]+300m;[[:space:]]*$' "$TEMPLATE" \
    || fail "template client_max_body_size is not 300m"
if grep -Eq '^[[:space:]]*client_max_body_size[[:space:]]+256m;' "$TEMPLATE"; then
    fail "template ties client_max_body_size exactly to the upload ceiling (256m)"
fi
if grep -Eq '^[[:space:]]*client_max_body_size[[:space:]]+100m;' "$TEMPLATE"; then
    fail "template still ties client_max_body_size to the individual PDF limit (100m)"
fi
if grep -q 'match MAX_PDF_INPUT_BYTES' "$TEMPLATE"; then
    fail "template comment still ties client_max_body_size to MAX_PDF_INPUT_BYTES"
fi

for boundary in 3m 64k 96m; do
    grep -Eq "^[[:space:]]*client_max_body_size[[:space:]]+$boundary;[[:space:]]*$" "$TEMPLATE" \
        || fail "template lacks route boundary $boundary"
done
grep -q 'Nginx ordinary form boundary' "$VERIFY" \
    || fail "verifier does not check the ordinary form boundary"
grep -Eq '^[[:space:]]*proxy_read_timeout[[:space:]]+95s;[[:space:]]*$' "$TEMPLATE" \
    || fail "template proxy_read_timeout is not 95s"
if grep -Eq '^[[:space:]]*proxy_read_timeout[[:space:]]+30s;[[:space:]]*$' "$TEMPLATE"; then
    fail "template still uses the premature 30s proxy_read_timeout"
fi
grep -Eq '^[[:space:]]*timeout[[:space:]]*=[[:space:]]*90[[:space:]]*$' \
    "$REPO_ROOT/deploy/gunicorn/gunicorn.conf.py" \
    || fail "Gunicorn timeout is not retained at 90s"
grep -q 'Nginx proxy_read_timeout is 95s' "$VERIFY" \
    || fail "verifier does not check the 95s proxy timeout"

if [[ $failures -eq 0 ]]; then
    echo "ok: Nginx outer boundary (300m) sits above the 256 MiB upload ceiling"
else
    exit 1
fi
