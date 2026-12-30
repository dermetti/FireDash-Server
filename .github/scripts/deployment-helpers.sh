#!/usr/bin/env bash
# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# Job control gives each workload a separate process group, including its children.
set -Eeuo pipefail
set -m
(( $# > 0 ))
report=
helpers=
cancelled=0
cancel() {
    # A signal can arrive between starting a child and recording $!.
    cancelled=$1
    if [[ -n $helpers ]]; then exit "$cancelled"; fi
}
trap 'cancel 130' INT
trap 'cancel 143' TERM
trap 'cancel 129' HUP

scratch=$(mktemp -d)
cleanup() {
    trap '' INT TERM HUP
    # Give pytest a chance to unwind fixtures and subprocess.run() calls,
    # including installer commands that start in a session of their own.
    if [[ -n $helpers ]] && kill -INT -- "-$helpers" 2>/dev/null; then
        sleep 1
    fi
    for pid in "$report" "$helpers"; do
        [[ -n $pid ]] || continue
        if kill -TERM -- "-$pid" 2>/dev/null; then
            sleep 0.2
            kill -KILL -- "-$pid" 2>/dev/null || :
        fi
        wait "$pid" 2>/dev/null || :  # Reap on cancellation. Normal statuses are checked below.
    done
    rm -rf -- "$scratch"
}
trap cleanup EXIT

# Keep the synthetic release and its output private even on interruption.
TMPDIR="$scratch" bash deploy/tests/test_report_transfer_deployment.sh >"$scratch/report.log" 2>&1 &
report=$!
"$@" &
helpers=$!
if (( cancelled )); then exit "$cancelled"; fi

report_status=0
helper_status=0
wait -f "$report" || report_status=$?
wait -f "$helpers" || helper_status=$?
cat "$scratch/report.log"
printf 'Report Transfer exit %d, Python deployment helpers exit %d\n' "$report_status" "$helper_status"
(( report_status == 0 && helper_status == 0 ))
