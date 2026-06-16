#!/usr/bin/env python3
"""
paperTablesSingle.py -- per-configuration variant of paperTables.py.

Where paperTables.py aggregates the entire sweep into one set of tables,
this script generates the same shape of tables ONCE PER (k, e) configuration
of the sweep, using only the data inside that combo's subdirectory. The
output lands inside the combo directory itself so that each configuration
carries its own self-contained set of paper-grade artefacts.

Output layout per combo:
    <sweep_dir>/eX_kY_f2/paper_tables/
        table1_throughput_vs_size.{tex,png,pdf}
        table3_memory_footprint.{tex,png,pdf}
        table5_aes_ceiling.{tex,png,pdf}
        table6_core_breakdown.{tex,png,pdf}
        table7_core_algoonly.{tex,png,pdf}
        table10_tail_latency.{tex,png,pdf}
        table11_gc_behavior.{tex,png,pdf}
        table12_cold_vs_warm.{tex}        (no plot: one row only)
        table13_jit_convergence.{tex,png,pdf}
        table_json_vs_multipart.{tex,png,pdf}

Tables intentionally NOT generated per-combo (require a comparison across
configurations and are produced only by paperTables.py at the sweep level):
    T2  (per-(k,e) @ payload), T4 (speedup heatmaps), T8/T9 (best (k,e)),
    T_sota_trend (SOTA ranking comparison).

Usage:
    ./paperTablesSingle.py <sweep_dir> --all-combos
    ./paperTablesSingle.py <sweep_dir> --combo e2_k4_f2
    ./paperTablesSingle.py <sweep_dir> --all-combos --no-plots

Stdlib + matplotlib (optional). Self-contained: does NOT import from
paperTables.py.
"""
from __future__ import annotations

import argparse
import json
import math
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

# Canonical payload ordering used for table rows.
SIZE_ORDER = ["1kb", "5kb", "10kb", "50kb", "100kb", "500kb", "1mb", "5mb", "10mb"]

_plt = None


def setup_mpl():
    """Import matplotlib lazily with the headless Agg backend."""
    global _plt
    if _plt is not None:
        return _plt
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        matplotlib.rcParams.update({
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
            "font.size": 18, "axes.titlesize": 19, "axes.labelsize": 18,
            "xtick.labelsize": 17, "ytick.labelsize": 17, "legend.fontsize": 16,
            "axes.titleweight": "bold", "axes.labelweight": "bold",
        })
        _plt = plt
        return plt
    except ImportError:
        return None


def savefig(fig, out_dir: Path, name: str, formats: list[str]) -> None:
    for ext in formats:
        fig.savefig(out_dir / f"{name}.{ext}", bbox_inches="tight", dpi=150)
    import matplotlib.pyplot as plt
    plt.close(fig)


# --------------------------------------------------------------------------
# IO helpers
# --------------------------------------------------------------------------

def load_combo_bench(combo_dir: Path, include_warmup: bool = False,
                     drop_first_n: int = 0) -> list[dict[str, Any]]:
    """Load the combo's own bench_*.jsonl. Mirrors load_bench() semantics in
    paperTables.py (filter warmup, drop first N iter per cell)."""
    files = sorted(combo_dir.glob("bench_*.jsonl"))
    if not files:
        return []
    rows: list[dict[str, Any]] = []
    for line in files[0].read_text().splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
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


def load_combo_stats(combo_dir: Path) -> list[dict[str, Any]]:
    """Load the combo's pi_remote_stats_*.jsonl (SSH sampler)."""
    files = sorted(combo_dir.glob("pi_remote_stats_*.jsonl"))
    if not files:
        return []
    out: list[dict[str, Any]] = []
    for line in files[0].read_text().splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "error" in r:
            continue
        out.append(r)
    return out


def throughput(row: dict[str, Any]) -> float | None:
    """Server-reported throughput in MB/s; field name varies by mode."""
    sm = row.get("server_metrics") or {}
    for key in ("throughputMB_s", "throughputMBps"):
        v = sm.get(key)
        if isinstance(v, (int, float)):
            return float(v)
    return None


# --------------------------------------------------------------------------
# Statistics (stdlib only)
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
        return {"n": 0, "mean": nan, "std": nan, "min": nan, "max": nan,
                "p50": nan, "p99": nan, "conv": nan}
    mean = sum(values_in_order) / n
    var = sum((v - mean) ** 2 for v in values_in_order) / (n - 1) if n > 1 else 0.0
    sv = sorted(values_in_order)
    return {"n": n, "mean": mean, "std": math.sqrt(var),
            "min": sv[0], "max": sv[-1],
            "p50": _percentile(sv, 50), "p99": _percentile(sv, 99),
            "conv": _convergence_delta(values_in_order)}


# --------------------------------------------------------------------------
# Number formatting
# --------------------------------------------------------------------------

def f3(x): return "--" if x != x else f"{x:.2f}"
def f1pct(x): return "--" if x != x else f"{x:.2f}"
def fmb(b): return "--" if b != b else f"{b / 1024 / 1024:.2f}"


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
# Generic table emitters (plain-text grid + LaTeX)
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
    esc_header = (lambda s: s.replace("%", r"\%")
                           .replace("±", r"$\pm$").replace("°", r"$^{\circ}$"))
    esc_cell = (lambda s: s.replace("_", r"\_").replace("%", r"\%")
                         .replace("±", r"$\pm$").replace("°", r"$^{\circ}$"))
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
# Combo metadata
# --------------------------------------------------------------------------

_COMBO_RE = re.compile(r"^e(?P<e>\d+)_k(?P<k>\d+)_f(?P<f>\d+)$")


def parse_combo_dirname(name: str) -> tuple[int, int, int] | None:
    m = _COMBO_RE.match(name)
    if not m:
        return None
    return int(m.group("k")), int(m.group("e")), int(m.group("f"))


def combo_blurb(k: int, e: int, f: int = 2) -> str:
    """Short LaTeX-safe descriptor used in every caption."""
    return f"$(k{{=}}{k}, e{{=}}{e}, f{{=}}{f})$"


# --------------------------------------------------------------------------
# Table 1 -- Throughput vs payload size (core + full), this combo only
# --------------------------------------------------------------------------

