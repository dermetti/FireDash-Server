#!/usr/bin/env bash
# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

set -Eeuo pipefail
ROOT=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
TMP=$(mktemp -d)
trap 'rm -rf -- "$TMP"' EXIT
mkdir "$TMP/bin" "$TMP/ssh"
export ROOT TMP TRACE="$TMP/trace" DEFAULTS="$TMP/ssh/defaults" EFFECTIVE="$TMP/effective"
export SERVICE="$TMP/service" SERVICE_FAILURE=0 SOCKET=inactive SOCKET_FAILURE=0
export SSHD_STATUS=0 PACKAGE_STATUS='not-installed' PACKAGE_EXIT=0 UNSHARE_STATUS=0
export LEGAL_PREVIEW=0 PREPARE_SAFETY=0 FIREDASH_OUTPUT_MODE=default

reference="$ROOT/deploy/examples/ssh/01-post-quantum.conf"
cmp "$reference" - <<'EOF'
# FireDash SSH Security Policy
# Enforce hybrid post-quantum key exchange
# No classical key exchange fallback

KexAlgorithms mlkem768x25519-sha256,sntrup761x25519-sha512,sntrup761x25519-sha512@openssh.com

GSSAPIKeyExchange no
EOF
cp "$reference" "$TMP/ssh/01-post-quantum.conf"
printf '# Options for the packaged SSH service\nSSHD_OPTS=\n' > "$DEFAULTS"
cat > "$TMP/standard-service" <<'EOF'
Environment=
EnvironmentFiles=/etc/default/ssh (ignore_errors=yes)
PassEnvironment=
ExecStart={ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd -D $SSHD_OPTS ; ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }
FragmentPath=/usr/lib/systemd/system/ssh.service
DropInPaths=
NeedDaemonReload=no
EOF
cp "$TMP/standard-service" "$SERVICE"

for tool in awk timeout; do
    ln -s "$(type -P "$tool")" "$TMP/bin/$tool"
done
cat > "$TMP/bin/systemctl" <<'EOF'
#!/bin/bash
case "$*" in
    '--system show --all ssh.service -p FragmentPath -p DropInPaths -p NeedDaemonReload -p ExecStart -p EnvironmentFiles -p Environment -p PassEnvironment')
        printf 'show ssh.service\n' >> "$TRACE"
        printf '%s\n' "$(<"$SERVICE")"
        exit "$SERVICE_FAILURE" ;;
    '--system show ssh.socket -p ActiveState --value')
        printf 'show ssh.socket\n' >> "$TRACE"
        printf '%s\n' "$SOCKET"
        exit "$SOCKET_FAILURE" ;;
    *) printf 'unexpected systemctl call\n' >> "$TRACE"; exit 97 ;;
