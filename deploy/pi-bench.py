#!/usr/bin/env python3
"""
PE-AONT LIGHT — Raspberry Pi benchmark runner (orchestrator-side).

Wrapper around `benchmark/bench.py` that:
  1. Reads `deploy/inventory.env` for the cluster IPs.
  2. Forces the bench against nodo01 over the LAN (no docker-compose locally).
  3. Spawns a thread that samples CPU / RAM / network on every Pi via SSH
     in parallel, every --ssh-sample-secs seconds, and appends a JSONL row
     per (host, sample) to <out>/pi_remote_stats_<ts>.jsonl.
  4. Delegates everything else to bench.py (run subcommand).

This file is intentionally separate from bench.py so the local-development
benchmark workflow stays untouched. Only stdlib is used.

Usage examples
--------------

  # Default sweep, 30 iterations, all default sizes, JSON mode, full + core.
  ./deploy/pi-bench.py --out results/pi_run_$(date +%Y%m%d_%H%M)

  # Only 1kb/100kb/1mb/10mb, mode=full, 10 iterations, sample every 1s.
  ./deploy/pi-bench.py --sizes 1kb,100kb,1mb,10mb --iterations 10 \\
      --mode full --ssh-sample-secs 1 \\
      --out results/pi_smoke

  # Skip the remote sampler (just record server/client metrics).
  ./deploy/pi-bench.py --no-ssh-sample --out results/pi_no_sampler

  # Pass anything else through to bench.py verbatim.
  ./deploy/pi-bench.py -- --cold-vs-warm --warmup 5
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
BENCH_PY = PROJECT_ROOT / "benchmark" / "bench.py"
INVENTORY = SCRIPT_DIR / "inventory.env"


# --- inventory loading -------------------------------------------------------

def load_inventory(path: Path) -> dict[str, str]:
    """Parse a shell-style KEY=VALUE file. Quotes are stripped; values that
    contain bash array syntax or command substitution are kept verbatim (we
    only need scalar keys here)."""
    env: dict[str, str] = {}
    if not path.is_file():
        sys.exit(f"inventory not found: {path}")
    for raw in path.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or "=" not in line or line.startswith("(") or "(" in line.split("=", 1)[1].split("#")[0]:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        # Resolve ${VAR} against what we've parsed so far, falling back to the
        # process env (so ${HOME}, ${USER}, etc. work like in shell).
        def _sub(m):
            name = m.group(1)
            return env.get(name) or os.environ.get(name, "")
        import re
        val = re.sub(r"\$\{([A-Z_][A-Z0-9_]*)\}", _sub, val)
        env[key] = val
    return env


# --- SSH stats sampler -------------------------------------------------------

REMOTE_SAMPLE_SCRIPT = r"""
proc_stat=$(head -n1 /proc/stat)
mem=$(awk '/^MemTotal:|^MemFree:|^MemAvailable:|^Buffers:|^Cached:/ {printf "%s=%s\n",$1,$2}' /proc/meminfo | tr -d ':' )
load=$(cut -d' ' -f1-3 /proc/loadavg)
# Per-process CPU/RSS for java + mongod (sum across instances, then total).
ps_out=$(ps -A -o pid,pcpu,pmem,rss,comm | awk 'NR>1 && ($5=="java" || $5=="mongod"){print}')
# Network counters for the default interface (the one with the default route).
iface=$(ip route show default 2>/dev/null | awk '/default/ {print $5; exit}')
net="0 0"
if [ -n "$iface" ]; then
    net=$(awk -v i="$iface" '$1==i":" {print $2, $10}' /proc/net/dev)
fi
# CPU temperature in milli-degrees C (thermal_zone0); empty if unreadable.
temp=$(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null || echo "")
echo "STAT|$proc_stat"
echo "LOAD|$load"
echo "IFACE|$iface"
echo "NET|$net"
echo "TEMP|$temp"
while IFS= read -r line; do
    echo "MEM|$line"
done <<<"$mem"
while IFS= read -r line; do
    [ -n "$line" ] && echo "PS|$line"