def table1(rows, out_dir, plot_formats, combo_tag: str):
    headers = ["Payload - Mode", "Thr ± σ (MB/s)", "Min", "Max",
               "p99", "p50", "DConv%"]
    sizes = list(SIZE_ORDER)
    grid_rows, rule_after = [], None
    series = {"core": {}, "full": {}}

    for mode in ["core", "full"]:
        for size in sizes:
            vals = [throughput(r) for r in rows
                    if r["mode"] == mode and r["size_label"] == size]
            vals = [v for v in vals if v is not None]
            s = summarize(vals)
            series[mode][size] = s
            grid_rows.append([f"{format_size(size)} - {format_mode(mode)}",
                              f"{f3(s['mean'])} ± {f3(s['std'])}",
                              f3(s["min"]), f3(s["max"]), f3(s["p99"]),
                              f3(s["p50"]), f1pct(s["conv"])])
        if mode == "core":
            rule_after = len(grid_rows) - 1

    print_grid(f"Table 1 -- Throughput vs payload size  [{combo_tag}]",
               headers, grid_rows)
    tex = latex_table(
        caption=(f"System throughput (MB/s) versus payload size for the "
                 f"core and full pipelines at the {combo_tag} "
                 f"configuration, pooled over both payload encodings."),
        label=f"tab:throughput-vs-size-{combo_tag.replace(' ', '').replace('=', '').replace(',', '-')}",
        col_spec="l rrrrr r",
        headers=headers, rows=grid_rows,
        group_rules_after=[rule_after] if rule_after is not None else [])
    (out_dir / "table1_throughput_vs_size.tex").write_text(tex)

    if plot_formats:
        _plot_table1(series, sizes, out_dir, plot_formats, combo_tag)


def _plot_table1(series, sizes, out_dir, fmts, combo_tag):
    plt = setup_mpl()
    if plt is None:
        return
    xs = sizes
    x = list(range(len(xs)))
    fig, ax = plt.subplots(figsize=(11, 6.5))
    for mode, color in (("core", "tab:blue"), ("full", "tab:red")):
        m = [series[mode].get(s, {}).get("mean", float("nan")) for s in xs]
        e = [series[mode].get(s, {}).get("std", float("nan")) for s in xs]
        ax.errorbar(x, m, yerr=e, marker="o", capsize=3, color=color,
                    label=f"{format_mode(mode)} mean ± σ")
    ax.set_yscale("log")
    ax.set_xticks(x)
    ax.set_xticklabels([format_size(s) for s in xs], rotation=30, ha="right",
                       fontweight="bold")
    ax.set_xlabel("Payload size")
    ax.set_ylabel("Throughput (MB/s, log scale)")
    ax.set_title(f"Throughput vs payload size  [{combo_tag}]")
    ax.legend(loc="best", framealpha=0.9)
    ax.grid(True, alpha=0.3, which="both")
    savefig(fig, out_dir, "table1_throughput_vs_size", fmts)


# --------------------------------------------------------------------------
# Table 3 -- Memory footprint (per-combo SSH sampler data + this combo's gc.logs)
# --------------------------------------------------------------------------

def _role_for_host(host: str, register_ip: str) -> str:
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


def _extract_heap_from_gc_log(path: Path) -> dict[str, float]:
    """Peak used heap (max heap_before) and peak committed (max heap_total)
    from a single gc.log file. Same parser convention as paperTables.py."""
    re_heap = re.compile(
        r"\]\[info\]\[gc\s*\]\s+GC\(\d+\)\s+Pause\s+\w+(?:\s+\(\w+\))?"
        r"\s+\([^)]+\)\s+(?P<heap>\S+)\s+\d+[.,]\d+ms")
    re_delta = re.compile(
        r"^(?P<b>\d+(?:[.,]\d+)?)([KMGkmg])?"
        r"->(?P<a>\d+(?:[.,]\d+)?)([KMGkmg])?"
        r"\((?P<t>\d+(?:[.,]\d+)?)([KMGkmg])?\)$")
    SCALE = {"K": 1024.0, "M": 1024.0 ** 2, "G": 1024.0 ** 3, "": 1.0}

    def parse_token(num_str: str, suf: str | None) -> float:
        return float(num_str.replace(",", ".")) * SCALE[(suf or "").upper()]

    peak_used = 0.0
    peak_total = 0.0
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return {"peak_used_mb": 0.0, "peak_committed_mb": 0.0}
    for line in text.splitlines():
        m = re_heap.search(line)
        if not m:
            continue
        d = re_delta.match(m.group("heap"))
        if not d:
            continue
        before = parse_token(d.group("b"), d.group(2))
        total = parse_token(d.group("t"), d.group(6))
        if before > peak_used:
            peak_used = before
        if total > peak_total:
            peak_total = total
    return {"peak_used_mb": peak_used / 1024 ** 2,
            "peak_committed_mb": peak_total / 1024 ** 2}


