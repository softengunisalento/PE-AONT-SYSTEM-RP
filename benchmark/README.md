# PE-AONT Benchmark Suite

A single Python entry point — `bench.py` — that drives the full benchmark
workflow: **sweep parameter grids, collect raw measurements, compute
descriptive statistics, and emit paper-ready LaTeX tables**. Pure stdlib,
no `pip install` needed.

```
bench.py
├── run         — execute a benchmark sweep against a running cluster
├── stats       — descriptive statistics (mean, std, CV, 95 % CI, p50/p95/p99, convergence)
├── latex       — paper-ready LaTeX table snippets from a stats CSV
├── report      — one-shot: every stats CSV + every LaTeX table + every plot + REPORT.md
├── export-csv  — split JSONL into per-(mode, format) CSVs for external plot tools
└── summarize   — quick console summary
```

## Key metric semantics

| Metric | What it measures | Server field |
|--------|-----------------|--------------|
| **throughput** (MB/s) | Always recomputed from the **server-side** processing timer, for **all** modes. Never includes reconstruction time. This ensures apples-to-apples comparisons. | `processingTimeMs` (full, full-encryption-full) · `totalTimeMs` (core, full-encryption, breakdown, aes-baseline) |
| **process_time_ms** | Server-side forward-path wall clock: ingest → AES → AONT → Mongo → distribute. | `processingTimeMs` |
| **fragmentation_time_ms** | Core algorithm: fragmentation + partial AES + AONT XOR in one timer (no storage/network). | `coreTimeMs` (new) · `fragmentationTimeMs` (legacy fallback) |
| **aont_time_ms** | *Deprecated.* Always `0.0` in current responses — AONT XOR cost is now included in `coreTimeMs`. Kept for backward compatibility. | `aontTimeMs` |
| **total_time_ms** | End-to-end: process + reconstruction GET. Only non-null for `full` and `full-encryption-full` modes. | `total_time_ms` (JSONL top-level) |
| **reconstruction_verification_ms** | GET + byte-comparison round trip. `full` mode only. | `reconstruction_verification_ms` (JSONL top-level) |
| **phase{1..4}_{ms,pct}** | Per-phase timings: split / AES / assembly / AONT XOR. `breakdown` mode only. Phases sum to `totalTimeMs`. | `phase{1..4}_{ms,pct}` in `server_metrics` |


## Quick Start

```bash
# 1. Start the cluster (see ../README.md). With the default config:
../scripts/start.sh

# 2. Wait for the node to answer
until curl -sf http://localhost:8081/nodo01/data/lista > /dev/null; do sleep 2; done

# 3. Run a sweep (defaults: e=2, k=4, f=2, mode=full, format=json, 9 sizes, 30 iter)
./bench.py run --target-port 8081 --skip-compose --out results

# 4. Read the headline numbers
./bench.py summarize results/bench_<timestamp>.jsonl

# 5. Paper-ready statistics
./bench.py stats results/bench_<timestamp>.jsonl --out-csv results/stats.csv

# 6. LaTeX snippets
./bench.py latex results/stats.csv --type variability --out-prefix results/variability
```

## Full Sweep Pipeline

A single end-to-end recipe that exercises **every mode, every format, both
encryption levels, and every payload size**, then produces statistics and
LaTeX-ready tables. Copy-paste, wait, ship the outputs to the paper.

```bash
# 0. (one-time) make sure the executable bit is set
chmod +x bench.py

# 1. Sweep the full parameter grid.
#    - 6 modes × 2 formats × 2 encryption levels × 9 sizes × 30 iterations
#    - Pre-flight skips infeasible cells (e == k for non-baseline) and
#      auto-sets l to the exact value required for each (k, f).
#    - The runner restarts compose between (l, f, k, e) groups so each
#      cell runs against a JVM that picked up the matching env vars.
#    - --cold-vs-warm records the warmup invocations so the paper can
#      report cold-start latency separately from steady-state.
#    - --mem-sample-secs 2 samples docker stats every 2s in parallel,
#      so peak RSS/CPU are available alongside the throughput numbers.
TS=$(date +%Y%m%d_%H%M%S)
./bench.py run \
  --mode full,core,full-encryption,full-encryption-full,breakdown,aes-baseline \
  --format json,files \
  --e 2,3 --k 4 --f 2 \
  --sizes 1kb,5kb,10kb,50kb,100kb,500kb,1mb,5mb,10mb \
  --iterations 30 --warmup 3 --delay-ms 2000 \
  --cold-vs-warm --mem-sample-secs 2 \
  --env-file ../.env.smoke \
  --target-port 8091 --target-path /nodo01 \
  --compose-down-after \
  --out results/full_sweep_${TS}

# 2. Quick numeric summary, just to see if anything looks off.
./bench.py summarize results/full_sweep_${TS}/bench_*.jsonl

# 3. Headline statistics (mean ± 95 % CI, p50/p95/p99, convergence check)
#    for every (mode, format, e, size) cell. Throughput in MB/s.
./bench.py stats results/full_sweep_${TS}/bench_*.jsonl \
  --metric throughput \
  --out-csv results/full_sweep_${TS}/stats_throughput.csv

# 4. Same statistics with PE-AONT-vs-full-encryption speed-ups attached
#    (the JSON full-encryption rows become the reference baseline).
./bench.py stats results/full_sweep_${TS}/bench_*.jsonl \
  --metric throughput \
  --baseline mode=full-encryption,format=json \
  --out-csv results/full_sweep_${TS}/stats_speedup.csv

# 5. Additional metric views useful for the paper:
#    end-to-end latency, server processing time, reconstruction time,
#    and the four phase timings for the breakdown view.
for m in total_time_ms process_time_ms reconstruction_verification_ms \
         phase1_split_ms phase2_aes_ms phase3_assembly_ms phase4_aont_ms; do
  ./bench.py stats results/full_sweep_${TS}/bench_*.jsonl \
    --metric ${m} \
    --out-csv results/full_sweep_${TS}/stats_${m}.csv
done

# 6. LaTeX table snippets ready to \input{} into the manuscript:
#    one variability table per payload size (Configuration × throughput),
#    one single-payload comparison table at 10 MB, and the wide
#    all-payloads comparison matrix.
./bench.py latex results/full_sweep_${TS}/stats_throughput.csv \
  --type variability \
  --filter mode=core,full --filter format=json,files \
  --out-prefix results/full_sweep_${TS}/variability

./bench.py latex results/full_sweep_${TS}/stats_speedup.csv \
  --type baseline-single --payload 10mb \
  --filter mode=core,full-encryption --filter format=json \
  --out-path  results/full_sweep_${TS}/baseline_10mb.tex

./bench.py latex results/full_sweep_${TS}/stats_speedup.csv \
  --type baseline-extended \
  --filter mode=core,full-encryption --filter format=json \
  --out-path  results/full_sweep_${TS}/baseline_extended.tex

# 7. Legacy-CSV split per (mode, format) for any external plotting tool
#    that prefers tabular CSV input.
./bench.py export-csv results/full_sweep_${TS}/bench_*.jsonl

# 8. Done. Everything for the paper is under results/full_sweep_${TS}/:
ls results/full_sweep_${TS}/
```