esac
EOF
cat > "$TMP/bin/unshare" <<'EOF'
#!/bin/bash
if [[ $# != 5 || $1 != --net || $2 != -- || $3 != "$TMP/bin/sshd" ]]; then
    printf 'unexpected unshare call\n' >> "$TRACE"
    exit 97
fi
printf 'unshare --net\n' >> "$TRACE"
(( UNSHARE_STATUS == 0 )) || exit "$UNSHARE_STATUS"
shift 2
exec "$@"
EOF
cat > "$TMP/bin/sshd" <<'EOF'
#!/bin/bash
if [[ $# != 2 || $1 != -T || $2 != -G ]]; then
    printf 'unexpected sshd call\n' >> "$TRACE"
    exit 97
fi
printf 'sshd -T -G\n' >> "$TRACE"
printf '%s\n' "$(<"$EFFECTIVE")"
printf 'private diagnostic must not be logged\n' >&2
exit "$SSHD_STATUS"
EOF
cat > "$TMP/bin/dpkg-query" <<'EOF'
#!/bin/bash
if [[ $# != 3 || $1 != -W || $2 != '-f=${db:Status-Status}' || $3 != openssh-server ]]; then
    printf 'unexpected dpkg-query call\n' >> "$TRACE"
    exit 97
fi
printf 'query openssh-server\n' >> "$TRACE"
[[ -z $PACKAGE_STATUS ]] || printf '%s\n' "$PACKAGE_STATUS"
exit "$PACKAGE_EXIT"
EOF
chmod +x "$TMP/bin/"{systemctl,unshare,sshd,dpkg-query}

# Exercise the shared stage-1 path and both early exits. Supply a fixture for
# the Debian defaults file, and stop at the next installer phase boundary.
awk '/^if \[\[ \$LEGAL_PREVIEW == 1 \]\]; then$/ { copying = 1 }
     /^# Validate protected configuration/ { exit }
     copying {
         sub(/check_ssh_security \/etc\/default\/ssh \/usr\/sbin\/sshd/,
             "check_ssh_security \"$DEFAULTS\" \"$TMP/bin/sshd\"")
         print
     }' \
    "$ROOT/deploy/install-local.sh" > "$TMP/preflight"
cat > "$TMP/attempt" <<'EOF'
set -Eeuo pipefail
trap 'printf "fatal handler\n" >> "$TRACE"; exit 98' ERR
source "$ROOT/deploy/lib/common.sh"
source "$ROOT/deploy/lib/ssh-security.sh"
legal_preflight() { printf 'legal %s\n' "$1" >> "$TRACE"; }
source "$TMP/preflight"
printf 'continued to configuration\n' >> "$TRACE"
EOF
hybrid='firedash: SSH configuration enforces recognized hybrid post-quantum key exchange.'
fallback='firedash warning: Hybrid post-quantum SSH key exchange is not exclusively enforced. Review the recommended SSH hardening configuration in docs/security.md.'
unverified='firedash warning: Unable to verify post-quantum SSH key exchange enforcement. Review your SSH security policy.'
full_trace=$'show ssh.service\nshow ssh.socket\nunshare --net\nsshd -T -G\ncontinued to configuration'
run_case() {
    local name=$1 expected=$2 expected_trace=$3 output stdout='' stderr=''
    : > "$TRACE"
    cp "$DEFAULTS" "$TMP/before-defaults"
    if ! PATH="$TMP/bin" /bin/bash "$TMP/attempt" > "$TMP/stdout" 2> "$TMP/stderr"; then
        printf 'FAIL: %s exited early\n' "$name" >&2
        exit 1
    fi
    if [[ $expected == 'firedash warning:'* ]]; then
        stderr=$expected
    else
        stdout=$expected
    fi
    output=$(<"$TRACE")
    if [[ $(<"$TMP/stdout") != "$stdout" || $(<"$TMP/stderr") != "$stderr" || $output != "$expected_trace" ]]; then
        printf 'FAIL: %s\nstdout: %s\nstderr: %s\ntrace: %s\n' \
            "$name" "$(<"$TMP/stdout")" "$(<"$TMP/stderr")" "$output" >&2
        exit 1
    fi
    cmp "$DEFAULTS" "$TMP/before-defaults"
    cmp "$TMP/ssh/01-post-quantum.conf" "$reference"
    [[ $(find "$TMP/ssh" -mindepth 1 | wc -l) == 2 ]]
}

awk 'NF && !/^#/ { print tolower($1), $2 }' "$reference" > "$EFFECTIVE"
run_case 'exact reference' "$hybrid" "$full_trace"
printf 'kexalgorithms sntrup761x25519-sha512@openssh.com,mlkem768x25519-sha256\ngssapikeyexchange no\n' > "$EFFECTIVE"
run_case 'strict subset' "$hybrid" "$full_trace"

for algorithms in mlkem768x25519-sha256,curve25519-sha256 curve25519-sha256 hypothetical-kex@example.test; do
    printf 'kexalgorithms %s\ngssapikeyexchange no\n' "$algorithms" > "$EFFECTIVE"
    run_case "$algorithms" "$fallback" "$full_trace"
done
printf 'kexalgorithms mlkem768x25519-sha256\ngssapikeyexchange yes\n' > "$EFFECTIVE"
run_case 'GSSAPI enabled' "$fallback" "$full_trace"
FIREDASH_OUTPUT_MODE=quiet run_case 'fallback warning in quiet mode' "$fallback" "$full_trace"

for fixture in '' \
        $'kexalgorithms \ngssapikeyexchange no' \
        $'kexalgorithms mlkem768x25519-sha256,\ngssapikeyexchange no' \
        $'kexalgorithms mlkem768x25519-sha256,,sntrup761x25519-sha512\ngssapikeyexchange no' \
        $'kexalgorithms +mlkem768x25519-sha256\ngssapikeyexchange no' \
        $'kexalgorithms mlkem768x25519-sha256\ngssapikeyexchange maybe' \
        $'kexalgorithms mlkem768x25519-sha256' \
        $'kexalgorithms mlkem768x25519-sha256\ngssapikeyexchange no\ngssapikeyexchange no' \
        $'kexalgorithms mlkem768x25519-sha256\nkexalgorithms mlkem768x25519-sha256\ngssapikeyexchange no'; do
    printf '%s' "$fixture" > "$EFFECTIVE"
    run_case 'incomplete or malformed output' "$unverified" "$full_trace"
done

awk 'NF && !/^#/ { print tolower($1), $2 }' "$reference" > "$EFFECTIVE"
FIREDASH_OUTPUT_MODE=quiet run_case 'hybrid notice suppressed in quiet mode' '' "$full_trace"
SSHD_STATUS=1 run_case 'failed inspection with valid-looking stdout' "$unverified" "$full_trace"
SSHD_STATUS=124 FIREDASH_OUTPUT_MODE=quiet run_case 'failed inspection warning in quiet mode' "$unverified" "$full_trace"
UNSHARE_STATUS=1 run_case 'network isolation unavailable' "$unverified" \
    $'show ssh.service\nshow ssh.socket\nunshare --net\ncontinued to configuration'
SERVICE_FAILURE=1 run_case 'service inspection failed' "$unverified" $'show ssh.service\ncontinued to configuration'
SOCKET_FAILURE=1 run_case 'socket inspection failed' "$unverified" $'show ssh.service\nshow ssh.socket\ncontinued to configuration'
SOCKET=active run_case 'SSH socket activation' "$unverified" $'show ssh.service\nshow ssh.socket\ncontinued to configuration'
sed 's/^DropInPaths=.*/DropInPaths=\/etc\/systemd\/system\/ssh.service.d\/override.conf/' "$TMP/standard-service" > "$SERVICE"
run_case 'service drop-in' "$unverified" $'show ssh.service\ncontinued to configuration'
sed 's/-D \$SSHD_OPTS/-D -f \/etc\/ssh\/alternate.conf/' "$TMP/standard-service" > "$SERVICE"
run_case 'overridden service arguments' "$unverified" $'show ssh.service\ncontinued to configuration'
cp "$TMP/standard-service" "$SERVICE"
printf 'SSHD_OPTS="-o KexAlgorithms=curve25519-sha256"\n' > "$DEFAULTS"
run_case 'SSHD_OPTS override' "$unverified" $'show ssh.service\nshow ssh.socket\ncontinued to configuration'

LEGAL_PREVIEW=1 run_case 'legal preview excluded' '' 'legal preview'
PREPARE_SAFETY=1 run_case 'safety acknowledgment preparation excluded' '' 'legal prepare-safety'
mv "$TMP/bin/sshd" "$TMP/sshd-unavailable"
run_case 'SSH server absent' '' $'query openssh-server\ncontinued to configuration'
PACKAGE_STATUS='' PACKAGE_EXIT=1 run_case 'SSH package unknown to dpkg' '' \
    $'query openssh-server\ncontinued to configuration'
PACKAGE_STATUS='' PACKAGE_EXIT=2 run_case 'package inspection failed' "$unverified" \
    $'query openssh-server\ncontinued to configuration'
PACKAGE_STATUS=installed run_case 'SSH package installed with missing sshd' "$unverified" \
    $'query openssh-server\ncontinued to configuration'

printf 'ok: SSH advisory decisions, warnings, install continuation and read-only commands\n'