def table3(samples, combo_dir, ram_gb: float, register_ip: str,
           out_dir, plot_formats, combo_tag: str):
    if not samples:
        print(f"[Table 3] no SSH stats samples for {combo_tag}; skipped.")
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

    # Per-combo heap stats: scan THIS combo's per_node/*_gc.log
    heap_by_role = {}
    per_node = combo_dir / "per_node"
    if per_node.is_dir():
        for role in ("nodo01", "nodo02", "nodo03", "nodo04", "register"):
            gc_path = per_node / f"{role}_gc.log"
            if gc_path.is_file():
                heap_by_role[role] = _extract_heap_from_gc_log(gc_path)

    hosts = sorted(set(jv) | set(mg) | set(su),
                   key=lambda h: _role_for_host(h, register_ip))
    device_labels = [_role_for_host(h, register_ip) for h in hosts]

    per_device = []
    plot_data = []
    for h, label in zip(hosts, device_labels):
        jv_peak = max(jv[h]) if jv[h] else float("nan")
        jv_mean = (sum(jv[h]) / len(jv[h])) if jv[h] else float("nan")
        mg_peak = max(mg[h]) if mg[h] else float("nan")
        sys_peak = max(su[h]) if su[h] else float("nan")
        pct = (sys_peak / ram_bytes * 100.0) if sys_peak == sys_peak else float("nan")
        heap = heap_by_role.get(label, {})
        heap_peak = heap.get("peak_used_mb", float("nan")) or float("nan")
        heap_committed = heap.get("peak_committed_mb", float("nan")) or float("nan")
        cpu_peak = max(cpu[h]) if cpu[h] else float("nan")
        cpu_mean = (sum(cpu[h]) / len(cpu[h])) if cpu[h] else float("nan")
        temp_peak = max(temp[h]) if temp[h] else float("nan")
        temp_mean = (sum(temp[h]) / len(temp[h])) if temp[h] else float("nan")
        load1_peak = max(load1[h]) if load1[h] else float("nan")
        nrx = (max(net_rx[h]) - min(net_rx[h])) if net_rx[h] else float("nan")
        ntx = (max(net_tx[h]) - min(net_tx[h])) if net_tx[h] else float("nan")
        net_total_gb = (nrx + ntx) / (1024 ** 3) if (nrx == nrx and ntx == ntx) else float("nan")
        per_device.append({
            "label": label,
            "heap_peak_mb": heap_peak, "heap_committed_mb": heap_committed,
            "jv_peak": jv_peak, "jv_mean": jv_mean,
            "mg_peak": mg_peak, "sys_peak": sys_peak, "pct": pct,
            "cpu_peak": cpu_peak, "cpu_mean": cpu_mean,
            "temp_peak": temp_peak, "temp_mean": temp_mean,
            "load1_peak": load1_peak, "net_total_gb": net_total_gb,
        })
        plot_data.append((label, heap_peak, jv_peak, mg_peak, sys_peak))

    headers = ["Metric"] + device_labels

    def _f(val, fmt="{:.2f}"):
        return fmt.format(val) if val == val else "--"

    metric_specs = [
        ("Heap peak (MB)",
         lambda d: (f"{d['heap_peak_mb']:.2f}"
                    if d["heap_peak_mb"] == d["heap_peak_mb"]
                    and d["heap_peak_mb"] > 0 else "--"), "mem"),
        ("Heap committed (MB)",
         lambda d: (f"{d['heap_committed_mb']:.2f}"
                    if d["heap_committed_mb"] == d["heap_committed_mb"]
                    and d["heap_committed_mb"] > 0 else "--"), "mem"),
        ("JVM RSS peak (MB)",     lambda d: fmb(d["jv_peak"]),  "mem"),
        ("JVM RSS mean (MB)",     lambda d: fmb(d["jv_mean"]),  "mem"),
        ("MongoDB RSS peak (MB)", lambda d: fmb(d["mg_peak"]),  "mem"),
        ("Sys used peak (MB)",    lambda d: fmb(d["sys_peak"]), "mem"),
        (f"% of {ram_gb:.0f} GB",  lambda d: f1pct(d["pct"]),    "mem"),
        ("Java CPU peak (%)",     lambda d: _f(d["cpu_peak"],  "{:.1f}"), "cpu"),
        ("Java CPU mean (%)",     lambda d: _f(d["cpu_mean"],  "{:.1f}"), "cpu"),
        ("Temp peak (°C)",        lambda d: _f(d["temp_peak"], "{:.1f}"), "temp"),
        ("Temp mean (°C)",        lambda d: _f(d["temp_mean"], "{:.1f}"), "temp"),
        ("Load1 peak",            lambda d: _f(d["load1_peak"], "{:.2f}"), "load"),
        ("Net traffic total (GB)", lambda d: _f(d["net_total_gb"]),       "load"),
    ]
    grid_rows = [[name] + [val_fn(dev) for dev in per_device]
                 for name, val_fn, _ in metric_specs]
    group_rules = []
    for i, (_, _, gid) in enumerate(metric_specs[:-1]):
        if gid != metric_specs[i + 1][2]:
            group_rules.append(i)

    print_grid(f"Table 3 -- System utilization (4 GB device)  [{combo_tag}]",
               headers, grid_rows)

    col_spec = "l " + " ".join(["r"] * len(device_labels))
    tex = latex_table(
        caption=(f"Per-node system utilization at the {combo_tag} configuration "
                 f"of the sweep, sampled by the SSH instrumentation every "
                 f"$2$~seconds for the duration of this combo. Heap peak / "
                 f"committed are derived from the per-combo \\texttt{{gc.log}}; "
                 f"all other rows are OS-level peaks / means."),
        label=f"tab:memory-footprint-{combo_tag.replace(' ', '').replace('=', '').replace(',', '-')}",
        col_spec=col_spec, headers=headers, rows=grid_rows,
        group_rules_after=group_rules)
    (out_dir / "table3_memory_footprint.tex").write_text(tex)

    if plot_formats:
        _plot_table3(plot_data, ram_gb, out_dir, plot_formats, combo_tag)


def _plot_table3(plot_data, ram_gb, out_dir, fmts, combo_tag):
    plt = setup_mpl()
    if plt is None:
        return
    labels = [d[0] for d in plot_data]
    heap = [(d[1] if d[1] == d[1] else 0.0) for d in plot_data]
    jv = [d[2] / 1024 / 1024 for d in plot_data]
    mg = [d[3] / 1024 / 1024 for d in plot_data]
    non_heap = [max(0.0, jv_i - h_i) for h_i, jv_i in zip(heap, jv)]
    x = list(range(len(labels)))
    fig, ax = plt.subplots(figsize=(11, 7))
    ax.bar(x, heap, color="#1f77b4", label="JVM heap")
    ax.bar(x, non_heap, bottom=heap, color="#aec7e8",
           label="JVM non-heap")
    ax.bar(x, mg, bottom=[h + n for h, n in zip(heap, non_heap)],
           color="#2ca02c", label="MongoDB RSS")
    ax.axhline(ram_gb * 1024, color="red", ls="--", lw=1.5,
               label=f"{ram_gb:.0f} GB RAM")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, rotation=20, ha="right", fontweight="bold")
    ax.set_ylabel("Resident memory (MB)")
    ax.set_title(f"Memory footprint  [{combo_tag}]")
    ax.legend(loc="best", framealpha=0.9)
    savefig(fig, out_dir, "table3_memory_footprint", fmts)


# --------------------------------------------------------------------------
# Table 5 -- AES-128 platform ceiling (this combo's aes-baseline rows)
# --------------------------------------------------------------------------

def table5(rows, out_dir, plot_formats, combo_tag: str):
    headers = ["Payload", "AES Thr (MB/s)", "σ", "Min", "Max",
               "p99", "p50", "DConv%"]
    grid_rows, series = [], {}
    for size in SIZE_ORDER:
        vals = [throughput(r) for r in rows
                if r["mode"] == "aes-baseline" and r["size_label"] == size]
        vals = [v for v in vals if v is not None]
        s = summarize(vals)
        series[size] = s
        grid_rows.append([format_size(size), f3(s["mean"]), f3(s["std"]),
                          f3(s["min"]), f3(s["max"]), f3(s["p99"]),
                          f3(s["p50"]), f1pct(s["conv"])])

    print_grid(f"Table 5 -- AES-128 platform ceiling  [{combo_tag}]",
               headers, grid_rows)
    tex = latex_table(
        caption=(f"AES-128-CBC software ceiling at the {combo_tag} configuration. "
                 f"The \\texttt{{aes-baseline}} mode is a pure AES loop through "
                 f"the JVM JCE provider (no fragmentation, AONT, storage, "
                 f"network)."),
        label=f"tab:aes-ceiling-{combo_tag.replace(' ', '').replace('=', '').replace(',', '-')}",
        col_spec="l rrrrrr r", headers=headers, rows=grid_rows)
    (out_dir / "table5_aes_ceiling.tex").write_text(tex)

    if plot_formats:
        _plot_line_vs_size(series, out_dir, "table5_aes_ceiling",
                           f"AES-128 ceiling  [{combo_tag}]",
                           "#9467bd", "AES-128-CBC", plot_formats)