What gets produced under `results/full_sweep_<TS>/`:

```
bench_<TS>.jsonl                                  # raw measurements (one row per invocation)
bench_<TS>.memory.jsonl                           # docker stats samples (if --mem-sample-secs N)
bench_<TS>.log                                    # run log

stats_throughput.csv                              # mean, std, CV, 95 % CI, p50/p95/p99, conv
stats_speedup.csv                                 # same + speed-up vs full-encryption JSON
stats_total_time_ms.csv                           # end-to-end latency per cell
stats_process_time_ms.csv                         # server processing time
stats_reconstruction_verification_ms.csv          # GET-reconstruction latency
stats_phase{1..4}_*.csv                           # per-phase timings (breakdown mode)

stats_memory.csv                                  # peak/mean RSS+CPU per container (whole sweep)
stats_memory_per_config.csv                       # peak/mean RSS+CPU correlated to each
                                                  # (mode, format, k, e, size_label) cell

variability_1kb.tex                               # one LaTeX table per payload size
variability_5kb.tex
…
variability_10mb.tex

baseline_10mb.tex                                 # 3-column comparison at 10 MB
baseline_extended.tex                             # wide matrix, all payloads × schemes

bench_<TS>__full_json.csv                         # tabular CSV split (one per mode×format)
bench_<TS>__full_files.csv
bench_<TS>__core_json.csv
…
```

Expected wall-clock time, default 4-peer cluster on a laptop, defaults
above (`--iterations 30 --delay-ms 2000`):
- about 30–45 minutes for the `core`/`breakdown`/`full-encryption` modes
  (sub-millisecond invocations, gated by the 2 s delay);
- about 60–90 minutes for `full` mode at the larger sizes (10 MB +
  reconstruction GET dominate);
- the `compose down/up` cycle between `(l, f, k, e)` groups adds ~30 s
  per cell change.

To trim the run while keeping the same shape, drop `--iterations` to 10
(less statistical power but ~3× faster) or drop `--delay-ms` to 500. The
statistics command will flag any cell whose first-half and second-half
means diverge by more than 3 %, so you immediately know which cells
need more iterations.

### Running across multiple cluster sizes

The recipe above stays on the default 4-peer cluster. If the paper wants
to compare 4- vs 6- vs 8-peer deployments (one fragment per peer in all
three), run the sweep three times against the matching profile:

```bash
# k = 4 (default)
./bench.py run ... --env-file ../.env.smoke --out results/k4_${TS}

# k = 6, six real nodes
./bench.py run --k 6 --compose-profile k6 --env-file ../.env.k6 \
  --out results/k6_${TS}

# k = 8, eight real nodes
./bench.py run --k 8 --compose-profile k8 --env-file ../.env.k8 \
  --out results/k8_${TS}
```

Each output directory is independent and can be analysed with the same
`stats` / `latex` / `export-csv` commands.

## What Gets Tested

The benchmark cross-references four orthogonal dimensions, all selectable
from the command line:

| Dimension      | Values                                                                                                 |
| -------------- | ------------------------------------------------------------------------------------------------------ |
| `--mode`       | `full` · `core` · `full-encryption` · `full-encryption-full` · `breakdown` · `aes-baseline`           |
| `--format`     | `json` · `files`                                    |
| `--l`          | any list (e.g. `7,11,15`)                           |
| `--e`          | any list (e.g. `2,3,4,5`)                           |
| `--k`          | any list (e.g. `4,6,8`)                             |
| `--f`          | any list (e.g. `2,3`)                               |
| `--sizes`      | comma-separated, e.g. `1kb,10kb,100kb,1mb,10mb`     |
| `--iterations` | iterations per cell (default 30)                    |

### Pre-flight resolution

Every `(l, f, k, e)` combo is checked against the PE-AONT paper
Kapusta, K. & Memmi, G. (2022) "PE-AONT: Partial Encryption All or Nothing Transform" SECRYPT 2022, Lisbon, Portugal DOI: 10.5220/0011300600003283  and the implementation invariants. **Hard rules
skip the cell**; **soft rules log a warning and keep it**; `l` is
auto-derived.

Hard rules (skip; under `--strict` they abort the whole sweep):

| Rule              | Paper reference                         | Notes                                                  |
| ----------------- | --------------------------------------- | ------------------------------------------------------ |
| `e < k`           | §3.1 — only `e < k` fragments encrypted | Use `--mode full-encryption` to drive `e = k` as a baseline. |
| `k` even          | §4 — AONT self-inverse needs k even     | Odd `k` would not reconstruct.                          |
| `f = 2`           | Fig. 2 fixes `#f = 2`                   | The implementation's BlockDTO[0] layout is non-uniform for any other f. |

Soft rules (run anyway, flagged in the log):

| Rule         | Paper reference                                                                                            |
| ------------ | ---------------------------------------------------------------------------------------------------------- |
| `k ≥ 4`      | §4 — *"The minimum value of k is then 4."*                                                                  |
| `e ≥ 3`      | §4 — *"the minimum value of e is 3"* for key-exposure protection. `e = 2` is the paper's "lower protection" regime. |

Auto-derived:

| Parameter | Formula                |
| --------- | ---------------------- |
| `l`       | `(k - 1) · f + 1`      | (= `k · f − 1` for `f = 2`, matching `(m + 1) / k = #f`)

After resolution, combinations that collapse to the same effective
`(l, f, k, e)` are deduplicated so the JSONL doesn't double-count.

The paper dispersal constraint (§3.3 — `e = k-1` → ≤ `k-2` fragments per
storage site; `e < k-1` → 1 per site) is **not** enforced by the runner.
If you ask for `k > peers.size`, the node falls back to round-robin and
prints `WARN: PE-AONT paper dispersal violated` at startup so the
trade-off is visible. The benchmark still runs; record the trade-off in
the paper section that discusses your specific deployment.

Example sweep on a 4-peer cluster across a mixed `(e, k)` grid:

