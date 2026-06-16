# PE-AONT LIGHT — Raspberry Pi cluster deployment

This directory contains the orchestration scripts to deploy PE-AONT LIGHT on
a 5-Pi cluster and run benchmarks against it from a laptop. **Nothing in
`benchmark/` is touched** — the local-Docker workflow keeps working unchanged.

```
deploy/
├── inventory.env           # IPs, SSH user, paths — single source of truth
├── _lib.sh                 # shared bash helpers
├── systemd/
│   ├── peaont-node.service       # user-level systemd unit for nodo01..04
│   └── peaont-register.service   # user-level systemd unit for the register
├── pi-bootstrap.sh         # one-time: install systemd units on every Pi
├── pi-deploy.sh            # build JARs locally, ship to all 5 Pis, (re)start services
├── pi-start.sh / pi-stop.sh
├── pi-tear.sh              # stop services, optional Mongo wipe
├── pi-collect.sh           # rsync per-node CSV + logs after a bench
├── pi-bench.py             # benchmark runner (wraps benchmark/bench.py + SSH stats sampler)
└── sweep.sh                # multi-(e,k,f) sweep: deploy → bench → collect → tear, repeat
```

## Hardware / network assumptions

- 5 Raspberry Pi on the same LAN (default: `192.168.1.0/24`).
  - `nodo01..04` are `192.168.1.101..104` (compute nodes).
  - `register` is `192.168.1.105`.