# --------------------------------------------------------------------------
# Table 6 -- Core-mode cost decomposition (breakdown mode of this combo)
# --------------------------------------------------------------------------

def phase_val(row, key):
    v = row.get("server_metrics", {}).get(key)
    return float(v) if isinstance(v, (int, float)) else None


def table6(rows, out_dir, plot_formats, combo_tag: str):
    headers = ["Payload", "Frag", "AES", "Re-serialize", "AONT XOR", "Total (ms)"]
    grid_rows, pct_series = [], {}
    PHK = ["phase1_split_ms", "phase2_aes_ms", "phase3_assembly_ms",
           "phase4_aont_ms"]

    for size in SIZE_ORDER:
        subset = [r for r in rows if r["mode"] == "breakdown"
                  and r["size_label"] == size]
        if not subset:
            continue
        means = {}
        for key in PHK:
            vals = [phase_val(r, key) for r in subset]
            vals = [v for v in vals if v is not None]
            means[key] = (sum(vals) / len(vals)) if vals else float("nan")
        total = sum(v for v in means.values() if v == v)
        if total <= 0:
            continue
        pct = {k: (v / total * 100.0 if v == v else float("nan"))
               for k, v in means.items()}
        pct_series[size] = pct
        grid_rows.append([
            format_size(size),
            f"{means['phase1_split_ms']:.2f} ({pct['phase1_split_ms']:.1f}%)",
            f"{means['phase2_aes_ms']:.2f} ({pct['phase2_aes_ms']:.1f}%)",
            f"{means['phase3_assembly_ms']:.2f} ({pct['phase3_assembly_ms']:.1f}%)",
            f"{means['phase4_aont_ms']:.2f} ({pct['phase4_aont_ms']:.1f}%)",
            f"{total:.2f}",
        ])

    if not grid_rows:
        print(f"[Table 6] no breakdown data for {combo_tag}; skipping.")
        return

    print_grid(f"Table 6 -- Core-mode cost decomposition  [{combo_tag}]",
               headers, grid_rows)
    tex = latex_table(
        caption=(f"Core-mode phase breakdown at the {combo_tag} configuration. "
                 f"Cells: mean ms (\\% of core time) for fragmentation, AES, "
                 f"re-serialisation, and the AONT XOR pass."),
        label=f"tab:core-breakdown-{combo_tag.replace(' ', '').replace('=', '').replace(',', '-')}",
        col_spec="l ccccc", headers=headers, rows=grid_rows)
    (out_dir / "table6_core_breakdown.tex").write_text(tex)

    if plot_formats:
        _plot_table6(pct_series, out_dir, plot_formats, combo_tag)


def _plot_table6(pct_series, out_dir, fmts, combo_tag):
    plt = setup_mpl()
    if plt is None:
        return
    sizes = [s for s in SIZE_ORDER if s in pct_series]
    if not sizes:
        return
    PHASES = [("phase1_split_ms", "Fragmentation", "#1f77b4"),
              ("phase2_aes_ms", "AES", "#d62728"),
              ("phase3_assembly_ms", "Re-serialize", "#2ca02c"),
              ("phase4_aont_ms", "AONT XOR", "#ff7f0e")]
    x = list(range(len(sizes)))
    bottoms = [0.0] * len(sizes)
    fig, ax = plt.subplots(figsize=(11, 7))
    for key, label, color in PHASES:
        vals = [pct_series[s][key] for s in sizes]
        ax.bar(x, vals, bottom=bottoms, color=color, label=label)
        bottoms = [b + v for b, v in zip(bottoms, vals)]
    ax.set_xticks(x)
    ax.set_xticklabels([format_size(s) for s in sizes], rotation=30, ha="right",
                       fontweight="bold")
    ax.set_xlabel("Payload size")
    ax.set_ylabel("Share of core time (%)")
    ax.set_title(f"Core-mode phase breakdown  [{combo_tag}]")
    ax.legend(loc="best", framealpha=0.9)
    ax.set_ylim(0, 100)
    savefig(fig, out_dir, "table6_core_breakdown", fmts)


# --------------------------------------------------------------------------
# Table 7 -- Core-mode algorithm-only throughput (this combo)
# --------------------------------------------------------------------------

def table7(rows, out_dir, plot_formats, combo_tag: str):
    headers = ["Payload", "Core Thr (MB/s)", "σ", "Min", "Max", "p99", "p50"]
    grid_rows, series = [], {}
    for size in SIZE_ORDER:
        vals = [throughput(r) for r in rows
                if r["mode"] == "core" and r["size_label"] == size]
        vals = [v for v in vals if v is not None]
        s = summarize(vals)
        series[size] = s
        grid_rows.append([format_size(size), f3(s["mean"]), f3(s["std"]),
                          f3(s["min"]), f3(s["max"]), f3(s["p99"]),
                          f3(s["p50"])])

    print_grid(f"Table 7 -- Core-mode algorithm-only  [{combo_tag}]",
               headers, grid_rows)
    tex = latex_table(
        caption=(f"Core-mode throughput at the {combo_tag} configuration, "
                 f"derived from the server-side \\texttt{{coreTimeMs}}: "
                 f"network-free and storage-free by construction."),
        label=f"tab:core-algoonly-{combo_tag.replace(' ', '').replace('=', '').replace(',', '-')}",
        col_spec="l rrrrrr", headers=headers, rows=grid_rows)
    (out_dir / "table7_core_algoonly.tex").write_text(tex)

    if plot_formats:
        _plot_line_vs_size(series, out_dir, "table7_core_algoonly",
                           f"Core-mode algorithm-only  [{combo_tag}]",
                           "#1f77b4", "core (network-free)", plot_formats)


