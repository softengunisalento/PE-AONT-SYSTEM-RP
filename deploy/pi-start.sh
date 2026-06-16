#!/usr/bin/env bash
# Start peaont-{node,register} on every Pi (no JAR/env update — use pi-deploy.sh
# for that). Useful after a manual stop or a reboot if linger isn't enabled.
set -euo pipefail
source "$(cd "$(dirname "$0")" && pwd)/_lib.sh"

start_role() {
    local role=$1 ip=$2 unit
    if [[ "$role" == "register" ]]; then unit="peaont-register.service"
    else unit="peaont-node.service"; fi
    ssh_run "$ip" "systemctl --user start ${unit}" && \
        ok "${ip}/${role}: started" || \
        err "${ip}/${role}: failed to start"
}

log "Starting services on all 5 Pis"
start_role "register" "${REGISTER_IP}"
for entry in "${NODE_ROLES[@]}"; do
    start_role "${entry%%:*}" "${entry##*:}"
done
