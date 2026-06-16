#!/usr/bin/env bash
# Iterate (e, k, f) combos against the Pi cluster: deploy → bench → collect → tear.
# Each combo lands in its own results sub-directory so a later
# `bench.py report` / `stats` can aggregate them.
#
# Two ways to specify the combos:
#
#   (1) Cartesian product from CSV lists, like `bench.py run --e 2,3 --k 4,6`:
#       ./sweep.sh --e 2,3 --k 4,6 --f 2 --iterations 30
#       Combos infeasible by paper constraints (e > k, k odd, f != 2) are
#       skipped automatically; an explicit table is printed before the run.
#
#   (2) Explicit combo list (full control, skips no filter):
#       ./sweep.sh --combos "e=2,k=4 e=3,k=4 e=2,k=6"
#
# Tip: add --dry-run to preview which combos will actually run.
set -euo pipefail
source "$(cd "$(dirname "$0")" && pwd)/_lib.sh"

COMBOS=""
E_LIST=""
K_LIST=""
F_LIST="2"
SIZES="1kb,5kb,10kb,50kb,100kb,500kb,1mb,5mb,10mb"
ITERATIONS=30
WARMUP=3
DELAY_MS=2000
MODE="full,core"
FORMAT="json"
SSH_SAMPLE_SECS=2
OUT_ROOT="${PROJECT_ROOT}/benchmark/results/pi_sweep_$(date +%Y%m%d_%H%M%S)"
KEEP_RUNNING=0
DRY_RUN=0
STRICT=0
EXTRA_ARGS=()    # anything after `--` is forwarded verbatim to bench.py
                 # (via pi-bench.py's --extra). Useful for --cold-vs-warm.

while (( $# )); do
    case "$1" in
        --combos) COMBOS=$2; shift 2;;
        --e) E_LIST=$2; shift 2;;
        --k) K_LIST=$2; shift 2;;
        --f) F_LIST=$2; shift 2;;
        --sizes) SIZES=$2; shift 2;;
        --iterations) ITERATIONS=$2; shift 2;;
        --warmup) WARMUP=$2; shift 2;;
        --delay-ms) DELAY_MS=$2; shift 2;;
        --mode) MODE=$2; shift 2;;
        --format) FORMAT=$2; shift 2;;
        --ssh-sample-secs) SSH_SAMPLE_SECS=$2; shift 2;;
        --out) OUT_ROOT=$2; shift 2;;
        --keep-running) KEEP_RUNNING=1; shift;;
        --dry-run) DRY_RUN=1; shift;;
        --strict) STRICT=1; shift;;
        --) shift; EXTRA_ARGS=("$@"); break;;
        -h|--help) sed -n '2,20p' "$0"; exit 0;;
        *) err "unknown flag: $1"; exit 2;;
    esac
done

# --- combo enumeration ------------------------------------------------------
# If --combos was given, use it verbatim (no filtering). Otherwise build the
# cartesian product of --e × --k × --f and apply the same hard constraints
# as bench.py's _resolve_combo: e > k → skip, k odd → skip, f != 2 → skip.
# Soft warnings (k < 4, e < 3) are printed but the combo is still run.

skipped_combos=()
if [[ -n "$COMBOS" ]]; then
    # Pre-existing explicit list. Pass it through.
    :
