#!/usr/bin/env bash
# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# Stage-0 FireDash installer bootstrap. Fully self-contained; fetches the public
# repository over HTTPS and delegates to deploy/install-local.sh from the checkout.
set -Eeuo pipefail

REPO=https://github.com/dermetti/FireDash-Server.git
REF=main
REF_EXPLICIT=0
PASSTHROUGH=()
FIREDASH_OUTPUT_MODE=default

die() { printf 'firedash: %s\n' "$*" >&2; exit 1; }

while (($#)); do
    case "$1" in
        --verbose|--quiet)
            requested_mode=${1#--}
            [[ $FIREDASH_OUTPUT_MODE == default || $FIREDASH_OUTPUT_MODE == "$requested_mode" ]] \
                || die "--verbose and --quiet are mutually exclusive"
            FIREDASH_OUTPUT_MODE=$requested_mode
            PASSTHROUGH+=("$1"); shift ;;
        --ref) (($# >= 2)) || die "--ref requires a value"; REF=$2; REF_EXPLICIT=1; shift 2 ;;
        --ref=*) REF=${1#--ref=}; REF_EXPLICIT=1; shift ;;
        --eula-preview)
            [[ $# -ge 2 && -n $2 && $2 != -* ]] || die "--eula-preview requires a directory"
            PASSTHROUGH+=("$1" "$2"); shift 2 ;;
        *) PASSTHROUGH+=("$1"); shift ;;
    esac
done

[[ ${EUID:-$(id -u)} -eq 0 ]] || die "must run as root (use: curl -fsSL .../install.sh | sudo bash)"

# Stage zero may still be reading a release after current switches.
if [[ -d /srv/firedash/releases ]]; then
    exec 8</srv/firedash/releases
    flock -sn 8 || die "release maintenance in progress"
fi

# shellcheck disable=SC1091
. /etc/os-release 2>/dev/null || die "cannot read /etc/os-release"
[[ ${ID:-} == debian && ${VERSION_ID:-} == 13 ]] || die "Debian 13 (trixie) is required"
[[ $(dpkg --print-architecture 2>/dev/null) == amd64 ]] || die "amd64 architecture is required"
[[ $(ps -p 1 -o comm= 2>/dev/null) == systemd ]] || die "systemd must be PID 1"

# Ensure minimal fetch prerequisites (curl/git commands, ca-certificates package).
need=""
command -v curl >/dev/null 2>&1 || need="$need curl"
command -v git >/dev/null 2>&1 || need="$need git"
command -v python3 >/dev/null 2>&1 || need="$need python3"
dpkg-query -W -f='${Status}' ca-certificates 2>/dev/null | grep -q 'install ok installed' || need="$need ca-certificates"
if [[ -n $need ]]; then
    # Package hooks could apply legacy tmpfiles policy before we have
    # Python or the reviewed checkout. Serialize only this provisioning
    # window, releasing the lock before install-local takes it independently.
    (
        exec 9>>/run/lock/firedash-install.lock
        flock -n 9 || die "installer busy during prerequisite check; retry when idle"
        for marker in /etc/tmpfiles.d/fire-backend.conf /etc/fire-backend /var/lib/fire-backend \
            /srv/firedash /etc/systemd/system/nginx.service.d/90-firedash-recovery.conf; do
            if [[ -e $marker || -L $marker ]]; then
                die "existing FireDash state; check static storage and legacy tmpfiles before restoring missing prerequisites:$need"
            fi
        done
        apt-get update -qq
        DEBIAN_FRONTEND=noninteractive apt-get install -qq -y --no-install-recommends $need
    )
fi

[[ $FIREDASH_OUTPUT_MODE == quiet ]] || printf 'firedash: resolving requested release\n'

TMP=$(mktemp -d)
cleanup() { rm -rf "$TMP"; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
TMP=$(CDPATH= cd -- "$TMP" && pwd -P)

if [[ $REF =~ ^[0-9a-f]{40}$ ]]; then
    git init -q "$TMP"
    git -C "$TMP" remote add origin "$REPO"
    git -C "$TMP" fetch -q --depth 1 origin "$REF"
    git -C "$TMP" checkout -q FETCH_HEAD
else
    git clone -q --depth 1 --branch "$REF" "$REPO" "$TMP"
fi

SHA=$(git -C "$TMP" rev-parse HEAD)
if [[ $REF =~ ^[0-9a-f]{40}$ && $SHA != "$REF" ]]; then
    die "resolved SHA $SHA does not match requested $REF"
fi

export FIREDASH_OUTPUT_MODE
export FIREDASH_RESOLVED_SHA=$SHA
export FIREDASH_REQUESTED_REF=$REF
export FIREDASH_REF_EXPLICIT=$REF_EXPLICIT
export FIREDASH_REPO_ROOT=$TMP

[[ $FIREDASH_OUTPUT_MODE == verbose ]] && printf 'firedash: requested ref: %s\n' "$REF"
[[ $FIREDASH_OUTPUT_MODE == verbose ]] && printf 'firedash: resolved SHA: %s\n' "$SHA"

set +e
bash "$TMP/deploy/install-local.sh" "${PASSTHROUGH[@]}"
rc=$?
set -e
exit "$rc"