```bash
./bench.py run --l 7 --e 2,3,4,5 --k 4,6 --f 2 --mode core ...

Pre-flight: 2 infeasible (l, f, k, e) combo(s) skipped:
  SKIP l=7 f=2 k=4 e=5: e > k (5 > 4): paper §3.1 requires e < k
  SKIP l=7 f=2 k=4 e=4: e == k (4 == 4): paper §3.1 requires e < k;
                         use --mode full-encryption to run as a baseline
Pre-flight: 5 note(s) (duplicates collapsed after bumps):
  l=7 f=2 k=4 e=2: WARN e = 2 < 3: paper §4 lower-protection regime
  l=7 f=2 k=6 e=2: l set to 11 (requested 7): l is fully determined by (k, f)
  l=7 f=2 k=6 e=3: l set to 11 (requested 7): l is fully determined by (k, f)
  l=7 f=2 k=6 e=4: l set to 11 (requested 7): l is fully determined by (k, f)
  l=7 f=2 k=6 e=5: l set to 11 (requested 7): l is fully determined by (k, f)
Total invocations planned: ... (6 effective (l,f,k,e) combos after dedup)
```

`k=6` cells run with round-robin distribution across the 4 peers; the
server logs the dispersal warning so you can flag the trade-off in
your paper. To run those cells with one-fragment-per-peer instead, bring
up the 6-node cluster via the `k6` profile (see below).

For each unique `(e, k, f, mode, format, size, iteration)` the runner issues
one HTTP call and records timing + metadata. Configurations involving
different `e`/`k`/`f` are run sequentially with an automatic Docker Compose
restart between groups so the JVM picks up the new env-var values.

### Modes

| Mode                     | Endpoint family                                                                 | What it measures                                                                                       |
| ------------------------ | ------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `full`                   | `/data/benchmark/process` · `/data/benchmark/multipart`                         | MongoDB save → fragmentation+AES → AONT → MongoDB remove → distribute to `k` peers + register lookup   |
| `core`                   | `/data/benchmark/fragmentation` · `/filedata/benchmark/fragmentation`           | fragmentation + AES + AONT only (no MongoDB, no network)                                              |
| `full-encryption`        | `/data/benchmark/fragmentation-full` · `/filedata/benchmark/fragmentation-full` | **core** baseline with `e = k` (every fragment encrypted before the AONT pass)                         |
| `full-encryption-full`   | `/data/benchmark/process-full-encryption` · `/data/benchmark/multipart-full-encryption` | **full pipeline** baseline with `e = k` (same workflow as `full`, every ciphertext-bearing fragment encrypted) |
| `breakdown`              | `/data/benchmark/fragmentation-breakdown` · `/filedata/benchmark/fragmentation-breakdown` | per-phase timings (split / AES / assembly / AONT XOR)                                       |
| `aes-baseline`           | `/data/benchmark/aes-only` · `/filedata/benchmark/aes-only`                     | pure AES-128-CBC loop on the payload (no fragmentation, no AONT, no storage, no network). Establishes the platform's intrinsic AES ceiling. |

Pairs of modes that are useful together:

- **`core` vs `full-encryption`** — partial- vs full-encryption cost on the
  core algorithm only (matches the paper's original setup).
- **`full` vs `full-encryption-full`** — same comparison but on the
  complete pipeline (MongoDB + distribution + register). This is the
  apples-to-apples baseline for "PE-AONT is X% faster than full-encryption
  AONT on the same testbed, including storage and network".
- **`aes-baseline` vs `core`** — isolates the AONT XOR + fragmentation
  overhead from the underlying AES throughput on the hardware (ARM
  Crypto Extensions vs AES-NI). Useful to explain throughput differences
  across platforms.

### Formats

| Format  | Payload | What's measured under the hood                                                              |
| ------- | ------- | ------------------------------------------------------------------------------------------- |
| `json`  | JSON envelope with a uniform-random ASCII-alphanumeric `body` of the requested size | `inputDataSize = jsonReq.getBytes(UTF_8).length` |
| `files` | A runnable Python "Hello PEAONT!" script padded to the requested byte count with a comment line | `inputDataSize` includes Base64 encoding overhead (~33%) because the server algorithm operates on the Base64-encoded form |

The `files` payload is deliberately a **syntactically valid Python program**
at every size:

```python
#!/usr/bin/env python3
print("Hello PEAONT!")
# AAAAAAAAA...AAA       <- single-line comment, padding to size_bytes
```

After a reconstruction you can run the recovered file as a Python script:

```bash
# pick the object name of a `format=files` row from the JSONL
OBJECT=$(python3 -c "
import json
with open('results/bench_<ts>.jsonl') as fh:
    for line in fh:
        r = json.loads(line)
        if r['format'] == 'files' and r['http_status'] == 200:
            print(r['object_name']); break
")

curl -s "http://localhost:8091/nodo01/filedata/object?object=$OBJECT" -o /tmp/rec.py
python3 /tmp/rec.py
# Hello PEAONT!
```

This is a tangible end-to-end check beyond byte-by-byte comparison: the
full round-trip (fragmentation + AES + AONT + distribution + register +
reverse AONT + decryption + concatenation) preserves the executable.

The `json` body uses uniform random ASCII (`a-zA-Z0-9`) so the input is
non-compressible and free of artefacts that could be attributed to repeated
bytes — the paper itself runs the algorithm against a random data sample.
The ASCII alphabet keeps `len(body) == body_size` exactly in bytes.

## Output Schema

### Per-invocation JSONL

`bench.py run` writes one JSON object per invocation to
`results/bench_<timestamp>.jsonl`:

```json
{
  "timestamp_iso": "2026-05-20T10:32:00.123456",
  "timestamp_ns": 1747729920123456000,
  "l": 7, "e": 2, "k": 4, "f": 2,
  "mode": "full", "format": "json",
  "size_label": "10mb", "size_bytes": 10485760,
  "iteration": 7,
  "object_name": "bench_full_json_e2k4f2_10mb_7_a1b2c3",
  "http_status": 200,
  "client_total_ms": 1190.4,
  "reconstruction_verification_ms": 36.5,
  "validation_result": "PASSED",
  "total_time_ms": 1226.9,
  "server_metrics": {
    "processingTimeMs": 1190.4,
    "throughputMB_s": 8.41,
    "e_param": 2, "k_param": 4, "f_param": 2
  },
  "error": null
}
```

Every row is self-describing: filtering or grouping downstream requires no
schema knowledge beyond the field names above.

### Validation step (full mode)

For `--mode full`, after every POST the runner issues a `GET /data/object`
(or `/filedata/object`), measures the reconstruction time, and compares the
response to the original payload. The result lands in:

- `reconstruction_verification_ms` — wall-clock time of the GET
- `validation_result` — `PASSED` / `FAILED` / `NO_DATA` / `ERROR` / `SKIPPED`
- `total_time_ms` = `client_total_ms + reconstruction_verification_ms`

`FAILED` means the recovered prefix does not match the original; `ERROR`
typically means the response body wasn't parseable (e.g. a server-side
exception). Pass `--no-validate` to skip the GET if you only want the
forward-path timing.

