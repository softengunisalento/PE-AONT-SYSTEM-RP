#!/usr/bin/env python3
"""
paperTables.py — generate the LaTeX tables (and matching plots) for the
PE-AONT paper from a Raspberry-Pi benchmark sweep directory.

Input: a directory produced by deploy/sweep.sh, i.e. one that contains
  - bench_merged.jsonl          (per-call metrics, all combos × modes × sizes)
  - pi_remote_stats_merged.jsonl (per-Pi CPU/RAM/network samples) -- optional,
                                  only needed for the memory-footprint table.

Output (written to <results_dir>/paper_tables/ by default):
  table1_throughput_vs_size.tex / .png / .pdf   throughput vs payload, core+full
  table2_config_<payload>.{tex,png,pdf}         per-(k,e) config at a payload
  table3_memory_footprint.{tex,png,pdf}         peak JVM/MongoDB RSS per device
  table4_speedup_heatmap_core.{tex,png,pdf}     PE-AONT vs full-encryption speedup, core mode (heatmap over (k,e) × payload)
  table4_speedup_heatmap_full.{tex,png,pdf}     PE-AONT vs full-encryption-full speedup, full mode (heatmap over (k,e) × payload)
  table5_aes_ceiling.{tex,png,pdf}              AES-128 platform ceiling      (reviewer R1)
  table6_core_breakdown.{tex,png,pdf}           core cost decomposition       (reviewer R2)
  table7_core_algoonly.{tex,png,pdf}            core algorithm-only, no Wi-Fi (reviewer R3)
  table8_best_core.{tex,png,pdf}                best (k,e,payload) for core + 3D plot
  table9_best_full.{tex,png,pdf}                best (k,e,payload) for full + 3D plot
  table10_tail_latency.{tex,png,pdf}            p50/p95/p99/p99.9/max latency  (reviewer R10)
  table11_gc_behavior.{tex,png,pdf}             JVM GC pauses per Pi role     (reviewer R3)
  table12_cold_vs_warm.{tex,png,pdf}            warmup vs steady-state ratio  (reviewer R6)
  table_sota_trend.{tex,png,pdf}                core throughput vs a SOTA paper's expected (k,e) ranking

Each table is also printed to stdout as a readable plain-text grid.

Plots: when matplotlib is available (and --no-plots is not given) one figure
per table is produced. Where core vs full are compared, the gap between the
two series is shaded in red.

Stdlib + matplotlib (optional). Run:
  ./benchmark/paperTables.py benchmark/results/pi_sweep_<TS>
  ./benchmark/paperTables.py <dir> --e 2 --k 4 --payload 10mb --ram-gb 4
  ./benchmark/paperTables.py <dir> --no-plots          # tables only
"""
from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path
from collections import defaultdict
from typing import Any

# Canonical payload ordering (small → large) used for table rows.
SIZE_ORDER = ["1kb", "5kb", "10kb", "50kb", "100kb", "500kb", "1mb", "5mb", "10mb"]

# matplotlib is optional; resolved lazily in setup_mpl().
_plt = None


def setup_mpl():
    """Import matplotlib with the headless Agg backend. Returns the pyplot
    module, or None if matplotlib isn't installed."""
    global _plt
    if _plt is not None:
        return _plt
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        plt.rcParams.update({
            "figure.dpi": 150,
            "savefig.bbox": "tight",
            # Manuscript font convention: Times New Roman for every textual
            # element of every figure (titles, labels, ticks, legend, in-cell
            # annotations). Fallbacks cover headless Linux CI boxes that may
            # not ship the proprietary TNR file: 'Times' is the Type-1 clone
            # bundled with most TeX distributions, 'DejaVu Serif' is the
            # matplotlib default serif. mathtext.fontset='stix' keeps math
            # symbols in a matching serif so that '$\\sigma$' renders next to
            # the regular body text without an obvious style break.
            "font.family": "serif",
            "font.serif": ["Times New Roman", "Times", "DejaVu Serif"],
            "mathtext.fontset": "stix",
            "font.size": 18,
            "axes.labelsize": 20,
            "axes.labelweight": "bold",
            "axes.titlesize": 20,
            "axes.titleweight": "bold",
            "xtick.labelsize": 17,
            "ytick.labelsize": 17,
            "legend.fontsize": 17,
            "axes.grid": True,
            "grid.alpha": 0.3,
            "axes.axisbelow": True,
        })
        _plt = plt
        return plt
    except Exception:
        return None


def savefig(fig, out_dir: Path, name: str, formats: list[str]) -> None:
    for ext in formats:
        fig.savefig(out_dir / f"{name}.{ext}")
    setup_mpl().close(fig)


def bold_xticklabels(ax, labels, **kwargs) -> None:
    """Set x tick labels in bold (axis labels/titles are bold via rcParams,
    but tick labels need an explicit fontweight)."""
    ax.set_xticks(list(range(len(labels))))
    ax.set_xticklabels(labels, fontweight="bold", **kwargs)


def cfg_label(k: int, e: int) -> str:
    """Standard per-configuration x-axis label: 'k=..; e=..'."""
    return f"k={k}; e={e}"


# --------------------------------------------------------------------------
# data loading
# --------------------------------------------------------------------------

def load_bench(path: Path, include_warmup: bool = False,
               drop_first_n: int = 0) -> list[dict[str, Any]]:
    """Load bench_merged.jsonl, keeping only successful rows.

    By default the JVM warmup invocations (recorded by bench.py when
    ``--cold-vs-warm`` is set) are filtered out — Tables 1–9 want
    steady-state numbers only. Pass ``include_warmup=True`` to keep them
    (Table 12 needs both populations to compute the cold/warm ratio).

    ``drop_first_n`` removes the first N iterations of each
    ``(combo, mode, format, size_label)`` cell. bench.py only warms up
    ``mode[0]/format[0]/1kb``; when the loop moves to a different
    ``(mode, format)`` the JIT has not yet seen the new endpoint, so the
    first handful of iterations are still warming up and skew the cell's
    mean/variance/p99. Default for the runner is 5, matching the warmup
    count, so every cell ends up with the same kind of steady-state
    sample. Pass ``drop_first_n=0`` to keep the full 50 iterations
    (Table 12 does this — it explicitly compares the first 5 main rows
    against the 5 warmup rows)."""
    rows = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("http_status") != 200:
            continue
        if r.get("warmup") and not include_warmup:
            continue
        if r.get("error"):
            continue
        if drop_first_n > 0 and not r.get("warmup"):
            it = r.get("iteration")
            if isinstance(it, int) and it <= drop_first_n:
                continue
        rows.append(r)
    return rows


def load_stats(path: Path) -> list[dict[str, Any]]:
    """Load pi_remote_stats_merged.jsonl, keeping only valid (non-error) samples."""
    if not path.is_file():
        return []
    out = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if "error" in r:
            continue
        out.append(r)
    return out


def throughput(row: dict[str, Any]) -> float | None:
    """Server-reported throughput in MB/s. The field name differs by mode
    (throughputMB_s vs throughputMBps); accept either."""
    sm = row.get("server_metrics") or {}
    for key in ("throughputMB_s", "throughputMBps"):
        v = sm.get(key)
        if isinstance(v, (int, float)):
            return float(v)
    return None


# --------------------------------------------------------------------------
# statistics (stdlib, matches bench.py conventions)
# --------------------------------------------------------------------------

def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return float("nan")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = rank - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def _convergence_delta(values_in_order: list[float]) -> float:
    n = len(values_in_order)
    if n < 4:
        return float("nan")
    half = n // 2
    m1 = sum(values_in_order[:half]) / half
    m2 = sum(values_in_order[half:]) / (n - half)
    if m1 == 0:
        return float("nan")
    return abs(m2 - m1) / m1 * 100.0


def summarize(values_in_order: list[float]) -> dict[str, float]:
    n = len(values_in_order)
    if n == 0:
        nan = float("nan")
        return {"n": 0, "mean": nan, "var": nan, "std": nan,
                "min": nan, "max": nan, "p50": nan, "p99": nan, "conv": nan}
    mean = sum(values_in_order) / n
    var = sum((v - mean) ** 2 for v in values_in_order) / (n - 1) if n > 1 else 0.0
    sv = sorted(values_in_order)
    return {
        "n": n, "mean": mean, "var": var, "std": math.sqrt(var),
        "min": sv[0], "max": sv[-1],
        "p50": _percentile(sv, 50), "p99": _percentile(sv, 99),
        "conv": _convergence_delta(values_in_order),
    }


# --------------------------------------------------------------------------
# number formatting
# --------------------------------------------------------------------------

# All table values are rounded to 2 decimal places.
def f3(x): return "--" if x != x else f"{x:.2f}"
def f2(x): return "--" if x != x else f"{x:.2f}"
def f1pct(x): return "--" if x != x else f"{x:.2f}"
def fmb(b): return "--" if b != b else f"{b / 1024 / 1024:.2f}"


def fvar(x):
    # Variance is also rounded to 2 decimals; for values that would round to
    # 0.00 we fall back to 2-significant-digit scientific notation so the
    # column is not silently zeroed out.
    if x != x:
        return "--"
    if x == 0:
        return "0.00"
    if x < 0.005:
        return f"{x:.2e}"
    return f"{x:.2f}"


# --------------------------------------------------------------------------
# Display-name helpers (used for table cells, headers, plot ticks/legends)
# --------------------------------------------------------------------------

def format_size(size_label: str) -> str:
    """Convert the internal lowercase payload label (e.g. '1kb', '500kb',
    '10mb') to the display form expected by the manuscript ('1kB', '500kB',
    '10MB'): lowercase prefix letter for kilo, uppercase for mega/giga, with
    a single uppercase 'B' for byte. Unknown suffixes are returned
    unchanged."""
    s = size_label.lower()
    if s.endswith("kb"):
        return s[:-2] + "kB"
    if s.endswith("mb"):
        return s[:-2] + "MB"
    if s.endswith("gb"):
        return s[:-2] + "GB"
    return size_label


def format_mode(mode: str) -> str:
    """Display name for benchmark modes. The two PE-AONT pipelines compared
    in the manuscript ('core' and 'full') become 'Core-mode' and 'Full-mode'
    respectively (capitalised, hyphenated); other modes are returned
    unchanged so internal mode names remain searchable."""
    if mode == "core":
        return "Core-mode"
    if mode == "full":
        return "Full-mode"
    return mode


# --------------------------------------------------------------------------
# generic plain-text + LaTeX table emitters
# --------------------------------------------------------------------------

def print_grid(title: str, headers: list[str], rows: list[list[str]]) -> None:
    print(f"\n=== {title} ===")
    widths = [len(h) for h in headers]
    for r in rows:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], len(c))
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    print(line)
    print("-" * len(line))
    for r in rows:
        print("  ".join(c.ljust(widths[i]) for i, c in enumerate(r)))


def latex_table(caption, label, col_spec, headers, rows,
                group_rules_after=None) -> str:
    group_rules_after = group_rules_after or []
    # The ± and ° symbols work fine in the plain-text grid, but Elsevier's
    # pdfLaTeX template (without explicit UTF-8 support) renders them more
    # reliably via the math-mode equivalents. We swap them here so the data
    # flows unchanged through the grid printer and only the LaTeX path
    # picks up the math-mode form.
    esc_header = (lambda s: s.replace("%", r"\%")
                             .replace("±", r"$\pm$")
                             .replace("°", r"$^{\circ}$"))
    esc_cell = (lambda s: s.replace("_", r"\_")
                           .replace("%", r"\%")
                           .replace("±", r"$\pm$")
                           .replace("°", r"$^{\circ}$"))
    out = [r"\begin{table}[ht]", r"  \centering",
           f"  \\caption{{{caption}}}", f"  \\label{{{label}}}",
           f"  \\begin{{tabular}}{{{col_spec}}}", r"    \toprule",
           "    " + " & ".join(esc_header(h) for h in headers) + r" \\",
           r"    \midrule"]
    for i, r in enumerate(rows):
        out.append("    " + " & ".join(esc_cell(c) for c in r) + r" \\")
        if i in group_rules_after and i != len(rows) - 1:
            out.append(r"    \midrule")
    out += [r"    \bottomrule", r"  \end{tabular}", r"\end{table}"]
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------
# Table 1 — throughput vs payload size (core + full), at a fixed (e,k)
# --------------------------------------------------------------------------

def table1(rows, out_dir, plot_formats, suffix="", fmt_label=""):
    """Throughput vs payload size, aggregated over ALL (e,k) configurations,
    grouped only by (payload size, mode). One block of rows for core, one for
    full. Each cell aggregates every iteration of every (e,k) combo at that
    size+mode, so the statistics describe the system's payload-size behaviour
    independently of the PE-AONT parameters."""
    # Throughput and dispersion are merged into a single column ("mean ± std")
    # to keep the table within the paper's text-width budget; otherwise the
    # 8-column version overflows the page in the two-column Elsevier template.
    headers = ["Payload - Mode", "Thr ± σ (MB/s)", "Min", "Max", "p99", "p50", "DConv%"]
    sizes = list(SIZE_ORDER)
    grid_rows, rule_after = [], None
    series = {"core": {}, "full": {}}  # mode -> size -> summary

    for mode in ["core", "full"]:
        for size in sizes:
            vals = [throughput(r) for r in rows
                    if r["mode"] == mode and r["size_label"] == size]
            vals = [v for v in vals if v is not None]
            s = summarize(vals)
            series[mode][size] = s
            thr_std = f"{f3(s['mean'])} ± {f3(s['std'])}"
            grid_rows.append([f"{format_size(size)} - {format_mode(mode)}", thr_std,
                              f3(s["min"]), f3(s["max"]), f3(s["p99"]),
                              f3(s["p50"]), f1pct(s["conv"])])
        if mode == "core":
            rule_after = len(grid_rows) - 1

    print_grid("Table 1 — Throughput vs payload size (aggregated over all (e,k))"
               + (f"  [{fmt_label}]" if fmt_label else ""), headers, grid_rows)
    tex = latex_table(
        caption=(r"System throughput (MB/s) versus payload size for the core and "
                 r"full pipelines, aggregated over all PE-AONT configurations "
                 r"$(e,k)$. Each cell summarises every iteration at that "
                 r"payload size and mode; the second column reports the "
                 r"mean throughput $\overline{x}$ followed by the sample "
                 r"standard deviation $\sigma$ after the $\pm$ separator "
                 r"(both in MB/s). Throughput grows with payload size as "
                 r"fixed per-request overheads (MongoDB persistence, HTTP "
                 r"fan-out) are amortised.")
                + (f" Payload encoding: {fmt_label}." if fmt_label else ""),
        label="tab:throughput-vs-size" + suffix, col_spec="l rrrrr r",
        headers=headers, rows=grid_rows,
        group_rules_after=[rule_after] if rule_after is not None else [])
    (out_dir / f"table1_throughput_vs_size{suffix}.tex").write_text(tex)

    if plot_formats:
        _plot_table1(series, sizes, out_dir, plot_formats, suffix, fmt_label)


def _plot_table1(series, sizes, out_dir, fmts, suffix="", fmt_label=""):
    plt = setup_mpl()
    if plt is None:
        return
    # Keep only sizes that have data for both modes.
    xs = [s for s in sizes
          if series["core"][s]["mean"] == series["core"][s]["mean"]
          and series["full"][s]["mean"] == series["full"][s]["mean"]]
    if not xs:
        return
    x = list(range(len(xs)))
    core_m = [series["core"][s]["mean"] for s in xs]
    core_e = [series["core"][s]["std"] for s in xs]
    full_m = [series["full"][s]["mean"] for s in xs]
    full_e = [series["full"][s]["std"] for s in xs]

    fig, ax = plt.subplots(figsize=(11, 7))
    # Red shaded gap between full (low) and core (high).
    ax.fill_between(x, full_m, core_m, color="red", alpha=0.15,
                    label="I/O Overhead", zorder=1)
    ax.errorbar(x, core_m, yerr=core_e, marker="o", capsize=3,
                color="#1f77b4", label="Core mode", zorder=3)
    ax.errorbar(x, full_m, yerr=full_e, marker="s", capsize=3,
                color="#ff7f0e", label="Full mode", zorder=3)
    ax.set_yscale("log")
    bold_xticklabels(ax, [format_size(s) for s in xs], rotation=30, ha="right")
    ax.set_xlabel("Payload size")
    ax.set_ylabel("Throughput (MB/s)")
    ax.set_title("Throughput vs payload size (aggregated over all (e,k))"
                 + (f" — {fmt_label}" if fmt_label else ""))
    ax.legend(loc="best", framealpha=0.9)
    savefig(fig, out_dir, f"table1_throughput_vs_size{suffix}", fmts)


# --------------------------------------------------------------------------
# Table 2 — per-(k,e) config at a fixed payload, full+core alternated
# --------------------------------------------------------------------------

def combos_in(rows):
    return sorted({(r["k"], r["e"]) for r in rows})


def table2(rows, payload, out_dir, plot_formats, suffix="", fmt_label=""):
    headers = ["Config (mode)", "Thr (MB/s)", "σ", "Min", "Max", "p99", "p50", "DConv%"]
    grid_rows, rules = [], []
    data = {}  # (k,e) -> {mode: summary}

    for (k, e) in combos_in(rows):
        data[(k, e)] = {}
        for mode in ["full", "core"]:
            vals = [throughput(r) for r in rows
                    if r["mode"] == mode and r["e"] == e and r["k"] == k
                    and r["size_label"] == payload]
            vals = [v for v in vals if v is not None]
            s = summarize(vals)
            data[(k, e)][mode] = s
            grid_rows.append([f"k={k}, e={e} ({mode})", f3(s["mean"]), f3(s["std"]),
                              f3(s["min"]), f3(s["max"]), f3(s["p99"]),
                              f3(s["p50"]), f1pct(s["conv"])])
        rules.append(len(grid_rows) - 1)

    print_grid(f"Table 2 — Throughput per (k,e) config @ {payload} (full / core)"
               + (f"  [{fmt_label}]" if fmt_label else ""), headers, grid_rows)
    tex = latex_table(
        caption=(f"Throughput (MB/s) at a fixed {payload} payload across PE-AONT "
                 f"configurations $(k,e)$, for the full pipeline and the cryptographic "
                 f"core. Rows alternate full/core for each configuration.")
                 + (f" Payload encoding: {fmt_label}." if fmt_label else ""),
        label="tab:config-throughput" + suffix, col_spec="l rrrrrr r",
        headers=headers, rows=grid_rows, group_rules_after=rules)
    (out_dir / f"table2_config_{payload}{suffix}.tex").write_text(tex)

    if plot_formats:
        _plot_table2(data, payload, out_dir, plot_formats, suffix, fmt_label)