elif [[ -n "$E_LIST" && -n "$K_LIST" ]]; then
    IFS=',' read -ra es <<<"$E_LIST"
    IFS=',' read -ra ks <<<"$K_LIST"
    IFS=',' read -ra fs <<<"$F_LIST"

    combo_list=()
    for e in "${es[@]}"; do
        for k in "${ks[@]}"; do
            for f in "${fs[@]}"; do
                # --- hard rules (skip) ---
                if (( e > k )); then
                    skipped_combos+=("e=$e,k=$k,f=$f: e > k (paper §3.1 requires e < k)")
                    continue
                fi
                if (( e == k )); then
                    # bench.py allows this only as a baseline mode; not supported here.
                    skipped_combos+=("e=$e,k=$k,f=$f: e == k (use --mode full-encryption manually if desired)")
                    continue
                fi
                if (( k % 2 != 0 )); then
                    skipped_combos+=("e=$e,k=$k,f=$f: k odd (paper §4 needs k even)")
                    continue
                fi
                if (( f != 2 )); then
                    skipped_combos+=("e=$e,k=$k,f=$f: f != 2 (current matrix layout requires f = 2)")
                    continue
                fi
                # --- soft warnings (still run) ---
                soft=""
                (( k < 4 )) && soft="${soft} k<4(weak protection)"
                (( e < 3 )) && soft="${soft} e<3(lower-protection regime)"
                if [[ -n "$soft" ]]; then
                    warn "e=$e,k=$k,f=$f:${soft}"
                fi
                combo_list+=("e=$e,k=$k,f=$f")
            done
        done
    done
    COMBOS="${combo_list[*]}"
else
    err "Specify either --combos \"...\" or --e CSV --k CSV (--f defaults to 2)."
    err "Examples:"
    err "  $0 --e 2,3 --k 4,6 --iterations 30"
    err "  $0 --combos \"e=2,k=4 e=3,k=4 e=4,k=6\" --iterations 30"
    exit 2
fi

if [[ -z "$COMBOS" ]]; then
    err "No feasible combos after filtering. Skipped:"
    for s in "${skipped_combos[@]}"; do err "  $s"; done
    exit 1
fi

# --- preview / dry-run ------------------------------------------------------
log "================================================================"
log "Sweep plan"
log "================================================================"
log "Out root:    ${OUT_ROOT}"
log "Sizes:       ${SIZES}"
log "Iterations:  ${ITERATIONS}"
log "Mode/Fmt:    ${MODE} / ${FORMAT}"
log "SSH sample:  ${SSH_SAMPLE_SECS}s"
combo_count=0
combo_lines=""
for combo in $COMBOS; do
    combo_count=$((combo_count + 1))
    combo_lines+="  [$combo_count] $combo"$'\n'