### Server-side metrics

Each endpoint returns its own JSON envelope; `bench.py run` preserves it
under `server_metrics`. Field names depend on the mode:

- All modes: `inputSizeBytes`, `e_param`, `k_param`, `f_param`
- `full` / `full-encryption-full`: `processingTimeMs`, `throughputMB_s`,
  `scheme`, `note`.  For `full-encryption-full`, `e_param` is overridden
  to `k` to reflect what was actually run.
- `core` / `full-encryption`: `coreTimeMs` (wraps fragmentation + partial AES +
  AONT XOR — the entire single-timer core path), `totalTimeMs` (= `coreTimeMs`),
  `throughputMBps`, `fragmentsCreated`, `fragmentsPerBlock`, `totalBlocks`.
  > **Legacy note**: early recordings may have `fragmentationTimeMs` and
  > `aontTimeMs` instead of `coreTimeMs`. `bench.py` falls back transparently;
  > `aontTimeMs` was always `0.0` (AONT cost was already subsumed in the
  > fragmentation timer).
- `breakdown`: `phase1_split_ms`, `phase2_aes_ms`, `phase3_assembly_ms`,
  `phase4_aont_ms`, `phase{1..4}_pct`, `totalTimeMs`, `throughputMB_s`,
  `fragmentsCreated`.  Phase percentages sum to 100 % of `totalTimeMs`.
- `aes-baseline`: `encryptionTimeMs`, `totalTimeMs` (= `encryptionTimeMs`),
  `throughputMB_s`, `throughputMBps`, `ciphertextSizeBytes`,
  `scheme` = `"aes-only-baseline"`, `note`.

### Adding metrics

Adding a new metric on the Java side surfaces automatically under
`server_metrics` in the JSONL — no schema migration is required to start
using it in `stats`/`latex` afterwards. Adding a new sweep dimension
(e.g. an `l` axis) means one extra top-level field on `RunRow`, which is
again backward-compatible with existing rows.

## JVM Warmup

The runner issues `--warmup` (default 3) warmup invocations against the
first `(mode, format)` pair before the measurement loop. By default they
do **not** land in the JSONL (or the CSV); they exist to prime JIT
compilation, class loading, CPU caches, and the MongoDB / HTTP
connection pools.

A separate warmup block fires every time `(l, f, k, e)` changes (i.e.
before each Docker Compose restart in a multi-config sweep). Disable
with `--warmup 0` if you have a reason to.

### Recording the warmup (`--cold-vs-warm`)

Pass `--cold-vs-warm` to keep the warmup invocations in the JSONL,
tagged `warmup=true`. Use this when you want to measure the cold-start
effect explicitly against the steady-state. The default `bench.py stats`
output **drops** warmup rows so the headline numbers stay clean; pass
`--include-warmup` (keeps both) or `--only-warmup` (keeps only cold rows)
to the stats command to surface the cold path.

```bash
./bench.py run --cold-vs-warm --warmup 5 ... --out results/

# Steady-state stats only (default).
./bench.py stats results/bench_*.jsonl --metric process_time_ms

# Cold-start stats.
./bench.py stats results/bench_*.jsonl --metric process_time_ms --only-warmup
```

## Memory footprint (`--mem-sample-secs`)

Set `--mem-sample-secs N` to launch a background thread that snapshots
`docker stats` every `N` seconds for the duration of the sweep. The
samples land in `results/bench_<ts>.memory.jsonl` (one JSON Lines row
per `(container, sample)`):

```json
{
  "timestamp_ns": 1779290632397485000,
  "timestamp_iso": "2026-05-20T17:23:52.397487",
  "container": "nodo01",
  "cpu_percent": 8.04,
  "memory_usage_bytes": 340158054,
  "memory_percent": 4.14,
  "net_io_raw": "26kB / 24.4kB",
  "block_io_raw": "0B / 32.8kB",
  "pids": "50"
}
```

Align by `timestamp_ns` with the main `bench_<ts>.jsonl` to attribute
peak RSS / CPU to a specific invocation. Set to `0` (default) to disable.

## Workflow Examples

### Sweep e=2 vs e=3, both formats, full and core, 30 iters

```bash
./bench.py run \
  --e 2,3 --mode full,core --format json,files \
  --sizes 1kb,5kb,10kb,50kb,100kb,500kb,1mb,5mb,10mb \
  --iterations 30 --warmup 3 \
  --target-port 8081
```

With the auto-Compose-restart enabled (default), the runner stops and
restarts the cluster between `e=2` and `e=3`, applies the new env, and
waits for the nodes to be reachable before running warmup again.

If you want to manage the cluster lifecycle yourself, add
`--skip-compose`.

### Sweep k = 4 vs k = 6 vs k = 8

The cluster topology and the algorithm `k` are independent. Two scenarios:

**(A) Round-robin on a fixed-size cluster.** Keep the default 4-peer
cluster running and let the node round-robin fragments when `k > 4`.
Each peer ends up holding more than one fragment per object. Useful when
you want to study how the scheme behaves on a fixed amount of physical
hardware as `k` grows.

```bash
./scripts/start.sh                                  # 4-peer cluster
./bench.py run --l 7,11,15 --k 4,6,8 --e 2,4 --f 2 --mode core
# Pre-flight skips (l=7,k>4); valid cells run with round-robin.
```

**(B) One fragment per peer.** Bring up 6 or 8 actual nodes via the
`k6` / `k8` profile, so every peer holds exactly one fragment per object.
This is the configuration the paper describes and the one to use when
measuring the overhead of adding more storage sites.

```bash
# k = 6 (real 6-node cluster)
./bench.py run --env-file ../.env.k6 --compose-profile k6 \
  --l 11 --k 6 --e 2,4 --f 2 --mode core,full

# k = 8 (real 8-node cluster)
./bench.py run --env-file ../.env.k8 --compose-profile k8 \
  --l 15 --k 8 --e 2,4 --f 2 --mode core,full
```

The runner now manages the lifecycle itself: it stops the default
cluster, starts the profiled one, waits for it to be reachable, runs
the sweep, and (with `--compose-down-after`) tears it down at the end.

