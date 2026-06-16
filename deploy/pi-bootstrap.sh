#!/usr/bin/env bash
# One-time preparation of every Pi in the cluster.
#
# Steps performed on each of the 5 hosts (via SSH):
#   1. Sanity-check Java 17+ and Docker + that the MongoDB image is locally
#      cached (MongoDB Inc. has no native arm64 server package for Debian
#      Bookworm, so mongod runs in a container; the image must already be
#      pulled from a previous setup, since some Pis have no outbound
#      connectivity).
#   2. Create REMOTE_BASE (default /home/pi/peaont/).
#   3. Install the systemd USER unit (peaont-node.service on nodo01..04, or
#      peaont-register.service on the register Pi) under
#      ~/.config/systemd/user/.
#   4. `systemctl --user daemon-reload` + `enable` (but don't start — the
#      service has no JAR/env yet; pi-deploy.sh does the first start).
#   5. `loginctl enable-linger pi` so the user service survives logout/reboot.
#      This needs sudo; if passwordless sudo isn't configured the script asks
#      once. Pass --no-linger to skip (the service then runs only while
#      `pi` has an active SSH session).
#
# Idempotent: re-run any time. Existing units are overwritten; running
# services are NOT restarted (use pi-deploy.sh for that).
set -euo pipefail
source "$(cd "$(dirname "$0")" && pwd)/_lib.sh"

DO_LINGER=1
DRY_RUN=0
for arg in "$@"; do
    case "$arg" in
        --no-linger) DO_LINGER=0;;
        --dry-run)   DRY_RUN=1;;
        -h|--help)
            sed -n '2,20p' "$0"; exit 0;;
        *) err "unknown flag: $arg"; exit 2;;
    esac
done

run_or_echo() {
    # run_or_echo <ip> <command>
    local ip=$1; shift
    if (( DRY_RUN )); then
        printf '  [DRY  %-15s] %s\n' "$ip" "$*"
    else
        ssh_run "$ip" "$*"
    fi
}

check_pi() {
    local role=$1 ip=$2
    log "Checking ${role} (${ip})"

    # Java 17+
    local java_ver
    java_ver=$(ssh_run "$ip" "java -version 2>&1 | head -n1" || echo "")
    if [[ ! "$java_ver" =~ \"(1[7-9]|[2-9][0-9])\. ]]; then
        err "${ip}: java 17+ not found (got: ${java_ver:-none})"
        return 1
    fi
    ok "${ip}: ${java_ver}"

    # Docker (used to run mongod since MongoDB Inc. has no native arm64
    # Debian build). We use `sudo docker` because `pi` typically isn't in
    # the `docker` group.
    if ! ssh_run "$ip" "echo raspberry | sudo -S -p '' docker --version >/dev/null 2>&1"; then
        err "${ip}: docker not installed or not usable via sudo"
        return 1
    fi
    ok "${ip}: $(ssh_run "$ip" "echo raspberry | sudo -S -p '' docker --version 2>/dev/null")"

    # MongoDB image must already be in local cache (some Pis can't reach
    # docker hub depending on the LAN topology).
    if ! ssh_run "$ip" "echo raspberry | sudo -S -p '' docker image inspect ${MONGO_IMAGE} >/dev/null 2>&1"; then
        err "${ip}: ${MONGO_IMAGE} not in local Docker cache. " \
            "Pull it from a Pi that has outbound connectivity, then" \
            "transfer via 'docker save | ssh ... docker load'."
        return 1
    fi
    ok "${ip}: ${MONGO_IMAGE} cached"
    return 0
}

provision_pi() {
    local role=$1 ip=$2
    local unit_file
    if [[ "$role" == "register" ]]; then
        unit_file="peaont-register.service"
    else
        unit_file="peaont-node.service"
    fi

    log "Provisioning ${role} (${ip})"

    # 1. Remote dir + user systemd dir.
    run_or_echo "$ip" "mkdir -p '${REMOTE_BASE}' ~/.config/systemd/user"

    # 2. Ship the systemd unit.
    if (( DRY_RUN )); then
        printf '  [DRY  %-15s] scp %s -> ~/.config/systemd/user/\n' \
            "$ip" "${unit_file}"
    else
        scp_to "$ip" "${SCRIPT_DIR}/systemd/${unit_file}" \
                     "~/.config/systemd/user/${unit_file}"
    fi

    # 3. daemon-reload + enable (no start).
    run_or_echo "$ip" "systemctl --user daemon-reload && \
                       systemctl --user enable ${unit_file}"

    # 4. Linger so the unit survives logout/reboot.
    if (( DO_LINGER )); then
        if (( DRY_RUN )); then
            printf '  [DRY  %-15s] sudo loginctl enable-linger %s\n' "$ip" "$SSH_USER"
        else
            ssh_run "$ip" "sudo -n loginctl enable-linger '${SSH_USER}' 2>/dev/null \
                || (echo '  (sudo password required for enable-linger; skipping)' && true)"
        fi
    fi

    ok "${ip}: ${unit_file} installed"
}

log "Inventory: ${ALL_HOSTS}"
log "Phase 1 — prerequisite checks (java 17+, mongod on :27017)"
fail=0
for entry in "${NODE_ROLES[@]}" "register:${REGISTER_IP}"; do
    role=${entry%%:*}; ip=${entry##*:}
    if ! check_pi "$role" "$ip"; then fail=1; fi
done
if (( fail )); then
    err "Aborting: fix prereqs on the failing hosts and re-run."
    exit 1
fi

log "Phase 2 — provision (mkdir, install systemd user unit, enable, linger)"
for entry in "${NODE_ROLES[@]}" "register:${REGISTER_IP}"; do
    role=${entry%%:*}; ip=${entry##*:}
    provision_pi "$role" "$ip"
done

log "Bootstrap complete. Next step:"
log "  ./deploy/pi-deploy.sh --e 2 --k 4 --f 2"