done
log "Combos to run (${combo_count}):"
printf '%s' "$combo_lines"
if (( ${#skipped_combos[@]} > 0 )); then
    log "Skipped by paper constraints (${#skipped_combos[@]}):"
    for s in "${skipped_combos[@]}"; do log "  - $s"; done
fi
if (( STRICT )) && (( ${#skipped_combos[@]} > 0 )); then
    err "--strict was set and some combos were skipped. Aborting."
    exit 1
fi
if (( DRY_RUN )); then
    log "--dry-run: stopping here. Nothing was deployed."
    exit 0
fi

# Estimate wall-clock time (very rough): combos × sizes × iters × ~3s + per-deploy overhead.
n_sizes=$(awk -F',' '{print NF}' <<<"$SIZES")
est_seconds=$(( combo_count * (60 + n_sizes * ITERATIONS * 3) ))
log "Estimated wall-clock: ~${est_seconds}s (rough)"
echo
sleep 2  # 2-second nudge so the operator can ^C if they want

# --- run --------------------------------------------------------------------
mkdir -p "$OUT_ROOT"
cat > "${OUT_ROOT}/sweep_manifest.txt" <<EOF
sweep started: $(date -Iseconds)
combos:        ${COMBOS}
sizes:         ${SIZES}
iterations:    ${ITERATIONS}
mode:          ${MODE}
format:        ${FORMAT}
ssh-sample-s:  ${SSH_SAMPLE_SECS}
inventory:     $(grep -E '^NODE0[1-4]_IP|^REGISTER_IP' "${SCRIPT_DIR}/inventory.env" | tr '\n' ' ')
skipped:       ${skipped_combos[*]:-none}
EOF

failed=()
for combo in $COMBOS; do
    e_val=""; k_val=""; f_val="2"
    IFS=',' read -ra parts <<<"$combo"
    for kv in "${parts[@]}"; do
        case "${kv%%=*}" in
            e) e_val=${kv#*=};;
            k) k_val=${kv#*=};;
            f) f_val=${kv#*=};;
            *) warn "ignoring unknown combo part: $kv";;
        esac
    done
    if [[ -z "$e_val" || -z "$k_val" ]]; then
        err "combo \"$combo\" missing e or k; skipping"
        failed+=("$combo")
        continue
    fi

    tag="e${e_val}_k${k_val}_f${f_val}"
    combo_out="${OUT_ROOT}/${tag}"
    log "================================================================"
    log "COMBO ${tag} → ${combo_out}"
    log "================================================================"

    if ! "${SCRIPT_DIR}/pi-deploy.sh" --e "$e_val" --k "$k_val" --f "$f_val"; then
        err "deploy failed for ${tag}; skipping bench"
        failed+=("$combo")
        continue
    fi

    # Build the pi-bench.py command, optionally appending extra args (after
    # `--`) that get forwarded to bench.py — e.g. --cold-vs-warm.
    pibench_cmd=("${SCRIPT_DIR}/pi-bench.py"
                 --e "$e_val" --k "$k_val" --f "$f_val"
                 --mode "$MODE" --format "$FORMAT"
                 --sizes "$SIZES" --iterations "$ITERATIONS"
                 --warmup "$WARMUP" --delay-ms "$DELAY_MS"
                 --ssh-sample-secs "$SSH_SAMPLE_SECS"
                 --out "$combo_out")
    if (( ${#EXTRA_ARGS[@]} > 0 )); then
        # Join all extras into ONE shell-quoted string so pi-bench.py can
        # shlex-split it. argparse.REMAINDER is unreliable for tokens that
        # start with "--" (e.g. --cold-vs-warm gets caught as an unknown flag);
        # using "--extra=VALUE" (= sign) is the one form argparse always
        # accepts when the value itself starts with "--".
        pibench_cmd+=("--extra=${EXTRA_ARGS[*]}")
    fi
    if ! "${pibench_cmd[@]}"; then
        err "bench failed for ${tag} (results partial)"
        failed+=("$combo")
        # fall through: still try to collect what we have
    fi

    "${SCRIPT_DIR}/pi-collect.sh" "$combo_out" || warn "collect partial for ${tag}"

    if (( KEEP_RUNNING == 0 )); then
        "${SCRIPT_DIR}/pi-stop.sh" || warn "stop returned non-zero"
    fi
done

# --- merged JSONLs ----------------------------------------------------------
# bench.py runs once per combo on the Pi cluster, so each combo produces its
# own bench_<TS>.jsonl in its sub-dir. Concatenate them into a single
# long-format file at the sweep root, byte-identical in schema to what
# `bench.py run --e 2,3 --k 4,6` would have produced locally — every row
# already carries (e, k, f), so the merged file is 1:1 consumable by
# `bench.py stats|report|latex|export-csv`.
merge_jsonl() {
    local pattern=$1 dst=$2
    local files=()
    while IFS= read -r -d '' f; do files+=("$f"); done < \
        <(find "${OUT_ROOT}" -mindepth 2 -name "$pattern" -print0 2>/dev/null)
    if (( ${#files[@]} == 0 )); then
        warn "no files matching '${pattern}' to merge"
        return
    fi
    cat "${files[@]}" > "$dst"
    local n; n=$(wc -l < "$dst" | tr -d ' ')
    ok "merged ${#files[@]} file(s) → $(basename "$dst") (${n} rows)"
}

log "Merging per-combo JSONLs into long-format files at the sweep root"
merge_jsonl "bench_*.jsonl"            "${OUT_ROOT}/bench_merged.jsonl"
merge_jsonl "pi_remote_stats_*.jsonl"  "${OUT_ROOT}/pi_remote_stats_merged.jsonl"

log "================================================================"
log "Sweep complete: ${OUT_ROOT}"
log "  Aggregated:    bench_merged.jsonl  (consume with bench.py stats|report)"
log "  Per-combo:     e<E>_k<K>_f<F>/  (raw, also has per_node/ CSVs)"
if (( ${#failed[@]} > 0 )); then
    warn "Failed/partial combos: ${failed[*]}"
    exit 1
fi
ok "All combos succeeded."