### Per-phase breakdown

```bash
./bench.py run --mode breakdown --format json \
  --sizes 1kb,100kb,1mb,10mb --iterations 30
```

Each row's `server_metrics.phase{1..4}_ms` and `phase{1..4}_pct` capture
where the cryptographic time is spent.

### PE-AONT vs full-encryption baseline

```bash
# 1. Run both
./bench.py run --mode core,full-encryption --format json --iterations 30

# 2. Compute stats with speedup vs full-encryption
./bench.py stats results/bench_<ts>.jsonl \
  --baseline mode=full-encryption,format=json \
  --filter mode=core,full-encryption --filter format=json \
  --out-csv results/baseline.csv

# 3. LaTeX table for the paper (one payload)
./bench.py latex results/baseline.csv --type baseline-single \
  --payload 10mb --filter mode=core,full-encryption --filter format=json \
  --out-path results/baseline_10mb.tex

# 4. LaTeX wide matrix (all payloads)
./bench.py latex results/baseline.csv --type baseline-extended \
  --filter mode=core,full-encryption --filter format=json \
  --out-path results/baseline_extended.tex
```

## Statistics (`stats` subcommand)

For every unique `(mode, format, e, k, f, size_label)` group in the JSONL,
`stats` computes:

| Field                | Meaning                                                                 |
| -------------------- | ----------------------------------------------------------------------- |
| `n`                  | number of observations after filtering                                  |
| `mean`               | sample mean                                                             |
| `std`                | sample standard deviation (Bessel's correction, ddof = 1)               |
| `cv_pct`             | coefficient of variation, `std / mean × 100`                            |
| `ci95_half`          | half-width of the 95 % Student's-t confidence interval on the mean      |
| `ci95_low`, `ci95_high` | absolute CI bounds                                                   |
| `median`, `p95`, `p99`  | percentiles (linear interpolation)                                   |
| `min`, `max`         | extrema                                                                 |
| `conv_first_half_mean` | mean over the first half of iterations                                |
| `conv_second_half_mean` | mean over the second half                                            |
| `conv_delta_pct`     | `|first_half - second_half| / first_half × 100`                         |
| `conv_ok`            | `true` if `conv_delta_pct < 3 %`                                        |

Optional with `--baseline <selector>`:

| Field         | Meaning                                                  |
| ------------- | -------------------------------------------------------- |
| `baseline_mean` | mean of the baseline group at the same payload size    |
| `speedup`     | `mean / baseline_mean`                                   |

### Picking the metric

```bash
# Default: throughput (MB/s).
#
# Always recomputed from the SERVER-SIDE processing timer, regardless of mode:
#   - full / full-encryption-full  → server_metrics.processingTimeMs
#   - core / full-encryption / breakdown / aes-baseline → server_metrics.totalTimeMs
#
# This guarantees apples-to-apples comparisons across mode pairs.
# The end-to-end round-trip (process + reconstruction GET) is available
# separately via --metric total_time_ms.
./bench.py stats <jsonl> --metric throughput

# End-to-end latency (process + reconstruction, full mode only; = process time for others)
./bench.py stats <jsonl> --metric total_time_ms

# Server-side processing time only (excludes reconstruction GET)
./bench.py stats <jsonl> --metric process_time_ms

# Reconstruction GET latency (full mode only; null/absent for all other modes)
./bench.py stats <jsonl> --metric reconstruction_verification_ms

# Core algorithm wall-clock (coreTimeMs = frag + AES + AONT, no storage/network)
# Reads server_metrics.coreTimeMs; falls back to legacy fragmentationTimeMs.
./bench.py stats <jsonl> --metric fragmentation_time_ms

# DEPRECATED — always 0.0 in current server responses.
# Kept for backward compatibility with pre-fix JSONL files only.
./bench.py stats <jsonl> --metric aont_time_ms

# Per-phase breakdown (breakdown mode only)
./bench.py stats <jsonl> --metric phase1_split_ms
./bench.py stats <jsonl> --metric phase2_aes_ms
./bench.py stats <jsonl> --metric phase3_assembly_ms
./bench.py stats <jsonl> --metric phase4_aont_ms
```

### Filtering

| Flag                  | Effect                                                                       |
| --------------------- | ---------------------------------------------------------------------------- |
| `--include-errors`    | include rows where `http_status != 200` (default: filtered out)              |
| `--only-validated`    | for `mode=full`, drop rows where `validation_result != PASSED`              |

`stats` always drops zero / NaN throughput observations (these usually
correspond to failed iterations or to a hung peer).

## One-shot report (`report` subcommand)

After a sweep finishes, point `bench.py report` at the results directory
and it computes **every** stats CSV, LaTeX snippet and plot in one go,
plus a `REPORT.md` that indexes the outputs.

```bash
./bench.py report results/full_smoke_<TS>
```

What gets produced under `results/full_smoke_<TS>/report/`:

```
report/
├── REPORT.md                                        # guided tour + per-config index
│
├── csv/        ┐
├── tables/     │   AGGREGATED level — every (k, e, mode, format) together.
├── plots/      ┘   Same files as below, but one line/bar per configuration.
│
└── configs/                                         # PER-CONFIG level
    ├── k4_e2/
    │   ├── csv/
    │   │   ├── stats_throughput.csv                # mean, std, CV%, 95 % CI, p50/p95/p99
    │   │   ├── stats_latency_total.csv             # end-to-end latency
    │   │   ├── stats_latency_process.csv           # server-side processing
    │   │   ├── stats_latency_recon.csv             # GET reconstruction (full mode)
    │   │   ├── stats_phase{1..4}_*.csv             # per-phase (breakdown mode)
    │   │   ├── stats_speedup_core_throughput.csv   # PE-AONT vs full-encryption (core)
    │   │   ├── stats_speedup_full_throughput.csv   # vs full-encryption-full (full pipeline)
    │   │   ├── stats_cold.csv / stats_warm.csv     # only if --cold-vs-warm was used
    │   │   └── stats_memory_per_config.csv         # per-(mode, format, k, e, size) RSS+CPU
    │   │                                           # (only if --mem-sample-secs N was used)
    │   ├── tables/
    │   │   ├── variability_<size>.tex              # one per payload size
    │   │   ├── baseline_<largest>.tex
    │   │   └── baseline_extended.tex
    │   └── plots/
    │       ├── throughput_vs_size.png              # focused on (k=4, e=2)
    │       ├── latency_total_vs_size.png
    │       ├── latency_process_vs_size.png
    │       ├── speedup_core.png
    │       ├── speedup_full_pipeline.png
    │       ├── phases_stacked.png
    │       └── cold_vs_warm.png                    # only if --cold-vs-warm was used
    │
    ├── k4_e3/ … (same layout)
    ├── k6_e2/ … k6_e5/
    └── k8_e2/ … k8_e7/
```

The **aggregated** level under `report/csv|tables|plots/` mixes every
configuration — useful for the "all-in-one" paper figure. The
**per-config** levels under `report/configs/k<K>_e<E>/` contain the same
analysis filtered to a single `(k, e)`, which is normally what you want
when picking which configuration to feature in a paper figure or table.

`REPORT.md` opens with the aggregated outputs and ends with an index
table listing every per-configuration sub-directory plus how many rows /
tables / plots are in each.

Flags:

```bash
pip install matplotlib                          # one-time, only if you want the PNGs

./bench.py report <results_dir>                  # default: aggregated + per-config sub-reports
./bench.py report <results_dir> --no-per-config  # only the aggregated top-level
./bench.py report <results_dir> --no-plots       # all CSVs/LaTeX, no PNGs
```

### Reviewer mapping

The report covers every quantitative request you'd typically get on a
fragmentation/dispersal paper:

| Concern                       | Where in the report                                                |
|-------------------------------|--------------------------------------------------------------------|
| std / 95 % CI / percentiles   | every `stats_*.csv` (cols `std`, `ci95_low`, `ci95_high`, `p95`, `p99`) |
| sample convergence            | every `stats_*.csv` (`conv_delta_pct`, `conv_ok`)                  |
| tail latency                  | `stats_latency_total.csv` (`p95`, `p99`)                           |
| per-phase decomposition       | `stats_phase{1..4}_*.csv`, `plots/phases_stacked.png`              |
| AES intrinsic ceiling         | rows with `mode=aes-baseline` in `stats_throughput.csv`; ready-to-`\input` tables in `tables/aes_ceiling_<size>.tex` |
| Full-encryption baseline (core) | `stats_speedup_core_throughput.csv`, `plots/speedup_core.png`    |
| Full-encryption baseline (full pipeline) | `stats_speedup_full_throughput.csv`, `plots/speedup_full_pipeline.png`; `tables/baseline_<size>.tex`, `tables/baseline_extended.tex` |
| Pipeline overhead (algorithm vs end-to-end) | `tables/pipeline_overhead_<size>.tex` — Core/Full throughput ratio per family (PE-AONT, Full-encryption) |
| Per-phase breakdown           | `tables/phases_<size>.tex` (ms + % per phase); `stats_phase{1..4}_*.csv`; `plots/phases_stacked.png` |
| cold-start vs warm-state      | `stats_cold.csv` vs `stats_warm.csv`, `plots/cold_vs_warm.png`     |
| memory footprint (global)     | `stats_memory.csv`, `plots/memory_over_time.png`                   |
| memory footprint (per config) | `stats_memory_per_config.csv` — RSS+CPU per `(mode,format,k,e,size)` cell |
| paper tables (drop-in)        | `tables/variability_*.tex`, `tables/baseline_*.tex`                |

## LaTeX (`latex` subcommand)

Three table styles, all generated from a `stats.csv`:

| `--type`              | Output                                                                                      |
| --------------------- | ------------------------------------------------------------------------------------------- |
| `variability`         | One file per payload size: `<prefix>_<size>.tex`. 5 columns: Configuration, Throughput ± CI, p99/p50 ratio, Δ_conv, **Speedup** (scope-paired against `full-encryption` for Core-scope rows and `full-encryption-full` for Full-scope rows, at the same `(k, format)`; AES-baseline rows show `-`). |
| `baseline-single`     | A single payload table, **4 columns**: Scheme, PE-AONT Throughput, Baseline (k=e) Throughput, Speedup. The Baseline column is the n-weighted mean of the matching `full-encryption(-full)` baseline at the **same (k, format)** so the speedup is the direct ratio of the two visible columns. Requires `--baseline`. |
| `baseline-extended`   | Wide matrix with `(payload, format, k)` as row dimension and `e` values as column groups. The Full-enc base column is per-row (per-`k`), so the speedup of each PE-AONT cell is the literal ratio of the two visible columns. Requires `--baseline`. |
| `aes-ceiling`         | One file per payload, each mode's throughput against the raw AES-128-CBC ceiling (pooled n-weighted over k,e since AES-baseline doesn't depend on k/e). Ratio > 1 indicates PE-AONT-style partial encryption (`e<k`); ratio < 1 indicates non-AES overhead (frag + AONT XOR, or full-pipeline I/O). |
| `pipeline-overhead`   | One file per payload pairing Core-scope vs Full-pipeline-scope throughput at the same `(k, e, format)`: Core/Full ratio quantifies how much MongoDB + distribution + register lookup costs vs the pure algorithm. Two families: `PE-AONT` (core ↔ full) and `Full-encryption` (full-encryption ↔ full-encryption-full). |
| `phase-breakdown`     | One file per payload joining the four `stats_phaseN_*.csv` files into one row per (k, e, format): ms + % per phase, total Core ms. Available only when the sweep included `mode=breakdown`. Pass `stats_phase1_split_ms.csv` as input; phase 2/3/4 are auto-resolved from sibling filenames. |

