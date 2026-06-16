#!/usr/bin/env bash
# Pull per-node CSVs and logs from every Pi into the given results dir.
#
# Usage:
#   ./pi-collect.sh results/pi_run_20260526_1430
#
# Layout produced under <results_dir>/per_node/:
#   nodo01_node_benchmark.csv   nodo02_node_benchmark.csv   ...
#   nodo01.log                  nodo02.log                  ...   register.log
set -euo pipefail
source "$(cd "$(dirname "$0")" && pwd)/_lib.sh"

if (( $# < 1 )); then
    err "Usage: $0 <results_dir>"
    exit 2
fi

results_dir=$1
mkdir -p "${results_dir}/per_node"

collect_one() {
    local role=$1 ip=$2
    local dst_csv="${results_dir}/per_node/${role}_node_benchmark.csv"
    local dst_log="${results_dir}/per_node/${role}.log"
    local dst_gc="${results_dir}/per_node/${role}_gc.log"

    if [[ "$role" != "register" ]]; then
        if rsync -az -e "ssh ${SSH_OPTS_ARR[*]}" \
                "${SSH_USER}@${ip}:${REMOTE_BENCH_CSV}" "$dst_csv" 2>/dev/null; then
            ok "${ip}: ${role}_node_benchmark.csv ($(wc -l <"$dst_csv" 2>/dev/null) lines)"
        else
            warn "${ip}: no node_benchmark.csv (maybe BENCHMARK_MODE was off?)"
        fi
    fi

    local remote_log
    if [[ "$role" == "register" ]]; then
        remote_log="${REMOTE_BASE}/register.log"
    else
        remote_log="${REMOTE_BASE}/node.log"
    fi
    if rsync -az -e "ssh ${SSH_OPTS_ARR[*]}" \
            "${SSH_USER}@${ip}:${remote_log}" "$dst_log" 2>/dev/null; then
        ok "${ip}: ${role}.log"
    else
        warn "${ip}: no log file"
    fi

    # JVM GC log (reviewer R3 — quantify warm-up/JIT/GC pauses).
    # Written by `-Xlog:gc*,safepoint:file=/home/pi/peaont/gc.log:time,uptime,…`
    # in the systemd unit; one full GC log per service restart.
    if rsync -az -e "ssh ${SSH_OPTS_ARR[*]}" \
            "${SSH_USER}@${ip}:${REMOTE_BASE}/gc.log" "$dst_gc" 2>/dev/null \
            && [[ -s "$dst_gc" ]]; then
        local nrec
        nrec=$(grep -c -E "^\[[0-9.]+s\]\[info\]\[gc" "$dst_gc" 2>/dev/null || echo 0)
        ok "${ip}: ${role}_gc.log (${nrec} GC events)"
    else
        rm -f "$dst_gc"
        warn "${ip}: no gc.log (JVM started without -Xlog:gc* — rerun pi-bootstrap.sh to install the new systemd unit)"
    fi

    # Heap dump (only present if the JVM ever hit OutOfMemoryError).
    local dst_hprof="${results_dir}/per_node/${role}.hprof"
    if rsync -az -e "ssh ${SSH_OPTS_ARR[*]}" \
            --include='java_pid*.hprof' --exclude='*' \
            "${SSH_USER}@${ip}:${REMOTE_BASE}/" "${results_dir}/per_node/" 2>/dev/null; then
        if ls "${results_dir}/per_node/java_pid"*.hprof >/dev/null 2>&1; then
            warn "${ip}: heap dump found (JVM OOM during sweep!) — see ${results_dir}/per_node/"
        fi
    fi
}

log "Collecting artifacts → ${results_dir}/per_node/"
for entry in "${NODE_ROLES[@]}" "register:${REGISTER_IP}"; do
    collect_one "${entry%%:*}" "${entry##*:}"
done
ok "Done."