def _plot_table2(data, payload, out_dir, fmts, suffix="", fmt_label=""):
    plt = setup_mpl()
    if plt is None:
        return
    configs = sorted(data.keys())
    labels = [cfg_label(k, e) for (k, e) in configs]
    x = list(range(len(configs)))
    full_m = [data[c]["full"]["mean"] for c in configs]
    full_e = [data[c]["full"]["std"] for c in configs]
    core_m = [data[c]["core"]["mean"] for c in configs]
    core_e = [data[c]["core"]["std"] for c in configs]

    fig, ax = plt.subplots(figsize=(12, 7))
    # Red shaded gap between full (low) and core (high), like Table 1.
    ax.fill_between(x, full_m, core_m, color="red", alpha=0.15,
                    label="I/O Overhead", zorder=1)
    ax.errorbar(x, core_m, yerr=core_e, marker="o", capsize=3,
                color="#1f77b4", label="Core mode", zorder=3)
    ax.errorbar(x, full_m, yerr=full_e, marker="s", capsize=3,
                color="#ff7f0e", label="Full mode", zorder=3)
    ax.set_yscale("log")
    bold_xticklabels(ax, labels, rotation=45, ha="right")
    ax.set_xlabel("Configuration")
    ax.set_ylabel("Throughput (MB/s)")
    ax.set_title(f"Throughput per configuration @ {payload.upper()}"
                 + (f" — {fmt_label}" if fmt_label else ""))
    ax.legend(loc="best", framealpha=0.9)
    savefig(fig, out_dir, f"table2_config_{payload}{suffix}", fmts)


# --------------------------------------------------------------------------
# Table 3 — memory footprint (peak JVM RSS / MongoDB RSS) per device
# --------------------------------------------------------------------------

def _role_for_host(host, register_ip):
    if host == register_ip:
        return "register"
    last = host.rsplit(".", 1)[-1]
    try:
        n = int(last)
        if 101 <= n <= 199:
            return f"nodo{n - 100:02d}"
    except ValueError:
        pass
    return host


def table3(samples, ram_gb, register_ip, out_dir, plot_formats,
           results_dir=None):
    """Memory footprint per device. Combines OS-level sampling (RSS via the
    SSH sampler) with JVM-level introspection (peak heap from the per-combo
    \texttt{gc.log} files, only available if ``results_dir`` is provided)."""
    if not samples:
        print("\n[Table 3] no pi_remote_stats_merged.jsonl samples found — skipped.")
        return

    ram_bytes = ram_gb * 1024 ** 3
    jv = defaultdict(list); mg = defaultdict(list); su = defaultdict(list)
    cpu = defaultdict(list); temp = defaultdict(list); load1 = defaultdict(list)
    net_rx = defaultdict(list); net_tx = defaultdict(list)
    for r in samples:
        h = r.get("host")
        if not h:
            continue
        v = r.get("java_rss_bytes_sum")
        if isinstance(v, (int, float)) and v > 0:
            jv[h].append(float(v))
        v = r.get("mongod_rss_bytes_sum")
        if isinstance(v, (int, float)) and v > 0:
            mg[h].append(float(v))
        mem = r.get("mem_bytes") or {}
        mt, ma = mem.get("MemTotal"), mem.get("MemAvailable")
        if isinstance(mt, (int, float)) and isinstance(ma, (int, float)):
            su[h].append(float(mt - ma))
        v = r.get("java_cpu_percent_sum")
        if isinstance(v, (int, float)) and v >= 0:
            cpu[h].append(float(v))
        v = r.get("cpu_temp_c")
        if isinstance(v, (int, float)) and v > 0:
            temp[h].append(float(v))
        v = r.get("load1")
        if isinstance(v, (int, float)) and v >= 0:
            load1[h].append(float(v))
        v = r.get("net_rx_bytes")
        if isinstance(v, (int, float)) and v >= 0:
            net_rx[h].append(float(v))
        v = r.get("net_tx_bytes")
        if isinstance(v, (int, float)) and v >= 0:
            net_tx[h].append(float(v))

    # Peak JVM heap per role from the gc.log files, when available.
    heap_by_role = (_collect_heap_stats_per_role(results_dir)
                    if results_dir is not None else {})

    hosts = sorted(set(jv) | set(mg) | set(su),
                   key=lambda h: _role_for_host(h, register_ip))
    device_labels = [_role_for_host(h, register_ip) for h in hosts]

    # Collect every metric per device once; we then emit the table either
    # as device-per-row (legacy layout) or as metric-per-row (transposed,
    # taller-than-wide, more friendly to a paper column). We default to
    # the transposed layout because the reviewer-requested set of metrics
    # has grown from 5 to 7 columns and the device-per-row table overflows
    # the page in the Elsevier two-column template.
    plot_data = []
    per_device = []  # list of dicts, one per host, in display order
    for h, label in zip(hosts, device_labels):
        jv_peak = max(jv[h]) if jv[h] else float("nan")
        jv_mean = (sum(jv[h]) / len(jv[h])) if jv[h] else float("nan")
        mg_peak = max(mg[h]) if mg[h] else float("nan")
        sys_peak = max(su[h]) if su[h] else float("nan")
        pct = (sys_peak / ram_bytes * 100.0) if sys_peak == sys_peak else float("nan")
        heap = heap_by_role.get(label, {})
        heap_peak = heap.get("peak_used_mb", float("nan")) or float("nan")
        heap_committed = heap.get("peak_committed_mb", float("nan")) or float("nan")
        # CPU / temperature / load
        cpu_peak = max(cpu[h]) if cpu[h] else float("nan")
        cpu_mean = (sum(cpu[h]) / len(cpu[h])) if cpu[h] else float("nan")
        temp_peak = max(temp[h]) if temp[h] else float("nan")
        temp_mean = (sum(temp[h]) / len(temp[h])) if temp[h] else float("nan")
        load1_peak = max(load1[h]) if load1[h] else float("nan")
        # Network: total bytes transferred during the sweep, computed as
        # max - min of the monotonically-increasing cumulative counter.
        # If the sampler reset (e.g. service restart) the value still
        # gives a sensible lower bound on the actual transfer.
        if net_rx[h]:
            net_rx_total = max(net_rx[h]) - min(net_rx[h])
        else:
            net_rx_total = float("nan")
        if net_tx[h]:
            net_tx_total = max(net_tx[h]) - min(net_tx[h])
        else:
            net_tx_total = float("nan")
        if net_rx_total == net_rx_total and net_tx_total == net_tx_total:
            net_total_gb = (net_rx_total + net_tx_total) / (1024 ** 3)
        else:
            net_total_gb = float("nan")
        per_device.append({
            "label": label,
            "heap_peak_mb": heap_peak,
            "heap_committed_mb": heap_committed,
            "jv_peak": jv_peak, "jv_mean": jv_mean,
            "mg_peak": mg_peak, "sys_peak": sys_peak, "pct": pct,
            "cpu_peak": cpu_peak, "cpu_mean": cpu_mean,
            "temp_peak": temp_peak, "temp_mean": temp_mean,
            "load1_peak": load1_peak,
            "net_total_gb": net_total_gb,
        })
        plot_data.append((label, heap_peak, jv_peak, mg_peak, sys_peak))

    # ----- transposed layout: metrics on rows, devices on columns --------
    # Rows are grouped into four thematic blocks (memory, CPU, temperature,
    # network) separated by a midrule in the LaTeX output so the reader can
    # scan one phenomenon at a time.
    headers = ["Metric"] + device_labels

    def _f(val, fmt="{:.2f}"):
        return fmt.format(val) if val == val else "--"

    # (row label, value-extractor function, group id). Rows sharing the
    # same group id appear contiguously; a midrule is inserted after the
    # last row of every group except the final one.
    metric_specs = [
        # ---- memory ---------------------------------------------------
        ("Heap peak (MB)",
         lambda d: (f"{d['heap_peak_mb']:.2f}"
                    if d["heap_peak_mb"] == d["heap_peak_mb"]
                    and d["heap_peak_mb"] > 0 else "--"), "mem"),
        ("Heap committed (MB)",
         lambda d: (f"{d['heap_committed_mb']:.2f}"
                    if d["heap_committed_mb"] == d["heap_committed_mb"]
                    and d["heap_committed_mb"] > 0 else "--"), "mem"),
        ("JVM RSS peak (MB)",    lambda d: fmb(d["jv_peak"]),    "mem"),
        ("JVM RSS mean (MB)",    lambda d: fmb(d["jv_mean"]),    "mem"),
        ("MongoDB RSS peak (MB)", lambda d: fmb(d["mg_peak"]),    "mem"),
        ("Sys used peak (MB)",   lambda d: fmb(d["sys_peak"]),   "mem"),
        (f"% of {ram_gb:.0f} GB",  lambda d: f1pct(d["pct"]),                "mem"),
        # ---- CPU ------------------------------------------------------
        ("Java CPU peak (%)",      lambda d: _f(d["cpu_peak"],  "{:.1f}"),   "cpu"),
        ("Java CPU mean (%)",      lambda d: _f(d["cpu_mean"],  "{:.1f}"),   "cpu"),
        # ---- temperature ----------------------------------------------
        ("Temp peak (°C)",         lambda d: _f(d["temp_peak"], "{:.1f}"),   "temp"),
        ("Temp mean (°C)",         lambda d: _f(d["temp_mean"], "{:.1f}"),   "temp"),
        # ---- load + network ------------------------------------------
        ("Load1 peak",           lambda d: _f(d["load1_peak"], "{:.2f}"), "load"),
        ("Net traffic total (GB)", lambda d: _f(d["net_total_gb"]),       "load"),
    ]
    grid_rows = [
        [name] + [val_fn(dev) for dev in per_device]
        for name, val_fn, _ in metric_specs
    ]
    # Build group_rules_after: index of the last row of each group (except
    # the very last group, which doesn't need a trailing midrule).
    group_rules: list[int] = []
    for i, (_, _, gid) in enumerate(metric_specs[:-1]):
        if gid != metric_specs[i + 1][2]:
            group_rules.append(i)

    print_grid(f"Table 3 — System utilization on a {ram_gb:.0f} GB device",
               headers, grid_rows)
    print("  NOTE: 'Heap peak/committed' come from the JVM-internal G1 log "
          "(peak working set / peak G1-sized heap). 'JVM RSS' is the OS-level "
          "resident set (heap + metaspace + threads + code cache + GC "
          "structures) sampled via SSH; the gap RSS - heap quantifies "
          "non-heap overhead. 'MongoDB RSS' approximates the WiredTiger "
          "working-set size. 'Java CPU' is per-process CPU% sampled by the "
          "SSH instrumentation; on a 4-core Pi the upper bound is 400%. "
          "'Temp' is the on-die CPU sensor reading; the Pi 4 throttles at "
          "80°C. 'Net traffic total' is the sum of rx and tx bytes "
          "transferred during the sweep, derived from /proc/net/dev.")
    # Build a column spec with one "l" column for the metric label and one
    # right-aligned column per device.
    col_spec = "l " + " ".join(["r"] * len(device_labels))
    tex = latex_table(
        caption=(f"Per-node system utilization on a {ram_gb:.0f}~GB "
                 r"Raspberry Pi~4 during the sweep. Rows enumerate the "
                 r"metrics, grouped into four thematic blocks (memory, CPU, "
                 r"temperature, network/load); columns enumerate the five "
                 r"nodes of the cluster (\texttt{nodo01}--\texttt{nodo04} "
                 r"act as PE-AONT storage and compute nodes, "
                 r"\texttt{register} is the coordinator). "
                 r"\emph{Heap peak} is the maximum used heap observed by the "
                 r"JVM itself, taken from the per-combo \texttt{gc.log} as "
                 r"the largest \texttt{before-collection} value across the "
                 r"sweep; \emph{Heap committed} is the matching maximum of "
                 r"the G1-sized total heap. \emph{JVM RSS} is the OS-level "
                 r"resident set of the \texttt{java} process and exceeds the "
                 r"heap by metaspace, thread stacks, the code cache and "
                 r"G1's internal data structures. \emph{MongoDB RSS} "
                 r"approximates the WiredTiger working set. The "
                 r"\emph{\% of " + f"{ram_gb:.0f}" + r"\,GB} row reports "
                 r"the peak system-used memory as a percentage of the "
                 r"device's physical RAM. \emph{Java CPU} is the per-process "
                 r"CPU percentage, with an upper bound of 400\% on the "
                 r"4-core Pi~4. \emph{Temp} is the on-die CPU sensor "
                 r"reading; the Pi 4 reduces its clock from $1.5$\,GHz to "
                 r"$1.0$\,GHz at $80\,^{\circ}$C. \emph{Load1 peak} is the "
                 r"highest one-minute load average observed during the "
                 r"sweep; values below $4.0$ indicate that the scheduler "
                 r"has spare capacity. \emph{Net traffic total} is the sum "
                 r"of rx and tx bytes transferred during the sweep."),
        label="tab:memory-footprint", col_spec=col_spec,
        headers=headers, rows=grid_rows,
        group_rules_after=group_rules)
    (out_dir / "table3_memory_footprint.tex").write_text(tex)

    if plot_formats:
        _plot_table3(plot_data, ram_gb, out_dir, plot_formats)


def _plot_table3(plot_data, ram_gb, out_dir, fmts):
    plt = setup_mpl()
    if plt is None:
        return
    labels = [d[0] for d in plot_data]
    heap = [(d[1] if d[1] == d[1] else 0.0) for d in plot_data]
    jv = [d[2] / 1024 / 1024 for d in plot_data]
    mg = [d[3] / 1024 / 1024 for d in plot_data]
    # Non-heap overhead = RSS - heap (positive: RSS > heap by metaspace etc).
    non_heap = [max(0.0, jv_i - h_i) for h_i, jv_i in zip(heap, jv)]
    x = list(range(len(labels)))

    fig, ax = plt.subplots(figsize=(11, 7))
    ax.bar(x, heap, color="#1f77b4", label="JVM heap")
    ax.bar(x, non_heap, bottom=heap, color="#aec7e8",
           label="JVM non-heap (metaspace, code cache, ...)")
    ax.bar(x, mg, bottom=[h + n for h, n in zip(heap, non_heap)],
           color="#2ca02c", label="MongoDB RSS")
    ax.axhline(ram_gb * 1024, color="red", ls="--", lw=1.5,
               label=f"{ram_gb:.0f} GB device RAM")
    bold_xticklabels(ax, labels, rotation=20, ha="right")
    ax.set_ylabel("Resident memory (MB)")
    ax.set_title("Peak memory footprint per device\n"
                 "(JVM heap from gc.log, non-heap = RSS - heap, MongoDB RSS)")
    ax.legend(loc="best", framealpha=0.9)
    savefig(fig, out_dir, "table3_memory_footprint", fmts)


# --------------------------------------------------------------------------
# Table 4 — core & full vs full-encryption baselines, at a fixed payload
# --------------------------------------------------------------------------

def _mean_throughput(rows, mode, e, k, payload):
    vals = [throughput(r) for r in rows
            if r["mode"] == mode and r["e"] == e and r["k"] == k
            and r["size_label"] == payload]
    vals = [v for v in vals if v is not None]
    return (sum(vals) / len(vals)) if vals else float("nan")


def _speedup_matrix(rows, target_mode, baseline_mode):
    """Return {(k,e,size): speedup} where speedup = mean throughput of
    target_mode divided by mean throughput of baseline_mode at the same
    (k,e,size). Cells with a missing or zero baseline are omitted."""
    cell = {}
    for (k, e) in combos_in(rows):
        for size in SIZE_ORDER:
            t = _mean_throughput(rows, target_mode, e, k, size)
            b = _mean_throughput(rows, baseline_mode, e, k, size)
            # Guard against NaN / zero. NaN-check via x == x.
            if t == t and b == b and b > 0:
                cell[(k, e, size)] = t / b
    return cell


# Pairs of (target_mode, baseline_mode, short_tag) for the two Table 4
# heatmaps. The short_tag is appended to the file name and used in the
# LaTeX label.
_SPEEDUP_PAIRS = [
    ("core", "full-encryption",       "core"),
    ("full", "full-encryption-full",  "full"),
]