Filters via `--filter key=val1,val2` (multiple values OR-ed; repeat the
flag for AND):

```bash
# Variability table, only Core + Full modes, both formats
./bench.py latex stats.csv --type variability \
  --filter mode=core,full --filter format=json,files \
  --out-prefix paper_tables/variability

# Baseline comparison restricted to Core JSON vs Full-encryption JSON
./bench.py latex stats.csv --type baseline-single --payload 10mb \
  --filter mode=core,full-encryption --filter format=json \
  --out-path paper_tables/baseline_10mb.tex
```

Each emitted file is a self-contained `\begin{table}...\end{table}` block
with a caption that documents the underlying methodology (Student's-t 95 %
CI, `Δ_conv` convergence criterion, etc.) so it can drop straight into a
manuscript via `\input{}`.

## Paper-grade tables (`paperTables.py` / `paperTablesSingle.py`)

Two standalone Python scripts that turn a finished sweep directory into the
exact set of LaTeX tables (and matching matplotlib plots) used by the
Elsevier IoT paper. Both consume the same `bench_merged.jsonl` /
`pi_remote_stats_merged.jsonl` produced by the Raspberry-Pi deployment
(`deploy/sweep.sh`), require only the Python stdlib + matplotlib, and
emit `.tex`, `.png` and `.pdf` artefacts side by side.

