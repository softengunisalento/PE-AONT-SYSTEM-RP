#!/usr/bin/env bash
# Stop services and (optionally) wipe MongoDB collections so the next
# pi-deploy.sh run starts from a clean state.
#
# Usage:
#   ./pi-tear.sh                # stop services, leave Mongo data intact
#   ./pi-tear.sh --wipe         # also drop nodo01db..nodo04db + regdb
#   ./pi-tear.sh --wipe --csv   # also delete the per-node CSV + logs
set -euo pipefail
source "$(cd "$(dirname "$0")" && pwd)/_lib.sh"

DO_WIPE=0
DO_CSV=0
for arg in "$@"; do
    case "$arg" in
        --wipe) DO_WIPE=1;;
        --csv)  DO_CSV=1;;
        -h|--help) sed -n '2,12p' "$0"; exit 0;;
        *) err "unknown flag: $arg"; exit 2;;
    esac
done

# 1. Stop services.
"${SCRIPT_DIR}/pi-stop.sh"

if (( DO_WIPE )); then
    log "Wiping MongoDB on all 5 Pis (docker rm -f ${MONGO_CONTAINER})"
    # Since mongo runs in a no-volume container, removing it drops every
    # database. Faster + more reliable than mongosh dropDatabase.
    for entry in "${NODE_ROLES[@]}" "register:${REGISTER_IP}"; do
        ip=${entry##*:}
        ssh_run "$ip" "echo raspberry | sudo -S -p '' docker rm -f ${MONGO_CONTAINER} 2>/dev/null || true" >/dev/null
        ok "${ip}: ${MONGO_CONTAINER} removed"
    done
fi

if (( DO_CSV )); then
    log "Removing per-node CSV + logs"
    for entry in "${NODE_ROLES[@]}" "register:${REGISTER_IP}"; do
        ip=${entry##*:}
        ssh_run "$ip" "rm -f '${REMOTE_BENCH_CSV}' '${REMOTE_BASE}/node.log' '${REMOTE_BASE}/register.log'"
    done
fi

ok "Teardown complete."