# --------------------------------------------------------------------------
# Table 10 -- Tail latency per (mode, payload), this combo
# --------------------------------------------------------------------------

def table10(rows, out_dir, plot_formats, combo_tag: str):
    headers = ["Mode - Payload", "n", "p50 (ms)", "p95 (ms)", "p99 (ms)",
               "p99.9 (ms)", "max (ms)", "server p99 (ms)"]
    sizes = list(SIZE_ORDER)
    modes_order = ["core", "full", "breakdown",
                   "full-encryption", "full-encryption-full", "aes-baseline"]
    PCTS = [50.0, 95.0, 99.0, 99.9]
    grid_rows, group_rules = [], []
    plot_series: dict[str, dict[str, dict[str, float]]] = {}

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
            pct = {p: _percentile(client, p) for p in PCTS}
            srv_p99 = float("nan")
            if mode in ("full", "full-encryption-full"):
                srv = sorted(float((r.get("server_metrics") or {})
                                   .get("processingTimeMs", float("nan")))
                             for r in mode_rows if r["size_label"] == size)
                srv = [v for v in srv if v == v]
                if srv:
                    srv_p99 = _percentile(srv, 99.0)
            grid_rows.append([f"{format_mode(mode)} - {format_size(size)}",
                              str(len(client)),
                              f3(pct[50.0]), f3(pct[95.0]), f3(pct[99.0]),
                              f3(pct[99.9]), f3(client[-1]), f3(srv_p99)])
            plot_series[mode][size] = {"p50": pct[50.0], "p99": pct[99.0],
                                       "p999": pct[99.9], "max": client[-1]}
        if last_mode is not None:
            group_rules.append(len(grid_rows) - len(plot_series[mode]) - 1)
        last_mode = mode

    print_grid(f"Table 10 -- Tail latency per (mode, payload)  [{combo_tag}]",
               headers, grid_rows)
    tex = latex_table(
        caption=(f"Client-side tail latency per processing mode and payload "
                 f"size at the {combo_tag} configuration. "
                 f"\\texttt{{client\\_total\\_ms}} is the Mac-side wall-clock "
                 f"time of the POST round-trip."),
        label=f"tab:tail-latency-{combo_tag.replace(' ', '').replace('=', '').replace(',', '-')}",
        col_spec="l r rrrrr r", headers=headers, rows=grid_rows,
        group_rules_after=group_rules)
    (out_dir / "table10_tail_latency.tex").write_text(tex)

    if plot_formats:
        _plot_table10(plot_series, sizes, out_dir, plot_formats, combo_tag)


def _plot_table10(series, sizes, out_dir, fmts, combo_tag):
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
        ax.plot(x, p50, "o--", color=colors[mode], alpha=0.7,
                label=f"{format_mode(mode)} p50")
        ax.plot(x, p99, "s-", color=colors[mode], linewidth=2,
                label=f"{format_mode(mode)} p99")
    ax.set_yscale("log")
    ax.set_xticks(x)
    ax.set_xticklabels([format_size(s) for s in sizes], rotation=30, ha="right",
                       fontweight="bold")
    ax.set_xlabel("Payload size")
    ax.set_ylabel("Latency (ms, log scale)")
    ax.set_title(f"Tail latency p50/p99  [{combo_tag}]")
    ax.legend(loc="best", framealpha=0.9)
    ax.grid(True, alpha=0.3, which="both")
    savefig(fig, out_dir, "table10_tail_latency", fmts)


# --------------------------------------------------------------------------
# Table 11 -- GC behavior for this combo only
# --------------------------------------------------------------------------

_GC_SUMMARY_RE = re.compile(
    r"\[(?P<iso>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+[+-]\d{4})\]"
    r"\[[^\]]+\]\[info\]\[gc\s*\]\s+GC\(\d+\)\s+"
    r"Pause\s+(?P<kind>\w+)(?:\s+\((?P<sub>\w+)\))?"
    r"\s+\([^)]+\)\s+\S+\s+(?P<dur>\d+[.,]\d+)ms")


def _parse_gc_log(path: Path) -> list[dict[str, Any]]:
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
        events.append({"kind": m.group("kind"), "duration_ms": dur})
    return events


def table11(combo_dir: Path, out_dir, plot_formats, combo_tag: str):
    role_order = ["nodo01", "nodo02", "nodo03", "nodo04", "register"]
    per_node = combo_dir / "per_node"
    if not per_node.is_dir():
        print(f"[Table 11] no per_node dir for {combo_tag}; skipped.")
        return

    headers = ["Role", "GC events", "Young", "Mixed", "Full",
               "Total pause (ms)", "Mean (ms)", "p99 (ms)", "Max (ms)"]
    grid_rows, plot_data = [], {}
    for role in role_order:
        gc_path = per_node / f"{role}_gc.log"
        if not gc_path.is_file():
            continue
        events = _parse_gc_log(gc_path)
        if not events:
            grid_rows.append([role, "0", "0", "0", "0", "0.00",
                              "--", "--", "--"])
            continue
        durs = sorted(e["duration_ms"] for e in events)
        young = sum(1 for e in events if e["kind"] == "Young")
        mixed = sum(1 for e in events if e["kind"] == "Mixed")
        full = sum(1 for e in events if e["kind"] == "Full")
        total = sum(durs)
        mean = total / len(durs)
        grid_rows.append([role, str(len(events)),
                          str(young), str(mixed), str(full),
                          f3(total), f3(mean),
                          f3(_percentile(durs, 99.0)), f3(durs[-1])])
        plot_data[role] = {"durations": durs, "total": total}

    if not grid_rows:
        print(f"[Table 11] no gc.log events for {combo_tag}; skipped.")
        return

    print_grid(f"Table 11 -- GC behavior per Pi role  [{combo_tag}]",
               headers, grid_rows)
    tex = latex_table(
        caption=(f"JVM G1 pause events observed during the {combo_tag} "
                 f"combo, parsed from the per-node \\texttt{{gc.log}} files "
                 f"in this combo's \\texttt{{per\\_node/}}."),
        label=f"tab:gc-behavior-{combo_tag.replace(' ', '').replace('=', '').replace(',', '-')}",
        col_spec="l rrrrr rrrr", headers=headers, rows=grid_rows)
    (out_dir / "table11_gc_behavior.tex").write_text(tex)

    if plot_formats:
        _plot_table11(plot_data, out_dir, plot_formats, combo_tag)