| Script                  | Scope                                  | Output location                              | Tables emitted |
| ----------------------- | -------------------------------------- | -------------------------------------------- | -------------- |
| `paperTables.py`        | the sweep as a whole — every $(k,e)$ aggregated together | `<sweep_dir>/paper_tables/`                  | T1–T13, plus the SOTA-trend and JSON-vs-multipart tables (≈ 33 `.tex` files in three variants) |
| `paperTablesSingle.py`  | **one set per $(k,e)$ configuration**  | `<sweep_dir>/eX_kY_f2/paper_tables/` (one per combo) | T1, T3, T5, T6, T7, T10, T11, T12, T13, JSON-vs-multipart (≈ 28 files per combo) |

### Why two scripts

`paperTables.py` answers questions about the sweep as a whole — *“on
average across the twelve $(k,e)$ configurations, how fast is Core mode at
10 MB?”*. `paperTablesSingle.py` answers questions about the individual
combo — *“on the $k=8, e=2$ deployment specifically, what does the GC
behaviour look like at every payload size?”*. Tables that intrinsically
require a comparison between configurations (T2 per-$(k,e)$ at fixed
payload, T4 speedup heatmaps, T8/T9 best-$(k,e)$ heatmaps, the SOTA-trend
table) are produced only by `paperTables.py`; everything that can be
restricted to a single combo is produced by both.

### Usage

```bash
# 1. Aggregate over the whole sweep
./benchmark/paperTables.py <sweep_dir>
./benchmark/paperTables.py <sweep_dir> --no-plots             # tables only
./benchmark/paperTables.py <sweep_dir> --warm-drop 0          # keep iter 1..5 of every cell
./benchmark/paperTables.py <sweep_dir> --core-e 2 --core-k 4  # (k,e) of T6 (breakdown)
./benchmark/paperTables.py <sweep_dir> \
  --sota-configs 'k=4,e=2;k=6,e=4;k=4,e=3;k=6,e=5'            # SOTA ranking reference

# 2. One set of tables PER combo
./benchmark/paperTablesSingle.py <sweep_dir> --all-combos     # every e*_k*_f* dir
./benchmark/paperTablesSingle.py <sweep_dir> --combo e2_k8_f2 # a single combo
./benchmark/paperTablesSingle.py <sweep_dir> --all-combos --no-plots
./benchmark/paperTablesSingle.py <sweep_dir> --all-combos \
  --ram-gb 4 --register-ip 192.168.1.105                      # device-specific overrides
```

Both scripts accept `--warm-drop N` (default 5) to discard the first $N$
iterations of every $(k, e, \text{format}, \text{size})$ cell as residual
JIT transient, matching the methodology described in the paper.

### What lands in each `paper_tables/` directory

`paperTables.py` (sweep-level, `<sweep_dir>/paper_tables/`):

```
table1_throughput_vs_size{,_json,_files}.{tex,png,pdf}        # aggregate + per-format split
table2_config_<payload>{,_json,_files}.{tex,png,pdf}
table3_memory_footprint.{tex,png,pdf}                          # system-level, no format split
table4_speedup_heatmap_{core,full}{,_json,_files}.{tex,png,pdf}  # speedup heatmaps
table5_aes_ceiling{,_json,_files}.{tex,png,pdf}
table6_core_breakdown{,_json,_files}.{tex,png,pdf}            # per-phase decomposition
table7_core_algoonly{,_json,_files}.{tex,png,pdf}              # algorithm-only, full (k,e) sweep
table8_best_core{,_json,_files}.{tex,png,pdf}                  # heatmap + best-(k,e) markers
table9_best_full{,_json,_files}.{tex,png,pdf}
table10_tail_latency{,_json,_files}.{tex,png,pdf}              # p50/p95/p99/p99.9/max
table10_tail_latency_compact{,_json,_files}.{tex,png,pdf}      # core+full, figure-friendly
table11_gc_behavior.{tex,png,pdf}                              # 5-row matrix (per Pi role × payload)
table11_gc_behavior_compact.{tex,png,pdf}                      # 3-row compact (nodo01/storage-avg/register)
table12_cold_vs_warm.{tex,png,pdf}                             # true cold-start at one cell
table13_jit_convergence{,_core,_full}.{tex,png,pdf}            # post-bootstrap JIT transient
table_sota_trend.{tex,png,pdf}                                 # ranking check against Kapusta & Memmi
table_json_vs_multipart.{tex,png,pdf}                          # JSON vs multipart, throughput AND processing time per (mode, payload)
```

`paperTablesSingle.py` (per-combo, `<sweep_dir>/eX_kY_f2/paper_tables/`):

```
table1_throughput_vs_size.{tex,png,pdf}                        # core + full @ this (k,e) only
table3_memory_footprint.{tex,png,pdf}                          # SSH samples of this combo only
table5_aes_ceiling.{tex,png,pdf}                               # aes-baseline restricted to this combo
table6_core_breakdown.{tex,png,pdf}
table7_core_algoonly.{tex,png,pdf}
table10_tail_latency.{tex,png,pdf}
table11_gc_behavior.{tex,png,pdf}                              # this combo's per_node/*_gc.log
table12_cold_vs_warm.tex                                       # one-row table (no plot)
table13_jit_convergence.{tex,png,pdf}
table_json_vs_multipart.{tex,png,pdf}                          # per-(mode, payload) JSON vs multipart, throughput and processing time
```

`paperTablesSingle.py` is intentionally **independent** of
`paperTables.py` (no imports, no shared module): the two scripts can be
edited or moved separately without breaking the other. Captions in the
per-combo output are decorated with the $(k, e)$ tag of the source
directory so that tables generated for different configurations remain
unambiguous when combined in the manuscript.

### Where each table comes from

