#!/usr/bin/env bash
# Deploy a fresh (e, k, f) configuration to the whole Pi cluster.
#
# 1. Build node.jar + register.jar on the Mac (skipped with --no-build).
# 2. For each Pi: ship the JAR + write a per-role env file (node.env or
#    register.env) into REMOTE_BASE, with the right NODE_ID, MONGO_DB,
#    PEAONT_PEERS, REGISTER_URL, ALLOWED_SUBNET, PEAONT_E/K/F/L.
# 3. systemctl --user restart the unit.
# 4. Poll the health endpoint of every node + the register; abort if any
#    fails to come up within --health-timeout seconds.
#
# Usage:
#   ./pi-deploy.sh                              # defaults: e=2 k=4 f=2
#   ./pi-deploy.sh --e 3 --k 4 --f 2
#   ./pi-deploy.sh --no-build                   # reuse existing JARs
#   ./pi-deploy.sh --validate                   # send a round-trip probe at the end
set -euo pipefail
source "$(cd "$(dirname "$0")" && pwd)/_lib.sh"

# --- defaults ---------------------------------------------------------------
PEAONT_E=2
PEAONT_K=4
PEAONT_F=2
DO_BUILD=1
DO_VALIDATE=0
HEALTH_TIMEOUT=120

# --- arg parsing ------------------------------------------------------------
while (( $# )); do
    case "$1" in
        --e) PEAONT_E=$2; shift 2;;
        --k) PEAONT_K=$2; shift 2;;
        --f) PEAONT_F=$2; shift 2;;
        --no-build) DO_BUILD=0; shift;;
        --validate) DO_VALIDATE=1; shift;;
        --health-timeout) HEALTH_TIMEOUT=$2; shift 2;;
        -h|--help) sed -n '2,18p' "$0"; exit 0;;
        *) err "unknown flag: $1"; exit 2;;
    esac
done

# l is fully determined by (k, f) — same rule as bench.py / DataService.
PEAONT_L=$(( (PEAONT_K - 1) * PEAONT_F + 1 ))

log "Configuration: l=${PEAONT_L} f=${PEAONT_F} k=${PEAONT_K} e=${PEAONT_E}"
log "Cluster: nodo01..04 = ${NODE01_IP}..${NODE04_IP}, register = ${REGISTER_IP}"

# --- phase 1: build JARs on the Mac -----------------------------------------
NODE_JAR="${PROJECT_ROOT}/node/build/libs/node.jar"
REG_JAR="${PROJECT_ROOT}/register/build/libs/register.jar"

if (( DO_BUILD )); then
    log "Building node.jar"
    ( cd "${PROJECT_ROOT}/node" && ./gradlew --no-daemon bootJar -x test )
    log "Building register.jar"
    ( cd "${PROJECT_ROOT}/register" && ./gradlew --no-daemon bootJar -x test )
fi

[[ -f "$NODE_JAR" ]] || { err "node.jar not found at $NODE_JAR"; exit 1; }
[[ -f "$REG_JAR"  ]] || { err "register.jar not found at $REG_JAR"; exit 1; }
ok "Artifacts: $(ls -lh "$NODE_JAR" "$REG_JAR" | awk '{print $5, $NF}' | xargs)"

# --- phase 2: ship JAR + env to every Pi ------------------------------------
write_node_env() {
    local role=$1 ip=$2
    local node_id; node_id=$(id_for_role "$role")
    cat <<EOF
NODE_ID=${node_id}
PEAONT_NODE_NAME=${role}
MONGO_HOST=localhost
MONGO_PORT=27017
MONGO_DB=${role}db
PEAONT_PEERS=${PEAONT_PEERS}
REGISTER_URL=${REGISTER_URL}
PEAONT_L=${PEAONT_L}
PEAONT_F=${PEAONT_F}
PEAONT_K=${PEAONT_K}
PEAONT_E=${PEAONT_E}
TIMER_ENABLED=false
BOOL_DATA=true
BENCHMARK_MODE=true
BENCHMARK_FILE=${REMOTE_BENCH_CSV}
DEBUG_PEAONT=false
EOF
}

write_register_env() {
    cat <<EOF
MONGO_HOST=localhost
MONGO_PORT=27017
MONGO_DB=regdb
ALLOWED_SUBNET=${LAN_SUBNET}
EOF
}

ensure_mongo_container() {
    # Idempotent: if peaont-mongo isn't running, (re)create it. --network host
    # makes the JVM connect via localhost:27017 transparently. No volume mount
    # (we want a clean DB per (e,k,f) sweep — pi-tear.sh --wipe removes the
    # container, dropping all data).
    local ip=$1
    local state
    state=$(ssh_run "$ip" "echo raspberry | sudo -S -p '' docker inspect -f '{{.State.Status}}' ${MONGO_CONTAINER} 2>/dev/null" || true)
    case "$state" in
        running) ok "${ip}: ${MONGO_CONTAINER} already running"; return 0;;
        exited|created)
            ssh_run "$ip" "echo raspberry | sudo -S -p '' docker start ${MONGO_CONTAINER} >/dev/null"
            ok "${ip}: ${MONGO_CONTAINER} restarted"
            return 0;;
        *) ;;  # absent — create below
    esac
    ssh_run "$ip" "echo raspberry | sudo -S -p '' docker run -d \
        --name ${MONGO_CONTAINER} --restart unless-stopped \
        --network host ${MONGO_IMAGE} >/dev/null"
    ok "${ip}: ${MONGO_CONTAINER} created from ${MONGO_IMAGE}"
}