- The laptop runs the scripts and the benchmark, and is on the same LAN
  (must be inside `LAN_SUBNET` so the register's IP filter lets it through).
- On every Pi:
  - **Java 17+** in `/usr/bin/java`.
  - **MongoDB** listening on `localhost:27017` (any version; `mongosh` or
    legacy `mongo` client present for the optional wipe step).
  - SSH key-based access for the `pi` user (the scripts run `BatchMode=yes`
    — no password prompts).
- Each Pi runs **one service**: a node OR the register. MongoDB is shared by
  the local service only — no cross-Pi Mongo traffic.

If any of the above is not already in place, fix it before running
`pi-bootstrap.sh` (the bootstrap script aborts on prereq failure).

## Quick start (default config `e=2, k=4, f=2`)

```bash
# 1) Edit IPs / SSH user if needed
$EDITOR deploy/inventory.env

# 2) One-time provisioning of all 5 Pis (idempotent)
./deploy/pi-bootstrap.sh

# 3) Build JARs on the laptop, ship to all 5 Pis, (re)start services
./deploy/pi-deploy.sh --e 2 --k 4 --f 2 --validate

# 4) Run the benchmark, with SSH-based CPU/RAM/network sampling every 2s
./deploy/pi-bench.py --out benchmark/results/pi_$(date +%Y%m%d_%H%M)

# 5) Pull per-node CSVs + logs into the same results dir
./deploy/pi-collect.sh benchmark/results/pi_<timestamp>

# 6) Stop everything (Mongo data preserved); add --wipe to drop DBs.
./deploy/pi-tear.sh
```

After step 5 the `pi_<timestamp>/` directory holds:

| File                            | Source              | Contents                                 |
| ------------------------------- | ------------------- | ---------------------------------------- |
| `bench_<ts>.jsonl`              | bench.py            | one row per HTTP invocation (server-side metrics included) |
| `bench_<ts>.log`                | bench.py            | runner log                               |
| `pi_remote_stats_<ts>.jsonl`    | pi-bench.py         | per-Pi CPU/RAM/network samples (one row per host per sample) |
| `pi_bench_<ts>.log`             | pi-bench.py         | wrapper log                              |
| `per_node/nodoXX_node_benchmark.csv` | server-side    | TimerTask / synchronous CSV written by the Java node when `BENCHMARK_MODE=true` |
| `per_node/nodoXX.log`           | server-side stdout  | the node's `java` log                    |
| `per_node/register.log`         | server-side stdout  | the register's `java` log                |

All `bench.py` analysis subcommands work as-is against `bench_<ts>.jsonl`:

```bash
./benchmark/bench.py summarize benchmark/results/pi_<ts>/bench_*.jsonl
./benchmark/bench.py stats     benchmark/results/pi_<ts>/bench_*.jsonl --metric throughput --out-csv …
./benchmark/bench.py report    benchmark/results/pi_<ts>/
```

## Running a multi-configuration sweep

`sweep.sh` accepts the same `--e/--k/--f` CSV shape as `bench.py run`. It
generates the cartesian product, skips combos infeasible under the PE-AONT
paper constraints (`e > k`, `e == k`, `k` odd, `f ≠ 2`), and runs the rest.
Each combo gets its own sub-directory under
`benchmark/results/pi_sweep_<ts>/e<E>_k<K>_f<F>/` so a later `bench.py
report` / `stats` can aggregate them.

```bash
# Automatic cartesian product (closest analog to bench.py)
./deploy/sweep.sh --e 2,3 --k 4,6 --f 2 --iterations 30

# Preview which combos would be run, without deploying anything
./deploy/sweep.sh --e 2,3,5 --k 3,4,6 --f 2 --dry-run

# Abort if any combo would be skipped by the paper-constraint filter
./deploy/sweep.sh --e 2,3 --k 4,6 --strict

# Explicit list (full control, no filter)
./deploy/sweep.sh --combos "e=2,k=4 e=3,k=4 e=4,k=6"
```

The default sweep `--e 2,3 --k 4,6 --f 2` (4 valid combos: `e2k4`, `e3k4`,
`e2k6`, `e3k6`) covers what the paper revision asks for. Add `--keep-running`
to skip the `pi-stop.sh` between combos when only `e` is changing — faster
iteration, at the cost of a non-pristine starting state.

The sweep prints the full plan (combos to run + skipped + rough wall-clock
estimate) before doing anything, so a `^C` in the first two seconds aborts
without touching the cluster.

### Sweep output layout (vs. `bench.py run` locally)

`bench.py` run locally puts every iteration of every combo into a single
long-format `bench_<TS>.jsonl`. On the Pi cluster the same long-format
file *would* require bench.py to redeploy the cluster between combos
(SSH + systemctl), which is not how bench.py works — so the sweep runs
bench.py once per combo and concatenates the per-combo JSONLs at the end:

```
benchmark/results/pi_sweep_<TS>/
├── sweep_manifest.txt                  # combo list, IPs, skipped combos
├── bench_merged.jsonl                  # ← consume this with bench.py stats|report
├── pi_remote_stats_merged.jsonl        # ← per-host CPU/RAM/net, all combos
├── e2_k4_f2/
│   ├── bench_<TS>.jsonl                # per-combo raw, identical schema to merged
│   ├── pi_remote_stats_<TS>.jsonl
│   ├── pi_bench_<TS>.log
│   └── per_node/
│       ├── nodo01_node_benchmark.csv   # server-side CSV (BENCHMARK_MODE=true)
│       ├── …
│       └── register.log
├── e2_k6_f2/  …
├── e3_k4_f2/  …
└── e3_k6_f2/  …
```

`bench_merged.jsonl` is **byte-identical in schema** to the JSONL that
`bench.py run` would have produced locally — every row already carries
`(e, k, f, mode, format, size_label, iteration)`, so `bench.py stats
bench_merged.jsonl` and `bench.py report pi_sweep_<TS>/` both work as-is.

If you need to look at one combo in isolation (e.g. to inspect why a
specific cell is slower than expected), the per-combo sub-directory has
the original `bench_*.jsonl` plus the SSH sampler JSONL and the per-node
CSVs — nothing is collapsed away by the merge.

### Paper-grade tables for the sweep

After the sweep completes, two scripts in `benchmark/` turn the contents
of `pi_sweep_<TS>/` into the exact tables (and matplotlib plots) used in
the manuscript:

```bash
# Aggregate the whole sweep -> <sweep>/paper_tables/   (~33 .tex)
./benchmark/paperTables.py benchmark/results/pi_sweep_<TS>

# One self-contained set of tables per (k,e) combo, inside each combo dir:
#   <sweep>/eX_kY_f2/paper_tables/   (~28 files per combo)
./benchmark/paperTablesSingle.py benchmark/results/pi_sweep_<TS> --all-combos
```

`paperTables.py` answers questions about the sweep as a whole (best
$(k,e)$ at each payload, SOTA-trend ranking, speedup heatmaps);
`paperTablesSingle.py` answers them per-configuration so the manuscript
can drop in figures and tables specific to one $(k,e)$ deployment
without re-aggregating the raw data. See
[`benchmark/README.md`](../benchmark/README.md#paper-grade-tables-papertablespy--papertablessinglepy)
for the full table catalogue and CLI options.

## Metrics surface

| Layer                | Where                                              | How collected                            |
| -------------------- | -------------------------------------------------- | ---------------------------------------- |
| Per-call processing time, phase 1..4 ms, throughput | `bench_<ts>.jsonl` (`server_metrics.*`) | bench.py parses the JSON response from the node |
| Reconstruction latency, validation result        | `bench_<ts>.jsonl`                  | bench.py issues a follow-up GET when `--validate` |
| TimerTask / synchronous CSV (per node)           | `per_node/nodoXX_node_benchmark.csv` | written by `DataService` when `BENCHMARK_MODE=true` |
| Host-level CPU / load / memory                   | `pi_remote_stats_<ts>.jsonl`         | SSH sampler in pi-bench.py: `/proc/stat`, `/proc/meminfo`, `/proc/loadavg` |
| Per-process (java, mongod) CPU% + RSS            | `pi_remote_stats_<ts>.jsonl` (`procs[]`) | SSH sampler: `ps -A -o pid,pcpu,pmem,rss,comm` |
| Per-host network rx/tx bytes                     | `pi_remote_stats_<ts>.jsonl` (`net_rx_bytes`, `net_tx_bytes`) | `/proc/net/dev` for the default route interface |

## Operational notes

- **Linger** (`loginctl enable-linger pi`) lets user systemd units survive
  logout and reboot. `pi-bootstrap.sh` tries to enable it but falls back
  gracefully if sudo isn't passwordless. Without linger, you must SSH into
  each Pi after a reboot before `pi-start.sh` will find the user manager.
- **TimerTask is forced off** during benchmarks (`TIMER_ENABLED=false` in
  `node.env`). The synchronous `/benchmark/process` endpoint is what
  bench.py drives.
- **CSV truncation**: `pi-deploy.sh` removes `/home/pi/peaont/node_benchmark.csv`
  on every redeploy so each `(e, k, f)` run gets a clean CSV. Collect first
  if you want to keep the previous one.
- **Build artefact reuse**: `pi-deploy.sh --no-build` reuses the existing
  `node/build/libs/node.jar` and `register/build/libs/register.jar`. Use this
  when only the config (env file) needs to change between runs.

## Troubleshooting

| Symptom                                          | Likely cause / fix                                    |
| ------------------------------------------------ | ----------------------------------------------------- |
| `pi-deploy.sh` hangs at health check             | `node.log` on that Pi shows the cause — `tail -f /home/pi/peaont/node.log`. Common: Mongo not running, wrong `PEAONT_PEERS`, port 8080 already bound. |
| `register: TCP up` but reconstruction returns 403 | Laptop is outside `LAN_SUBNET`. Either move it onto the LAN or widen `LAN_SUBNET` in `inventory.env` and redeploy. |
| `pi_remote_stats_*.jsonl` rows mostly `error: unreachable_or_empty` | SSH timed out. Raise `--ssh-sample-secs` (e.g. `5`), or check the cluster network. |
| `e > k` errors in the bench log                  | Combo is infeasible by paper §3.1; the runner skips it. Adjust `--combos`. |
| Per-node CSV empty after a run                   | `BENCHMARK_MODE=false` or the JAR was old. Redeploy with `pi-deploy.sh` (which sets `BENCHMARK_MODE=true` by default). |