def _plot_table11(plot_data, out_dir, fmts, combo_tag):
    plt = setup_mpl()
    if plt is None:
        return
    roles = list(plot_data.keys())
    if not roles:
        return
    fig, (axL, axR) = plt.subplots(1, 2, figsize=(14, 6))
    totals = [plot_data[r]["total"] for r in roles]
    axL.bar(range(len(roles)), totals, color="tab:purple", alpha=0.8)
    axL.set_xticks(range(len(roles)))
    axL.set_xticklabels([r.upper() for r in roles], rotation=20, ha="right",
                        fontweight="bold")
    axL.set_ylabel("Total GC pause (ms)")
    axL.set_title("Cumulative pause per Pi")
    axL.grid(True, alpha=0.3, axis="y")
    distros = [plot_data[r]["durations"] for r in roles]
    axR.boxplot(distros, labels=[r.upper() for r in roles], showfliers=True)
    axR.set_yscale("log")
    axR.set_ylabel("Single-pause duration (ms, log)")
    axR.set_title("Per-pause distribution")
    axR.grid(True, alpha=0.3, axis="y", which="both")
    for lbl in axR.get_xticklabels():
        lbl.set_fontweight("bold")
        lbl.set_rotation(20)
        lbl.set_ha("right")
    fig.suptitle(f"GC behavior  [{combo_tag}]", fontsize=20, fontweight="bold")
    savefig(fig, out_dir, "table11_gc_behavior", fmts)


# --------------------------------------------------------------------------
# Table 12 -- Cold-vs-warm at (full, json, 1kb) for this combo
# --------------------------------------------------------------------------

def table12(rows_with_warmup, out_dir, combo_tag: str):
    cold, warm = [], []
    for r in rows_with_warmup:
        if r.get("mode") != "full" or r.get("format") != "json" \
                or r.get("size_label") != "1kb":
            continue
        ms = r.get("client_total_ms")
        if not isinstance(ms, (int, float)):
            continue
        (cold if r.get("warmup") else warm).append(float(ms))

    if not cold:
        print(f"[Table 12] no warmup rows for {combo_tag}; skipped.")
        return

    warm_first5 = warm[:5]
    cold_mean = sum(cold) / len(cold)
    warm5_mean = sum(warm_first5) / len(warm_first5) if warm_first5 else float("nan")
    warm_mean = sum(warm) / len(warm) if warm else float("nan")
    ratio = cold_mean / warm_mean if warm_mean and warm_mean == warm_mean else float("nan")

    headers = ["Config", "Cold mean (ms)", "Warm mean n=5 (ms)",
               "Warm mean n=50 (ms)", "Overhead (cold/warm)"]
    grid_rows = [[combo_tag, f3(cold_mean), f3(warm5_mean), f3(warm_mean),
                  f3(ratio)]]
    print_grid(f"Table 12 -- Cold-vs-warm at (full, json, 1kb)  [{combo_tag}]",
               headers, grid_rows)
    tex = latex_table(
        caption=(f"JVM cold-start overhead at the {combo_tag} configuration, "
                 f"measured on the (\\texttt{{full}}, \\textsc{{JSON}}, "
                 f"$1$~kB) cell that immediately follows the JVM warm-up."),
        label=f"tab:cold-vs-warm-{combo_tag.replace(' ', '').replace('=', '').replace(',', '-')}",
        col_spec="l rrrr", headers=headers, rows=grid_rows)
    (out_dir / "table12_cold_vs_warm.tex").write_text(tex)


# --------------------------------------------------------------------------
# Table 13 -- JIT convergence (within-JVM) per (mode, payload), this combo
# --------------------------------------------------------------------------

def table13(rows_with_warmup, out_dir, plot_formats, combo_tag: str):
    modes = ["core", "full"]
    sizes = list(SIZE_ORDER)
    by_subcell: dict[tuple, list[tuple[int, float]]] = defaultdict(list)
    for r in rows_with_warmup:
        if r.get("warmup"):
            continue
        if r.get("mode") not in modes:
            continue
        if r.get("size_label") not in sizes:
            continue
        it = r.get("iteration")
        thr = throughput(r)
        if thr is None or not isinstance(it, int):
            continue
        by_subcell[(r["mode"], r.get("format"), r["size_label"])].append((it, thr))

    per_cell: dict[tuple, list[float]] = defaultdict(list)
    for (mode, fmt, size), iter_thr in by_subcell.items():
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
        print(f"[Table 13] no JIT data for {combo_tag}; skipped.")
        return

    headers = ["Mode", "Payload", "n sub-cells",
               "JIT improv. % (median)", "IQR Q1, Q3 (%)"]
    grid_rows, group_rules = [], []
    for m_idx, mode in enumerate(modes):
        for size_idx, size in enumerate(sizes):
            improvements = sorted(per_cell.get((mode, size), []))
            mode_cell = format_mode(mode) if size_idx == 0 else ""
            if not improvements:
                grid_rows.append([mode_cell, format_size(size),
                                  "0", "--", "--"])
                continue
            n = len(improvements)
            median = _percentile(improvements, 50.0)
            q1 = _percentile(improvements, 25.0)
            q3 = _percentile(improvements, 75.0)
            grid_rows.append([mode_cell, format_size(size), str(n),
                              f"{median:+.2f}",
                              f"({q1:+.2f}, {q3:+.2f})"])
        if m_idx < len(modes) - 1:
            group_rules.append(len(grid_rows) - 1)

    print_grid(f"Table 13 -- JIT convergence  [{combo_tag}]",
               headers, grid_rows)
    tex = latex_table(
        caption=(f"Within-JVM JIT convergence indicator at the {combo_tag} "
                 f"configuration. Per $(\\text{{mode}}, \\text{{payload}})$ "
                 f"cell: median (and IQR) of the relative throughput shift "
                 f"between iter 1--10 and iter 41--50, computed within each "
                 f"50-iteration block."),
        label=f"tab:jit-convergence-{combo_tag.replace(' ', '').replace('=', '').replace(',', '-')}",
        col_spec="l l r r l", headers=headers, rows=grid_rows,
        group_rules_after=group_rules)
    (out_dir / "table13_jit_convergence.tex").write_text(tex)

    if plot_formats:
        _plot_table13(per_cell, modes, sizes, out_dir, plot_formats, combo_tag)


