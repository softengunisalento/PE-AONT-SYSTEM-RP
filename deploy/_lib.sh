#!/usr/bin/env bash
# Shared helpers for every deploy/*.sh. Sourced via:
#   source "$(dirname "$0")/_lib.sh"

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
# shellcheck source=inventory.env
source "${SCRIPT_DIR}/inventory.env"

# Word-splitting on the SSH_OPTS string is unreliable across bash versions
# (esp. macOS bash 3.2). Materialize the string into a real array so every
# ssh/scp invocation can splat with "${SSH_OPTS_ARR[@]}".
read -ra SSH_OPTS_ARR <<<"$SSH_OPTS"

# Colors (auto-disabled when stdout is not a TTY).
if [[ -t 1 ]]; then
    C_GREEN=$'\033[0;32m'; C_RED=$'\033[0;31m'
    C_YELLOW=$'\033[1;33m'; C_BLUE=$'\033[0;34m'; C_OFF=$'\033[0m'
else
    C_GREEN=""; C_RED=""; C_YELLOW=""; C_BLUE=""; C_OFF=""
fi

log()  { printf '%s[%s]%s %s\n' "$C_BLUE" "$(date +%H:%M:%S)" "$C_OFF" "$*"; }
ok()   { printf '%s  ✓ %s%s\n' "$C_GREEN" "$*" "$C_OFF"; }
warn() { printf '%s  ! %s%s\n' "$C_YELLOW" "$*" "$C_OFF"; }
err()  { printf '%s  ✗ %s%s\n' "$C_RED" "$*" "$C_OFF" >&2; }

ssh_run() {
    # ssh_run <ip> <command…>
    local ip=$1; shift
    ssh "${SSH_OPTS_ARR[@]}" "${SSH_USER}@${ip}" "$@"
}

scp_to() {
    # scp_to <ip> <local-path> <remote-path>
    local ip=$1 src=$2 dst=$3
    scp "${SSH_OPTS_ARR[@]}" "$src" "${SSH_USER}@${ip}:${dst}"
}

rsync_to() {
    # rsync_to <ip> <local-path> <remote-path>
    # rsync needs the ssh command as a single -e string; build it from the array.
    local ip=$1 src=$2 dst=$3
    rsync -az -e "ssh ${SSH_OPTS_ARR[*]}" "$src" "${SSH_USER}@${ip}:${dst}"
}

# Run the same command in parallel against every Pi (compute + register).
# Output is prefixed with the IP. Aborts the script if any host fails.
ssh_each() {
    local cmd=$*
    local pids=() ips=() rc=0
    for entry in "${NODE_ROLES[@]}" "register:${REGISTER_IP}"; do
        local ip=${entry##*:}
        ips+=("$ip")
        (
            out=$(ssh_run "$ip" "$cmd" 2>&1) || rc=$?
            while IFS= read -r line; do
                printf '  [%-15s] %s\n' "$ip" "$line"
            done <<<"$out"
            exit ${rc:-0}
        ) &
        pids+=($!)
    done
    local fail=0
    for i in "${!pids[@]}"; do
        if ! wait "${pids[$i]}"; then
            err "host ${ips[$i]} failed (exit $?)"
            fail=1
        fi
    done
    return $fail
}

wait_for_http() {
    # wait_for_http <ip> <port> <path> <timeout_s>
    # Waits for HTTP 200 specifically. Use wait_for_tcp for "the service binds
    # the port but the endpoint may 4xx" (e.g. the register's subnet filter).
    local ip=$1 port=$2 path=$3 timeout=$4
    local deadline=$(( $(date +%s) + timeout ))
    while (( $(date +%s) < deadline )); do
        if curl -s -m 2 -o /dev/null -w '%{http_code}' "http://${ip}:${port}${path}" | grep -q '^200$'; then
            return 0
        fi
        sleep 2
    done
    return 1
}

wait_for_tcp() {
    # wait_for_tcp <ip> <port> <timeout_s>
    # Returns 0 as soon as the TCP port accepts a connection (any HTTP code).
    local ip=$1 port=$2 timeout=$3
    local deadline=$(( $(date +%s) + timeout ))
    while (( $(date +%s) < deadline )); do
        # /dev/tcp opens the TCP socket from bash; no curl/nc dependency.
        if (echo > /dev/tcp/${ip}/${port}) 2>/dev/null; then
            return 0
        fi
        sleep 2
    done
    return 1
}

# Map nodo01..04 → IP, register → REGISTER_IP.
ip_for_role() {
    case "$1" in
        nodo01) echo "${NODE01_IP}";;
        nodo02) echo "${NODE02_IP}";;
        nodo03) echo "${NODE03_IP}";;
        nodo04) echo "${NODE04_IP}";;
        register) echo "${REGISTER_IP}";;
        *) err "unknown role: $1"; return 1;;
    esac
}

# id_for_role: 1..4 for nodo01..04, 0 for register.
id_for_role() {
    case "$1" in
        nodo01) echo 1;; nodo02) echo 2;; nodo03) echo 3;; nodo04) echo 4;;
        register) echo 0;;
        *) err "unknown role: $1"; return 1;;
    esac
}