deploy_role() {
    local role=$1 ip=$2
    local jar_src env_content unit
    if [[ "$role" == "register" ]]; then
        jar_src="$REG_JAR"
        env_content=$(write_register_env)
        unit="peaont-register.service"
    else
        jar_src="$NODE_JAR"
        env_content=$(write_node_env "$role" "$ip")
        unit="peaont-node.service"
    fi

    log "Deploying ${role} → ${ip}"

    # 1. Make sure the mongo container is up first — the JVM will probe
    # localhost:27017 at boot and the connection pool retries fast.
    ensure_mongo_container "$ip"

    # 2. Stop the JVM service before overwriting the JAR; ignore failure if
    # unit isn't running yet (first deploy).
    ssh_run "$ip" "systemctl --user stop ${unit} 2>/dev/null || true"

    ssh_run "$ip" "mkdir -p '${REMOTE_BASE}'"

    if [[ "$role" == "register" ]]; then
        rsync_to "$ip" "$jar_src" "${REMOTE_BASE}/register.jar"
        printf '%s\n' "$env_content" | \
            ssh_run "$ip" "cat > '${REMOTE_BASE}/register.env'"
    else
        rsync_to "$ip" "$jar_src" "${REMOTE_BASE}/node.jar"
        printf '%s\n' "$env_content" | \
            ssh_run "$ip" "cat > '${REMOTE_BASE}/node.env'"
    fi

    # Truncate the per-node CSV at every deploy so each (e, k, f) run gets a
    # clean file; the timestamped JSONL on the Mac is the cross-run record.
    ssh_run "$ip" "rm -f '${REMOTE_BENCH_CSV}' '${REMOTE_BASE}/node.log' '${REMOTE_BASE}/register.log' 2>/dev/null || true"

    ssh_run "$ip" "systemctl --user daemon-reload && systemctl --user restart ${unit}"
    ok "${ip}: ${unit} restarted"
}

# Register first (nodes need it up to register their fragments), then the 4 nodes.
deploy_role "register" "${REGISTER_IP}"
for entry in "${NODE_ROLES[@]}"; do
    role=${entry%%:*}; ip=${entry##*:}
    deploy_role "$role" "$ip"
done

# --- phase 3: health checks --------------------------------------------------
log "Waiting for services to become healthy (timeout ${HEALTH_TIMEOUT}s)"
fail=0
for entry in "${NODE_ROLES[@]}"; do
    role=${entry%%:*}; ip=${entry##*:}
    if wait_for_http "$ip" "${NODE_PORT}" "/${role}/data/lista" "$HEALTH_TIMEOUT"; then
        ok "${ip}/${role}: UP"
    else
        err "${ip}/${role}: did not come up within ${HEALTH_TIMEOUT}s"
        fail=1
    fi
done
# The register has no unauthenticated health endpoint and every path is
# behind hasIpAddress(allowed-subnet) — we just check the TCP port is open.
if wait_for_tcp "${REGISTER_IP}" "${REGISTER_PORT}" "$HEALTH_TIMEOUT"; then
    ok "${REGISTER_IP}/register: TCP up"
else
    err "${REGISTER_IP}/register: did not come up within ${HEALTH_TIMEOUT}s"
    fail=1
fi
(( fail == 0 )) || { err "Health check failed. See node.log on each Pi."; exit 1; }

# --- phase 4: optional round-trip validation --------------------------------
if (( DO_VALIDATE )); then
    log "Round-trip validation: POST → GET via nodo01"
    obj="deploy_probe_$(date +%s)"
    payload="{\"id\":\"01\",\"object\":\"${obj}\",\"body\":\"hello PE-AONT from pi-deploy\"}"
    if ! curl -fsS -m 30 -X POST \
            "http://${NODE01_IP}:${NODE_PORT}/nodo01/data/benchmark/process" \
            -H 'Content-Type: application/json' -d "$payload" >/dev/null; then
        err "POST failed"; exit 1
    fi
    if got=$(curl -fsS -m 30 "http://${NODE01_IP}:${NODE_PORT}/nodo01/data/object?object=${obj}"); then
        if grep -q "hello PE-AONT from pi-deploy" <<<"$got"; then
            ok "Round-trip OK"
        else
            err "Round-trip: body mismatch (got: ${got:0:120})"; exit 1
        fi
    else
        err "GET failed"; exit 1
    fi
fi

log "Deploy complete. Now run:"
log "  ./deploy/pi-bench.py --out results/pi_run_\$(date +%Y%m%d_%H%M)"
