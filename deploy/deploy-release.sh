#!/usr/bin/env bash
# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# Immutable release construction and mutable activation.
# Usage: deploy-release.sh {build|activate}
set -Eeuo pipefail

SELF_DIR=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(CDPATH= cd -- "$SELF_DIR/.." && pwd)

# shellcheck source=lib/common.sh
source "$SELF_DIR/lib/common.sh"
# shellcheck source=lib/release.sh
source "$SELF_DIR/lib/release.sh"

FIREDASH_REPO_ROOT=${FIREDASH_REPO_ROOT:-$ROOT}
export FIREDASH_REPO_ROOT

require_root

# Direct helper invocations must also exclude concurrent release retirement.
if [[ -d $RELEASES_DIR ]]; then
    exec 7<"$RELEASES_DIR"
    flock -sn 7 || die "release maintenance in progress"
fi

cmd=${1:-}
case "$cmd" in
    build) build_release ;;
    activate) activate_release ;;
    *) die "usage: deploy-release.sh {build|activate}" ;;
esac