def table4_speedup_heatmap(rows, out_dir, plot_formats,
                           suffix="", fmt_label=""):
    """Two heatmaps showing the PE-AONT speedup over the full-encryption
    baselines as a function of $(k,e)$ configuration and payload size.

    Like other variant-aware tables (T1, T5, T7) this function is invoked
    once per encoding "variant":
      - ``suffix=""`` / ``fmt_label=""`` → the aggregate over BOTH JSON
        and multipart/form-data (the "generic" view of the speedup);
      - ``suffix="_json"`` / ``fmt_label="JSON"`` → only JSON-encoded
        requests;
      - ``suffix="_files"`` / ``fmt_label="multipart/form-data"`` → only
        multipart-encoded requests.

    For each pair (target_mode, baseline_mode) in _SPEEDUP_PAIRS the
    function builds a matrix
        speedup[(k,e), size] = mean_throughput(target_mode) /
                               mean_throughput(baseline_mode)
    and emits one LaTeX matrix table plus one viridis heatmap in the same
    visual style as Tables 8 and 9. The cell with the highest speedup is
    starred and outlined in red.

    Output files (in <out_dir>):
        table4_speedup_heatmap_core{suffix}.{tex,png,pdf}
        table4_speedup_heatmap_full{suffix}.{tex,png,pdf}
    """
    configs = combos_in(rows)
    sizes = list(SIZE_ORDER)
    encoding_blurb = (f" Payload encoding: {fmt_label}." if fmt_label
                      else " Aggregated over both JSON and "
                           "multipart/form-data encodings.")

    for target, baseline, tag in _SPEEDUP_PAIRS:
        cell = _speedup_matrix(rows, target, baseline)
        if not cell:
            print(f"[Table 4 / {tag}{suffix}] no data for "
                  f"{target} / {baseline} — skipped.")
            continue

        # Highest speedup → star annotation.
        best_global = None  # (speedup, k, e, size)
        for (k, e, size), v in cell.items():
            if best_global is None or v > best_global[0]:
                best_global = (v, k, e, size)

        # LaTeX/print layout is the long format the reviewer asked for: one
        # row per (k, e, payload), with both throughputs side-by-side and the
        # speedup in the rightmost column. The Config column is only printed
        # on the first row of each (k, e) group so the table reads cleanly;
        # configurations are separated by a \midrule in LaTeX. The row that
        # contains the largest speedup is bold-emphasised.
        target_label_short = "Core" if target == "core" else "Full"
        baseline_label_short = ("Full-enc." if baseline == "full-encryption"
                                else "Full-enc.-full")
        headers = ["Config", "Payload",
                   f"{target_label_short} (MB/s)",
                   f"{baseline_label_short} (MB/s)", "Speedup"]
        grid_rows = []
        group_rules = []   # row indices after which to insert \midrule
        for cfg_idx, (k, e) in enumerate(configs):
            for size_idx, size in enumerate(sizes):
                t = _mean_throughput(rows, target, e, k, size)
                b = _mean_throughput(rows, baseline, e, k, size)
                v = cell.get((k, e, size))
                cfg_cell = cfg_label(k, e) if size_idx == 0 else ""
                t_cell = f3(t) if t == t else "--"
                b_cell = f3(b) if b == b else "--"
                sp_cell = f"{v:.2f}×" if v is not None else "--"
                # Mark the global-best row by wrapping the speedup cell in
                # \textbf{} and prefixing it with a star.
                if (best_global is not None
                        and (k, e, size) == (best_global[1], best_global[2],
                                             best_global[3])):
                    sp_cell = "★ " + sp_cell
                grid_rows.append([cfg_cell, format_size(size),
                                  t_cell, b_cell, sp_cell])
            if cfg_idx < len(configs) - 1:
                group_rules.append(len(grid_rows) - 1)

        variant_tag = (f" [{fmt_label}]" if fmt_label
                       else " [JSON + multipart aggregated]")
        title = (f"Table 4 — Speedup detail: {target} vs {baseline}"
                 f"{variant_tag}")
        print_grid(title, headers, grid_rows)
        if best_global is not None:
            v, bk, be, bs = best_global
            print(f"  ★ Best speedup: {v:.2f}× at k={bk}, e={be}, "
                  f"payload={format_size(bs)}")

        bg_text = ""
        if best_global is not None:
            v, bk, be, bs = best_global
            bg_text = (f" The row marked with $\\star$ identifies the "
                       f"largest observed speedup, "
                       f"\\textbf{{{v:.2f}$\\times$}} at $k={bk}$, $e={be}$, "
                       f"{format_size(bs)}.")

        col_spec = "l l r r r"
        tex = latex_table(
            caption=(f"PE-AONT speedup over the \\texttt{{{baseline}}} "
                     f"baseline in \\texttt{{{target}}} mode, listed in long "
                     f"form so that both the absolute mean throughputs and "
                     f"their ratio are visible side by side. Each row "
                     f"corresponds to one $(k, e, \\text{{payload}})$ cell; "
                     f"the columns are, from left to right, the configuration, "
                     f"the payload size, the mean server-side throughput of "
                     f"the PE-AONT mode, the mean server-side throughput of "
                     f"the matching full-encryption baseline, and their "
                     f"ratio $\\mathrm{{Thr}}_{{\\texttt{{{target}}}}} / "
                     f"\\mathrm{{Thr}}_{{\\texttt{{{baseline}}}}}$."
                     + encoding_blurb +
                     " Values above $1.0\\times$ indicate that the PE-AONT "
                     "pipeline outperforms the baseline; horizontal rules "
                     "separate the twelve configurations."
                     + bg_text),
            label=f"tab:speedup-heatmap-{tag}{suffix}",
            col_spec=col_spec,
            headers=headers,
            rows=grid_rows,
            group_rules_after=group_rules)
        (out_dir / f"table4_speedup_heatmap_{tag}{suffix}.tex").write_text(tex)

        if plot_formats:
            _plot_speedup_heatmap(cell, configs, sizes, best_global,
                                  target, baseline, tag,
                                  out_dir, plot_formats, suffix, fmt_label)


def _plot_speedup_heatmap(cell, configs, sizes, best_global,
                          target_mode, baseline_mode, tag,
                          out_dir, fmts, suffix="", fmt_label=""):
    """Viridis heatmap in the same style as Tables 8/9, but with speedup
    values (×) in the cells rather than throughput. The best (largest)
    speedup is outlined in red and starred."""
    plt = setup_mpl()
    if plt is None:
        return
    import numpy as np
    from matplotlib.patches import Rectangle

    n_cfg, n_size = len(configs), len(sizes)
    M = np.full((n_cfg, n_size), np.nan)
    for i, (k, e) in enumerate(configs):
        for j, size in enumerate(sizes):
            if (k, e, size) in cell:
                M[i, j] = cell[(k, e, size)]
    masked = np.ma.masked_invalid(M)
    if masked.count() == 0:
        return
    vmin = float(masked.min())
    vmax = float(masked.max())

    fig, ax = plt.subplots(figsize=(13, 9))
    im = ax.imshow(masked, aspect="auto", cmap="viridis", vmin=vmin, vmax=vmax)
    cbar = fig.colorbar(im, ax=ax, pad=0.02)
    cbar.set_label("Speedup (×)", fontweight="bold", fontsize=20)
    cbar.ax.tick_params(labelsize=13)

    # Per-cell annotations, white text on the dark end of the cmap.
    span = (vmax - vmin) or 1.0
    for i in range(n_cfg):
        for j in range(n_size):
            v = M[i, j]
            if v != v:
                continue
            color = "white" if (v - vmin) / span < 0.5 else "black"
            ax.text(j, i, f"{v:.2f}×", ha="center", va="center",
                    fontsize=16, fontweight="bold", color=color)

    # Outline the global-best cell with a red rectangle. The textual "★"
    # marker is intentionally NOT drawn on the figure: the manuscript caption
    # (and the long-form .tex, which keeps the leading "★" in front of the
    # winning cell's textual value) carry the best-cell annotation.
    if best_global is not None:
        v, bk, be, bs = best_global
        bi = configs.index((bk, be))
        bj = sizes.index(bs)
        ax.add_patch(Rectangle((bj - 0.5, bi - 0.5), 1, 1, fill=False,
                               edgecolor="red", lw=3))

    ax.set_xticks(range(n_size))
    ax.set_xticklabels([format_size(s) for s in sizes], rotation=30, ha="right",
                       fontweight="bold", fontsize=19)
    ax.set_yticks(range(n_cfg))
    ax.set_yticklabels([cfg_label(k, e) for (k, e) in configs],
                       fontweight="bold", fontsize=19)
    ax.set_xlabel("Payload size", fontsize=21)
    ax.set_ylabel("Configuration", fontsize=21)
    title = f"Speedup heatmap — {target_mode} / {baseline_mode}"
    if fmt_label:
        title += f"  [{fmt_label}]"
    else:
        title += "  [JSON + multipart aggregated]"
    if best_global is not None:
        v, bk, be, bs = best_global
        title += f"\n(best: k={bk}, e={be}, {format_size(bs)} = {v:.2f}×)"
    ax.set_title(title)
    savefig(fig, out_dir, f"table4_speedup_heatmap_{tag}{suffix}", fmts)


# --------------------------------------------------------------------------
# Reviewer-requested tables (R1, R2, R3)
# --------------------------------------------------------------------------

def phase_val(row, key):
    v = row.get("server_metrics", {}).get(key)
    return float(v) if isinstance(v, (int, float)) else None


# --- Table 5 — AES-128 platform ceiling (reviewer R1) ---------------------

def table5(rows, out_dir, plot_formats, suffix="", fmt_label=""):
    """AES-128-CBC throughput ceiling of the Raspberry Pi 4, measured with the
    aes-baseline mode (pure AES loop through the JVM's JCE provider, no
    fragmentation / AONT / storage / network). The node JVM runs with
    -XX:+UseAES -XX:+UseAESIntrinsics. Note that the Pi 4's Broadcom BCM2711
    SoC implements the Cortex-A72 *without* the optional ARMv8 Crypto
    Extensions (no `aes`/`sha2`/`pmull` flags in /proc/cpuinfo), so the
    HotSpot intrinsic falls back to a JIT-optimised software AES path; the
    numbers reported here therefore characterise the platform's
    SOFTWARE-AES ceiling, not the hardware-AES limit attainable on cores
    that do include the Crypto Extensions. e/k are irrelevant for this
    measurement (the endpoint just encrypts the payload), so all
    configurations are aggregated."""
    headers = ["Payload", "AES Thr (MB/s)", "σ", "Min", "Max", "p99", "p50", "DConv%"]
    grid_rows, series = [], {}
    for size in SIZE_ORDER:
        vals = [throughput(r) for r in rows
                if r["mode"] == "aes-baseline" and r["size_label"] == size]
        vals = [v for v in vals if v is not None]
        s = summarize(vals)
        series[size] = s
        grid_rows.append([size, f3(s["mean"]), f3(s["std"]), f3(s["min"]),
                          f3(s["max"]), f3(s["p99"]), f3(s["p50"]), f1pct(s["conv"])])

    print_grid("Table 5 — AES-128 platform ceiling (aes-baseline, software AES)"
               + (f"  [{fmt_label}]" if fmt_label else ""), headers, grid_rows)
    print("  NOTE: node JVM runs with -XX:+UseAES -XX:+UseAESIntrinsics, but the "
          "Pi 4's BCM2711 SoC omits the optional ARMv8 Crypto Extensions, so the "
          "intrinsic falls back to a JIT-optimised SOFTWARE AES path. This is the "
          "algorithm-free AES ceiling on this platform; any PE-AONT mode below "
          "this line pays additional fragmentation/AONT/transport overhead.")
    tex = latex_table(
        caption=(r"AES-128-CBC throughput ceiling of the Raspberry Pi~4 "
                 r"platform. Measured with the aes-baseline mode (a pure AES "
                 r"loop through the JVM JCE provider, no fragmentation, AONT, "
                 r"storage or network), with the JVM started with "
                 r"\texttt{-XX:+UseAES -XX:+UseAESIntrinsics}. Because the "
                 r"Pi~4's Broadcom BCM2711 SoC implements the Cortex-A72 "
                 r"\emph{without} the optional ARMv8 Crypto Extensions "
                 r"(no \texttt{aes}/\texttt{sha2}/\texttt{pmull} flags in "
                 r"\texttt{/proc/cpuinfo}), the HotSpot intrinsic falls back "
                 r"to a JIT-optimised software AES path; the figures reported "
                 r"here therefore characterise the platform's "
                 r"\emph{software-AES} ceiling, not the hardware-AES limit "
                 r"attainable on ARM cores that do include the Crypto "
                 r"Extensions. This baseline isolates the encryption cost "
                 r"from every PE-AONT-specific overhead.")
                 + (f" Payload encoding: {fmt_label}." if fmt_label else ""),
        label="tab:aes-ceiling" + suffix, col_spec="l rrrrrr r",
        headers=headers, rows=grid_rows)
    (out_dir / f"table5_aes_ceiling{suffix}.tex").write_text(tex)

    if plot_formats:
        _plot_line_vs_size(series, out_dir, f"table5_aes_ceiling{suffix}",
                           "AES-128 throughput ceiling (ARMv8 Crypto Extensions)"
                           + (f" — {fmt_label}" if fmt_label else ""),
                           "#9467bd", "AES-128-CBC (aes-baseline)", plot_formats)


# --- Table 6 — Core-mode cost decomposition (reviewer R2) -----------------

def table6(rows, e, k, out_dir, plot_formats, suffix="", fmt_label=""):
    """Decompose the Core-mode cost into its four phases:
       (a) fragmentation  = phase1_split
       (b) AES encryption = phase2_aes   (only the e selected blocks)
       (c) re-serialization = phase3_assembly (padding + matrix assembly)
       (d) AONT XOR pass  = phase4_aont
    reported as mean ms and % of the core time, per payload size, at a fixed
    (e,k). The AES term is compute-bound on the Crypto Extensions; the AONT
    XOR pass is memory-bound and scales differently."""
    headers = ["Payload", "Frag", "AES", "Re-serialize", "AONT XOR", "Total (ms)"]
    grid_rows, pct_series = [], {}
    PHK = ["phase1_split_ms", "phase2_aes_ms", "phase3_assembly_ms", "phase4_aont_ms"]

    for size in SIZE_ORDER:
        bd = [r for r in rows if r["mode"] == "breakdown"
              and r["e"] == e and r["k"] == k and r["size_label"] == size]
        means = []
        for key in PHK:
            vals = [phase_val(r, key) for r in bd]
            vals = [v for v in vals if v is not None]
            means.append(sum(vals) / len(vals) if vals else float("nan"))
        total = sum(m for m in means if m == m)
        def cell(m):
            if m != m or total <= 0:
                return "--"
            return f"{m:.2f} ({m / total * 100:.1f}%)"
        grid_rows.append([size, cell(means[0]), cell(means[1]),
                          cell(means[2]), cell(means[3]),
                          f"{total:.2f}" if total > 0 else "--"])
        if total > 0:
            pct_series[size] = tuple(
                (m / total * 100 if m == m else 0.0) for m in means)

    print_grid(f"Table 6 — Core-mode cost decomposition (e={e}, k={k})"
               + (f"  [{fmt_label}]" if fmt_label else ""), headers, grid_rows)
    print("  Columns: Frag = split, AES = phase2 (e blocks), Re-serialize = "
          "padding+assembly, AONT XOR = phase4. Cells: mean ms (% of core time).")
    tex = latex_table(
        caption=(f"Core-mode cost decomposition at PE-AONT configuration "
                 f"$e={e}$, $k={k}$. Each cell reports the mean phase time in "
                 f"milliseconds and its share of the core time: fragmentation, "
                 f"AES encryption of the $e$ selected blocks, re-serialization "
                 f"(padding and matrix assembly), and the AONT XOR pass. AES is "
                 f"compute-bound (Crypto Extensions); the AONT XOR pass is "
                 f"memory-bound and scales differently.")
                 + (f" Payload encoding: {fmt_label}." if fmt_label else ""),
        label="tab:core-breakdown" + suffix, col_spec="l rrrr r",
        headers=headers, rows=grid_rows)
    (out_dir / f"table6_core_breakdown{suffix}.tex").write_text(tex)

    if plot_formats:
        _plot_table6(pct_series, e, k, out_dir, plot_formats, suffix, fmt_label)


def _plot_table6(pct_series, e, k, out_dir, fmts, suffix="", fmt_label=""):
    plt = setup_mpl()
    if plt is None:
        return
    sizes = [s for s in SIZE_ORDER if s in pct_series]
    if not sizes:
        return
    x = list(range(len(sizes)))
    frag = [pct_series[s][0] for s in sizes]
    aes = [pct_series[s][1] for s in sizes]
    res = [pct_series[s][2] for s in sizes]
    aont = [pct_series[s][3] for s in sizes]

    fig, ax = plt.subplots(figsize=(12, 7))
    b0 = ax.bar(x, frag, label="Fragmentation", color="#1f77b4")
    bot = list(frag)
    b1 = ax.bar(x, aes, bottom=bot, label="AES encryption", color="#d62728")
    bot = [a + b for a, b in zip(bot, aes)]
    b2 = ax.bar(x, res, bottom=bot, label="Re-serialization", color="#2ca02c")
    bot = [a + b for a, b in zip(bot, res)]
    b3 = ax.bar(x, aont, bottom=bot, label="AONT XOR (memory-bound)", color="#ff7f0e")
    ax.set_ylim(0, 100)
    bold_xticklabels(ax, [format_size(s) for s in sizes], rotation=30, ha="right")
    ax.set_xlabel("Payload size")
    ax.set_ylabel("Share of core time (%)")
    ax.set_title(f"Core-mode cost decomposition  (e={e}, k={k})"
                 + (f" — {fmt_label}" if fmt_label else ""))
    ax.legend(loc="lower center", ncol=2, framealpha=0.9)
    savefig(fig, out_dir, f"table6_core_breakdown{suffix}", fmts)


# --- Table 7 — Core-mode algorithm-only (reviewer R3) ---------------------

def table7(rows, out_dir, plot_formats, suffix="", fmt_label=""):
    """Core-mode throughput computed from the SERVER-SIDE core time
    (coreTimeMs), i.e. fragmentation + AES + AONT only — no MongoDB, no
    peer fan-out, no Wi-Fi. The HTTP trigger RTT is excluded (it lives in
    client_total_ms, not in the server-reported throughput). This is the
    algorithm-only measurement that is apples-to-apples with the
    algorithm-only numbers reported by Kapusta & Memmi (2018).

    Previously the table was emitted for a single, hand-picked $(e, k)$
    cell; now it spans the FULL $(k, e) \\times$ payload-size parameter
    space (12$\\times$9 = 108 cells) so the SOTA comparison is not made on
    a cherry-picked configuration. The LaTeX output is a long-form table
    with full per-cell statistics; the plot is a viridis heatmap in the
    same visual style as Tables 8 and 9."""
    cell = {}
    for (k, e) in combos_in(rows):
        for size in SIZE_ORDER:
            vals = [throughput(r) for r in rows
                    if r["mode"] == "core" and r["k"] == k and r["e"] == e
                    and r["size_label"] == size]
            vals = [v for v in vals if v is not None]
            if vals:
                cell[(k, e, size)] = summarize(vals)

    if not cell:
        print(f"[Table 7{suffix}] no core-mode data; skipped.")
        return

    # Star annotation: best (highest mean) algorithm-only throughput.
    best_global = None  # (mean, k, e, size)
    for (k, e, size), s in cell.items():
        if best_global is None or s["mean"] > best_global[0]:
            best_global = (s["mean"], k, e, size)

    configs = combos_in(rows)
    sizes = list(SIZE_ORDER)
    encoding_blurb = (f" Payload encoding: {fmt_label}." if fmt_label
                      else " Aggregated over both JSON and "
                           "multipart/form-data encodings.")

    # ----- Long-form .tex + plain-text grid (108 rows) -------------------
    headers = ["Config", "Payload", "Algo-only Thr (MB/s)",
               "σ", "p99", "DConv%"]
    grid_rows, group_rules = [], []
    for cfg_idx, (k, e) in enumerate(configs):
        for size_idx, size in enumerate(sizes):
            s = cell.get((k, e, size))
            cfg_cell = cfg_label(k, e) if size_idx == 0 else ""
            if s is None:
                grid_rows.append([cfg_cell, format_size(size),
                                  "--", "--", "--", "--"])
                continue
            thr_cell = f3(s["mean"])
            # ★ mark the global-best cell
            if (best_global is not None
                    and (k, e, size) == (best_global[1], best_global[2],
                                         best_global[3])):
                thr_cell = "★ " + thr_cell
            grid_rows.append([
                cfg_cell, format_size(size), thr_cell,
                f3(s["std"]), f3(s["p99"]), f1pct(s["conv"]),
            ])
        if cfg_idx < len(configs) - 1:
            group_rules.append(len(grid_rows) - 1)

    variant_tag = (f" [{fmt_label}]" if fmt_label
                   else " [JSON + multipart aggregated]")
    print_grid(f"Table 7 — Core-mode algorithm-only, network-free, full"
               f" $(k,e) \\times$ payload sweep{variant_tag}",
               headers, grid_rows)
    print("  NOTE: throughput from server-side coreTimeMs (algorithm only). "
          "Compare to Kapusta & Memmi (2018).")
    if best_global is not None:
        m, bk, be, bs = best_global
        print(f"  ★ Best algorithm-only throughput: {m:.2f} MB/s at "
              f"k={bk}, e={be}, payload={format_size(bs)}")

    bg_text = ""
    if best_global is not None:
        m, bk, be, bs = best_global
        bg_text = (f" The row marked with $\\star$ identifies the best "
                   f"algorithm-only throughput in the sweep, "
                   f"$\\mathbf{{{m:.2f}}}$\\,MB/s at "
                   f"$k={bk}$, $e={be}$, {format_size(bs)}.")

    tex = latex_table(
        caption=(r"Core-mode throughput, network-free and algorithm-only, "
                 r"covering the full sweep parameter space ($12$ "
                 r"configurations $\times$ $9$ payload sizes). Each row is one "
                 r"$(k,e,\text{payload})$ cell; the throughput column is "
                 r"derived from the server-side \texttt{coreTimeMs} reported "
                 r"by every benchmark invocation, so it excludes MongoDB "
                 r"persistence, peer fan-out and the Wi-Fi/HTTP trigger RTT. "
                 r"This is the apples-to-apples figure to compare against the "
                 r"algorithm-only numbers reported by Kapusta \& "
                 r"Memmi~(2018), now without restriction to any single "
                 r"$(k, e)$ choice."
                 + encoding_blurb +
                 r" \emph{Algo-only Thr} is the sample mean throughput, "
                 r"$\sigma$ the Bessel-corrected sample standard deviation, "
                 r"\emph{p99} the 99th-percentile, and \emph{DConv\%} the "
                 r"relative drift between the first and second halves of the "
                 r"iteration sequence (values close to zero indicate that "
                 r"the cell has reached steady state)."
                 + bg_text),
        label="tab:core-algoonly" + suffix,
        col_spec="l l r r r r",
        headers=headers, rows=grid_rows,
        group_rules_after=group_rules)
    (out_dir / f"table7_core_algoonly{suffix}.tex").write_text(tex)

    if plot_formats:
        _plot_t7_heatmap(cell, configs, sizes, best_global,
                         out_dir, plot_formats, suffix, fmt_label)