def _plot_table13(per_cell, modes, sizes, out_dir, fmts, combo_tag):
    plt = setup_mpl()
    if plt is None:
        return
    import numpy as np
    n_mode, n_size = len(modes), len(sizes)
    M = np.full((n_mode, n_size), np.nan)
    for i, mode in enumerate(modes):
        for j, size in enumerate(sizes):
            imp = per_cell.get((mode, size), [])
            if imp:
                M[i, j] = _percentile(sorted(imp), 50.0)
    masked = np.ma.masked_invalid(M)
    if masked.count() == 0:
        return
    vabs = max(abs(float(masked.min())), abs(float(masked.max())), 1.0)
    fig, ax = plt.subplots(figsize=(13, 4.2))
    im = ax.imshow(masked, aspect="auto", cmap="RdBu_r",
                   vmin=-vabs, vmax=vabs)
    cbar = fig.colorbar(im, ax=ax, pad=0.02)
    cbar.set_label("JIT improvement % (median)", fontweight="bold", fontsize=20)
    for i in range(n_mode):
        for j in range(n_size):
            v = M[i, j]
            if v != v:
                continue
            ax.text(j, i, f"{v:+.1f}%", ha="center", va="center",
                    fontsize=17, fontweight="bold")
    ax.set_xticks(range(n_size))
    ax.set_xticklabels([format_size(s) for s in sizes], rotation=30, ha="right",
                       fontweight="bold")
    ax.set_yticks(range(n_mode))
    ax.set_yticklabels([format_mode(m) for m in modes], fontweight="bold")
    ax.set_xlabel("Payload size")
    ax.set_ylabel("Mode")
    ax.set_title(f"JIT convergence  [{combo_tag}]")
    savefig(fig, out_dir, "table13_jit_convergence", fmts)


# --------------------------------------------------------------------------
# Table -- JSON vs multipart throughput comparison, this combo
# --------------------------------------------------------------------------

def _server_time_ms(row):
    """Server-reported processing time in ms, regardless of mode (mirrors
    the helper in paperTables.py). Full mode emits processingTimeMs;
    core/full-encryption/aes-baseline emit coreTimeMs and (redundantly)
    totalTimeMs."""
    sm = row.get("server_metrics") or {}
    for key in ("processingTimeMs", "totalTimeMs", "coreTimeMs"):
        v = sm.get(key)
        if isinstance(v, (int, float)):
            return float(v)
    return None


def table_json_vs_multipart(rows, out_dir, plot_formats, combo_tag: str):
    sizes = list(SIZE_ORDER)
    # 'breakdown' intentionally excluded: its per-phase decomposition is not
    # comparable to a single Mode-level throughput number on the format axis
    # (mirrors the choice in paperTables.py for the sweep-level table).
    modes = ["full", "core",
             "full-encryption", "full-encryption-full", "aes-baseline"]
    # Collect throughput and processing-time samples per (mode, format, size).
    # Both are needed: the throughput shows the server-reported metric
    # (potentially misleading on the multipart path because input_size_bytes
    # is the Base64-inflated envelope), the ms column shows the wall-time
    # that disambiguates whether an apparent advantage is a true gain.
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

    headers = ["Mode", "Payload",
               "JSON (MB/s)", "multipart (MB/s)",
               "JSON (ms)", "multipart (ms)"]
    grid_rows, group_rules = [], []
    for m_idx, mode in enumerate(modes):
        any_mode = False
        for size_idx, size in enumerate(sizes):
            j_thr = agg_thr.get((mode, "json", size), [])
            f_thr = agg_thr.get((mode, "files", size), [])
            j_ms_v = agg_ms.get((mode, "json", size), [])
            f_ms_v = agg_ms.get((mode, "files", size), [])
            mode_cell = format_mode(mode) if size_idx == 0 else ""
            if not j_thr or not f_thr:
                continue
            any_mode = True
            j_thr_mean = sum(j_thr) / len(j_thr)
            f_thr_mean = sum(f_thr) / len(f_thr)
            j_ms_mean = sum(j_ms_v) / len(j_ms_v) if j_ms_v else float("nan")
            f_ms_mean = sum(f_ms_v) / len(f_ms_v) if f_ms_v else float("nan")
            grid_rows.append([mode_cell, format_size(size),
                              f3(j_thr_mean), f3(f_thr_mean),
                              f3(j_ms_mean), f3(f_ms_mean)])
        if any_mode and m_idx < len(modes) - 1:
            group_rules.append(len(grid_rows) - 1)

    if not grid_rows:
        print(f"[Table json-vs-multipart] no data for {combo_tag}; skipped.")
        return

    print_grid(f"Table -- JSON vs multipart, throughput and time  [{combo_tag}]",
               headers, grid_rows)
    tex = latex_table(
        caption=(f"JSON versus multipart/form-data throughput and processing "
                 f"time at the {combo_tag} configuration, mode by mode and "
                 f"payload by payload. The two \\textsc{{ms}} columns disambiguate "
                 f"the throughput numbers: the throughput numerator on the "
                 f"multipart path is the size of the Base64-wrapped envelope "
                 f"($\\sim 4N/3$) rather than the original payload ($N$), so "
                 f"an apparent multipart advantage in the \\textsc{{MB/s}} "
                 f"columns may correspond to a slower wall-time in the "
                 f"\\textsc{{ms}} columns."),
        label=f"tab:json-vs-multipart-{combo_tag.replace(' ', '').replace('=', '').replace(',', '-')}",
        col_spec="l l r r r r", headers=headers, rows=grid_rows,
        group_rules_after=group_rules)
    (out_dir / "table_json_vs_multipart.tex").write_text(tex)

    if plot_formats:
        _plot_jvm(agg_thr, modes, sizes, out_dir, plot_formats, combo_tag)


def _plot_jvm(agg, modes, sizes, out_dir, fmts, combo_tag):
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
            if j_vals and f_vals:
                jm = sum(j_vals) / len(j_vals)
                fm = sum(f_vals) / len(f_vals)
                if fm > 0:
                    M[i, j] = jm / fm
    masked = np.ma.masked_invalid(M)
    if masked.count() == 0:
        return
    log_max = max(abs(float(np.log(masked.max()))),
                  abs(float(np.log(masked.min()))), 0.1)
    vmin = float(np.exp(-log_max)); vmax = float(np.exp(log_max))
    fig, ax = plt.subplots(figsize=(13, 5.5))
    im = ax.imshow(masked, aspect="auto", cmap="RdBu_r",
                   vmin=vmin, vmax=vmax)
    cbar = fig.colorbar(im, ax=ax, pad=0.02)
    cbar.set_label("Ratio JSON / multipart", fontweight="bold", fontsize=20)
    for i in range(n_mode):
        for j in range(n_size):
            v = M[i, j]
            if v != v:
                continue
            ax.text(j, i, f"{v:.2f}×", ha="center", va="center",
                    fontsize=15, fontweight="bold")
    ax.set_xticks(range(n_size))
    ax.set_xticklabels([format_size(s) for s in sizes], rotation=30, ha="right",
                       fontweight="bold")
    ax.set_yticks(range(n_mode))
    ax.set_yticklabels([format_mode(m) for m in modes], fontweight="bold")
    ax.set_xlabel("Payload size")
    ax.set_ylabel("Mode")
    ax.set_title(f"JSON / multipart ratio  [{combo_tag}]")
    savefig(fig, out_dir, "table_json_vs_multipart", fmts)