| Table | Data source | Computation |
|-------|-------------|-------------|
| T1 / T7 | `bench_merged.jsonl` (or per-combo `bench_*.jsonl`) | mean/σ/min/max/p99/p50/ΔConv% of throughput, per (mode, size) |
| T3 | `pi_remote_stats_merged.jsonl` (or per-combo) + per-combo `gc.log` | peak heap from G1 log; peak/mean RSS/CPU/temp/network from SSH samples |
| T4 | bench JSONL | speedup ratio of core/full vs full-encryption(-full) baselines |
| T5 | bench JSONL (mode = `aes-baseline`) | per-payload AES throughput statistics |
| T6 | bench JSONL (mode = `breakdown`) | phase-wise decomposition `phase{1..4}_ms` |
| T8/T9 | bench JSONL (mode = `core` / `full`) | best $(k,e)$ per payload, viridis heatmap |
| T10 | bench JSONL (`client_total_ms`) | per-(mode, size) tail percentiles |
| T11 | per-combo `per_node/*_gc.log` files + per-combo bench JSONL (for timestamp matching) | G1 pause events bucketed by (Pi role, payload size) |
| T12 | bench JSONL with `warmup=True` rows | 5 cold vs 50 warm iterations at the (full, json, 1kb) cell |
| T13 | bench JSONL (all main rows) | within-JVM throughput shift between iter 1–10 and 41–50 |
| `tab:sota-trend` | bench JSONL (mode = `core`) | aggregate ranking across the four Kapusta & Memmi configurations |
| JSON-vs-multipart | bench JSONL (`server_metrics.throughputMB_s` and `processingTimeMs` / `coreTimeMs`) | per-(mode, payload) JSON vs multipart, throughput **and** server-side processing time. The two `ms` columns disambiguate the throughput numbers: the multipart numerator is inflated by the Base64-wrapped envelope ($\sim 4N/3$) rather than the original payload ($N$), so an apparent multipart advantage in the throughput columns may correspond to a slower wall-time in the `ms` columns. |

### Practical notes

- **Matplotlib is optional**: both scripts fall back gracefully to the
  `.tex` files when matplotlib is not installed (a warning is printed).
  Install with `pip install matplotlib` once if you want the PNG / PDF
  plots.
- **Per-combo cold-vs-warm (T12)** uses the 5 warmup rows of the matching
  $(k,e)$ at the (`full`, `json`, `1kb`) cell, so it works only when the
  sweep was launched with `--cold-vs-warm` (which is the default of
  `deploy/sweep.sh`).
- **Per-combo GC table (T11)** parses the `per_node/<role>_gc.log` files
  that `pi-collect.sh` rsyncs into the combo directory after every run;
  if those files are missing the table is silently skipped.
- The per-combo output is **idempotent**: re-running `paperTablesSingle.py`
  overwrites the previous `.tex`/`.png`/`.pdf` in place. Safe to invoke
  inside a `for` loop or a `Makefile`.

## Tabular CSV Export (`export-csv` subcommand)

If a downstream analysis tool expects CSV files with specific column
headers (rather than the JSONL produced by `run`), use:

```bash
./bench.py export-csv results/bench_<ts>.jsonl
```

This splits the JSONL by `(mode, format)` and writes one CSV per group:

| Output filename suffix              | CSV header                                                                                    |
| ----------------------------------- | --------------------------------------------------------------------------------------------- |
| `__full_json.csv`                   | `timestamp,test_id,payload_size_str,payload_size_bytes,iteration,peaont_process_time_ms,reconstruction_verification_ms,total_time_ms,throughput_mb_per_s,http_status,validation_result,object_name,e_param,l_param,k_param,f_param` |
| `__full_files.csv`                  | as above with `file_size_*` columns                                                           |
| `__core_json.csv`                   | `..._fragmentation_time_ms,aont_time_ms†,total_time_ms,throughput_mb_per_s,fragments_created,http_status,object_name,e_param,l_param,k_param,f_param` |
| `__core_files.csv`                  | as above with `file_size_*` columns                                                           |
| `__full-encryption_json.csv`        | same shape as `__core_json.csv`                                                               |
| `__full-encryption_files.csv`       | same shape as `__core_files.csv`                                                              |
| `__breakdown_json.csv`              | `..._phase1_split_ms,phase2_aes_ms,phase3_assembly_ms,phase4_aont_ms,phase{1..4}_pct,total_time_ms,throughput_mb_per_s,fragments_created,...` |
| `__breakdown_files.csv`             | as above with `file_size_*` columns                                                           |

> **†** `fragmentation_time_ms` maps to `server_metrics.coreTimeMs` (new) or
> the legacy `fragmentationTimeMs` field. `aont_time_ms` is always `0.0`
> in current server responses — the AONT XOR cost is subsumed in `coreTimeMs`.
> The column is kept for backward compatibility with downstream analysis scripts.

The headers are stable and ordered, so consuming the files from R / pandas
/ plotting scripts is straightforward.

## Compose Lifecycle Control

| Flag                  | Effect                                                                                  |
| --------------------- | --------------------------------------------------------------------------------------- |
| (default)             | restart the cluster between each `(e, k, f)` combo so the new env is picked up         |
| `--skip-compose`      | leave the cluster untouched; useful when iterating on a single configuration            |
| `--compose-down-after`| run `docker compose down` once the entire sweep finishes                                |
| `--compose-dir DIR`   | path to the directory containing `docker-compose.yml` (default: project root)           |
| `--health-timeout S`  | seconds to wait for nodes to become reachable on `--target-port` after each restart    |

The runner uses the same `docker compose` binary in your PATH. The active
parameter values are passed as `PEAONT_L`, `PEAONT_F`, `PEAONT_K`,
`PEAONT_E`, plus `TIMER_ENABLED=false` and `BENCHMARK_MODE=true` (so the
TimerTask doesn't compete with the synchronous benchmark endpoints).

## Choosing Iterations & Sizes

- **iterations**: 30 is the default. With 30 observations per cell the
  95 % CI on the mean shrinks to ~0.37 × σ, which is usually tight
  enough for paper tables. `stats` flags samples that haven't converged
  (`conv_delta_pct ≥ 3 %`) with a `*` so you can spot under-sampled cells
  at a glance.
- **sizes**: the default sweep covers 1 KB → 10 MB across nine geometric
  points. Smaller payloads expose per-request overhead (network, MongoDB
  index lookup); larger payloads expose the AES + XOR throughput ceiling.
- **delay-ms**: gap between successive invocations (default 2000 ms).
  Tightening it accelerates the sweep; widening it reduces co-tenancy
  noise on shared machines.

## Reference: Total Test Count

A **full** sweep (all 6 modes, both formats, e=2,3, k=4) covers:

```
modes × formats × |e| × |k| × |f| × |sizes| × iterations
= 6   × 2       × 2   × 1   × 1   × 9       × 30 = 6 480 invocations
```

With the default delay of 2 s + ~50 ms median latency, this completes in
roughly 3–4 hours. The `full` and `full-encryption-full` modes dominate
because of the MongoDB save + distribution + reconstruction steps.

A **core-focused** sweep (core, full-encryption, breakdown, aes-baseline):

```
= 4 × 2 × 2 × 1 × 1 × 9 × 30 = 4 320 invocations  (~2 hours)
```

Reduce by trimming sizes, iterations, or restricting modes/formats on
the command line.
