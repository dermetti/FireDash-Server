#!/usr/bin/env bash
# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# Recognize the standard Debian ssh.service invocation. Leave custom launches
# and socket activation to the operator rather than interpreting their options.
ssh_service_uses_default_config() {
    local defaults=$1 socket_state
    timeout -k 1s 3s systemctl --system show --all ssh.service \
        -p FragmentPath -p DropInPaths -p NeedDaemonReload -p ExecStart \
        -p EnvironmentFiles -p Environment -p PassEnvironment |
        LC_ALL=C awk '
            /^FragmentPath=\/(usr\/)?lib\/systemd\/system\/ssh\.service$/ { fragment++ }
            /^DropInPaths=$/ { dropins++ }
            /^NeedDaemonReload=no$/ { reload++ }
            /^ExecStart=\{ path=\/usr\/sbin\/sshd ; argv\[\]=\/usr\/sbin\/sshd -D( \$SSHD_OPTS)? ; [^{}]+ \}$/ { start++ }
            /^EnvironmentFiles=\/etc\/default\/ssh \(ignore_errors=yes\)$/ { files++ }
            /^Environment=$/ { environment++ }
            /^PassEnvironment=$/ { pass++ }
            END { exit !(NR == 7 && fragment && dropins && reload && start && files && environment && pass) }
        ' || return 1
    socket_state=$(timeout -k 1s 3s systemctl --system show ssh.socket -p ActiveState --value) || return 1
    [[ $socket_state == inactive && -f $defaults ]] || return 1
    # Require the packaged empty assignment, which also clears any inherited
    # SSHD_OPTS. Never source the file.
    LC_ALL=C timeout -k 1s 3s awk '
        /^[[:space:]]*($|[#;])/ { next }
        /^SSHD_OPTS=[[:space:]]*$/ { empty++; next }
        { other = 1 }
        END { exit !(empty && !other) }
    ' "$defaults"
}

ssh_kex_policy() (
    set -o pipefail
    # -G selects the config-only dump so -T does not load host keys or contact
    # a host key agent. Keep that dump offline even with hostname ListenAddress.
    timeout -k 1s 3s unshare --net -- "$1" -T -G |
        LC_ALL=C awk '
            tolower($1) == "kexalgorithms" {
                kex++
                if (NF != 2 || $2 !~ /^[A-Za-z0-9][A-Za-z0-9.@_-]*(,[A-Za-z0-9][A-Za-z0-9.@_-]*)*$/) malformed = 1
                count = split($2, algorithms, ",")
                for (i = 1; i <= count; i++) {
                    if (algorithms[i] != "mlkem768x25519-sha256" &&
                        algorithms[i] != "sntrup761x25519-sha512" &&
                        algorithms[i] != "sntrup761x25519-sha512@openssh.com") other = 1
                }
            }
            tolower($1) == "gssapikeyexchange" {
                gss++
                if (NF != 2 || ($2 != "yes" && $2 != "no")) malformed = 1
                if ($2 == "yes") other = 1
            }
            END {
                if (malformed || kex != 1 || gss != 1) exit 1
                print (other ? "fallback" : "hybrid")
            }
        '
)

check_ssh_security() {
    local sshd=$2 policy package_status status=0
    if [[ ! -x $sshd ]] && ! type -P sshd >/dev/null; then
        package_status=$(timeout -k 1s 3s dpkg-query -W -f='${db:Status-Status}' openssh-server 2>/dev/null) || status=$?
        case "$status:$package_status" in
            1:|0:not-installed|0:config-files) return 0 ;;
        esac
    fi

    if [[ -f $sshd && -x $sshd ]] && ssh_service_uses_default_config "$1" 2>/dev/null &&
        policy=$(ssh_kex_policy "$sshd" 2>/dev/null); then
        case "$policy" in
            hybrid)
                log "SSH configuration enforces recognized hybrid post-quantum key exchange."
                return 0 ;;
            fallback)
                log_warn "Hybrid post-quantum SSH key exchange is not exclusively enforced. Review the recommended SSH hardening configuration in docs/security.md."
                return 0 ;;
        esac
    fi
    log_warn "Unable to verify post-quantum SSH key exchange enforcement. Review your SSH security policy."
    return 0
}