done <<<"$ps_out"
"""


def _parse_remote_output(host: str, raw: str, ts_ns: int, ts_iso: str) -> dict | None:
    """Turn the multi-line output of REMOTE_SAMPLE_SCRIPT into a structured dict.
    Returns None if the output is empty (host unreachable / SSH timed out)."""
    if not raw.strip():
        return None
    cpu_jiffies = None
    iface = None
    net_rx = net_tx = None
    load1 = load5 = load15 = None
    cpu_temp_c = None
    mem: dict[str, int] = {}
    procs: list[dict] = []
    java_cpu = java_rss = mongo_cpu = mongo_rss = 0.0
    for line in raw.splitlines():
        if "|" not in line:
            continue
        tag, _, rest = line.partition("|")
        rest = rest.strip()
        if tag == "STAT":
            # "cpu  user nice system idle iowait irq softirq steal guest guest_nice"
            parts = rest.split()
            if len(parts) >= 8 and parts[0] == "cpu":
                try:
                    nums = [int(x) for x in parts[1:8]]
                    cpu_jiffies = {
                        "user": nums[0], "nice": nums[1], "system": nums[2],
                        "idle": nums[3], "iowait": nums[4], "irq": nums[5],
                        "softirq": nums[6],
                    }
                except ValueError:
                    pass
        elif tag == "LOAD":
            parts = rest.split()
            if len(parts) == 3:
                try:
                    load1, load5, load15 = (float(x) for x in parts)
                except ValueError:
                    pass
        elif tag == "IFACE":
            iface = rest or None
        elif tag == "TEMP":
            # /sys/class/thermal/thermal_zone0/temp is in milli-degrees C.
            try:
                cpu_temp_c = int(rest) / 1000.0 if rest.strip() else None
            except ValueError:
                cpu_temp_c = None
        elif tag == "NET":
            parts = rest.split()
            if len(parts) == 2:
                try:
                    net_rx, net_tx = int(parts[0]), int(parts[1])
                except ValueError:
                    pass
        elif tag == "MEM":
            if "=" in rest:
                k, _, v = rest.partition("=")
                try:
                    mem[k.strip()] = int(v.strip()) * 1024  # kB → B
                except ValueError:
                    pass
        elif tag == "PS":
            parts = rest.split(None, 4)
            if len(parts) >= 5:
                try:
                    pid = int(parts[0])
                    pcpu = float(parts[1])
                    pmem = float(parts[2])
                    rss_kb = int(parts[3])
                    comm = parts[4].strip()
                except ValueError:
                    continue
                procs.append({
                    "pid": pid, "comm": comm,
                    "cpu_percent": pcpu, "mem_percent": pmem,
                    "rss_bytes": rss_kb * 1024,
                })
                if comm == "java":
                    java_cpu += pcpu; java_rss += rss_kb * 1024
                elif comm == "mongod":
                    mongo_cpu += pcpu; mongo_rss += rss_kb * 1024

    return {
        "timestamp_ns": ts_ns,
        "timestamp_iso": ts_iso,
        "host": host,
        "load1": load1, "load5": load5, "load15": load15,
        "cpu_jiffies": cpu_jiffies,
        "cpu_temp_c": cpu_temp_c,
        "mem_bytes": mem,
        "iface": iface,
        "net_rx_bytes": net_rx, "net_tx_bytes": net_tx,
        "procs": procs,
        "java_cpu_percent_sum": java_cpu, "java_rss_bytes_sum": java_rss,
        "mongod_cpu_percent_sum": mongo_cpu, "mongod_rss_bytes_sum": mongo_rss,
    }


def _ssh_one(ssh_user: str, host: str, ssh_opts: list[str], timeout: float
             ) -> tuple[str, str]:
    """Run REMOTE_SAMPLE_SCRIPT on `host` and return its stdout. Returns ("","")
    on any failure (so the sampler keeps going)."""
    cmd = ["ssh", *ssh_opts, f"{ssh_user}@{host}", "bash", "-s"]
    try:
        result = subprocess.run(cmd, input=REMOTE_SAMPLE_SCRIPT,
                                capture_output=True, text=True,
                                timeout=timeout, check=False)
        if result.returncode != 0:
            return host, ""
        return host, result.stdout
    except subprocess.TimeoutExpired:
        return host, ""
    except Exception:
        return host, ""


def remote_sampler(out_path: Path, hosts: list[str], ssh_user: str,
                    ssh_opts: list[str], interval_s: float,
                    stop_event: threading.Event, log) -> None:
    """Background thread: every `interval_s` seconds, SSH into every host in
    parallel, collect the snapshot, and append one JSONL row per (host,
    sample) to `out_path`."""
    log(f"[remote-sampler] starting, interval={interval_s}s, hosts={hosts}")
    rows_written = 0
    with out_path.open("w", encoding="utf-8") as fh:
        while not stop_event.is_set():
            ts_ns = time.time_ns()
            ts_iso = datetime.now().isoformat(timespec="microseconds")
            threads: list[threading.Thread] = []
            results: dict[str, str] = {}

            def _runner(h: str) -> None:
                _, out = _ssh_one(ssh_user, h, ssh_opts,
                                  timeout=max(2.0, interval_s * 0.8))
                results[h] = out

            for h in hosts:
                t = threading.Thread(target=_runner, args=(h,), daemon=True)
                t.start()
                threads.append(t)
            for t in threads:
                t.join(timeout=max(3.0, interval_s))

            for host, raw in results.items():
                row = _parse_remote_output(host, raw, ts_ns, ts_iso)
                if row is None:
                    row = {"timestamp_ns": ts_ns, "timestamp_iso": ts_iso,
                           "host": host, "error": "unreachable_or_empty"}
                fh.write(json.dumps(row) + "\n")
                rows_written += 1
            fh.flush()
            stop_event.wait(interval_s)
    log(f"[remote-sampler] stopped, {rows_written} rows written")


# --- argument parser ---------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="pi-bench.py",
        description=("PE-AONT LIGHT benchmark runner targeting a Raspberry Pi "
                     "cluster. Wraps benchmark/bench.py and adds an SSH-based "
                     "CPU/RAM/network sampler that runs in parallel against "
                     "all 5 Pis."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # bench.py pass-through.
    p.add_argument("--mode", default="full,core",
                   help="comma-separated bench modes (default: full,core)")
    p.add_argument("--format", default="json",
                   help="comma-separated formats (default: json)")
    p.add_argument("--sizes", default="1kb,5kb,10kb,50kb,100kb,500kb,1mb,5mb,10mb",
                   help="comma-separated payload sizes (default: bench.py defaults)")
    p.add_argument("--iterations", type=int, default=30,
                   help="iterations per (size,mode,format) combo (default: 30)")
    p.add_argument("--warmup", type=int, default=3,
                   help="JVM warmup iterations per combo (default: 3)")
    p.add_argument("--delay-ms", type=int, default=2000,
                   help="delay between invocations in ms (default: 2000)")
    p.add_argument("--e", default="2", help="PE-AONT e values (CSV)")
    p.add_argument("--k", default="4", help="PE-AONT k values (CSV)")
    p.add_argument("--f", default="2", help="PE-AONT f values (CSV)")
    p.add_argument("--validate", action=argparse.BooleanOptionalAction, default=True,
                   help="round-trip validate every full-mode call (default: on)")
    p.add_argument("--out", required=True,
                   help="output directory (created if missing)")

    # pi-bench-specific.
    p.add_argument("--inventory", default=str(INVENTORY),
                   help=f"inventory.env path (default: {INVENTORY})")
    p.add_argument("--target-role", default="nodo01",
                   help="role to point bench.py at (default: nodo01)")
    p.add_argument("--ssh-sample-secs", type=float, default=2.0,
                   help="remote stats sample interval in seconds (default: 2)")
    p.add_argument("--no-ssh-sample", action="store_true",
                   help="disable the SSH stats sampler")
    p.add_argument("--sample-hosts", default=None,
                   help="comma-separated host list to sample (default: all 5 "
                        "Pis from inventory.env)")
    p.add_argument("--extra", default="",
                   help="extra flags forwarded verbatim to `bench.py run`, "
                        "as a single shell-quoted string. "
                        "Example: --extra='--cold-vs-warm --some-other-flag'. "
                        "(argparse.REMAINDER is unreliable for --prefixed args, "
                        "so we take one string and shlex-split it ourselves.)")
    return p


# --- main --------------------------------------------------------------------

def main() -> int:
    args = build_parser().parse_args()
    inv = load_inventory(Path(args.inventory))

    # Resolve target IP from inventory.
    role_to_ip = {
        "nodo01": inv.get("NODE01_IP"),
        "nodo02": inv.get("NODE02_IP"),
        "nodo03": inv.get("NODE03_IP"),
        "nodo04": inv.get("NODE04_IP"),
    }
    target_ip = role_to_ip.get(args.target_role)
    if not target_ip:
        sys.exit(f"unknown target role: {args.target_role}")
    node_port = inv.get("NODE_PORT", "8080")
    ssh_user = inv.get("SSH_USER", "pi")
    ssh_opts = shlex.split(inv.get("SSH_OPTS", "-o BatchMode=yes -o ConnectTimeout=10"))

    # Prepare output dir.
    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    sampler_path = out_dir / f"pi_remote_stats_{ts}.jsonl"
    log_path = out_dir / f"pi_bench_{ts}.log"

    log_fh = log_path.open("w", encoding="utf-8")
    def log(msg: str) -> None:
        line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
        print(line, flush=True)
        log_fh.write(line + "\n"); log_fh.flush()

    log(f"Target: http://{target_ip}:{node_port}/{args.target_role}")
    log(f"Out:    {out_dir}")
    log(f"Modes: {args.mode}  format={args.format}  iterations={args.iterations}")
    log(f"Sizes: {args.sizes}")
    log(f"PE-AONT: l (auto)  f={args.f}  k={args.k}  e={args.e}")

    # Build bench.py command line.
    bench_cmd = [
        sys.executable, str(BENCH_PY), "run",
        "--skip-compose", "--no-clean-before-start",
        "--target-base", f"http://{target_ip}",
        "--target-port", str(node_port),
        "--target-path", f"/{args.target_role}",
        "--mode", args.mode,
        "--format", args.format,
        "--sizes", args.sizes,
        "--iterations", str(args.iterations),
        "--warmup", str(args.warmup),
        "--delay-ms", str(args.delay_ms),
        "--e", args.e, "--k", args.k, "--f", args.f,
        "--out", str(out_dir),
    ]
    if not args.validate:
        bench_cmd.append("--no-validate")
    if args.extra:
        # --extra is a single shell-quoted string; split it like a shell would.
        # Tolerate a leading "--" (legacy from when this used REMAINDER).
        extra_tokens = shlex.split(args.extra)
        if extra_tokens and extra_tokens[0] == "--":
            extra_tokens = extra_tokens[1:]
        bench_cmd.extend(extra_tokens)

    log("Command: " + " ".join(shlex.quote(x) for x in bench_cmd))

    # Start the SSH sampler thread.
    sampler_stop = threading.Event()
    sampler_thread: threading.Thread | None = None
    if not args.no_ssh_sample:
        if args.sample_hosts:
            hosts = [h.strip() for h in args.sample_hosts.split(",") if h.strip()]
        else:
            hosts = [v for k, v in [
                ("NODE01_IP", inv.get("NODE01_IP")),
                ("NODE02_IP", inv.get("NODE02_IP")),
                ("NODE03_IP", inv.get("NODE03_IP")),
                ("NODE04_IP", inv.get("NODE04_IP")),
                ("REGISTER_IP", inv.get("REGISTER_IP")),
            ] if v]
        sampler_thread = threading.Thread(
            target=remote_sampler,
            args=(sampler_path, hosts, ssh_user, ssh_opts,
                  args.ssh_sample_secs, sampler_stop, log),
            daemon=True,
        )
        sampler_thread.start()
        log(f"SSH sampler → {sampler_path.name}")

    # Run bench.py in the foreground; let signals (Ctrl-C) propagate.
    proc = subprocess.Popen(bench_cmd)
    def _forward_signal(signum, _frame):
        if proc.poll() is None:
            proc.send_signal(signum)
    signal.signal(signal.SIGINT, _forward_signal)
    signal.signal(signal.SIGTERM, _forward_signal)

    rc = proc.wait()

    if sampler_thread is not None:
        sampler_stop.set()
        sampler_thread.join(timeout=max(5.0, args.ssh_sample_secs * 2))

    log(f"bench.py exited with rc={rc}")
    log_fh.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