def _plot_t7_heatmap(cell, configs, sizes, best_global,
                     out_dir, fmts, suffix, fmt_label):
    """Viridis heatmap of algorithm-only core throughput, same visual
    style as the T8/T9 best-throughput heatmaps."""
    plt = setup_mpl()
    if plt is None:
        return
    import numpy as np
    from matplotlib.patches import Rectangle

    n_cfg, n_size = len(configs), len(sizes)
    M = np.full((n_cfg, n_size), np.nan)
    for i, (k, e) in enumerate(configs):
        for j, size in enumerate(sizes):
            if (k, e, size) in cell:
                M[i, j] = cell[(k, e, size)]["mean"]
    masked = np.ma.masked_invalid(M)
    if masked.count() == 0:
        return
    vmin = float(masked.min())
    vmax = float(masked.max())

    fig, ax = plt.subplots(figsize=(13, 9))
    im = ax.imshow(masked, aspect="auto", cmap="viridis",
                   vmin=vmin, vmax=vmax)
    cbar = fig.colorbar(im, ax=ax, pad=0.02)
    cbar.set_label("Algorithm-only throughput (MB/s)",
                   fontweight="bold", fontsize=20)
    cbar.ax.tick_params(labelsize=13)

    span = (vmax - vmin) or 1.0
    for i in range(n_cfg):
        for j in range(n_size):
            v = M[i, j]
            if v != v:
                continue
            color = "white" if (v - vmin) / span < 0.5 else "black"
            ax.text(j, i, f"{v:.2f}", ha="center", va="center",
                    fontsize=16, fontweight="bold", color=color)

    # Outline the global-best cell with a red rectangle (no in-figure "★":
    # see the matching comment in _plot_speedup_heatmap).
    if best_global is not None:
        m, bk, be, bs = best_global
        bi = configs.index((bk, be))
        bj = sizes.index(bs)
        ax.add_patch(Rectangle((bj - 0.5, bi - 0.5), 1, 1, fill=False,
                               edgecolor="red", lw=3))

    ax.set_xticks(range(n_size))
    ax.set_xticklabels([format_size(s) for s in sizes], rotation=30, ha="right",
                       fontweight="bold", fontsize=19)
    ax.set_yticks(range(n_cfg))
    ax.set_yticklabels([cfg_label(k, e) for (k, e) in configs],
                       fontweight="bold", fontsize=19)
    ax.set_xlabel("Payload size", fontsize=21)
    ax.set_ylabel("Configuration", fontsize=21)
    title = "Algorithm-only core throughput (network-free)"
    if fmt_label:
        title += f"  [{fmt_label}]"
    else:
        title += "  [JSON + multipart aggregated]"
    if best_global is not None:
        m, bk, be, bs = best_global
        title += (f"\n(best: k={bk}, e={be}, {format_size(bs)} = {m:.2f} MB/s)")
    ax.set_title(title)
    savefig(fig, out_dir, f"table7_core_algoonly{suffix}", fmts)


# --------------------------------------------------------------------------
# Tables 8 & 9 — best (k, e, payload) combination per mode + 3D plot
# --------------------------------------------------------------------------

def table_best(rows, mode, table_num, out_dir, plot_formats, suffix="", fmt_label=""):
    """Identify, for a given mode (core or full), the (k, e) configuration that
    maximises throughput at each payload size, plus the single best
    (k, e, payload) combination overall. A 3D scatter (k, e, payload) coloured
    by throughput makes the optimum visually obvious."""
    # cell[(k,e,size)] = mean throughput
    cell = {}
    for (k, e) in combos_in(rows):
        for size in SIZE_ORDER:
            vals = [throughput(r) for r in rows
                    if r["mode"] == mode and r["k"] == k and r["e"] == e
                    and r["size_label"] == size]
            vals = [v for v in vals if v is not None]
            if vals:
                cell[(k, e, size)] = sum(vals) / len(vals)

    if not cell:
        print(f"\n[Table {table_num}] no '{mode}' rows — skipped.")
        return

    headers = ["Payload", "Best (k,e)", "Thr (MB/s)", "Runner-up (k,e)", "Runner-up Thr"]
    grid_rows = []
    best_global = None  # (thr, k, e, size)
    for size in SIZE_ORDER:
        ranked = sorted(((cell[(k, e, size)], k, e)
                         for (k, e) in combos_in(rows) if (k, e, size) in cell),
                        reverse=True)
        if not ranked:
            continue
        bt, bk, be = ranked[0]
        if best_global is None or bt > best_global[0]:
            best_global = (bt, bk, be, size)
        if len(ranked) > 1:
            rt, rk, re_ = ranked[1]
            runner = (f"k={rk}; e={re_}", f3(rt))
        else:
            runner = ("--", "--")
        grid_rows.append([size, f"k={bk}; e={be}", f3(bt), runner[0], runner[1]])

    # Mark the global-best row with a star in the Payload column.
    if best_global is not None:
        _, _, _, best_size = best_global
        for row in grid_rows:
            if row[0] == best_size:
                row[0] = "★ " + row[0]

    title = (f"Table {table_num} — Best (k,e) per payload — mode={mode}"
             + (f"  [{fmt_label}]" if fmt_label else ""))
    print_grid(title, headers, grid_rows)
    if best_global is not None:
        bt, bk, be, bs = best_global
        print(f"  ★ BEST GLOBAL ({mode}): payload={format_size(bs)}, k={bk}, e={be}, "
              f"throughput={bt:.2f} MB/s")

    bg_str = ""
    if best_global is not None:
        bt, bk, be, bs = best_global
        bg_str = (f" The overall optimum (\\textbf{{starred}}) is "
                  f"$k={bk}$, $e={be}$ at {format_size(bs)} "
                  f"(\\textbf{{{bt:.2f}}}~MB/s).")
    tex = latex_table(
        caption=(f"Best PE-AONT configuration $(k,e)$ by throughput at each "
                 f"payload size, {mode} mode. For every payload the table lists "
                 f"the top configuration and the runner-up.{bg_str}")
                 + (f" Payload encoding: {fmt_label}." if fmt_label else ""),
        label=f"tab:best-{mode}" + suffix, col_spec="l l r l r",
        headers=headers, rows=grid_rows)
    (out_dir / f"table{table_num}_best_{mode}{suffix}.tex").write_text(tex)

    if plot_formats:
        _plot_heatmap_best(rows, cell, mode, best_global, table_num,
                           out_dir, plot_formats, suffix, fmt_label)


def _plot_heatmap_best(rows, cell, mode, best_global, table_num, out_dir, fmts,
                       suffix="", fmt_label=""):
    """Heatmap of throughput over the full parameter space: rows = (k,e)
    configurations, columns = payload sizes, colour = throughput (linear
    scale). The hottest cell (global optimum) is outlined in red."""
    plt = setup_mpl()
    if plt is None:
        return
    import numpy as np
    from matplotlib.patches import Rectangle

    configs = combos_in(rows)              # rows of the heatmap
    sizes = list(SIZE_ORDER)               # columns
    n_cfg, n_size = len(configs), len(sizes)
    M = np.full((n_cfg, n_size), np.nan)
    for i, (k, e) in enumerate(configs):
        for j, size in enumerate(sizes):
            if (k, e, size) in cell:
                M[i, j] = cell[(k, e, size)]
    masked = np.ma.masked_invalid(M)
    if masked.count() == 0:
        return
    vmin = float(masked.min())
    vmax = float(masked.max())

    fig, ax = plt.subplots(figsize=(13, 9))
    im = ax.imshow(masked, aspect="auto", cmap="viridis", vmin=vmin, vmax=vmax)
    cbar = fig.colorbar(im, ax=ax, pad=0.02)
    cbar.set_label("Throughput (MB/s)", fontweight="bold", fontsize=20)
    cbar.ax.tick_params(labelsize=13)

    # Annotate every cell with its value, in bold; white text on the dark end.
    span = (vmax - vmin) or 1.0
    for i in range(n_cfg):
        for j in range(n_size):
            v = M[i, j]
            if v != v:
                continue
            color = "white" if (v - vmin) / span < 0.5 else "black"
            ax.text(j, i, f"{v:.2f}", ha="center", va="center",
                    fontsize=16, fontweight="bold", color=color)

    # Outline the global-best cell with a red rectangle (no in-figure "★":
    # see the matching comment in _plot_speedup_heatmap).
    if best_global is not None:
        bt, bk, be, bs = best_global
        bi = configs.index((bk, be))
        bj = sizes.index(bs)
        ax.add_patch(Rectangle((bj - 0.5, bi - 0.5), 1, 1, fill=False,
                               edgecolor="red", lw=3))

    ax.set_xticks(range(n_size))
    ax.set_xticklabels([format_size(s) for s in sizes], rotation=30, ha="right",
                       fontweight="bold", fontsize=19)
    ax.set_yticks(range(n_cfg))
    ax.set_yticklabels([cfg_label(k, e) for (k, e) in configs],
                       fontweight="bold", fontsize=19)
    ax.set_xlabel("Payload size", fontsize=21)
    ax.set_ylabel("Configuration", fontsize=21)
    title = f"Throughput heatmap — {mode} mode"
    if fmt_label:
        title += f" [{fmt_label}]"
    if best_global is not None:
        bt, bk, be, bs = best_global
        title += f"  (best: k={bk}, e={be}, {format_size(bs)} = {bt:.2f} MB/s)"
    ax.set_title(title)
    savefig(fig, out_dir, f"table{table_num}_best_{mode}{suffix}", fmts)


# --------------------------------------------------------------------------
# Table 10 — tail latency (p50/p95/p99/p99.9/max) per (mode, payload)
# --------------------------------------------------------------------------
#
# Data source: bench_merged.jsonl, field ``client_total_ms`` for the
# end-to-end (Mac→Pi HTTP round-trip + server work) latency, aggregated
# over every (e,k) combo at each (mode, payload size). For mode=full we
# also report the server-side ``processingTimeMs`` p99 so the reader can
# tell whether tail latency is dominated by the network or by the server.
# 64,800 data points total (warmup rows excluded).
#
# Reviewer R10: "what's the worst-case latency under load?"

def _percentiles(sorted_vals: list[float], pcts: list[float]) -> dict[float, float]:
    return {p: _percentile(sorted_vals, p) for p in pcts}


def table10_tail_latency(rows, out_dir, plot_formats, suffix="", fmt_label=""):
    headers = ["Mode - Payload", "n", "p50 (ms)", "p95 (ms)", "p99 (ms)",
               "p99.9 (ms)", "max (ms)", "server p99 (ms)"]
    sizes = list(SIZE_ORDER)
    modes_order = ["core", "full", "breakdown",
                   "full-encryption", "full-encryption-full", "aes-baseline"]
    PCTS = [50.0, 95.0, 99.0, 99.9]

    grid_rows, group_rules, plot_series = [], [], {}
    last_mode = None
    for mode in modes_order:
        mode_rows = [r for r in rows if r["mode"] == mode]
        if not mode_rows:
            continue
        plot_series[mode] = {}
        for size in sizes:
            client = sorted(float(r["client_total_ms"])
                            for r in mode_rows if r["size_label"] == size
                            and isinstance(r.get("client_total_ms"), (int, float)))
            if not client:
                continue
            pct = _percentiles(client, PCTS)
            # Server-side processingTimeMs is only emitted by mode=full
            # (and by full-encryption-full which is the matching baseline);
            # for the other modes the server reports coreTimeMs/totalTimeMs
            # in fractions of a millisecond, dominated by JIT noise — we
            # show "--" rather than a misleading server p99.
            srv_p99 = float("nan")
            if mode in ("full", "full-encryption-full"):
                srv = sorted(float((r.get("server_metrics") or {})
                                   .get("processingTimeMs", float("nan")))
                             for r in mode_rows if r["size_label"] == size)
                srv = [v for v in srv if v == v]   # drop NaN
                if srv:
                    srv_p99 = _percentile(srv, 99.0)
            grid_rows.append([
                f"{format_mode(mode)} - {format_size(size)}", str(len(client)),
                f3(pct[50.0]), f3(pct[95.0]), f3(pct[99.0]), f3(pct[99.9]),
                f3(client[-1]), f3(srv_p99),
            ])
            plot_series[mode][size] = {"p50": pct[50.0], "p99": pct[99.0],
                                       "p999": pct[99.9], "max": client[-1]}
        if last_mode is not None:
            group_rules.append(len(grid_rows) - len(plot_series[mode]) - 1)
        last_mode = mode

    print_grid("Table 10 — Tail latency per (mode, payload size)"
               + (f"  [{fmt_label}]" if fmt_label else ""), headers, grid_rows)
    tex = latex_table(
        caption=(r"End-to-end (client-side) latency tail per processing mode and "
                 r"payload size, aggregated over all PE-AONT $(e,k)$ configurations. "
                 r"\texttt{client\_total\_ms} is the wall-clock time from POST start "
                 r"to response on the Mac driver; \emph{server p99} is the JVM-side "
                 r"\texttt{processingTimeMs} 99th percentile, reported only for the "
                 r"two full-pipeline modes (\texttt{full}, \texttt{full-encryption-full}). "
                 r"The gap between client p99 and server p99 quantifies network "
                 r"jitter on the dedicated Wi-Fi link.")
                + (f" Payload encoding: {fmt_label}." if fmt_label else ""),
        label="tab:tail-latency" + suffix,
        col_spec="l r rrrrr r",
        headers=headers, rows=grid_rows,
        group_rules_after=group_rules)
    (out_dir / f"table10_tail_latency{suffix}.tex").write_text(tex)

    if plot_formats:
        _plot_table10(plot_series, sizes, out_dir, plot_formats, suffix, fmt_label)


def _plot_table10(series, sizes, out_dir, fmts, suffix="", fmt_label=""):
    plt = setup_mpl()
    if plt is None:
        return
    # Focus the plot on the two end-to-end modes the paper actually compares;
    # the breakdown/full-encryption variants would crowd the figure.
    focus = [m for m in ("core", "full") if m in series]
    if not focus:
        return
    fig, ax = plt.subplots(figsize=(11, 6.5))
    x = list(range(len(sizes)))
    colors = {"core": "tab:blue", "full": "tab:red"}
    for mode in focus:
        p50 = [series[mode].get(s, {}).get("p50", float("nan")) for s in sizes]
        p99 = [series[mode].get(s, {}).get("p99", float("nan")) for s in sizes]
        ax.plot(x, p50, "o--", color=colors[mode], alpha=0.7,
                label=f"{format_mode(mode)} p50")
        ax.plot(x, p99, "s-", color=colors[mode], linewidth=2,
                label=f"{format_mode(mode)} p99")
    ax.set_yscale("log")
    bold_xticklabels(ax, [format_size(s) for s in sizes], rotation=30, ha="right")
    ax.set_xlabel("Payload size")
    ax.set_ylabel("Latency (ms, log scale)")
    title = "Table 10 — Tail latency p50/p99 vs payload"
    if fmt_label:
        title += f"  [{fmt_label}]"
    ax.set_title(title)
    ax.legend(loc="best", framealpha=0.9)
    ax.grid(True, alpha=0.3, which="both")
    savefig(fig, out_dir, f"table10_tail_latency{suffix}", fmts)


# --------------------------------------------------------------------------
# Table 10 (compact) — figure-friendly tail latency for core & full
# --------------------------------------------------------------------------
#
# Restricted to the two PE-AONT pipelines compared in the paper, with only
# the three statistics that matter for an IoT discussion (median, p99,
# max). The companion plot is the existing core/full p50-p99 line plot
# extended with a max curve, providing a single visual answer to the
# "mean throughput hides p95/p99 latency" reviewer comment.

