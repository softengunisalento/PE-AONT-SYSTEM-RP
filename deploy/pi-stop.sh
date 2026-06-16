#!/usr/bin/env bash
# Stop peaont-{node,register} on every Pi. MongoDB stays up.
set -euo pipefail
source "$(cd "$(dirname "$0")" && pwd)/_lib.sh"

stop_role() {
    local role=$1 ip=$2 unit
    if [[ "$role" == "register" ]]; then unit="peaont-register.service"
    else unit="peaont-node.service"; fi
    ssh_run "$ip" "systemctl --user stop ${unit} 2>/dev/null || true"
    ok "${ip}/${role}: stopped"
}

log "Stopping services on all 5 Pis"
# Nodes first, so the register isn't gone while nodes are still trying to
# register fragments.
for entry in "${NODE_ROLES[@]}"; do
    stop_role "${entry%%:*}" "${entry##*:}"
done
stop_role "register" "${REGISTER_IP}"