# --------------------------------------------------------------------------
# Shared single-series line-vs-size plotter
# --------------------------------------------------------------------------

def _plot_line_vs_size(series, out_dir, name, title, color, label, fmts):
    plt = setup_mpl()
    if plt is None:
        return
    xs = [s for s in SIZE_ORDER
          if series.get(s, {}).get("mean", float("nan")) == series.get(s, {}).get("mean", float("nan"))]
    if not xs:
        return
    x = list(range(len(xs)))
    m = [series[s]["mean"] for s in xs]
    err = [series[s]["std"] for s in xs]
    fig, ax = plt.subplots(figsize=(11, 7))
    ax.errorbar(x, m, yerr=err, marker="o", capsize=3, color=color, label=label)
    ax.set_yscale("log")
    ax.set_xticks(x)
    ax.set_xticklabels([format_size(s) for s in xs], rotation=30, ha="right",
                       fontweight="bold")
    ax.set_xlabel("Payload size")
    ax.set_ylabel("Throughput (MB/s, log scale)")
    ax.set_title(title)
    ax.legend(loc="best", framealpha=0.9)
    savefig(fig, out_dir, name, fmts)


# --------------------------------------------------------------------------
# Per-combo driver
# --------------------------------------------------------------------------

def generate_for_combo(combo_dir: Path, plot_formats: list[str],
                       ram_gb: float, register_ip: str, warm_drop: int) -> None:
    parsed = parse_combo_dirname(combo_dir.name)
    if parsed is None:
        print(f"[skip] {combo_dir.name} does not match e<E>_k<K>_f<F>")
        return
    k, e, f = parsed
    combo_tag = f"k={k}, e={e}"

    rows = load_combo_bench(combo_dir, include_warmup=False,
                            drop_first_n=warm_drop)
    rows_all = load_combo_bench(combo_dir, include_warmup=True,
                                drop_first_n=0)
    if not rows:
        print(f"[skip] {combo_dir.name}: no usable bench rows")
        return

    out_dir = combo_dir / "paper_tables"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n################ Combo: {combo_tag} "
          f"({len(rows)} steady-state rows, {len(rows_all) - len(rows)} warmup) "
          f"→ {out_dir} ################")

    # Per-combo tables
    table1(rows, out_dir, plot_formats, combo_tag)
    table5(rows, out_dir, plot_formats, combo_tag)
    table6(rows, out_dir, plot_formats, combo_tag)
    table7(rows, out_dir, plot_formats, combo_tag)
    table10(rows, out_dir, plot_formats, combo_tag)
    table13(rows_all, out_dir, plot_formats, combo_tag)
    table_json_vs_multipart(rows, out_dir, plot_formats, combo_tag)
    # T12 (cold-vs-warm) only meaningful at (full, json, 1kb) of THIS combo
    table12(rows_all, out_dir, combo_tag)
    # T11 (GC): parses the combo's own per_node/*.gc.log files
    table11(combo_dir, out_dir, plot_formats, combo_tag)
    # T3 (memory): uses the combo's pi_remote_stats_*.jsonl
    samples = load_combo_stats(combo_dir)
    table3(samples, combo_dir, ram_gb, register_ip,
           out_dir, plot_formats, combo_tag)

    written = sorted(out_dir.glob("*"))
    by_ext: dict[str, int] = defaultdict(int)
    for f_p in written:
        by_ext[f_p.suffix] += 1
    summary = ", ".join(f"{n}× {ext}" for ext, n in sorted(by_ext.items()))
    print(f"  done: {summary}")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main() -> int:
    p = argparse.ArgumentParser(
        prog="paperTablesSingle.py",
        description=("Per-(k,e) variant of paperTables.py: produces one set "
                     "of paper-grade tables INSIDE each combo subdirectory."))
    p.add_argument("results_dir", help="sweep directory (contains e*_k*_f*/ "
                                       "combo subdirs)")
    p.add_argument("--all-combos", action="store_true",
                   help="process every e*_k*_f* subdirectory")
    p.add_argument("--combo", default=None,
                   help="process a single combo by name (e.g. e2_k4_f2)")
    p.add_argument("--ram-gb", type=float, default=4.0,
                   help="device RAM in GB for Table 3 (default: 4)")
    p.add_argument("--register-ip", default="192.168.1.105",
                   help="register Pi IP, for device labelling")
    p.add_argument("--warm-drop", type=int, default=5,
                   help="drop the first N main iterations of each cell "
                        "(default: 5, matching paperTables.py)")
    p.add_argument("--no-plots", action="store_true",
                   help="skip the matplotlib plots (tables only)")
    p.add_argument("--plot-format", default="png,pdf",
                   help="comma-separated plot formats (default: png,pdf)")
    args = p.parse_args()

    results_dir = Path(args.results_dir).resolve()
    if not results_dir.is_dir():
        raise SystemExit(f"not a directory: {results_dir}")

    plot_formats: list[str] = []
    if not args.no_plots:
        if setup_mpl() is None:
            print("WARNING: matplotlib not available — tables only.")
        else:
            plot_formats = [x.strip() for x in args.plot_format.split(",") if x.strip()]

    # Decide which combos to process.
    if args.combo:
        candidate = results_dir / args.combo
        if not candidate.is_dir():
            raise SystemExit(f"combo dir not found: {candidate}")
        combos = [candidate]
    elif args.all_combos:
        combos = sorted(d for d in results_dir.glob("e*_k*_f*") if d.is_dir())
    else:
        raise SystemExit("must pass either --all-combos or --combo <name>")

    if not combos:
        raise SystemExit(f"no combo dirs in {results_dir}")

    print(f"Processing {len(combos)} combo(s) from {results_dir}")
    for combo_dir in combos:
        try:
            generate_for_combo(combo_dir, plot_formats,
                               args.ram_gb, args.register_ip,
                               args.warm_drop)
        except Exception as ex:
            print(f"  ERROR processing {combo_dir.name}: {ex}")

    print("\nAll combos processed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