def table10_tail_latency_compact(rows, out_dir, plot_formats,
                                 suffix="", fmt_label=""):
    """Compact tail-latency table: core+full, columns p50/p99/max."""
    modes = ["core", "full"]
    sizes = list(SIZE_ORDER)
    encoding_blurb = (f" Payload encoding: {fmt_label}." if fmt_label
                      else " Aggregated over both JSON and "
                           "multipart/form-data encodings.")

    headers = ["Mode", "Payload", "p50 (ms)", "p99 (ms)", "max (ms)"]
    grid_rows, group_rules = [], []
    plot_series: dict[str, dict[str, dict[str, float]]] = {}

    for m_idx, mode in enumerate(modes):
        mode_rows = [r for r in rows if r["mode"] == mode]
        if not mode_rows:
            continue
        plot_series[mode] = {}
        for size_idx, size in enumerate(sizes):
            client = sorted(float(r["client_total_ms"])
                            for r in mode_rows if r["size_label"] == size
                            and isinstance(r.get("client_total_ms"),
                                           (int, float)))
            cell = mode if size_idx == 0 else ""
            if not client:
                grid_rows.append([cell, format_size(size), "--", "--", "--"])
                continue
            p50 = _percentile(client, 50.0)
            p99 = _percentile(client, 99.0)
            mx = client[-1]
            grid_rows.append([cell, format_size(size),
                              f3(p50), f3(p99), f3(mx)])
            plot_series[mode][size] = {"p50": p50, "p99": p99, "max": mx}
        if m_idx < len(modes) - 1:
            group_rules.append(len(grid_rows) - 1)

    print_grid("Table 10 (compact) — Tail latency for core and full"
               + (f"  [{fmt_label}]" if fmt_label else ""),
               headers, grid_rows)

    tex = latex_table(
        caption=(r"Client-side tail latency for the two PE-AONT pipelines "
                 r"compared in this paper, in a compact form intended for "
                 r"figure-style inclusion. Each cell reports the $50^{\text{th}}$, "
                 r"$99^{\text{th}}$ and maximum percentile of "
                 r"\texttt{client\_total\_ms} --- the wall-clock time from "
                 r"POST start on the Mac driver to the response on the same "
                 r"machine --- aggregated over the twelve $(k,e)$ "
                 r"configurations of the sweep."
                 + encoding_blurb +
                 r" Mean throughput hides this dispersion: at "
                 r"$(\texttt{full},\,10\,\text{MB})$, for instance, "
                 r"$1\%$ of the requests are slower than the $p_{99}$ "
                 r"reported here, with the maximum observed sample reaching "
                 r"the \emph{max} column --- which can be one or two orders "
                 r"of magnitude above the median for the largest payloads "
                 r"on the 4\,GB ARM device. The full per-mode breakdown "
                 r"(\texttt{breakdown}, \texttt{full-encryption}, "
                 r"\texttt{full-encryption-full}, \texttt{aes-baseline}) and "
                 r"the additional $p_{95}$, $p_{99.9}$ and server-side "
                 r"$p_{99}$ columns are in Table~\ref{tab:tail-latency}."),
        label="tab:tail-latency-compact" + suffix,
        col_spec="l l r r r",
        headers=headers, rows=grid_rows,
        group_rules_after=group_rules)
    (out_dir / f"table10_tail_latency_compact{suffix}.tex").write_text(tex)

    if plot_formats:
        _plot_table10_compact(plot_series, sizes, out_dir, plot_formats,
                              suffix, fmt_label)


def _plot_table10_compact(series, sizes, out_dir, fmts, suffix, fmt_label):
    """Line plot of p50 / p99 / max for core and full, on a log y-axis."""
    plt = setup_mpl()
    if plt is None:
        return
    focus = [m for m in ("core", "full") if m in series]
    if not focus:
        return
    fig, ax = plt.subplots(figsize=(11, 6.5))
    x = list(range(len(sizes)))
    colors = {"core": "tab:blue", "full": "tab:red"}
    for mode in focus:
        p50 = [series[mode].get(s, {}).get("p50", float("nan")) for s in sizes]
        p99 = [series[mode].get(s, {}).get("p99", float("nan")) for s in sizes]
        mx = [series[mode].get(s, {}).get("max", float("nan")) for s in sizes]
        ax.plot(x, p50, "o:", color=colors[mode], alpha=0.6,
                label=f"{format_mode(mode)} p50")
        ax.plot(x, p99, "s-", color=colors[mode], linewidth=2,
                label=f"{format_mode(mode)} p99")
        ax.plot(x, mx, "^--", color=colors[mode], alpha=0.85,
                label=f"{format_mode(mode)} max")
    ax.set_yscale("log")
    bold_xticklabels(ax, [format_size(s) for s in sizes], rotation=30, ha="right")
    ax.set_xlabel("Payload size", fontsize=19)
    ax.set_ylabel("Client latency (ms, log scale)", fontsize=19)
    title = "Tail latency for core and full pipelines"
    if fmt_label:
        title += f"  [{fmt_label}]"
    else:
        title += "  [JSON + multipart aggregated]"
    ax.set_title(title, fontweight="bold")
    ax.legend(loc="best", framealpha=0.9, ncol=2)
    ax.grid(True, alpha=0.3, which="both")
    savefig(fig, out_dir, f"table10_tail_latency_compact{suffix}", fmts)


# --------------------------------------------------------------------------
# Table 11 — GC behavior per Pi role
# --------------------------------------------------------------------------
#
# Data source: the per-combo gc.log files written by the JVM flag
#   -Xlog:gc*,safepoint:file=/home/pi/peaont/gc.log:time,uptime,level,tags
# in the systemd unit, then rsynced into <results_dir>/e?_k?_f?/per_node/
# by pi-collect.sh. There are 12 combos × 5 Pis = up to 60 log files.
# Each file covers one combo (the systemd service is restarted by
# pi-deploy.sh before each combo, which truncates the gc.log).
#
# We parse the "summary" line emitted by G1 for every GC pause:
#   [<ts>][<uptime>][info][gc            ] GC(N) Pause Young (Normal) \
#        (G1 Evacuation Pause) 13M->2M(60M) 9,872ms
# Locale: the Pis run with an Italian locale, so the duration uses a
# comma decimal separator ("9,872ms" = 9.872 ms). We accept both.
#
# Reviewer R3: "quantify JIT warmup and GC pauses".

_GC_SUMMARY_RE = re.compile(
    r"\[(?P<iso>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+[+-]\d{4})\]"
    r"\[[^\]]+\]"
    r"\[info\]\[gc\s*\]\s+GC\(\d+\)\s+"
    r"Pause\s+(?P<kind>\w+)(?:\s+\((?P<sub>\w+)\))?"
    r"\s+\([^)]+\)"             # cause, e.g. "(G1 Evacuation Pause)"
    r"\s+(?P<heap>\S+)\s+"      # heap delta, e.g. "13M->2M(60M)"
    r"(?P<dur>\d+[.,]\d+)ms"
)

# Heap-delta tokens use a single-letter suffix (K, M, G); parse them once.
_HEAP_TOKEN_RE = re.compile(r"^(\d+(?:[.,]\d+)?)([KMGkmg])?$")
_HEAP_DELTA_RE = re.compile(
    r"^(?P<before>\d+(?:[.,]\d+)?[KMGkmg]?)"
    r"->(?P<after>\d+(?:[.,]\d+)?[KMGkmg]?)"
    r"\((?P<total>\d+(?:[.,]\d+)?[KMGkmg]?)\)$"
)
_HEAP_SCALE = {"K": 1024.0, "M": 1024.0 ** 2, "G": 1024.0 ** 3, "": 1.0}


def _parse_heap_size_token(token: str) -> float | None:
    """Parse a single heap token like '13M', '1024K', '0.5G' into bytes."""
    if token is None:
        return None
    m = _HEAP_TOKEN_RE.match(token)
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", "."))
    except ValueError:
        return None
    suffix = (m.group(2) or "").upper()
    return val * _HEAP_SCALE.get(suffix, 1.0)


def _parse_heap_delta(s: str) -> tuple[float, float, float] | None:
    """Parse the heap-delta token of a G1 pause line (e.g. '13M->2M(60M)')
    into (heap_before, heap_after, heap_total) in bytes."""
    m = _HEAP_DELTA_RE.match(s)
    if not m:
        return None
    before = _parse_heap_size_token(m.group("before"))
    after = _parse_heap_size_token(m.group("after"))
    total = _parse_heap_size_token(m.group("total"))
    if before is None or after is None or total is None:
        return None
    return (before, after, total)


def _iso_to_ns(iso_str: str) -> int | None:
    """Parse an ISO timestamp with timezone offset ('+0200' form) and
    return ns since epoch. Returns None on failure."""
    from datetime import datetime
    try:
        dt = datetime.strptime(iso_str, "%Y-%m-%dT%H:%M:%S.%f%z")
        return int(dt.timestamp() * 1e9)
    except (ValueError, TypeError):
        return None


def _parse_gc_log(path: Path) -> list[dict[str, Any]]:
    """Return a list of {ts_ns, kind, subtype, duration_ms} for every G1
    pause line in the file. Tolerates Italian decimal commas. ts_ns is the
    wall-clock timestamp of the pause in nanoseconds since epoch (None if
    parsing fails)."""
    events: list[dict[str, Any]] = []
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return events
    for line in text.splitlines():
        m = _GC_SUMMARY_RE.search(line)
        if not m:
            continue
        dur = float(m.group("dur").replace(",", "."))
        events.append({
            "ts_ns": _iso_to_ns(m.group("iso")),
            "kind": m.group("kind"),
            "subtype": m.group("sub") or "",
            "duration_ms": dur,
        })
    return events


def _bench_size_windows(combo_dir: Path) -> dict[str, list[tuple[int, int]]]:
    """Return {size_label: [(t_start_ns, t_end_ns), ...]} from the combo's
    bench_*.jsonl. Each interval is a MAXIMAL contiguous block of
    iterations at that size (bench.py emits iterations in
    mode->format->size->iter order, so size blocks are contiguous in
    time). Warmup rows are excluded.

    The end of an interval is conservatively pushed past the last
    iteration's client_total_ms so that a GC event triggered by an
    iteration's allocation but observed slightly later still falls inside
    the window of that size."""
    bench_files = sorted(combo_dir.glob("bench_*.jsonl"))
    if not bench_files:
        return {}
    rows = []
    for line in bench_files[0].read_text().splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if r.get("warmup"):
            continue
        if r.get("timestamp_ns") is None:
            continue
        if not isinstance(r.get("client_total_ms"), (int, float)):
            continue
        rows.append(r)
    rows.sort(key=lambda x: x["timestamp_ns"])

    windows: dict[str, list[tuple[int, int]]] = defaultdict(list)
    current_size = None
    current_start = None
    current_end = None
    for r in rows:
        size = r["size_label"]
        t_start = int(r["timestamp_ns"])
        t_end = t_start + int(r["client_total_ms"] * 1e6)
        if size != current_size:
            if current_size is not None:
                windows[current_size].append((current_start, current_end))
            current_size = size
            current_start = t_start
            current_end = t_end
        else:
            if t_end > current_end:
                current_end = t_end
    if current_size is not None:
        windows[current_size].append((current_start, current_end))
    return windows


def _bucket_gc_event_by_size(ts_ns: int,
                              windows: dict[str, list[tuple[int, int]]]
                              ) -> str | None:
    """Return the size_label whose window contains ``ts_ns`` (None if no
    window matches). Windows are small lists so a linear scan is fine."""
    if ts_ns is None:
        return None
    for size, intervals in windows.items():
        for (t_start, t_end) in intervals:
            if t_start <= ts_ns <= t_end:
                return size
    return None


def _extract_heap_stats_from_gc_log(path: Path) -> dict[str, float]:
    """Scan a single gc.log file and return peak heap metrics in bytes:
       peak_used      = maximum heap_before observed (peak working set)
       peak_committed = maximum heap_total observed (peak G1 sizing)
    Missing or unparseable lines are silently skipped; a file with no
    GC summary lines returns zeros."""
    peak_used = 0.0
    peak_committed = 0.0
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return {"peak_used": 0.0, "peak_committed": 0.0}
    for line in text.splitlines():
        m = _GC_SUMMARY_RE.search(line)
        if not m:
            continue
        heap_str = m.group("heap")
        delta = _parse_heap_delta(heap_str) if heap_str else None
        if delta is None:
            continue
        before, _after, total = delta
        if before > peak_used:
            peak_used = before
        if total > peak_committed:
            peak_committed = total
    return {"peak_used": peak_used, "peak_committed": peak_committed}


def _collect_heap_stats_per_role(results_dir: Path) -> dict[str, dict[str, float]]:
    """Aggregate per-role peak heap stats across every combo. For each
    role, return the maximum across all combos' gc.log files, in MB."""
    role_order = ["nodo01", "nodo02", "nodo03", "nodo04", "register"]
    by_role: dict[str, dict[str, float]] = {r: {"peak_used_mb": 0.0,
                                                "peak_committed_mb": 0.0}
                                            for r in role_order}
    for combo_dir in sorted(results_dir.glob("e*_k*_f*")):
        per_node = combo_dir / "per_node"
        if not per_node.is_dir():
            continue
        for role in role_order:
            gc_path = per_node / f"{role}_gc.log"
            if not gc_path.is_file():
                continue
            stats = _extract_heap_stats_from_gc_log(gc_path)
            used_mb = stats["peak_used"] / (1024 ** 2)
            committed_mb = stats["peak_committed"] / (1024 ** 2)
            if used_mb > by_role[role]["peak_used_mb"]:
                by_role[role]["peak_used_mb"] = used_mb
            if committed_mb > by_role[role]["peak_committed_mb"]:
                by_role[role]["peak_committed_mb"] = committed_mb
    return by_role


def _collect_gc_events_per_role_size(results_dir: Path):
    """Walk the sweep directory and bucket every G1 pause event by (role,
    payload_size). Returns ``(agg, n_matched, n_unmatched)`` where
    ``agg[(role, size)]`` is the list of single-event pause durations in
    milliseconds, pooled across all combos. Shared by every variant of
    Table 11 (long-form per-Pi and compact storage-averaged)."""
    role_order = ["nodo01", "nodo02", "nodo03", "nodo04", "register"]

    agg: dict[tuple[str, str], list[float]] = defaultdict(list)
    n_unmatched = 0
    n_matched = 0
    for combo_dir in sorted(results_dir.glob("e*_k*_f*")):
        windows = _bench_size_windows(combo_dir)
        if not windows:
            continue
        per_node = combo_dir / "per_node"
        if not per_node.is_dir():
            continue
        for role in role_order:
            gc_path = per_node / f"{role}_gc.log"
            if not gc_path.is_file():
                continue
            for ev in _parse_gc_log(gc_path):
                size = _bucket_gc_event_by_size(ev["ts_ns"], windows)
                if size is None:
                    n_unmatched += 1
                    continue
                agg[(role, size)].append(ev["duration_ms"])
                n_matched += 1
    return agg, n_matched, n_unmatched


def table11_gc_behavior(results_dir: Path, out_dir, plot_formats):
    """GC pause activity per (Pi role, payload size), aggregated over all
    twelve combos via timestamp matching between the per-Pi ``gc.log``
    files and the per-combo bench JSONL.

    For every combo we (i) parse the per-combo bench JSONL and identify
    the contiguous time window during which each payload size was being
    processed, (ii) parse each Pi's gc.log for that combo, (iii) bucket
    every G1 pause event into the payload size whose window contains
    its timestamp. Cross-combo aggregation gives one matrix of
    (Pi role) x (payload size) cells.

    This replaces the previous Pi-level aggregation, which lumped pauses
    from every payload together and could not answer the reviewer's
    specific question on GC behaviour at the 10 MB payload size.

    A companion ``table11_gc_behavior_compact()`` emits a 3-row variant
    that averages \texttt{nodo02}..\texttt{nodo04} into a single
    "storage" row, intended for figure-friendly inclusion in the paper."""
    role_order = ["nodo01", "nodo02", "nodo03", "nodo04", "register"]
    sizes = list(SIZE_ORDER)

    agg, n_matched, n_unmatched = _collect_gc_events_per_role_size(results_dir)
    if not agg:
        print("[Table 11] no GC events matched any bench window; skipping. "
              "(Verify gc.log timestamps fall inside iteration windows.)")
        return

    # ----- long-form .tex / plain-text grid: 5 roles x 9 sizes (= 45 rows) ----
    headers = ["Role", "Payload", "# events",
               "Total pause (ms)", "Mean (ms)", "p99 (ms)", "Max (ms)"]
    grid_rows, group_rules = [], []
    role_totals: dict[str, dict[str, float]] = {}
    for role_idx, role in enumerate(role_order):
        if not any((role, s) in agg for s in sizes):
            continue
        role_n = 0
        role_total = 0.0
        role_max = 0.0
        for size_idx, size in enumerate(sizes):
            durs = agg.get((role, size), [])
            role_cell = role if size_idx == 0 else ""
            if not durs:
                grid_rows.append([role_cell, format_size(size),
                                  "0", "0.00", "--", "--", "--"])
                continue
            durs_sorted = sorted(durs)
            total = sum(durs)
            mean = total / len(durs)
            p99 = _percentile(durs_sorted, 99.0)
            max_ = durs_sorted[-1]
            grid_rows.append([
                role_cell, format_size(size),
                str(len(durs)),
                f3(total), f3(mean), f3(p99), f3(max_),
            ])
            role_n += len(durs)
            role_total += total
            role_max = max(role_max, max_)
        role_totals[role] = {"n": role_n, "total": role_total,
                             "max": role_max}
        if role_idx < len(role_order) - 1:
            group_rules.append(len(grid_rows) - 1)

    print_grid("Table 11 — GC behavior per (Pi role, payload size)",
               headers, grid_rows)
    print(f"  Matched {n_matched} GC events into payload windows "
          f"({n_unmatched} fell outside any iteration window, "
          f"e.g. JVM startup / cooldown).")

    tex = latex_table(
        caption=(r"JVM Garbage Collection activity per Raspberry-Pi role "
                 r"and payload size, aggregated over all twelve PE-AONT "
                 r"configurations of the sweep. Each $(\text{role}, "
                 r"\text{payload})$ cell is built by (i) parsing the "
                 r"per-combo \texttt{bench\_*.jsonl} to identify the "
                 r"contiguous time window during which the corresponding "
                 r"payload size was processed in that combo, (ii) parsing "
                 r"the matching node's \texttt{gc.log}, and (iii) "
                 r"bucketing every G1 pause event by timestamp into the "
                 r"window whose interval contains it; the resulting "
                 r"per-(role, payload) event sets are then pooled across "
                 r"the twelve combos. \emph{Total pause} is the cumulative "
                 r"wall-clock time the JVM was stopped for GC during the "
                 r"workload at that payload size; \emph{Mean}, \emph{p99} "
                 r"and \emph{Max} characterise the per-event pause "
                 r"distribution. The \textbf{10\,MB rows} answer the "
                 r"reviewer's specific concern about GC behaviour at the "
                 r"largest payload on a 4\,GB ARM device."),
        label="tab:gc-behavior",
        col_spec="l l r r r r r",
        headers=headers, rows=grid_rows,
        group_rules_after=group_rules)
    (out_dir / "table11_gc_behavior.tex").write_text(tex)

    if plot_formats:
        _plot_table11(agg, role_order, sizes, out_dir, plot_formats)


def _plot_table11(agg, role_order, sizes, out_dir, fmts):
    """Heatmap of total GC pause time per (Pi role x payload size), with
    per-cell annotation of (total ms, # events)."""
    plt = setup_mpl()
    if plt is None:
        return
    import numpy as np

    roles = [r for r in role_order if any((r, s) in agg for s in sizes)]
    if not roles:
        return
    n_role, n_size = len(roles), len(sizes)
    M_total = np.full((n_role, n_size), np.nan)
    M_count = np.zeros((n_role, n_size), dtype=int)
    for i, role in enumerate(roles):
        for j, size in enumerate(sizes):
            durs = agg.get((role, size), [])
            if durs:
                M_total[i, j] = sum(durs)
                M_count[i, j] = len(durs)

    masked = np.ma.masked_invalid(M_total)
    if masked.count() == 0:
        return
    vmin = float(masked.min())
    vmax = float(masked.max())

    fig, ax = plt.subplots(figsize=(13, 6.5))
    im = ax.imshow(masked, aspect="auto", cmap="viridis",
                   vmin=vmin, vmax=vmax)
    cbar = fig.colorbar(im, ax=ax, pad=0.02)
    cbar.set_label("Total GC pause (ms)", fontweight="bold", fontsize=20)
    cbar.ax.tick_params(labelsize=13)

    span = (vmax - vmin) or 1.0
    for i in range(n_role):
        for j in range(n_size):
            v = M_total[i, j]
            count = int(M_count[i, j])
            if count == 0:
                ax.text(j, i, "-", ha="center", va="center",
                        fontsize=15, color="grey")
                continue
            color = "white" if (v - vmin) / span < 0.5 else "black"
            ax.text(j, i, f"{v:.0f}\n({count})", ha="center", va="center",
                    fontsize=15, fontweight="bold", color=color,
                    linespacing=1.1)

    ax.set_xticks(range(n_size))
    ax.set_xticklabels([format_size(s) for s in sizes], rotation=30, ha="right",
                       fontweight="bold", fontsize=19)
    ax.set_yticks(range(n_role))
    ax.set_yticklabels([r.upper() for r in roles],
                       fontweight="bold", fontsize=19)
    ax.set_xlabel("Payload size", fontsize=21)
    ax.set_ylabel("Pi role", fontsize=21)
    ax.set_title("GC pause activity — total ms per (role $\\times$ payload)\n"
                 "annotation: total pause (ms) / # events",
                 fontweight="bold")
    savefig(fig, out_dir, "table11_gc_behavior", fmts)


# --------------------------------------------------------------------------
# Table 11 (compact) — 3-row GC behavior table for figure-style inclusion
# --------------------------------------------------------------------------
#
# Same data as Table 11 but condensed to three rows so the matrix fits
# inside a single column figure of the Elsevier template:
#   * nodo01 (the entry-point node)
#   * storage nodes (avg of nodo02..nodo04)
#   * register
#
# Aggregation for the storage-nodes row:
#   - # events, total pause:  arithmetic mean across nodo02..nodo04 (the
#     "average storage node" view, directly comparable to nodo01)
#   - mean / p99 / max:       pooled over the events of all three nodes
#     (so p99 and max reflect the worst-case observed across the storage
#     fleet, not an average of three per-node estimates)

_STORAGE_ROLES = ("nodo02", "nodo03", "nodo04")


def _compact_storage_stats(agg, size):
    """Compute the 'avg storage node' aggregate for a single payload size."""
    per_node = {r: agg.get((r, size), []) for r in _STORAGE_ROLES}
    pooled = [d for r in _STORAGE_ROLES for d in per_node[r]]
    if not pooled:
        return None
    n_storage = len(_STORAGE_ROLES)
    avg_n = sum(len(per_node[r]) for r in _STORAGE_ROLES) / n_storage
    avg_total = sum(sum(per_node[r]) for r in _STORAGE_ROLES) / n_storage
    pooled_sorted = sorted(pooled)
    return {
        "n_avg": avg_n,
        "total_avg": avg_total,
        "mean_pooled": sum(pooled) / len(pooled),
        "p99_pooled": _percentile(pooled_sorted, 99.0),
        "max_pooled": pooled_sorted[-1],
    }


def table11_gc_behavior_compact(results_dir: Path, out_dir, plot_formats):
    """Compact 3-row variant of Table 11 (nodo01 / storage avg / register)."""
    sizes = list(SIZE_ORDER)
    agg, _, _ = _collect_gc_events_per_role_size(results_dir)
    if not agg:
        print("[Table 11 compact] no GC events matched; skipping.")
        return

    headers = ["Role", "Payload",
               "Total pause (ms)", "Mean (ms)", "Max (ms)"]
    grid_rows, group_rules = [], []

    # ----- nodo01 -----------------------------------------------------
    for size_idx, size in enumerate(sizes):
        durs = agg.get(("nodo01", size), [])
        cell = "nodo01" if size_idx == 0 else ""
        if not durs:
            grid_rows.append([cell, format_size(size), "0.00", "--", "--"])
            continue
        sd = sorted(durs)
        grid_rows.append([
            cell, format_size(size),
            f3(sum(durs)),
            f3(sum(durs) / len(durs)),
            f3(sd[-1]),
        ])
    group_rules.append(len(grid_rows) - 1)

    # ----- storage nodes (avg of nodo02..nodo04) ----------------------
    storage_label = "storage (avg of nodo02-04)"
    for size_idx, size in enumerate(sizes):
        s = _compact_storage_stats(agg, size)
        cell = storage_label if size_idx == 0 else ""
        if s is None:
            grid_rows.append([cell, format_size(size), "0.00", "--", "--"])
            continue
        grid_rows.append([
            cell, format_size(size),
            f3(s["total_avg"]),
            f3(s["mean_pooled"]),
            f3(s["max_pooled"]),
        ])
    group_rules.append(len(grid_rows) - 1)

    # ----- register ---------------------------------------------------
    for size_idx, size in enumerate(sizes):
        durs = agg.get(("register", size), [])
        cell = "register" if size_idx == 0 else ""
        if not durs:
            grid_rows.append([cell, format_size(size), "0.00", "--", "--"])
            continue
        sd = sorted(durs)
        grid_rows.append([
            cell, format_size(size),
            f3(sum(durs)),
            f3(sum(durs) / len(durs)),
            f3(sd[-1]),
        ])

    print_grid("Table 11 (compact) — GC behavior: nodo01 / storage avg / register",
               headers, grid_rows)

    tex = latex_table(
        caption=(r"GC pause activity per Pi role and payload size, in a "
                 r"compact three-row form intended for figure-style "
                 r"inclusion. The first row is the entry-point node "
                 r"\texttt{nodo01}; the second is the arithmetic mean over "
                 r"\texttt{nodo02}--\texttt{nodo04} (the \emph{average} "
                 r"storage node, so the values are directly comparable to "
                 r"\texttt{nodo01}); the third is the \texttt{register}. "
                 r"\emph{Total pause} is the cumulative stop-the-world time "
                 r"the JVM spent in G1 collections during the workload at "
                 r"that payload size; \emph{Mean} is the mean per-event "
                 r"pause duration, and \emph{Max} the worst single pause "
                 r"observed. Within the storage row, \emph{Mean} and "
                 r"\emph{Max} are computed on the event set pooled across "
                 r"the three storage nodes, so the maximum figure reflects "
                 r"the worst case observed across the storage fleet rather "
                 r"than an average of per-node maxima. The full per-Pi "
                 r"breakdown, including event counts and the 99th-percentile, "
                 r"is reported in Table~\ref{tab:gc-behavior}."),
        label="tab:gc-behavior-compact",
        col_spec="l l r r r",
        headers=headers,
        rows=grid_rows,
        group_rules_after=group_rules)
    (out_dir / "table11_gc_behavior_compact.tex").write_text(tex)

    if plot_formats:
        _plot_table11_compact(agg, sizes, out_dir, plot_formats)


def _plot_table11_compact(agg, sizes, out_dir, fmts):
    """Three-row heatmap matching the compact .tex layout."""
    plt = setup_mpl()
    if plt is None:
        return
    import numpy as np

    rows_def = [
        ("nodo01", "NODO01"),
        ("storage", "STORAGE (avg)"),
        ("register", "REGISTER"),
    ]
    n_row, n_size = len(rows_def), len(sizes)
    M_total = np.full((n_row, n_size), np.nan)
    M_count = np.zeros((n_row, n_size), dtype=float)

    for j, size in enumerate(sizes):
        # nodo01
        durs = agg.get(("nodo01", size), [])
        if durs:
            M_total[0, j] = sum(durs)
            M_count[0, j] = len(durs)
        # storage avg
        s = _compact_storage_stats(agg, size)
        if s is not None:
            M_total[1, j] = s["total_avg"]
            M_count[1, j] = s["n_avg"]
        # register
        durs = agg.get(("register", size), [])
        if durs:
            M_total[2, j] = sum(durs)
            M_count[2, j] = len(durs)

    masked = np.ma.masked_invalid(M_total)
    if masked.count() == 0:
        return
    vmin = float(masked.min())
    vmax = float(masked.max())

    fig, ax = plt.subplots(figsize=(13, 4.5))
    im = ax.imshow(masked, aspect="auto", cmap="viridis",
                   vmin=vmin, vmax=vmax)
    cbar = fig.colorbar(im, ax=ax, pad=0.02)
    cbar.set_label("Total GC pause (ms)", fontweight="bold", fontsize=20)
    cbar.ax.tick_params(labelsize=13)

    span = (vmax - vmin) or 1.0
    for i in range(n_row):
        for j in range(n_size):
            v = M_total[i, j]
            count = M_count[i, j]
            if count == 0:
                ax.text(j, i, "-", ha="center", va="center",
                        fontsize=16, color="grey")
                continue
            color = "white" if (v - vmin) / span < 0.5 else "black"
            ax.text(j, i, f"{v:.0f}", ha="center", va="center",
                    fontsize=17, fontweight="bold", color=color)

    ax.set_xticks(range(n_size))
    ax.set_xticklabels([format_size(s) for s in sizes], rotation=30, ha="right",
                       fontweight="bold", fontsize=19)
    ax.set_yticks(range(n_row))
    ax.set_yticklabels([lbl for _, lbl in rows_def],
                       fontweight="bold", fontsize=18)
    ax.set_xlabel("Payload size", fontsize=21)
    ax.set_ylabel("Pi role", fontsize=21)
    ax.set_title("GC pause activity (compact) — total stop-the-world (ms)",
                 fontweight="bold")
    savefig(fig, out_dir, "table11_gc_behavior_compact", fmts)


# --------------------------------------------------------------------------
# Table 12 — cold-vs-warm (JVM warmup effect)
# --------------------------------------------------------------------------
#
# Data source: bench_merged.jsonl. With --cold-vs-warm, bench.py records
# the 5 warmup invocations (warmup=True) for every combo into the same
# JSONL. They share (mode, format, size) = (full, json, 1kb) — the first
# entries in --mode / --format / --sizes — so the cold-vs-warm comparison
# is only meaningful at that cell. We compare:
#   COLD = the 5 warmup rows of each combo (n=5 × 12 = 60)
#   WARM = the first 5 of the 50 main iterations at full/json/1kb of
#          each combo (n=5 × 12 = 60)  — same sample size as cold so
#          the ratio is not biased by averaging windows of different
#          length.
# We also report WARM (all 50) for context.
#
# Reviewer R6: "what's the first-request cold-path effect?"

# --------------------------------------------------------------------------
# Table — JSON vs multipart/form-data throughput comparison
# --------------------------------------------------------------------------
#
# Directly compares the two HTTP content types used by the benchmark, mode
# by mode and payload by payload, so the paper can state with quantitative
# evidence which encoding is faster for a given workload. Aggregated over
# the twelve (k,e) configurations of the sweep.
#
# The original paper claimed an 18% JSON advantage "across all
# configurations". Our data shows this is mode-dependent: JSON wins when
# the algorithm dominates the per-request cost (core, full-encryption),
# while multipart wins when MongoDB persistence and HTTP fan-out dominate
# (full, full-encryption-full). The compact summary at the bottom of the
# table makes this trade-off explicit.

def _server_time_ms(row):
    """Server-reported processing time in ms, regardless of mode.
    Full mode emits processingTimeMs; core/full-encryption/aes-baseline emit
    coreTimeMs and (redundantly) totalTimeMs. We prefer the most descriptive
    field that is actually present."""
    sm = row.get("server_metrics") or {}
    for key in ("processingTimeMs", "totalTimeMs", "coreTimeMs"):
        v = sm.get(key)
        if isinstance(v, (int, float)):
            return float(v)
    return None


def table_json_vs_multipart(rows, out_dir, plot_formats):
    sizes = list(SIZE_ORDER)
    # 'breakdown' intentionally excluded: its per-phase decomposition is not
    # comparable to a single Mode-level throughput number on the format axis,
    # and the table is meant to characterise the two principal formats on the
    # two principal modes (core, full) and the two encryption baselines.
    modes = ["full", "core",
             "full-encryption", "full-encryption-full", "aes-baseline"]

    # Per (mode, format, size) collect throughput AND processing-time samples.
    # We need both: the throughput shows the (potentially misleading) metric
    # the rest of the paper discusses, the time shows the wall-time that
    # disambiguates whether an apparent advantage is a true gain or a
    # consequence of the inflated input_size_bytes numerator on the multipart
    # path (see Sec. 4.1).
    agg_thr: dict[tuple, list[float]] = defaultdict(list)
    agg_ms: dict[tuple, list[float]] = defaultdict(list)
    for r in rows:
        thr = throughput(r)
        if thr is None:
            continue
        key = (r["mode"], r["format"], r["size_label"])
        agg_thr[key].append(thr)
        t = _server_time_ms(r)
        if t is not None:
            agg_ms[key].append(t)

    # ---- Long-form .tex + plain-text grid -----------------------------
    headers = ["Mode", "Payload",
               "JSON (MB/s)", "multipart (MB/s)",
               "JSON (ms)", "multipart (ms)"]
    grid_rows, group_rules = [], []

    for m_idx, mode in enumerate(modes):
        for size_idx, size in enumerate(sizes):
            j_thr = agg_thr.get((mode, "json", size), [])
            f_thr = agg_thr.get((mode, "files", size), [])
            j_ms_v = agg_ms.get((mode, "json", size), [])
            f_ms_v = agg_ms.get((mode, "files", size), [])
            mode_cell = mode if size_idx == 0 else ""
            if not j_thr or not f_thr:
                grid_rows.append([mode_cell, format_size(size),
                                  "--", "--", "--", "--"])
                continue
            j_thr_mean = sum(j_thr) / len(j_thr)
            f_thr_mean = sum(f_thr) / len(f_thr)
            j_ms_mean = sum(j_ms_v) / len(j_ms_v) if j_ms_v else float("nan")
            f_ms_mean = sum(f_ms_v) / len(f_ms_v) if f_ms_v else float("nan")
            grid_rows.append([
                mode_cell, format_size(size),
                f3(j_thr_mean), f3(f_thr_mean),
                f3(j_ms_mean), f3(f_ms_mean),
            ])
        if m_idx < len(modes) - 1:
            group_rules.append(len(grid_rows) - 1)

    print_grid("Table — JSON vs multipart, throughput and processing time "
               "(breakdown excluded)", headers, grid_rows)

    tex = latex_table(
        caption=(r"Side-by-side comparison of the per-request server-side "
                 r"throughput and processing time between the JSON and "
                 r"multipart/form-data content types, mode by mode and "
                 r"payload by payload, aggregated over the twelve $(k,e)$ "
                 r"configurations of the sweep. The two throughput columns "
                 r"reproduce the server-side metric discussed in "
                 r"\S\ref{subsec:performance-characterization}; the two "
                 r"\textsc{ms} columns report the corresponding wall-time "
                 r"measured by the same server-side timer "
                 r"(\texttt{processingTimeMs} for \texttt{full}, "
                 r"\texttt{coreTimeMs} for the algorithm-only modes). The "
                 r"throughput numerator on the multipart path is the size "
                 r"of the Base64-wrapped envelope ($\sim 4N/3$) rather than "
                 r"the original payload ($N$), so the throughput columns "
                 r"alone can produce a multipart advantage on \texttt{full} "
                 r"that the \textsc{ms} columns disambiguate as a metric "
                 r"artefact: at every cell the multipart \textsc{ms} value "
                 r"is at or above the JSON one, confirming that the JSON "
                 r"path is faster in wall-clock terms even where the "
                 r"server-reported throughput suggests the opposite."),
        label="tab:json-vs-multipart",
        col_spec="l l r r r r",
        headers=headers, rows=grid_rows,
        group_rules_after=group_rules)
    (out_dir / "table_json_vs_multipart.tex").write_text(tex)

    if plot_formats:
        _plot_json_vs_multipart(agg_thr, modes, sizes, out_dir, plot_formats)


def _plot_json_vs_multipart(agg, modes, sizes, out_dir, fmts):
    """Heatmap of the ratio JSON/multipart per (mode, payload). Diverging
    RdBu_r colormap centred at 1.0: red = JSON faster, blue = multipart
    faster, white = roughly equal."""
    plt = setup_mpl()
    if plt is None:
        return
    import numpy as np

    n_mode, n_size = len(modes), len(sizes)
    M = np.full((n_mode, n_size), np.nan)
    for i, mode in enumerate(modes):
        for j, size in enumerate(sizes):
            j_vals = agg.get((mode, "json", size), [])
            f_vals = agg.get((mode, "files", size), [])
            if not j_vals or not f_vals:
                continue
            j_mean = sum(j_vals) / len(j_vals)
            f_mean = sum(f_vals) / len(f_vals)
            if f_mean > 0:
                M[i, j] = j_mean / f_mean
    masked = np.ma.masked_invalid(M)
    if masked.count() == 0:
        return

    # Symmetric colour bounds around 1.0 (use log-ratio range for symmetry).
    log_max = max(abs(float(np.log(masked.max()))),
                  abs(float(np.log(masked.min()))), 0.1)
    vmin = float(np.exp(-log_max))
    vmax = float(np.exp(log_max))

    fig, ax = plt.subplots(figsize=(13, 5.5))
    im = ax.imshow(masked, aspect="auto", cmap="RdBu_r",
                   vmin=vmin, vmax=vmax)
    cbar = fig.colorbar(im, ax=ax, pad=0.02)
    cbar.set_label("Ratio JSON / multipart", fontweight="bold", fontsize=20)
    cbar.ax.tick_params(labelsize=13)

    log_span = log_max or 1.0
    for i in range(n_mode):
        for j in range(n_size):
            v = M[i, j]
            if v != v:
                continue
            # Pick text colour based on distance from 1.0 on log scale.
            color = "white" if abs(np.log(v)) > log_span * 0.55 else "black"
            ax.text(j, i, f"{v:.2f}×", ha="center", va="center",
                    fontsize=15, fontweight="bold", color=color)

    ax.set_xticks(range(n_size))
    ax.set_xticklabels([format_size(s) for s in sizes], rotation=30, ha="right",
                       fontweight="bold", fontsize=19)
    ax.set_yticks(range(n_mode))
    ax.set_yticklabels([format_mode(m) for m in modes], fontweight="bold", fontsize=18)
    ax.set_xlabel("Payload size", fontsize=21)
    ax.set_ylabel("Mode", fontsize=21)
    ax.set_title("JSON / multipart throughput ratio per (mode × payload)\n"
                 "red = JSON faster, blue = multipart faster, "
                 "white = roughly equal",
                 fontweight="bold", fontsize=17)
    savefig(fig, out_dir, "table_json_vs_multipart", fmts)


def table12_cold_vs_warm(rows_incl_warmup, out_dir, plot_formats):
    # Group all rows we care about by combo (k,e); within each combo
    # separate the 5 cold (warmup=True) from the 50 warm (warmup=False).
    by_combo_cold: dict[tuple, list[float]] = defaultdict(list)
    by_combo_warm: dict[tuple, list[float]] = defaultdict(list)
    for r in rows_incl_warmup:
        if r.get("mode") != "full" or r.get("format") != "json" \
                or r.get("size_label") != "1kb":
            continue
        ms = r.get("client_total_ms")
        if not isinstance(ms, (int, float)):
            continue
        key = (int(r.get("k")), int(r.get("e")))
        if r.get("warmup"):
            by_combo_cold[key].append(float(ms))
        else:
            # bench.py emits rows in invocation order, so the first 5
            # non-warmup rows are the 5 immediately-post-warmup iterations.
            by_combo_warm[key].append(float(ms))

    if not by_combo_cold:
        print("Table 12 — no warmup rows found; the sweep was not run with "
              "--cold-vs-warm. Skipping.")
        return

    headers = ["Config", "Cold mean (ms)",
               "Warm mean n=5 (ms)", "Warm mean n=50 (ms)",
               "Overhead (cold/warm)"]
    combos = sorted(set(by_combo_cold) | set(by_combo_warm))
    grid_rows, plot_data = [], []

    for key in combos:
        cold = by_combo_cold.get(key, [])
        warm_all = by_combo_warm.get(key, [])
        warm_first5 = warm_all[:5]
        cold_mean = sum(cold) / len(cold) if cold else float("nan")
        warm5_mean = sum(warm_first5) / len(warm_first5) if warm_first5 else float("nan")
        warm_mean = sum(warm_all) / len(warm_all) if warm_all else float("nan")
        ratio = cold_mean / warm_mean if warm_mean and warm_mean == warm_mean else float("nan")
        grid_rows.append([
            cfg_label(key[0], key[1]),
            f3(cold_mean), f3(warm5_mean), f3(warm_mean),
            f3(ratio),
        ])
        plot_data.append((key, cold_mean, warm_mean, ratio))

    print_grid("Table 12 — Cold-start vs warm-state at (full, json, 1kb)",
               headers, grid_rows)
    tex = latex_table(
        caption=(r"JVM cold-start overhead at the "
                 r"(\texttt{full},~\textsc{JSON},~$1\,$KB) cell, the only "
                 r"point of the parameter space at which a true cold-start "
                 r"measurement is available. By design, our benchmark runner "
                 r"\texttt{bench.py} fires its explicit \texttt{--cold-vs-warm} "
                 r"warm-up sequence on the first $(\text{mode}, \text{format}, "
                 r"\text{payload})$ cell of every $(k, e)$ configuration; "
                 r"this is the first cell in the runner's nested loop and "
                 r"is therefore the only one preceded by a freshly-launched, "
                 r"un-JIT'ed JVM. Extending the measurement to the remaining "
                 r"107 cells would require re-launching the JVM before each "
                 r"of them, which is incompatible with the per-combo single-"
                 r"JVM design of \texttt{bench.py}, so the scope below is "
                 r"intrinsic to the experiment, not a presentation choice. "
                 r"\emph{Cold mean} is the mean end-to-end latency of the "
                 r"5 explicit warm-up invocations of each $(k,e)$ "
                 r"configuration; we do not report a 99th-percentile of "
                 r"this column because, with $n=5$, a percentile estimate "
                 r"would degenerate into a near-maximum and add no "
                 r"statistically robust information. "
                 r"\emph{Warm mean $n=5$} is the mean of the first 5 "
                 r"steady-state iterations that immediately follow the "
                 r"warm-up, giving a sample-size-matched comparison with "
                 r"the cold mean. \emph{Warm mean $n=50$} is the mean over "
                 r"all 50 steady-state iterations of the same cell, "
                 r"representing the asymptotic latency once HotSpot has "
                 r"completed its tiered compilation. \emph{Overhead} is "
                 r"the ratio of \emph{Cold mean} to \emph{Warm mean $n=50$}; "
                 r"a value of $1.0$ would indicate no warm-up effect, "
                 r"while values above $1$ measure how much slower the "
                 r"cold path is than the steady-state. The residual "
                 r"JIT-compilation transient on the remaining 107 cells "
                 r"is captured by the \emph{DConv\%} column of "
                 r"Tables~\ref{tab:throughput-vs-size}, "
                 r"\ref{tab:aes-ceiling} and "
                 r"\ref{tab:core-algoonly}."),
        label="tab:cold-vs-warm", col_spec="l r rr r",
        headers=headers, rows=grid_rows)
    (out_dir / "table12_cold_vs_warm.tex").write_text(tex)

    if plot_formats:
        _plot_table12(plot_data, out_dir, plot_formats)


def _plot_table12(plot_data, out_dir, fmts):
    plt = setup_mpl()
    if plt is None or not plot_data:
        return
    labels = [cfg_label(k, e) for (k, e), *_ in plot_data]
    cold = [c for _, c, _, _ in plot_data]
    warm = [w for _, _, w, _ in plot_data]
    ratio = [r for _, _, _, r in plot_data]
    x = list(range(len(labels)))
    fig, (axL, axR) = plt.subplots(1, 2, figsize=(14, 6))
    width = 0.4
    axL.bar([i - width / 2 for i in x], cold, width=width, color="tab:red",
            label="cold (warmup iter)")
    axL.bar([i + width / 2 for i in x], warm, width=width, color="tab:blue",
            label="warm (steady state)")
    axL.set_xticks(x)
    axL.set_xticklabels(labels, rotation=30, ha="right", fontweight="bold")
    axL.set_ylabel("Mean client latency (ms)")
    axL.set_title("Cold vs warm latency @ (full, JSON, 1KB)")
    axL.legend(loc="best", framealpha=0.9)
    axL.grid(True, alpha=0.3, axis="y")
    axR.bar(x, ratio, color="tab:orange")
    axR.axhline(1.0, color="black", linestyle="--", linewidth=1)
    axR.set_xticks(x)
    axR.set_xticklabels(labels, rotation=30, ha="right", fontweight="bold")
    axR.set_ylabel("Overhead ratio (cold / warm)")
    axR.set_title("Cold-start overhead per combo")
    axR.grid(True, alpha=0.3, axis="y")
    fig.suptitle("Table 12 — JVM cold-start effect", fontsize=20, fontweight="bold")
    savefig(fig, out_dir, "table12_cold_vs_warm", fmts)


# --------------------------------------------------------------------------
# Table 12-bis — INTENTIONALLY REMOVED
# --------------------------------------------------------------------------
#
# An earlier revision of this file shipped a "T12-bis" table that tried to
# generalise the cold-vs-warm comparison to all (mode, size) cells by
# treating the first 5 main iterations of every cell as an "implicit
# cold" sample. Empirical investigation showed that this construct is
# unsound for the bulk of the matrix: bench.py only fires its explicit
# --cold-vs-warm warm-up on a single cell, (full, json, 1kb), and the
# first 5 main iterations of every OTHER cell are not a cold-start in
# any meaningful sense — they are simply early iterations of an already-
# JIT-compiled, already-running JVM whose only "new" cost is buffer
# scaling or, at most, a single endpoint first-touch (e.g. when the
# request loop first hits /core after exhausting /full). Mixing those
# few genuine first-touch cells with the rest of the matrix produced a
# misleading aggregate dominated by GC pressure noise (visible as a
# negative cold-warm delta at large payloads, see T11 for the matching
# GC counts). The function and its plot helper have been removed; the
# narrow but honest cold-start measurement at (full, json, 1kb) is
# preserved in Table 12 above, whose caption has been updated to make
# the scope explicit.
#
# def table12bis_implicit_cold_warm(...):  # removed; see comment above
# def _plot_table12bis(...):               # removed; see comment above


# --------------------------------------------------------------------------
# Table 13 — within-JVM JIT convergence per (mode, payload)
# --------------------------------------------------------------------------
#
# Complements Table 12. Where T12 quantifies the truly-cold start of a
# freshly-launched JVM (5 explicit warm-up invocations on a single cell),
# Table 13 isolates the post-warm-up JIT convergence within EVERY cell
# the request loop visits, using the 50 steady-state iterations of each
# (k, e, format) sub-cell as a single contiguous run inside ONE JVM
# lifetime.
#
# Per sub-cell, we compute the relative throughput shift from the first
# 10 iterations to the last 10:
#   JIT_imp.% = (mean_throughput(iter 41..50) -
#                mean_throughput(iter 1..10)) /
#                mean_throughput(iter 1..10) * 100
# A positive value indicates throughput grew during the iteration
# sequence — consistent with HotSpot still completing tiered compilation
# (C1->C2) on the new dispatch path. A value close to zero indicates
# the cell was already at C2 from the first iteration. The indicator
# can also turn NEGATIVE on large payloads: cumulative GC pressure
# during the iteration sequence (see Table 11) inflates the duration of
# the later iterations independently of any JIT effect; this is a
# confound that we acknowledge in the caption rather than hide.
#
# Aggregation: per (mode, size) cell we take the MEDIAN of the
# JIT_imp.% values computed on the 12*2 = 24 (k, e, format) sub-cells,
# together with the 25th-75th percentile range. The median is robust to
# the GC-induced negative tail of the underlying distribution.
#
# Three variants are emitted, matching the user-requested split:
#   table13_jit_convergence.tex            -> aggregate (core + full, 2x9)
#   table13_jit_convergence_core.tex       -> core only (1x9)
#   table13_jit_convergence_full.tex       -> full only (1x9)

def table13_jit_convergence(rows_with_warmup, out_dir, plot_formats,
                            mode_filter=None, suffix="", mode_label=""):
    """Within-JVM JIT convergence indicator per (mode, payload) cell."""
    modes = ["core", "full"] if mode_filter is None else [mode_filter]
    sizes = list(SIZE_ORDER)

    # Group rows by (mode, fmt, size, k, e) and collect (iteration, throughput).
    # Each group is a single contiguous 50-iter block inside one JVM lifetime,
    # so within-block ordering by `iteration` reflects real wall-clock order.
    by_subcell: dict[tuple, list[tuple[int, float]]] = defaultdict(list)
    for r in rows_with_warmup:
        if r.get("warmup"):
            continue
        mode = r.get("mode")
        if mode not in modes:
            continue
        size = r.get("size_label")
        if size not in sizes:
            continue
        it = r.get("iteration")
        thr = throughput(r)
        if thr is None or not isinstance(it, int):
            continue
        key = (mode, r.get("format"), size, r.get("k"), r.get("e"))
        by_subcell[key].append((it, thr))

    # Compute JIT_imp.% per sub-cell, then collect per (mode, size).
    per_cell: dict[tuple, list[float]] = defaultdict(list)
    for (mode, fmt, size, k, e), iter_thr in by_subcell.items():
        iter_thr.sort(key=lambda x: x[0])
        early = [thr for it, thr in iter_thr if 1 <= it <= 10]
        late = [thr for it, thr in iter_thr if 41 <= it <= 50]
        if len(early) < 5 or len(late) < 5:
            continue
        t_early = sum(early) / len(early)
        t_late = sum(late) / len(late)
        if t_early <= 0:
            continue
        per_cell[(mode, size)].append((t_late - t_early) / t_early * 100.0)

    if not per_cell:
        print(f"[Table 13{suffix}] no data; skipping.")
        return

    # ----- Build the .tex / plain-text grid ------------------------------
    if mode_filter is not None:
        headers = ["Payload", "n sub-cells",
                   "JIT improv. % (median)", "IQR Q1, Q3 (%)"]
        col_spec = "l r r l"
    else:
        headers = ["Mode", "Payload", "n sub-cells",
                   "JIT improv. % (median)", "IQR Q1, Q3 (%)"]
        col_spec = "l l r r l"
    grid_rows, group_rules = [], []

    for m_idx, mode in enumerate(modes):
        for size_idx, size in enumerate(sizes):
            improvements = sorted(per_cell.get((mode, size), []))
            row_prefix = ([] if mode_filter is not None
                          else [mode if size_idx == 0 else ""])
            if not improvements:
                grid_rows.append(row_prefix + [format_size(size), "0", "--", "--"])
                continue
            n = len(improvements)
            median = _percentile(improvements, 50.0)
            q1 = _percentile(improvements, 25.0)
            q3 = _percentile(improvements, 75.0)
            grid_rows.append(row_prefix + [
                format_size(size), str(n),
                f"{median:+.2f}",
                f"({q1:+.2f}, {q3:+.2f})",
            ])
        if mode_filter is None and m_idx < len(modes) - 1:
            group_rules.append(len(grid_rows) - 1)

    variant_tag = (f" — {mode_label}" if mode_label
                   else " — core + full aggregated")
    print_grid(f"Table 13 — JIT convergence (within JVM lifetime){variant_tag}",
               headers, grid_rows)

    # ----- LaTeX ---------------------------------------------------------
    if mode_label:
        mode_blurb = (rf"Restricted to the \texttt{{{mode_label}}} pipeline. ")
    else:
        mode_blurb = (r"Includes both the \texttt{core} and \texttt{full} "
                      r"pipelines. ")

    tex = latex_table(
        caption=(r"Within-JVM JIT convergence indicator per "
                 r"$(\text{mode}, \text{payload})$ cell. " + mode_blurb +
                 r"For every $(k, e, \text{format})$ sub-cell --- a single "
                 r"contiguous 50-iteration block within one JVM lifetime --- "
                 r"we compute the relative throughput shift from the first "
                 r"ten iterations to the last ten, "
                 r"$\text{JIT\,imp.\,\%} = "
                 r"(\overline{\text{Thr}}_{\text{iter\,41-50}} - "
                 r"\overline{\text{Thr}}_{\text{iter\,1-10}}) / "
                 r"\overline{\text{Thr}}_{\text{iter\,1-10}} \times 100$. "
                 r"The values reported per cell are the median and the "
                 r"$25^{\text{th}}$-$75^{\text{th}}$ percentile range across "
                 r"the underlying sub-cells (twelve $(k,e)$ configurations $"
                 r"\times$ two payload encodings, "
                 r"$n = 24$~per cell). \emph{Positive} values indicate that "
                 r"throughput grew during the iteration sequence, consistent "
                 r"with HotSpot still completing its tiered C1$\rightarrow$C2 "
                 r"compilation on a freshly-touched dispatch path; values "
                 r"close to zero indicate that the cell was already at C2 from "
                 r"iteration one. The indicator can turn \emph{negative} on "
                 r"large payloads: cumulative GC pressure during the iteration "
                 r"sequence (Table~\ref{tab:gc-behavior}) inflates the "
                 r"duration of the later iterations independently of any JIT "
                 r"effect, which is a confound we acknowledge rather than "
                 r"hide. The median is used in place of the mean to mitigate "
                 r"this asymmetric tail."),
        label=f"tab:jit-convergence{suffix}",
        col_spec=col_spec,
        headers=headers,
        rows=grid_rows,
        group_rules_after=group_rules,
    )
    (out_dir / f"table13_jit_convergence{suffix}.tex").write_text(tex)

    if plot_formats:
        _plot_table13(per_cell, modes, sizes, out_dir, plot_formats,
                      suffix, mode_label)


def _plot_table13(per_cell, modes, sizes, out_dir, fmts, suffix, mode_label):
    """Heatmap of median JIT improvement %. Diverging RdBu_r colormap
    centred at 0 so red marks JIT-driven throughput growth and blue marks
    GC-driven throughput drop."""
    plt = setup_mpl()
    if plt is None:
        return
    import numpy as np

    n_mode, n_size = len(modes), len(sizes)
    M = np.full((n_mode, n_size), np.nan)
    for i, mode in enumerate(modes):
        for j, size in enumerate(sizes):
            improvements = per_cell.get((mode, size), [])
            if improvements:
                M[i, j] = _percentile(sorted(improvements), 50.0)
    masked = np.ma.masked_invalid(M)
    if masked.count() == 0:
        return

    vabs = max(abs(float(masked.min())), abs(float(masked.max())), 1.0)

    fig_h = 3.2 if n_mode == 1 else 4.2
    fig, ax = plt.subplots(figsize=(13, fig_h))
    im = ax.imshow(masked, aspect="auto", cmap="RdBu_r",
                   vmin=-vabs, vmax=vabs)
    cbar = fig.colorbar(im, ax=ax, pad=0.02)
    cbar.set_label("JIT improvement % (median)",
                   fontweight="bold", fontsize=20)
    cbar.ax.tick_params(labelsize=13)

    for i in range(n_mode):
        for j in range(n_size):
            v = M[i, j]
            if v != v:
                continue
            color = "white" if abs(v) > vabs * 0.55 else "black"
            ax.text(j, i, f"{v:+.1f}%", ha="center", va="center",
                    fontsize=17, fontweight="bold", color=color)

    ax.set_xticks(range(n_size))
    ax.set_xticklabels([format_size(s) for s in sizes], rotation=30, ha="right",
                       fontweight="bold", fontsize=19)
    ax.set_yticks(range(n_mode))
    ax.set_yticklabels([format_mode(m) for m in modes],
                       fontweight="bold", fontsize=19)
    ax.set_xlabel("Payload size", fontsize=21)
    ax.set_ylabel("Mode", fontsize=21)
    variant_tag = (f" — {mode_label}" if mode_label
                   else " (core + full)")
    ax.set_title(f"JIT convergence — median improvement % "
                 f"(iter 41-50 vs 1-10){variant_tag}\n"
                 "red = throughput grew (JIT activity); "
                 "blue = throughput shrank (GC drift confound)",
                 fontweight="bold", fontsize=17)
    savefig(fig, out_dir, f"table13_jit_convergence{suffix}", fmts)


# --------------------------------------------------------------------------
# SOTA-trend — does our core-throughput ranking match a published SOTA?
# --------------------------------------------------------------------------
#
# Data source: bench_merged.jsonl, mode=core, server-reported throughput
# (server_metrics.throughputMBps), pooled across ALL payload sizes for
# each selected (k,e) configuration. Pooling is balanced because every
# size has the same number of iterations (45 after --warm-drop=5), so the
# arithmetic mean is not biased toward any size class.
#
# The function takes a list of (k,e) tuples in the EXPECTED rank order
# (first = fastest, as claimed by the reference paper) and:
#   1. computes our mean / std / p99 throughput for each one,
#   2. derives our OBSERVED ranking by sorting on our mean,
#   3. flags whether each configuration lands at its expected position,
#   4. prints a one-line verdict (full match / partial mismatch).
#
# If the observed ranking reproduces the expected one, the SOTA trend is
# corroborated on the Raspberry-Pi 4 platform; otherwise the discrepancy
# is worth a paragraph in the paper's discussion.

def _parse_sota_configs(arg: str) -> list[tuple[int, int]]:
    """Parse "k=4,e=2;k=6,e=4;..." into [(4,2), (6,4), ...] preserving order."""
    out: list[tuple[int, int]] = []
    for part in arg.split(";"):
        part = part.strip()
        if not part:
            continue
        kv: dict[str, int] = {}
        for token in part.split(","):
            token = token.strip()
            if "=" not in token:
                continue
            key, val = token.split("=", 1)
            try:
                kv[key.strip().lower()] = int(val.strip())
            except ValueError:
                continue
        if "k" in kv and "e" in kv:
            out.append((kv["k"], kv["e"]))
    return out


def table_sota_trend(rows, expected_order, out_dir, plot_formats,
                     sota_label: str = "SOTA reference"):
    """expected_order: list of (k, e) tuples, first = fastest in SOTA."""
    if not expected_order:
        print("SOTA Trend — no configurations provided; skipping.")
        return

    # Collect per-config statistics. mode=core only; all payload sizes pooled.
    stats: dict[tuple[int, int], dict[str, float]] = {}
    for (k, e) in expected_order:
        vals = [throughput(r) for r in rows
                if r["mode"] == "core"
                and int(r.get("k", -1)) == k and int(r.get("e", -1)) == e]
        vals = [v for v in vals if v is not None]
        stats[(k, e)] = summarize(vals)

    # Derive observed ranking: highest mean throughput = rank 1.
    # nan-safe ordering: missing configs go to the bottom.
    def _sort_key(cfg):
        mu = stats[cfg]["mean"]
        return -mu if mu == mu else float("inf")
    by_mean = sorted(expected_order, key=_sort_key)
    observed_rank = {c: i + 1 for i, c in enumerate(by_mean)}

    # Build the row set in EXPECTED order so the table reads top-to-bottom
    # like the SOTA claim ("1st should be k=4,e=2, then ...").
    headers = ["Exp. rank", "Config (k, e)", "n iter",
               "Mean Thr (MB/s)", "σ (MB/s)", "p99 (MB/s)",
               "Obs. rank", "Match"]
    grid_rows = []
    n_matches = 0
    for i, (k, e) in enumerate(expected_order):
        s = stats[(k, e)]
        expected = i + 1
        obs = observed_rank[(k, e)]
        match = "✓" if expected == obs else "✗"
        if match == "✓":
            n_matches += 1
        n_str = str(int(s["n"])) if s["n"] > 0 else "0"
        grid_rows.append([
            str(expected), f"k={k}, e={e}", n_str,
            f3(s["mean"]), f3(s["std"]), f3(s["p99"]),
            str(obs), match,
        ])

    overall_match = (n_matches == len(expected_order))
    expected_order_str = " > ".join(f"(k={k}, e={e})" for (k, e) in expected_order)
    observed_order_str = " > ".join(f"(k={k}, e={e})" for (k, e) in by_mean)
    if overall_match:
        verdict = (f"\\textbf{{Full match.}} Our ranking reproduces the "
                   f"{sota_label} ranking: {observed_order_str}.")
        verdict_txt = (f"FULL MATCH — our ranking reproduces "
                       f"{sota_label}: {observed_order_str}")
    else:
        verdict = (f"\\textbf{{Partial mismatch}} ({n_matches}/{len(expected_order)} "
                   f"configurations at their expected position). "
                   f"Expected order: {expected_order_str}. "
                   f"Observed order: {observed_order_str}.")
        verdict_txt = (f"PARTIAL MISMATCH — {n_matches}/{len(expected_order)} match. "
                       f"Expected: {expected_order_str}. "
                       f"Observed: {observed_order_str}")

    print_grid(f"Table SOTA-trend — Core throughput vs {sota_label} expected ranking",
               headers, grid_rows)
    print(f"  {verdict_txt}")

    tex = latex_table(
        caption=(r"Core-mode throughput on the Raspberry-Pi~4 cluster compared "
                 r"against the $(k,e)$ ranking reported by the " + sota_label +
                 r". Each row pools every core-mode iteration across all "
                 r"nine payload sizes (1\,KB \dots\ 10\,MB) for the corresponding "
                 r"configuration; pooling is balanced because the sweep ran the "
                 r"same number of iterations per size. \emph{Exp. rank} is the "
                 r"expected position (1\,=\,fastest in the reference); "
                 r"\emph{Obs. rank} is our position when sorting configurations "
                 r"by mean throughput; \emph{Match} flags whether the two agree. "
                 + verdict),
        label="tab:sota-trend", col_spec="r l r rrr r c",
        headers=headers, rows=grid_rows)
    (out_dir / "table_sota_trend.tex").write_text(tex)

    if plot_formats:
        _plot_sota_trend(stats, expected_order, observed_rank, rows,
                         out_dir, plot_formats, sota_label, overall_match)


def _plot_sota_trend(stats, expected_order, observed_rank, all_rows,
                     out_dir, fmts, sota_label, overall_match):
    plt = setup_mpl()
    if plt is None:
        return

    fig, (axL, axR) = plt.subplots(1, 2, figsize=(15, 6.5))

    # LEFT: bars in EXPECTED rank order. Green if our position matches the
    # expected one; orange otherwise. Annotate the observed rank on top.
    means = [stats[c]["mean"] for c in expected_order]
    stds = [stats[c]["std"] for c in expected_order]
    labels = [f"k={k}, e={e}" for (k, e) in expected_order]
    colors = ["tab:green" if observed_rank[c] == i + 1 else "tab:orange"
              for i, c in enumerate(expected_order)]
    x = list(range(len(expected_order)))
    axL.bar(x, means, yerr=stds, capsize=4, color=colors, alpha=0.85,
            edgecolor="black", linewidth=0.6)
    ylim_top = max(m + s for m, s in zip(means, stds)) * 1.18
    for i, c in enumerate(expected_order):
        axL.text(i, means[i] + stds[i] + ylim_top * 0.02,
                 f"obs #{observed_rank[c]}",
                 ha="center", fontweight="bold", fontsize=17)
    axL.set_ylim(0, ylim_top)
    axL.set_xticks(x)
    axL.set_xticklabels([f"#{i+1}\n{l}" for i, l in enumerate(labels)],
                        fontweight="bold")
    axL.set_ylabel("Mean core throughput (MB/s)")
    axL.set_title(f"Expected (x-axis) vs observed (annotated) ranking — "
                  f"{'MATCH' if overall_match else 'mismatch'}",
                  fontweight="bold")
    axL.grid(True, alpha=0.3, axis="y")

    # RIGHT: per-payload-size breakdown. Useful to spot whether the SOTA
    # ranking holds at every size or only on aggregate (e.g. some configs
    # could swap positions at small payloads).
    for c in expected_order:
        k, e = c
        per_size_means = []
        for size in SIZE_ORDER:
            vals = [throughput(r) for r in all_rows
                    if r["mode"] == "core"
                    and int(r.get("k", -1)) == k and int(r.get("e", -1)) == e
                    and r["size_label"] == size]
            vals = [v for v in vals if v is not None]
            per_size_means.append(sum(vals) / len(vals)
                                  if vals else float("nan"))
        axR.plot(list(range(len(SIZE_ORDER))), per_size_means, "o-",
                 label=f"k={k}, e={e}", linewidth=2, markersize=7)
    axR.set_xticks(list(range(len(SIZE_ORDER))))
    axR.set_xticklabels([format_size(s) for s in SIZE_ORDER], rotation=30,
                        ha="right", fontweight="bold")
    axR.set_xlabel("Payload size")
    axR.set_ylabel("Mean core throughput (MB/s, log scale)")
    axR.set_yscale("log")
    axR.set_title("Per-payload throughput — does the ranking hold across sizes?",
                  fontweight="bold")
    axR.legend(loc="best", framealpha=0.9)
    axR.grid(True, alpha=0.3, which="both")

    fig.suptitle(f"SOTA Trend — Core throughput vs {sota_label}",
                 fontsize=20, fontweight="bold")
    savefig(fig, out_dir, "table_sota_trend", fmts)


# --- shared single-series line-vs-size plotter ----------------------------

def _plot_line_vs_size(series, out_dir, name, title, color, label, fmts):
    plt = setup_mpl()
    if plt is None:
        return
    xs = [s for s in SIZE_ORDER if series.get(s, {}).get("mean", float("nan")) == series.get(s, {}).get("mean", float("nan"))]
    if not xs:
        return
    x = list(range(len(xs)))
    m = [series[s]["mean"] for s in xs]
    err = [series[s]["std"] for s in xs]
    fig, ax = plt.subplots(figsize=(11, 7))
    ax.errorbar(x, m, yerr=err, marker="o", capsize=3, color=color, label=label)
    ax.set_yscale("log")
    bold_xticklabels(ax, [format_size(s) for s in xs], rotation=30, ha="right")
    ax.set_xlabel("Payload size")
    ax.set_ylabel("Throughput (MB/s, log scale)")
    ax.set_title(title)
    ax.legend(loc="best", framealpha=0.9)
    savefig(fig, out_dir, name, fmts)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main() -> int:
    p = argparse.ArgumentParser(
        prog="paperTables.py",
        description="Generate PE-AONT paper LaTeX tables + plots from a Pi sweep dir.")
    p.add_argument("results_dir", help="sweep directory (contains bench_merged.jsonl)")
    p.add_argument("--bench-file", default=None,
                   help="override path to the bench JSONL")
    p.add_argument("--stats-file", default=None,
                   help="override path to the per-Pi stats JSONL")
    p.add_argument("--out-dir", default=None,
                   help="output directory (default: <results_dir>/paper_tables)")
    p.add_argument("--payload", default="10mb",
                   help="fixed payload for Table 2 (default: 10mb). Table 4 "
                        "now sweeps over every payload size as a heatmap and "
                        "ignores this flag.")
    p.add_argument("--ram-gb", type=float, default=4.0,
                   help="device RAM in GB for Table 3 (default: 4)")
    p.add_argument("--register-ip", default="192.168.1.105",
                   help="register Pi IP, for device labelling in Table 3")
    p.add_argument("--core-e", type=int, default=2,
                   help="PE-AONT e for Table 6 (phase breakdown, default: 2). "
                        "Table 7 no longer needs this — it now sweeps the "
                        "full (k,e) space as a heatmap.")
    p.add_argument("--core-k", type=int, default=4,
                   help="PE-AONT k for Table 6 (phase breakdown, default: 4). "
                        "Table 7 no longer needs this either.")
    p.add_argument("--warm-drop", type=int, default=5,
                   help="drop the first N iterations of each "
                        "(mode,format,size) cell from Tables 1-11 to filter "
                        "residual JIT warmup that bench.py's --cold-vs-warm "
                        "does not cover (it only warms up mode[0]/format[0]/1kb). "
                        "Default 5 matches the warmup count, so every cell ends "
                        "up with the same kind of post-warmup sample. Set to 0 "
                        "to use all 50 iterations. Table 12 ignores this and "
                        "always uses the unmodified data.")
    p.add_argument("--sota-configs",
                   default="k=4,e=2;k=6,e=4;k=4,e=3;k=6,e=5",
                   help="Configurations to compare against a SOTA paper's "
                        "expected ranking, in EXPECTED rank order "
                        "(first = fastest). Format: 'k=K,e=E' tuples separated "
                        "by ';'. Default mirrors the reference cited in the "
                        "thesis: k=4,e=2 > k=6,e=4 > k=4,e=3 > k=6,e=5.")
    p.add_argument("--sota-label", default="SOTA reference",
                   help="Short label used in the SOTA-trend table caption "
                        "and plot title (default: 'SOTA reference').")
    p.add_argument("--no-plots", action="store_true",
                   help="skip the matplotlib plots (tables only)")
    p.add_argument("--plot-format", default="png,pdf",
                   help="comma-separated plot formats (default: png,pdf)")
    args = p.parse_args()

    results_dir = Path(args.results_dir)
    bench_path = Path(args.bench_file) if args.bench_file else results_dir / "bench_merged.jsonl"
    stats_path = Path(args.stats_file) if args.stats_file else results_dir / "pi_remote_stats_merged.jsonl"
    out_dir = Path(args.out_dir) if args.out_dir else results_dir / "paper_tables"
    out_dir.mkdir(parents=True, exist_ok=True)

    if not bench_path.is_file():
        raise SystemExit(f"bench file not found: {bench_path}")

    plot_formats: list[str] = []
    if not args.no_plots:
        if setup_mpl() is None:
            print("WARNING: matplotlib not available — generating tables only "
                  "(install matplotlib or pass --no-plots to silence this).")
        else:
            plot_formats = [x.strip() for x in args.plot_format.split(",") if x.strip()]

    # Tables 1-11: drop the first --warm-drop iterations of each
    # (mode,format,size) cell so they all describe steady-state behavior.
    rows = load_bench(bench_path, drop_first_n=args.warm_drop)
    # Table 12 needs the unmodified data (warmup rows AND the first 5 main
    # rows). It is the one table that intentionally measures cold-path.
    rows_all = load_bench(bench_path, include_warmup=True, drop_first_n=0)
    samples = load_stats(stats_path)
    n_warmup = sum(1 for r in rows_all if r.get("warmup"))
    n_full = sum(1 for r in rows_all if not r.get("warmup"))
    n_dropped = n_full - len(rows)
    print(f"Loaded {len(rows)} steady-state bench rows from {bench_path.name}")
    print(f"  (dropped first {args.warm_drop} iter/cell = {n_dropped} rows, "
          f"+ {n_warmup} warmup rows kept for Table 12 only)")
    print(f"Loaded {len(samples)} stats samples from "
          f"{stats_path.name if stats_path.is_file() else '(none)'}")
    print(f"Output → {out_dir}  (plots: {plot_formats or 'disabled'})")

    # Build the list of variants to emit: always the aggregate (all formats),
    # plus one filtered set per payload encoding (json / files) when more than
    # one is present. Each variant gets its own filename/label suffix so the
    # tables don't overwrite each other. fmt_label is shown in titles/captions.
    FMT_DESC = {"json": "JSON", "files": "multipart/form-data"}
    formats_present = sorted({r.get("format") for r in rows if r.get("format")})
    variants = [(rows, "", "")]  # aggregate over all encodings
    if len(formats_present) > 1:
        for fmt in formats_present:
            sub = [r for r in rows if r.get("format") == fmt]
            label = FMT_DESC.get(fmt, fmt)
            variants.append((sub, f"_{fmt}", label))
    else:
        only = formats_present[0] if formats_present else "?"
        print(f"NOTE: only one payload encoding present ('{only}') — emitting the "
              f"aggregate tables only. Re-run the sweep with `--format json,files` "
              f"to get the per-encoding split.")

    for (rsub, suffix, fmt_label) in variants:
        tag = fmt_label or "AGGREGATE (all encodings)"
        print(f"\n################ Variant: {tag} "
              f"({len(rsub)} rows){' suffix=' + suffix if suffix else ''} ################")
        table1(rsub, out_dir, plot_formats, suffix, fmt_label)
        table2(rsub, args.payload, out_dir, plot_formats, suffix, fmt_label)
        # Table 4 speedup heatmaps — one variant for the aggregate, one
        # per encoding (JSON / multipart), exactly like Tables 1/5/7.
        table4_speedup_heatmap(rsub, out_dir, plot_formats, suffix, fmt_label)
        # Reviewer-requested tables (R1, R2, R3)
        table5(rsub, out_dir, plot_formats, suffix, fmt_label)
        table6(rsub, args.core_e, args.core_k, out_dir, plot_formats, suffix, fmt_label)
        # T7 was previously restricted to one hand-picked (e,k). It now
        # spans the full 12×9 (k,e)×payload matrix as a heatmap + long-form
        # detailed .tex, matching the visual style of T8/T9.
        table7(rsub, out_dir, plot_formats, suffix, fmt_label)
        # Best-combination tables + heatmaps (core / full)
        table_best(rsub, "core", 8, out_dir, plot_formats, suffix, fmt_label)
        table_best(rsub, "full", 9, out_dir, plot_formats, suffix, fmt_label)
        # Tail latency (reviewer R10) — per-format because tail behavior
        # differs noticeably between JSON and multipart encodings.
        table10_tail_latency(rsub, out_dir, plot_formats, suffix, fmt_label)
        # Compact figure-friendly variant: only core+full, only p50/p99/max.
        table10_tail_latency_compact(rsub, out_dir, plot_formats,
                                     suffix, fmt_label)

    # Table 3 (memory footprint) is a system-level metric, independent of the
    # payload encoding — emitted once, not split per format. The optional
    # results_dir argument enables JVM-heap extraction from the per-combo
    # gc.log files (the heap and 'heap committed' columns); without it the
    # function falls back to OS-level RSS only.
    table3(samples, args.ram_gb, args.register_ip, out_dir, plot_formats,
           results_dir=results_dir)

    # Tables 11 and 12 are also system-level: GC behavior is independent of
    # the request payload encoding, and the cold-vs-warm comparison is
    # pinned to (full, json, 1kb) by bench.py's warmup convention.
    table11_gc_behavior(results_dir, out_dir, plot_formats)
    # Compact 3-row variant of T11 (nodo01 / storage avg / register) for
    # figure-style inclusion in the paper.
    table11_gc_behavior_compact(results_dir, out_dir, plot_formats)
    # JSON vs multipart throughput comparison: aggregates over both formats
    # and computes the per-(mode, payload) ratio.
    table_json_vs_multipart(rows, out_dir, plot_formats)
    table12_cold_vs_warm(rows_all, out_dir, plot_formats)
    # NOTE: an earlier revision called a table12bis_implicit_cold_warm() here
    # that attempted to generalise cold-vs-warm to every (mode, size) cell
    # using the first 5 main iterations as a proxy-cold sample. Empirical
    # verification showed this was unsound: bench.py fires its explicit
    # warm-up on (full, json, 1kb) only, so the first 5 main iterations of
    # every other cell are not a cold-start in any meaningful sense (they
    # are early iterations of an already-JIT-compiled, already-running
    # JVM). The function has been removed; T12 above is the only honest
    # cold-vs-warm measurement we have.

    # Table 13 — within-JVM JIT convergence per (mode, payload). Three
    # variants per user request: core-only, full-only, and aggregate over
    # both. Each cell aggregates 12 (k,e) x 2 formats = 24 sub-cells.
    table13_jit_convergence(rows_all, out_dir, plot_formats)
    table13_jit_convergence(rows_all, out_dir, plot_formats,
                            mode_filter="core", suffix="_core",
                            mode_label="core")
    table13_jit_convergence(rows_all, out_dir, plot_formats,
                            mode_filter="full", suffix="_full",
                            mode_label="full")

    # SOTA-trend: core throughput vs the (k,e) ranking claimed by a SOTA
    # reference. Aggregated across all payload sizes & both encodings — the
    # SOTA comparison is a single algorithm-level number per configuration.
    sota_configs = _parse_sota_configs(args.sota_configs)
    if sota_configs:
        table_sota_trend(rows, sota_configs, out_dir, plot_formats,
                         sota_label=args.sota_label)
    else:
        print(f"WARNING: --sota-configs='{args.sota_configs}' parsed to an "
              f"empty list; SOTA-trend table skipped.")

    print(f"\nWrote to {out_dir}:")
    for f in sorted(out_dir.glob("*")):
        if f.suffix in (".tex", ".png", ".pdf"):
            print(f"  {f.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
