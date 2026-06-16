#!/usr/bin/env python3
"""
PE-AONT LIGHT benchmark runner.

Replaces the eight near-identical bash scripts in the original BENCHMARK/
directory with a single parametric command. The PE-AONT algorithm parameters
(l, f, k, e) are read from env vars by the running node, so changing them is
just `docker compose up` with different `PEAONT_*` env vars -- no Java rebuild,
no sed, no JAR copy.

Modes (--mode):
  full                  Full pipeline: MongoDB save → frag + AES(e) + AONT → distribute to k peers.
                        Throughput uses server-side processingTimeMs. Reconstruction GET is
                        a separate step recorded in reconstruction_verification_ms.
  core                  Core algorithm only: frag + AES(e) + AONT, no MongoDB/network.
                        Server returns coreTimeMs (wraps all three sub-steps).
  full-encryption       Core algorithm with e = k (every fragment AES-encrypted before AONT).
                        Same endpoint family as core; forces e = k at the algorithm boundary.
                        The apples-to-apples comparison partner for core.
  full-encryption-full  Full pipeline with e = k forced.  Same workflow as full but with
                        every fragment encrypted.  The apples-to-apples baseline for full.
  breakdown             Core algorithm with per-phase timings: split / AES / assembly / AONT XOR.
                        Useful for identifying which sub-step dominates the core cost.
  aes-baseline          Pure AES-128-CBC on the payload bytes only (no frag, no AONT, no
                        storage, no network).  Establishes the platform's intrinsic AES ceiling.

Throughput metric:
  For ALL modes, throughput is recomputed from server-side processingTimeMs (full,
  full-encryption-full) or totalTimeMs (core, full-encryption, breakdown, aes-baseline).

Usage examples:

  # Sweep e=2,3 with default sizes, full pipeline, JSON format, 30 iterations
  ./bench.py run --e 2,3 --mode full --format json --iterations 30

  # Core-only sweep on files, comparing two k values
  ./bench.py run --k 4,8 --mode core --format files --sizes 1kb,1mb,10mb

  # Per-phase breakdown (phase1..phase4 timings)
  ./bench.py run --e 2,3 --mode breakdown

  # Full-encryption baselines (core + full-pipeline variants)
  ./bench.py run --mode full-encryption,full-encryption-full --sizes 100kb,1mb

  # Intrinsic AES ceiling
  ./bench.py run --mode aes-baseline --sizes 1kb,1mb,10mb

Output: one JSON-Lines file per invocation in --out (default ./results/),
with one row per (e, k, f, mode, format, size, iteration). Each row is
self-describing so adding/removing parameters or metrics never breaks the
downstream analysis pipeline.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shlex
import string
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

SIZE_UNITS = {
    "b": 1,
    "byte": 1,
    "bytes": 1,
    "kb": 1024,
    "kib": 1024,
    "mb": 1024 * 1024,
    "mib": 1024 * 1024,
}
DEFAULT_SIZES = ["1kb", "5kb", "10kb", "50kb", "100kb", "500kb", "1mb", "5mb", "10mb"]
MODE_ENDPOINTS = {
    "full":                {"json": "/data/benchmark/process",
                            "files": "/data/benchmark/multipart"},
    "core":                {"json": "/data/benchmark/fragmentation",
                            "files": "/filedata/benchmark/fragmentation"},
    "full-encryption":     {"json": "/data/benchmark/fragmentation-full",
                            "files": "/filedata/benchmark/fragmentation-full"},
    "breakdown":           {"json": "/data/benchmark/fragmentation-breakdown",
                            "files": "/filedata/benchmark/fragmentation-breakdown"},
    # Pure AES-128-CBC loop, no fragmentation/AONT/storage/network. Used to
    # establish the platform's intrinsic AES ceiling.
    "aes-baseline":        {"json": "/data/benchmark/aes-only",
                            "files": "/filedata/benchmark/aes-only"},
    # Full pipeline (MongoDB + frag + AES + AONT + distribute) with e = k
    # forced at the algorithm boundary. Apples-to-apples baseline against
    # mode=full, isolating the partial-vs-full encryption cost.
    "full-encryption-full":{"json": "/data/benchmark/process-full-encryption",
                            "files": "/data/benchmark/multipart-full-encryption"},
}


@dataclass
class RunRow:
    timestamp_iso: str
    timestamp_ns: int
    l: int
    e: int
    k: int
    f: int
    mode: str          # full | core | full-encryption | breakdown
    format: str        # json | files
    size_label: str
    size_bytes: int
    iteration: int
    object_name: str
    http_status: int
    client_total_ms: float
    # Reconstruction step (full mode only). For core/full-encryption/breakdown
    # the data is never stored or distributed, so there's nothing to read back.
    reconstruction_verification_ms: float | None = None
    validation_result: str | None = None      # PASSED | FAILED | NO_DATA | ERROR | SKIPPED
    total_time_ms: float | None = None        # process + reconstruction (when applicable)
    warmup: bool = False                       # true for invocations recorded during the warmup phase
    server_metrics: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


# ---------- size parsing ----------

def parse_size(label: str) -> int:
    label = label.strip().lower()
    digits = ""
    i = 0
    while i < len(label) and (label[i].isdigit() or label[i] == "."):
        digits += label[i]
        i += 1
    unit = label[i:].strip()
    if not digits:
        raise ValueError(f"Invalid size: {label!r}")
    multiplier = SIZE_UNITS.get(unit, 1)
    return int(float(digits) * multiplier)


def parse_size_list(s: str) -> list[str]:
    return [x.strip() for x in s.split(",") if x.strip()]


def parse_int_list(s: str) -> list[int]:
    return [int(x.strip()) for x in s.split(",") if x.strip()]


def parse_str_list(s: str) -> list[str]:
    return [x.strip() for x in s.split(",") if x.strip()]


# ---------- payload generation ----------
#
# The paper benchmarks PE-AONT with a "random data sample" (Sez. 5). The two
# helpers below produce realistic, paper-aligned payloads:
#
#   * make_json_payload: a JSON envelope whose `body` is a uniform random
#     ASCII alphanumeric string. ASCII keeps `len(body)` exactly equal to
#     `body_size` in bytes (multi-byte UTF-8 would skew the size).
#   * make_file_payload: a syntactically valid Python "Hello PEAONT!"
#     program padded with a comment line so the total file size hits
#     `size_bytes` exactly. Running the file with `python3 payload.py`
#     prints "Hello PEAONT!", which makes any reconstructed file trivially
#     verifiable: write it to disk and execute it. The padding is a single
#     `# A...A` comment, so the script remains valid Python at any size.

_ALPHANUM = string.ascii_letters + string.digits  # 62 chars, ASCII-only
_HELLO_PYTHON = b"#!/usr/bin/env python3\nprint(\"Hello PEAONT!\")\n"


def make_json_payload(size_bytes: int, object_name: str) -> bytes:
    """JSON payload of approximately `size_bytes` total bytes, body is random ASCII."""
    rng_id = f"{uuid.uuid4().int % 1_000_000:06d}"
    envelope = f'{{"id":"{rng_id}","object":"{object_name}","body":""}}'
    body_size = max(1, size_bytes - len(envelope.encode("utf-8")))
    # random.choices is plenty for benchmarking (not crypto, just varied input).
    body = "".join(random.choices(_ALPHANUM, k=body_size))
    payload = f'{{"id":"{rng_id}","object":"{object_name}","body":"{body}"}}'
    return payload.encode("utf-8")


def make_file_payload(size_bytes: int) -> bytes:
    """A Python "Hello PEAONT!" program padded to exactly `size_bytes` bytes.

    Layout:
        #!/usr/bin/env python3        <- shebang
        print("Hello PEAONT!")        <- the actual print
        # AAAA...AAA                  <- single comment line padding
    The final file is runnable: `python3 payload.py` prints "Hello PEAONT!".
    """
    if size_bytes <= len(_HELLO_PYTHON):
        # Too small to host the program; fall back to the program prefix so
        # the payload still has the requested size in bytes.
        return _HELLO_PYTHON[:size_bytes]
    needed = size_bytes - len(_HELLO_PYTHON)
    # The comment line is `# ` + filler + `\n`. If the gap is too small for
    # all three, just pad with newlines to keep the file Python-valid.
    if needed < 3:
        return _HELLO_PYTHON + (b"\n" * needed)
    filler = b"A" * (needed - 3)
    return _HELLO_PYTHON + b"# " + filler + b"\n"


# ---------- HTTP ----------

def post_json(url: str, payload: bytes, timeout: float = 600.0) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url, data=payload, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as ex:
        body = ex.read().decode("utf-8", errors="replace")
        try:
            return ex.code, json.loads(body)
        except json.JSONDecodeError:
            return ex.code, {"error": body}


def post_multipart(url: str, file_bytes: bytes, *, id_: str, object_: str,
                   timeout: float = 600.0) -> tuple[int, dict[str, Any]]:
    """Build a minimal multipart/form-data body without external deps."""
    boundary = f"----PEAONTBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []
    # id field (text)
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="id"\r\n\r\n{id_}\r\n'.encode())
    # object field (text)
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="object"\r\n\r\n{object_}\r\n'.encode())
    # file field (binary)
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="payload.bin"\r\n'
        f'Content-Type: application/octet-stream\r\n\r\n'.encode()
    )
    parts.append(file_bytes)
    parts.append(f'\r\n--{boundary}--\r\n'.encode())
    body = b"".join(parts)

    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as ex:
        body = ex.read().decode("utf-8", errors="replace")
        try:
            return ex.code, json.loads(body)
        except json.JSONDecodeError:
            return ex.code, {"error": body}


def get(url: str, timeout: float = 10.0) -> int:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as ex:
        return ex.code
    except Exception:
        return 0


def get_bytes(url: str, timeout: float = 600.0) -> tuple[int, bytes]:
    """GET an arbitrary URL and return (status, raw body bytes)."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as ex:
        return ex.code, ex.read()
    except Exception:
        return 0, b""


# ---------- docker compose orchestration ----------

def _compose_base(env_file: str | None, profiles: list[str]) -> list[str]:
    cmd = ["docker", "compose"]
    if env_file:
        # Resolve to an absolute path against the *current* working directory
        # (where the user ran bench.py) before the subprocess switches cwd
        # to --compose-dir. Otherwise a relative path like '../.env.smoke'
        # would be re-interpreted relative to the compose directory.
        cmd += ["--env-file", os.path.abspath(env_file)]
    for prof in profiles:
        cmd += ["--profile", prof]
    return cmd


def compose_up(compose_dir: Path, env: dict[str, str], log,
                env_file: str | None = None, profiles: list[str] | None = None) -> None:
    cmd = _compose_base(env_file, profiles or []) + ["up", "-d", "--build"]
    log(f"$ {' '.join(shlex.quote(x) for x in cmd)}  (cwd={compose_dir})")
    merged_env = {**os.environ, **env}
    subprocess.run(cmd, cwd=str(compose_dir), env=merged_env, check=True)


def compose_down(compose_dir: Path, log, *, volumes: bool = False,
                  env_file: str | None = None, profiles: list[str] | None = None) -> None:
    cmd = _compose_base(env_file, profiles or []) + ["down"]
    if volumes:
        cmd.append("-v")
    log(f"$ {' '.join(shlex.quote(x) for x in cmd)}  (cwd={compose_dir})")
    subprocess.run(cmd, cwd=str(compose_dir), check=False)


def compose_clean(compose_dir: Path, log, *, env_file: str | None = None,
                   profiles: list[str] | None = None) -> None:
    """Tear down EVERYTHING from a previous run (containers + volumes +
    orphaned services from other profiles) so the next `up` starts from a
    blank slate. Runs `docker compose down -v --remove-orphans` first
    without any --profile (catch-all that removes services we may have
    started under a different profile last time), then with the requested
    profile/env-file to be sure nothing lingers."""
    # First pass: catch-all (no profile, but include the env-file so
    # variable interpolation works in the compose file).
    cmd = _compose_base(env_file, []) + ["down", "-v", "--remove-orphans"]
    log(f"-- pre-run cleanup")
    log(f"$ {' '.join(shlex.quote(x) for x in cmd)}  (cwd={compose_dir})")
    subprocess.run(cmd, cwd=str(compose_dir), check=False)
    # Second pass: with the active profile(s) — needed when going from a
    # k8 run to a k6 run (some services live only under "k8" profile and
    # the catch-all wouldn't see them).
    if profiles:
        cmd = _compose_base(env_file, profiles) + ["down", "-v", "--remove-orphans"]
        log(f"$ {' '.join(shlex.quote(x) for x in cmd)}  (cwd={compose_dir})")
        subprocess.run(cmd, cwd=str(compose_dir), check=False)


def wait_for_nodes(base: str, ports: list[int], path_for_port: dict[int, str],
                   log, *, timeout_s: float = 120.0) -> None:
    log(f"Waiting for nodes to become healthy on {base} ports {ports} (timeout {timeout_s}s)...")
    deadline = time.time() + timeout_s
    ready: set[int] = set()
    while time.time() < deadline:
        for p in ports:
            if p in ready:
                continue
            status = get(f"{base}:{p}{path_for_port[p]}/data/lista", timeout=2.0)
            if status == 200:
                ready.add(p)
                log(f"  port {p} ready")
        if len(ready) == len(ports):
            return
        time.sleep(2.0)
    raise SystemExit(f"Timed out waiting for nodes; ready={sorted(ready)} / wanted={ports}")


# ---------- memory sampling ----------
#
# A side-channel sampler that snapshots `docker stats` every N seconds and
# writes one JSON Lines row per container per sample. Lets the paper report
# peak RSS / CPU / memory % alongside the throughput measurements without
# instrumenting the JVM. The output file is independent from the run JSONL
# so adding/removing the sampler doesn't change the main result schema.

def _parse_mem_usage(raw: str) -> int | None:
    """`docker stats` reports memory usage as "31.34MiB / 16GiB". Parse the
    left side into bytes; return None if it doesn't look like that format."""
    if not raw or "/" not in raw:
        return None
    used = raw.split("/", 1)[0].strip()
    # Strip the unit and convert.
    num = ""
    i = 0
    while i < len(used) and (used[i].isdigit() or used[i] in ".eE+-"):
        num += used[i]; i += 1
    unit = used[i:].strip().upper()
    try:
        value = float(num)
    except ValueError:
        return None
    mult = {
        "B": 1, "KB": 1000, "KIB": 1024,
        "MB": 1_000_000, "MIB": 1024 ** 2,
        "GB": 1_000_000_000, "GIB": 1024 ** 3,
    }.get(unit, 1)
    return int(value * mult)


def _parse_percent(raw: str) -> float | None:
    if not raw:
        return None
    try:
        return float(raw.rstrip("%"))
    except ValueError:
        return None


def memory_sampler(out_path: Path, interval_s: float, stop_event: threading.Event,
                    log) -> None:
    """Background thread: every `interval_s` seconds, run `docker stats
    --no-stream --format '{{json .}}'`, parse the per-container line, and
    append a JSON Lines row to `out_path`. Stops when stop_event is set."""
    log(f"[memory-sampler] starting, interval={interval_s}s, out={out_path}")
    rows_written = 0
    with out_path.open("w", encoding="utf-8") as fh:
        while not stop_event.is_set():
            try:
                result = subprocess.run(
                    ["docker", "stats", "--no-stream", "--format", "{{json .}}"],
                    capture_output=True, text=True, timeout=10,
                )
                ts_ns = time.time_ns()
                ts_iso = datetime.now().isoformat(timespec="microseconds")
                if result.returncode == 0:
                    for raw_line in result.stdout.splitlines():
                        if not raw_line.strip():
                            continue
                        try:
                            stat = json.loads(raw_line)
                        except json.JSONDecodeError:
                            continue
                        row = {
                            "timestamp_ns": ts_ns,
                            "timestamp_iso": ts_iso,
                            "container": stat.get("Name") or stat.get("Container"),
                            "cpu_percent": _parse_percent(stat.get("CPUPerc", "")),
                            "memory_usage_bytes": _parse_mem_usage(stat.get("MemUsage", "")),
                            "memory_percent": _parse_percent(stat.get("MemPerc", "")),
                            "net_io_raw": stat.get("NetIO", ""),
                            "block_io_raw": stat.get("BlockIO", ""),
                            "pids": stat.get("PIDs"),
                        }
                        fh.write(json.dumps(row) + "\n")
                        rows_written += 1
                    fh.flush()
            except subprocess.TimeoutExpired:
                pass
            except Exception:
                # Sampler must never break the main run; swallow and retry.
                pass
            stop_event.wait(interval_s)
    log(f"[memory-sampler] stopped, {rows_written} rows written")


# ---------- main ----------

def _exact_l(f: int, k: int) -> int:
    """Exact value of l (number of plaintext fragments) required by the matrix
    layout in DataService.fragmentation().

    The assignment loop sets BlockDTO[0] = [IV, result[0]] (2 cells) and
    BlockDTO[1..k-1] = f cells each, consuming exactly 1 + (k-1)*f result
    entries. A larger result list re-enters the outer loop and dereferences
    past the end (IndexOutOfBoundsException). A smaller list doesn't fill the
    matrix. So l must be exactly (k-1)*f + 1 -- which, for the paper's
    canonical f = 2, equals 2k - 1 and matches the paper's relation
    (m+1)/k = #f for m = 2k - 1.
    """
    return (k - 1) * f + 1


def _resolve_combo(l_requested: int, f: int, k: int, e: int,
                    modes: list[str] | None = None) -> tuple[int | None, int, list[str]]:
    """Resolve a (l, f, k, e) cell for the sweep against the algorithmic
    constraints in DataService.fragmentation() and the parameter constraints
    from the PE-AONT paper.

    Returns (l_effective, l_requested, notes):
      - l_effective is None if the combo is unrecoverable (skip the cell);
      - otherwise l_effective is the exact value the matrix layout requires;
      - notes is a list of human-readable messages about bumps and soft
        warnings.

    Hard rules (skip the cell):
      * e > k                              — paper, "Only e < k of the fragments are encrypted"
        (exception: --mode full-encryption deliberately drives e = k as a baseline
         and is exempt from this check; the server-side endpoint ignores the
         configured e in that mode anyway)
      * k odd                              — paper §4, AONT self-inverse needs k even
      * f != 2                             — DataService.fragmentation() places exactly
                                             [IV, result[0]] in BlockDTO[0], which makes the
                                             matrix non-uniform for any f != 2

    Soft warnings (logged, combo runs):
      * k < 4                              — paper §4, "The minimum value of k is then 4"
      * e < 3                              — paper §4, key-exposure protection requires e >= 3
                                             (e = 2 still runs; it's the configuration the
                                              paper benchmarks as "lower protection")

    Bumps (silent, combo runs):
      * l != exact required value          — l is forced to (k-1)*f + 1 to match the matrix
    """
    notes: list[str] = []
    modes = modes or []
    # Baseline modes are e-agnostic at the algorithm boundary (the endpoint
    # ignores or overrides e), so the e<k constraint isn't meaningful for
    # them. Only treat the sweep as baseline-only when *every* requested
    # mode is one of these baselines.
    BASELINE_MODES = {"full-encryption", "full-encryption-full", "aes-baseline"}
    treat_as_baseline = bool(modes) and all(m in BASELINE_MODES for m in modes)

    # --- hard rules ---
    if e > k:
        return None, l_requested, [f"e > k ({e} > {k}): paper §3.1 requires e < k"]
    if e == k and not treat_as_baseline:
        return None, l_requested, [
            f"e == k ({e} == {k}): paper §3.1 requires e < k; "
            f"use --mode full-encryption to run this as a baseline"]
    if k % 2 != 0:
        return None, l_requested, [
            f"k = {k} is odd: paper §4 requires k even for the AONT self-inverse property "
            f"(reconstruction would not round-trip)"]
    if f != 2:
        return None, l_requested, [
            f"f = {f}: this implementation requires f = 2 (the paper layout in Fig. 2 "
            f"fixes #f = 2; the matrix becomes non-uniform for any other value)"]

    # --- soft warnings ---
    if k < 4:
        notes.append(f"WARN k = {k} < 4: paper §4 sets k_min = 4 (results are kept but flagged).")
    if e < 3:
        notes.append(f"WARN e = {e} < 3: paper §4 notes that key-exposure protection requires "
                     f"e >= 3; e = 2 still runs but is the 'lower protection' regime "
                     f"benchmarked in the paper.")

    # --- l bump to exact ---
    needed = _exact_l(f, k)
    l_eff = needed
    if l_requested != needed:
        notes.append(
            f"l set to {needed} (requested {l_requested}): l is fully determined by "
            f"(k, f) — exactly (k-1)*f + 1 — to keep the matrix uniform.")
    return l_eff, l_requested, notes


def cmd_run(args: argparse.Namespace) -> int:
    sizes = args.sizes
    iterations = args.iterations
    warmup_iters = args.warmup
    delay_ms = args.delay_ms

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    results_path = out_dir / f"bench_{ts}.jsonl"
    log_path = out_dir / f"bench_{ts}.log"

    log_fh = log_path.open("w", encoding="utf-8")
    def log(msg: str) -> None:
        line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
        print(line)
        log_fh.write(line + "\n")
        log_fh.flush()

    log(f"Results: {results_path}")
    log(f"Sizes:   {sizes}")
    log(f"Sweeps:  l={args.l_values}, e={args.e_values}, k={args.k_values}, f={args.f_values}")
    log(f"Modes:   {args.modes}")
    log(f"Formats: {args.formats}")
    log(f"Validate reconstruction: {args.validate}")

    compose_dir = Path(args.compose_dir).resolve()
    target_base = args.target_base
    target_port = args.target_port
    target_path = args.target_path  # e.g. /nodo01

    # Pre-flight resolution:
    #   - e > k is unrecoverable → skip the combo (also aborts the whole sweep
    #     under --strict).
    #   - otherwise l is auto-bumped to max(requested_l, (k-1)*f + 1, e*f - 1)
    #     so the algorithmic constraints hold; the (effective) combo is then
    #     deduplicated since two different requested l values may resolve to
    #     the same effective l for a given (f, k, e).
    #
    # The PE-AONT paper dispersal constraint (e==k-1 → ≤ k-2 fragments/site;
    # e<k-1 → ≤ 1 fragment/site) is NOT enforced by the runner. When k exceeds
    # the number of running peers the node falls back to round-robin and
    # prints a `WARN: PE-AONT paper dispersal violated` notice at startup, but
    # the benchmark still runs so the round-robin trade-off can be measured.
    valid_combos_set: set[tuple[int, int, int, int]] = set()
    notes_all: list[str] = []
    skipped: list[tuple[tuple[int, int, int, int], str]] = []
    for l_val in args.l_values:
        for e_val in args.e_values:
            for k_val in args.k_values:
                for f_val in args.f_values:
                    l_eff, l_req, notes = _resolve_combo(l_val, f_val, k_val, e_val,
                                                         modes=args.modes)
                    if l_eff is None:
                        # On a hard rule the first note carries the reason.
                        reason = notes[0] if notes else "infeasible"
                        skipped.append(((l_val, f_val, k_val, e_val), reason))
                        continue
                    for note in notes:
                        notes_all.append(f"  l={l_req} f={f_val} k={k_val} e={e_val}: {note}")
                    valid_combos_set.add((l_eff, f_val, k_val, e_val))
    if skipped:
        log(f"Pre-flight: {len(skipped)} infeasible (l, f, k, e) combo(s) skipped:")
        for combo, reason in skipped:
            l_v, f_v, k_v, e_v = combo
            log(f"  SKIP l={l_v} f={f_v} k={k_v} e={e_v}: {reason}")
    if notes_all:
        log(f"Pre-flight: {len(notes_all)} note(s) (duplicates collapsed after bumps):")
        for line in notes_all:
            log(line)
    if not valid_combos_set:
        log("Pre-flight: no valid combos remain. Aborting.")
        return 1
    if args.strict and skipped:
        log("Pre-flight: --strict was set and at least one combo is infeasible. Aborting.")
        return 1
    valid_combos = sorted(valid_combos_set)

    total_combos = (
        len(valid_combos) * len(args.modes) * len(args.formats) * len(sizes) * iterations
    )
    log(f"Total invocations planned: {total_combos} "
        f"({len(valid_combos)} effective (l,f,k,e) combos after dedup)")

    results_fh = results_path.open("w", encoding="utf-8")
    started_compose = False

    # Pre-run cleanup: stop and remove any container/volume left over from a
    # previous sweep so we always start from a known-blank state. Opt out
    # with --no-clean-before-start (e.g. when iterating against a cluster
    # someone else manages).
    if (not args.skip_compose) and args.clean_before_start:
        compose_clean(compose_dir, log, env_file=args.env_file,
                      profiles=args.compose_profile)

    # Optional background memory sampler (docker stats every N seconds).
    sampler_thread: threading.Thread | None = None
    sampler_stop = threading.Event()
    if args.mem_sample_secs and args.mem_sample_secs > 0:
        mem_path = out_dir / f"bench_{ts}.memory.jsonl"
        sampler_thread = threading.Thread(
            target=memory_sampler,
            args=(mem_path, args.mem_sample_secs, sampler_stop, log),
            daemon=True,
        )
        sampler_thread.start()

    try:
        invocation_counter = 0
        for (l_val, f_val, k_val, e_val) in valid_combos:
            env = {
                "PEAONT_L": str(l_val),
                "PEAONT_E": str(e_val),
                "PEAONT_K": str(k_val),
                "PEAONT_F": str(f_val),
                "TIMER_ENABLED": "false",        # benchmark mode: sync only
                "BENCHMARK_MODE": "true",
                "BOOL_DATA": "true",
            }

            if not args.skip_compose:
                log(f"-- (Re)starting compose for l={l_val} f={f_val} k={k_val} e={e_val}")
                compose_down(compose_dir, log, env_file=args.env_file,
                             profiles=args.compose_profile)
                compose_up(compose_dir, env, log, env_file=args.env_file,
                           profiles=args.compose_profile)
                started_compose = True
                wait_for_nodes(target_base, [target_port],
                               {target_port: target_path}, log,
                               timeout_s=args.health_timeout)

            # JVM warmup (one per (l,f,k,e) combo).
            # Default: warmup output is discarded -- only the post-warmup
            # iterations land in the JSONL. With --cold-vs-warm the warmup
            # invocations are also recorded and tagged warmup=true so the
            # cold-start effect can be measured against steady-state.
            wmode, wfmt = args.modes[0], args.formats[0]
            log(f"-- Warmup: {warmup_iters} iterations on {wmode}/{wfmt} 1kb"
                + (" (cold-vs-warm: recorded)" if args.cold_vs_warm else ""))
            for w_iter in range(1, warmup_iters + 1):
                if args.cold_vs_warm:
                    w_object = (f"warmup_{wmode}_{wfmt}_l{l_val}f{f_val}k{k_val}e{e_val}_"
                                f"1kb_{w_iter}_{uuid.uuid4().hex[:6]}")
                    row = invoke_one(target_base, target_port, target_path,
                                     wmode, wfmt, parse_size("1kb"), "1kb",
                                     w_object, iteration=w_iter,
                                     e_val=e_val, k_val=k_val, f_val=f_val,
                                     l_val=l_val, validate=False)
                    row.warmup = True
                    results_fh.write(json.dumps(asdict(row)) + "\n")
                    results_fh.flush()
                else:
                    do_invoke(target_base, target_port, target_path,
                              wmode, wfmt, parse_size("1kb"))
                time.sleep(0.5)

            for mode in args.modes:
                for fmt in args.formats:
                    endpoint = MODE_ENDPOINTS[mode][fmt]
                    log(f"== mode={mode} format={fmt} endpoint={endpoint} "
                        f"(l={l_val} f={f_val} k={k_val} e={e_val})")
                    for size_label in sizes:
                        size_bytes = parse_size(size_label)
                        for it in range(1, iterations + 1):
                            invocation_counter += 1
                            object_name = (f"bench_{mode}_{fmt}_l{l_val}f{f_val}k{k_val}e{e_val}_"
                                           f"{size_label}_{it}_{uuid.uuid4().hex[:6]}")

                            row = invoke_one(target_base, target_port, target_path,
                                             mode, fmt, size_bytes, size_label,
                                             object_name, iteration=it,
                                             e_val=e_val, k_val=k_val, f_val=f_val,
                                             l_val=l_val,
                                             validate=args.validate)
                            results_fh.write(json.dumps(asdict(row)) + "\n")
                            results_fh.flush()

                            if invocation_counter % 10 == 0 or it == iterations:
                                suffix = ""
                                if row.validation_result:
                                    suffix = f" validation={row.validation_result}"
                                    if row.reconstruction_verification_ms is not None:
                                        suffix += f" recon_ms={row.reconstruction_verification_ms:.1f}"
                                log(f"  [{invocation_counter}/{total_combos}] {row.size_label} "
                                    f"iter={row.iteration} status={row.http_status} "
                                    f"process_ms={row.client_total_ms:.1f}{suffix}")
                            if delay_ms > 0:
                                time.sleep(delay_ms / 1000.0)
        log(f"Done. {invocation_counter} invocations -> {results_path}")
        return 0
    finally:
        results_fh.close()
        # Stop the memory sampler before tearing the compose down — otherwise
        # the sampler would race with the container teardown and log spurious
        # "no such container" errors.
        if sampler_thread is not None:
            sampler_stop.set()
            sampler_thread.join(timeout=max(5.0, (args.mem_sample_secs or 2.0) * 2))
        # Run the optional final compose-down BEFORE closing the log file,
        # so log() (which is also called by compose_down) still has a
        # valid file handle.
        if started_compose and args.compose_down_after:
            compose_down(compose_dir, log, env_file=args.env_file,
                         profiles=args.compose_profile)
        log_fh.close()


def do_invoke(target_base: str, port: int, path: str, mode: str, fmt: str,
              size_bytes: int) -> tuple[int, dict[str, Any]]:
    """Warmup helper -- ignores returned row, just exercises the endpoint."""
    object_name = f"warmup_{uuid.uuid4().hex[:8]}"
    url = f"{target_base}:{port}{path}{MODE_ENDPOINTS[mode][fmt]}"
    if fmt == "json":
        payload = make_json_payload(size_bytes, object_name)
        return post_json(url, payload, timeout=120.0)
    file_bytes = make_file_payload(size_bytes)
    return post_multipart(url, file_bytes, id_=uuid.uuid4().hex[:8],
                          object_=object_name, timeout=120.0)


def invoke_one(target_base: str, port: int, path: str, mode: str, fmt: str,
               size_bytes: int, size_label: str, object_name: str,
               *, iteration: int, e_val: int, k_val: int, f_val: int,
               l_val: int, validate: bool) -> RunRow:
    """One benchmark invocation. For mode=full and validate=true, also issues a
    GET /data/object (or /filedata/object) to verify the payload reconstructs
    correctly and to measure the reconstruction step separately -- mirrors what
    ramping_json_test_*.sh and ramping_files_test_*.sh do.
    """
    url = f"{target_base}:{port}{path}{MODE_ENDPOINTS[mode][fmt]}"
    started_ns = time.monotonic_ns()
    started_wall = datetime.now()

    # Generate payload up-front so we have the original bytes for validation.
    if fmt == "json":
        payload = make_json_payload(size_bytes, object_name)
        original_body_str = json.loads(payload.decode("utf-8")).get("body", "")
    else:
        file_bytes = make_file_payload(size_bytes)
        original_body_str = None  # for files we compare bytes

    try:
        if fmt == "json":
            status, body = post_json(url, payload)
        else:
            status, body = post_multipart(
                url, file_bytes, id_=uuid.uuid4().hex[:8], object_=object_name,
            )
        process_ms = (time.monotonic_ns() - started_ns) / 1_000_000.0

        recon_ms: float | None = None
        validation: str | None = None
        if mode == "full" and validate and status == 200:
            recon_ms, validation = _verify_reconstruction(
                target_base, port, path, fmt, object_name,
                expected_body_str=original_body_str,
                expected_bytes=(file_bytes if fmt == "files" else None),
            )
        elif mode == "full" and not validate:
            validation = "SKIPPED"

        total_ms = process_ms + (recon_ms or 0.0)

        return RunRow(
            timestamp_iso=started_wall.isoformat(timespec="microseconds"),
            timestamp_ns=time.time_ns(),
            l=l_val, e=e_val, k=k_val, f=f_val,
            mode=mode, format=fmt,
            size_label=size_label, size_bytes=size_bytes,
            iteration=iteration, object_name=object_name,
            http_status=status,
            client_total_ms=process_ms,
            reconstruction_verification_ms=recon_ms,
            validation_result=validation,
            total_time_ms=total_ms if recon_ms is not None else None,
            server_metrics=body if isinstance(body, dict) else {"raw": body},
        )
    except Exception as ex:
        process_ms = (time.monotonic_ns() - started_ns) / 1_000_000.0
        return RunRow(
            timestamp_iso=started_wall.isoformat(timespec="microseconds"),
            timestamp_ns=time.time_ns(),
            l=l_val, e=e_val, k=k_val, f=f_val,
            mode=mode, format=fmt,
            size_label=size_label, size_bytes=size_bytes,
            iteration=iteration, object_name=object_name,
            http_status=0,
            client_total_ms=process_ms,
            error=repr(ex),
        )


def _verify_reconstruction(target_base: str, port: int, path: str, fmt: str,
                            object_name: str, *, expected_body_str: str | None,
                            expected_bytes: bytes | None) -> tuple[float, str]:
    """GET the reconstructed payload back from the node and compare to original.
    Returns (recon_time_ms, validation_result) where validation_result is one of
    PASSED / FAILED / NO_DATA / ERROR. For JSON, compares the `.body` field;
    for files, compares raw bytes.
    """
    if fmt == "json":
        verify_url = f"{target_base}:{port}{path}/data/object?object={object_name}"
    else:
        verify_url = f"{target_base}:{port}{path}/filedata/object?object={object_name}"

    started = time.monotonic_ns()
    try:
        status, raw = get_bytes(verify_url)
    except Exception:
        return ((time.monotonic_ns() - started) / 1_000_000.0), "ERROR"
    recon_ms = (time.monotonic_ns() - started) / 1_000_000.0

    if status != 200 or not raw:
        return recon_ms, "NO_DATA"

    if fmt == "json":
        # PE-AONT pads the final fragment with zero bytes, so the response can
        # have trailing NULs past the JSON terminator. Strip them before parse.
        cleaned = raw.rstrip(b"\x00")
        try:
            payload = json.loads(cleaned.decode("utf-8"))
            got = payload.get("body", "")
        except Exception:
            return recon_ms, "ERROR"
        return recon_ms, ("PASSED" if got == expected_body_str else "FAILED")

    # files: server returns raw bytes (possibly with trailing zero padding from
    # PE-AONT). Compare prefix.
    if expected_bytes is None:
        return recon_ms, "ERROR"
    if len(raw) < len(expected_bytes):
        return recon_ms, "FAILED"
    return recon_ms, ("PASSED" if raw[:len(expected_bytes)] == expected_bytes else "FAILED")


def cmd_summarize(args: argparse.Namespace) -> int:
    """Quick summary of a results file: avg/min/max per (mode, format, size, e, k, f)."""
    path = Path(args.results)
    if not path.is_file():
        print(f"Not found: {path}", file=sys.stderr)
        return 1

    grouped: dict[tuple, list[float]] = {}
    statuses: dict[tuple, list[int]] = {}
    for line in path.open("r", encoding="utf-8"):
        if not line.strip():
            continue
        row = json.loads(line)
        key = (row["mode"], row["format"], row["size_label"],
               row.get("l", 7), row["e"], row["k"], row["f"])
        statuses.setdefault(key, []).append(row.get("http_status", 0))
        ms = row.get("server_metrics", {}).get("processingTimeMs") or \
             row.get("server_metrics", {}).get("totalTimeMs") or \
             row.get("client_total_ms")
        if isinstance(ms, (int, float)):
            grouped.setdefault(key, []).append(float(ms))

    print(f"{'mode':<16} {'fmt':<6} {'size':<8} {'l':>2} {'e':>2} {'k':>2} {'f':>2} "
          f"{'n':>4} {'ok':>4} {'avg_ms':>10} {'min_ms':>10} {'max_ms':>10}")
    for key in sorted(grouped):
        vals = grouped[key]
        ok = sum(1 for s in statuses[key] if s == 200)
        avg = sum(vals) / len(vals)
        mode, fmt, size, l_v, e_v, k_v, f_v = key
        print(f"{mode:<16} {fmt:<6} {size:<8} {l_v:>2} {e_v:>2} {k_v:>2} {f_v:>2} "
              f"{len(vals):>4} {ok:>4} {avg:>10.2f} {min(vals):>10.2f} {max(vals):>10.2f}")
    return 0


# ---------- Statistics (replaces extract_variability.py + extract_baseline_comparison.py) ----------
#
# Compute per-cell descriptive statistics on a JSONL: n, mean, std, CV%,
# 95% confidence interval (Student's t), median, p95, p99, min, max, plus a
# convergence check (mean of first half vs second half of iterations). One
# row per unique (mode, format, e, k, f, size_label). Optional --baseline
# adds a `speedup` column (cell mean / baseline mean) so PE-AONT-vs-
# full-encryption comparisons are a single flag away.

# t critical values for two-sided 95% CI; df >= 30 falls back to z = 1.96.
# Kept in sync with extract_variability.py / extract_baseline_comparison.py.
_T_CRITICAL_95 = {
    1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571,
    6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228,
    11: 2.201, 12: 2.179, 13: 2.160, 14: 2.145, 15: 2.131,
    16: 2.120, 17: 2.110, 18: 2.101, 19: 2.093, 20: 2.086,
    21: 2.080, 22: 2.074, 23: 2.069, 24: 2.064, 25: 2.060,
    26: 2.056, 27: 2.052, 28: 2.048, 29: 2.045,
}
_Z_95 = 1.96


def _t_critical_95(df: int) -> float:
    if df <= 0:
        return float("nan")
    return _T_CRITICAL_95.get(df, _Z_95)


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Linear interpolation percentile (matches numpy.percentile default)."""
    if not sorted_values:
        return float("nan")
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac


def _summarize(values: list[float]) -> dict[str, float]:
    """Descriptive stats on a 1-D list, identical to extract_variability.py's
    summarize() with numpy replaced by stdlib."""
    n = len(values)
    if n == 0:
        nan = float("nan")
        return {"n": 0, "mean": nan, "std": nan, "cv_pct": nan,
                "ci95_half": nan, "ci95_low": nan, "ci95_high": nan,
                "median": nan, "p95": nan, "p99": nan, "min": nan, "max": nan}
    mean = sum(values) / n
    if n > 1:
        var = sum((v - mean) ** 2 for v in values) / (n - 1)
        std = var ** 0.5
    else:
        std = 0.0
    cv = (std / mean * 100.0) if mean != 0 else float("nan")
    ci_half = (_t_critical_95(n - 1) * std / (n ** 0.5)) if n > 1 else 0.0
    sv = sorted(values)
    return {
        "n": n, "mean": mean, "std": std, "cv_pct": cv,
        "ci95_half": ci_half, "ci95_low": mean - ci_half, "ci95_high": mean + ci_half,
        "median": _percentile(sv, 50), "p95": _percentile(sv, 95),
        "p99": _percentile(sv, 99), "min": sv[0], "max": sv[-1],
    }


def _convergence_delta(values_in_order: list[float]) -> tuple[float, float, float]:
    """Compare mean of first half vs second half. Returns (m1, m2, delta_pct).
    Mirrors convergence_check() in extract_variability.py."""
    n = len(values_in_order)
    if n < 4:
        return (float("nan"), float("nan"), float("nan"))
    half = n // 2
    m1 = sum(values_in_order[:half]) / half
    m2 = sum(values_in_order[half:]) / (n - half)
    if m1 == 0:
        return (m1, m2, float("nan"))
    return (m1, m2, abs(m2 - m1) / m1 * 100.0)


def _extract_metric(row: dict[str, Any], metric: str) -> float | None:
    """Pull `metric` out of a JSONL row. Falls back through server_metrics for
    backward compatibility with both the new schema (top-level total_time_ms)
    and the server response (server_metrics.processingTimeMs, etc.)."""
    sm = row.get("server_metrics") or {}
    candidates = {
        "throughput": [sm.get("throughputMB_s"), sm.get("throughputMBps")],
        "total_time_ms": [row.get("total_time_ms"), sm.get("totalTimeMs"),
                          sm.get("processingTimeMs"), row.get("client_total_ms")],
        "process_time_ms": [sm.get("processingTimeMs"), row.get("client_total_ms")],
        # `coreTimeMs` is the post-fix field; `fragmentationTimeMs` is the
        # legacy (and misleading: it bundled frag+AONT under fragmentation).
        # Falling back keeps old JSONL files parseable.
        "fragmentation_time_ms": [sm.get("coreTimeMs"), sm.get("fragmentationTimeMs")],
        "aont_time_ms": [sm.get("aontTimeMs")],  # deprecated; always 0 in new responses
        "phase1_split_ms": [sm.get("phase1_split_ms")],
        "phase2_aes_ms": [sm.get("phase2_aes_ms")],
        "phase3_assembly_ms": [sm.get("phase3_assembly_ms")],
        "phase4_aont_ms": [sm.get("phase4_aont_ms")],
        "reconstruction_verification_ms": [row.get("reconstruction_verification_ms")],
        "client_total_ms": [row.get("client_total_ms")],
    }
    if metric == "throughput":
        # Recompute throughput from the SERVER-SIDE processing time for ALL
        # modes (including `full`). The previous behaviour included client
        # reconstruction time for `full` only, which biased the speed-up
        # comparison against `full-encryption-full` (which does no recon).
        # Server-side processingTimeMs is the apples-to-apples denominator:
        # ingest -> AES -> AONT -> Mongo -> distribute, identical across
        # full-pipeline modes.
        # The end-to-end (round-trip) view is preserved as the separate
        # metrics `total_time_ms` and `reconstruction_verification_ms`.
        size_bytes = row.get("size_bytes", 0)
        denom_ms = (sm.get("processingTimeMs") or sm.get("totalTimeMs")
                    or row.get("client_total_ms") or 0.0)
        if denom_ms and denom_ms > 0 and size_bytes > 0:
            return (size_bytes / 1024.0 / 1024.0) / (denom_ms / 1000.0)
        return None

    for v in candidates.get(metric, []):
        if isinstance(v, (int, float)):
            return float(v)
    return None


def _key_to_str(key: tuple) -> str:
    mode, fmt, l_v, e_v, k_v, f_v, size = key
    return f"{mode}/{fmt} l={l_v} e={e_v} k={k_v} f={f_v} | {size}"


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read a JSON Lines file into a list of dicts. Skips empty lines."""
    out: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def _compute_stats_rows(rows: list[dict[str, Any]], metric: str,
                        baseline_filter: dict[str, Any] | None = None,
                        *, include_errors: bool = False,
                        only_validated: bool = False,
                        include_warmup: bool = False,
                        only_warmup: bool = False) -> list[dict[str, Any]]:
    """Group raw JSONL rows by (mode, format, l, e, k, f, size) and compute
    descriptive statistics for `metric`. Optionally compute the speed-up
    relative to a baseline group (same payload size). Pure function — no IO."""
    groups: dict[tuple, list[tuple[int, float]]] = {}
    for row in rows:
        if row.get("http_status") != 200 and not include_errors:
            continue
        if only_validated and row.get("mode") == "full" \
                and row.get("validation_result") not in (None, "PASSED"):
            continue
        is_warmup = bool(row.get("warmup", False))
        if only_warmup and not is_warmup:
            continue
        if (not only_warmup) and is_warmup and not include_warmup:
            continue
        val = _extract_metric(row, metric)
        if val is None or val <= 0:
            continue
        key = (row["mode"], row["format"], row.get("l", 7),
               row["e"], row["k"], row["f"], row["size_label"])
        groups.setdefault(key, []).append((row.get("iteration", 0), val))

    if not groups:
        return []

    baseline_mean_by_size: dict[str, float] = {}
    if baseline_filter:
        accum: dict[str, list[float]] = {}
        for key, items in groups.items():
            if not _key_matches(key, baseline_filter):
                continue
            size = key[6]
            for _, v in items:
                accum.setdefault(size, []).append(v)
        for size, vals in accum.items():
            baseline_mean_by_size[size] = sum(vals) / len(vals)

    out: list[dict[str, Any]] = []
    for key in sorted(groups.keys()):
        items_sorted = sorted(groups[key], key=lambda x: x[0])
        values_in_order = [v for _, v in items_sorted]
        stats = _summarize(values_in_order)
        m1, m2, conv_delta = _convergence_delta(values_in_order)
        mode, fmt, l_v, e_v, k_v, f_v, size = key
        row_out = {
            "mode": mode, "format": fmt,
            "l": l_v, "e": e_v, "k": k_v, "f": f_v,
            "size_label": size, "metric": metric,
            **stats,
            "conv_first_half_mean": m1, "conv_second_half_mean": m2,
            "conv_delta_pct": conv_delta,
            "conv_ok": (False if (conv_delta != conv_delta) else (conv_delta < 3.0)),
        }
        if baseline_filter and size in baseline_mean_by_size and baseline_mean_by_size[size] > 0:
            row_out["baseline_mean"] = baseline_mean_by_size[size]
            row_out["speedup"] = stats["mean"] / baseline_mean_by_size[size]
        out.append(row_out)
    return out


_STATS_COLS_BASE = [
    "mode", "format", "l", "e", "k", "f", "size_label", "metric",
    "n", "mean", "std", "cv_pct", "ci95_half", "ci95_low", "ci95_high",
    "median", "p95", "p99", "min", "max",
    "conv_first_half_mean", "conv_second_half_mean",
    "conv_delta_pct", "conv_ok",
]


def _write_stats_csv(summary_rows: list[dict[str, Any]], out_path: Path,
                      has_speedup: bool) -> None:
    import csv
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cols = list(_STATS_COLS_BASE)
    if has_speedup:
        cols += ["baseline_mean", "speedup"]
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for row in summary_rows:
            w.writerow(row)


def cmd_stats(args: argparse.Namespace) -> int:
    in_path = Path(args.results)
    if not in_path.is_file():
        print(f"Not found: {in_path}", file=sys.stderr)
        return 1

    rows = _load_jsonl(in_path)
    baseline_filter = _parse_baseline_selector(args.baseline) if args.baseline else None

    summary_rows = _compute_stats_rows(
        rows, args.metric,
        baseline_filter=baseline_filter,
        include_errors=args.include_errors,
        only_validated=args.only_validated,
        include_warmup=args.include_warmup,
        only_warmup=args.only_warmup,
    )
    if not summary_rows:
        print("No data after filtering.", file=sys.stderr)
        return 1

    _print_stats_table(summary_rows, args.metric, baseline_filter is not None)

    if args.out_csv:
        _write_stats_csv(summary_rows, Path(args.out_csv), baseline_filter is not None)
        print(f"\nWrote summary CSV: {args.out_csv}")
    return 0


def _parse_baseline_selector(spec: str) -> dict[str, Any]:
    """Parse "mode=full-encryption,format=json" into a dict for filtering."""
    out: dict[str, Any] = {}
    for chunk in spec.split(","):
        if "=" not in chunk:
            continue
        k, v = chunk.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k in ("l", "e", "k", "f"):
            out[k] = int(v)
        else:
            out[k] = v
    return out


def _key_matches(key: tuple, filt: dict[str, Any]) -> bool:
    mode, fmt, l_v, e_v, k_v, f_v, size = key
    if "mode" in filt and filt["mode"] != mode: return False
    if "format" in filt and filt["format"] != fmt: return False
    if "l" in filt and filt["l"] != l_v: return False
    if "e" in filt and filt["e"] != e_v: return False
    if "k" in filt and filt["k"] != k_v: return False
    if "f" in filt and filt["f"] != f_v: return False
    if "size_label" in filt and filt["size_label"] != size: return False
    return True


def _print_stats_table(rows: list[dict[str, Any]], metric: str, with_speedup: bool) -> None:
    if not rows:
        return
    # Group by configuration (mode, format, l, e, k, f) for readability.
    by_cfg: dict[tuple, list[dict[str, Any]]] = {}
    for r in rows:
        cfg = (r["mode"], r["format"], r.get("l", 7), r["e"], r["k"], r["f"])
        by_cfg.setdefault(cfg, []).append(r)

    print()
    title = f"PE-AONT statistics on metric: {metric}"
    print("=" * len(title)); print(title); print("=" * len(title))

    for cfg, cfg_rows in by_cfg.items():
        mode, fmt, l_v, e_v, k_v, f_v = cfg
        print(f"\n## {mode}/{fmt}  l={l_v} e={e_v} k={k_v} f={f_v}")
        header_cols = ["size", "n", "mean", "std", "cv%",
                       "95% CI", "p50", "p95", "p99", "conv Δ%"]
        if with_speedup:
            header_cols.append("speedup")
        widths = [8, 4, 9, 8, 6, 18, 9, 9, 9, 8] + ([8] if with_speedup else [])
        header = "  ".join(c.rjust(w) for c, w in zip(header_cols, widths))
        print("-" * len(header)); print(header); print("-" * len(header))
        for r in cfg_rows:
            ci = f"[{r['ci95_low']:.2f},{r['ci95_high']:.2f}]"
            conv = (f"{r['conv_delta_pct']:.2f}" + ("*" if not r["conv_ok"] else " ")) \
                if r["conv_delta_pct"] == r["conv_delta_pct"] else "  -  "
            cells = [r["size_label"], str(r["n"]),
                     f"{r['mean']:.3f}", f"{r['std']:.3f}", f"{r['cv_pct']:.1f}",
                     ci, f"{r['median']:.3f}", f"{r['p95']:.3f}",
                     f"{r['p99']:.3f}", conv]
            if with_speedup:
                cells.append(f"{r.get('speedup', float('nan')):.2f}x"
                              if "speedup" in r else "-")
            print("  ".join(c.rjust(w) for c, w in zip(cells, widths)))
        print("-" * len(header))
    print("\nLegend:")
    print("  cv%      = coefficient of variation (std/mean × 100)")
    print("  95% CI   = Student's t two-sided 95% confidence interval on the mean")
    print("  conv Δ%  = |mean(first half) - mean(second half)| / mean(first half) × 100")
    print("             (* marks Δ > 3% — sample may not have converged)")
    if with_speedup:
        print("  speedup  = cell mean / baseline mean (same payload size)")


# ---------- LaTeX tables (replaces variability_table_*.tex + baseline_comparison_*.tex) ----------
#
# Three flavors, matching the original BENCHMARK/ scripts:
#   - variability: one table per payload size, 4 columns
#                  (Configuration | Throughput ± CI | p99/p50 | Δ_conv)
#   - baseline-single:    one table at a chosen payload, 3 columns
#                         (Scheme | Throughput | Speedup vs baseline)
#   - baseline-extended:  one wide table, all payloads × all PE-AONT configs,
#                         with speedup of each PE-AONT cell vs baseline.

MODE_LABEL = {
    "core": "Core",
    "full": "Full",
    "full-encryption": "Full-encryption",
    "breakdown": "Breakdown",
}
FORMAT_LABEL = {"json": "JSON", "files": "File"}
SIZE_LATEX_LABEL = {
    "1kb": "1\\,kB", "5kb": "5\\,kB", "10kb": "10\\,kB",
    "50kb": "50\\,kB", "100kb": "100\\,kB", "500kb": "500\\,kB",
    "1mb": "1\\,MB", "5mb": "5\\,MB", "10mb": "10\\,MB",
}
PAYLOAD_ORDER = ["1kb", "5kb", "10kb", "50kb", "100kb", "500kb",
                 "1mb", "5mb", "10mb"]


def _config_label(row: dict[str, str]) -> str:
    """Build the human-readable scheme label from a stats CSV row.
    Includes k so rows with the same (mode, format, e) but different k
    are not collapsed into duplicate-looking labels.
    """
    mode = MODE_LABEL.get(row["mode"], row["mode"])
    fmt = FORMAT_LABEL.get(row["format"], row["format"])
    return f"{mode} {fmt} k={row['k']} e={row['e']}"


def _config_label_baseline(row: dict[str, str]) -> str:
    """Baseline tables read e.g. 'PE-AONT k=4, e=2 (JSON)' vs
    'Full-encryption AONT (JSON)'.

    Both the Core-scope baseline (`mode=full-encryption`) and the Full-pipeline
    baseline (`mode=full-encryption-full`) collapse to a single 'Full-encryption
    AONT' label so downstream callers (variability/baseline-extended) need not
    know which CSV they are consuming. Mode and format tags are appended so
    that Core vs Full PE-AONT rows, and JSON vs File rows, do not collide in
    tables that mix more than one of those dimensions.
    """
    fmt = FORMAT_LABEL.get(row.get("format", ""), row.get("format", ""))
    fmt_tag = f" ({fmt})" if fmt else ""
    if row["mode"] in ("full-encryption", "full-encryption-full"):
        return f"Full-encryption AONT{fmt_tag}"
    if row["mode"] == "full":
        return f"PE-AONT (Full) k={row['k']}, e={row['e']}{fmt_tag}"
    # mode in {core, breakdown}
    return f"PE-AONT k={row['k']}, e={row['e']}{fmt_tag}"


def _load_stats_csv(path: Path) -> list[dict[str, str]]:
    import csv
    with path.open("r", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _f(row: dict[str, str], col: str) -> float:
    try:
        return float(row[col])
    except (KeyError, ValueError, TypeError):
        return float("nan")


# Mode → comparison scope. Two modes are in the same scope iff they instrument
# the same set of operations; only same-scope rows can be compared via speed-up.
#   "core_scope" = Core algorithm only (frag + AES + AONT). PE-AONT-vs-full
#                  speed-up is meaningful here against `full-encryption`.
#   "full_scope" = Full pipeline (Core + MongoDB + distribute + register).
#                  PE-AONT-vs-full speed-up is meaningful against `full-encryption-full`.
#   "aes_scope"  = Raw AES-128-CBC ceiling. No coherent PE-AONT vs full-enc
#                  speed-up exists here (every byte is encrypted by definition).
_SCOPE_BY_MODE = {
    "core":                 "core_scope",
    "breakdown":            "core_scope",
    "full-encryption":      "core_scope",
    "full":                 "full_scope",
    "full-encryption-full": "full_scope",
    "aes-baseline":         "aes_scope",
}
_BASELINE_MODE_BY_SCOPE = {
    "core_scope": "full-encryption",
    "full_scope": "full-encryption-full",
    # "aes_scope" intentionally absent — no comparison.
}


def _build_paired_baselines(rows: list[dict[str, str]]) -> dict[tuple[str, str, str], float]:
    """Pool baseline throughput per (scope, k, format), n-weighted across all e
    values (the full-encryption modes force e=k server-side, so requested e
    just duplicates measurements at the same effective configuration).

    Returns a dict {(scope, k, fmt): pooled_mean_throughput} usable for
    same-scope, same-k, same-format PE-AONT-vs-full speed-up calculations.
    """
    from collections import defaultdict
    acc: dict[tuple[str, str, str], list[tuple[float, float]]] = defaultdict(list)
    for r in rows:
        mode = r.get("mode", "")
        scope = _SCOPE_BY_MODE.get(mode)
        if scope is None or scope == "aes_scope":
            continue
        if mode != _BASELINE_MODE_BY_SCOPE.get(scope):
            continue
        m = _f(r, "mean")
        try:
            n = float(r.get("n", 0))
        except (TypeError, ValueError):
            n = 0.0
        if m != m or n <= 0:
            continue
        acc[(scope, r.get("k", ""), r.get("format", ""))].append((m, n))

    out: dict[tuple[str, str, str], float] = {}
    for key, pairs in acc.items():
        total_n = sum(n for _, n in pairs)
        if total_n > 0:
            out[key] = sum(m * n for m, n in pairs) / total_n
    return out


def _row_speedup(r: dict[str, str],
                 paired_baselines: dict[tuple[str, str, str], float]) -> float | None:
    """Compute the paired (scope, k, format) speed-up for a single stats-CSV row.
    Returns None if the row is out of scope (aes-baseline) or no matching
    baseline exists in the data.
    """
    scope = _SCOPE_BY_MODE.get(r.get("mode", ""))
    if scope is None or scope == "aes_scope":
        return None
    base = paired_baselines.get((scope, r.get("k", ""), r.get("format", "")))
    if base is None or base <= 0:
        return None
    m = _f(r, "mean")
    if m != m:
        return None
    return m / base


def _write_variability_tex(rows: list[dict[str, str]], tex_prefix: str) -> list[Path]:
    """One LaTeX file per payload size; each file has a self-contained
    \\begin{table}...\\end{table} with 5 columns:
    Configuration | Throughput | p99/p50 | Δ_conv | Speedup.

    The Speedup column is the paired same-scope ratio against the full-encryption
    baseline at the same (k, format): `full-encryption` for Core-scope rows
    (core, breakdown, full-encryption), `full-encryption-full` for Full-pipeline-
    scope rows (full, full-encryption-full).  AES-baseline rows show '-' because
    no coherent PE-vs-full-enc comparison exists at that scope (every byte is
    encrypted).  Baseline rows themselves show their own mean / pooled-baseline
    (≈ 1.00 ± internal noise across e values).
    """
    # Pool baselines once per CSV (they cover every payload size in `rows`).
    paired_baselines_all = _build_paired_baselines(rows)

    # Bucket by payload, then sort each bucket by (mode, format, e, k, f).
    by_payload: dict[str, list[dict[str, str]]] = {}
    for r in rows:
        by_payload.setdefault(r["size_label"], []).append(r)

    written: list[Path] = []
    for payload in PAYLOAD_ORDER:
        cell_rows = by_payload.get(payload)
        if not cell_rows:
            continue
        cell_rows.sort(key=lambda r: (r["mode"], r["format"], int(r["e"]),
                                       int(r["k"]), int(r["f"])))

        # Rebuild paired baselines restricted to this payload — speed-up must
        # be computed at the same size_label as the row being scored.
        per_payload_rows = cell_rows
        paired_baselines = _build_paired_baselines(per_payload_rows)

        size_label = SIZE_LATEX_LABEL.get(payload, payload)
        safe = payload.replace(" ", "")
        lines: list[str] = []
        lines.append("% Auto-generated by bench.py latex --type variability")
        lines.append(f"% Payload size: {size_label}")
        lines.append("\\begin{table}[h]")
        lines.append("\\centering")
        lines.append(
            f"\\caption{{\\label{{tab:variability_{safe}}} Throughput at "
            f"{size_label} payload, reported as mean $\\pm$ 95\\,\\% confidence "
            f"interval (Student's $t$). The $p_{{99}}/p_{{50}}$ column is the "
            f"ratio between the 99th and 50th percentile of the per-iteration "
            f"throughput. The $\\Delta_{{\\text{{conv}}}}$ column reports the "
            f"relative gap between the mean over the first half and the second "
            f"half of the iterations; values below 3\\,\\% (unmarked) indicate "
            f"that the sample has converged, $\\dagger$ marks values above 3\\,\\%. "
            f"The Speedup column is the ratio of each row's mean to the "
            f"\\emph{{same-scope}} full-encryption baseline at the same "
            f"$(k, \\text{{format}})$: \\texttt{{full-encryption}} for "
            f"Core/Breakdown rows, \\texttt{{full-encryption-full}} for Full-"
            f"pipeline rows; AES-baseline rows have no coherent baseline and "
            f"show `-'.}}"
        )
        lines.append("\\begin{tabular}{lcccc}")
        lines.append("\\hline")
        lines.append(
            "Configuration & Throughput (MB/s) "
            "& $p_{99}/p_{50}$ & $\\Delta_{\\text{conv}}$ & Speedup \\\\"
        )
        lines.append("\\hline")
        for r in cell_rows:
            mean = _f(r, "mean")
            ci_half = _f(r, "ci95_half")
            p99 = _f(r, "p99")
            p50 = _f(r, "median")
            conv = _f(r, "conv_delta_pct")
            conv_ok = (r.get("conv_ok", "").lower() == "true")

            c_thr = f"${mean:.2f} \\pm {ci_half:.2f}$"
            if p50 != p50 or p50 == 0:
                c_ratio = "-"
            else:
                c_ratio = f"${p99 / p50:.2f}\\times$"
            if conv != conv:  # NaN
                c_conv = "-"
            else:
                marker = "" if conv_ok else "$^\\dagger$"
                c_conv = f"${conv:.2f}\\,\\%${marker}"

            spd = _row_speedup(r, paired_baselines)
            if spd is None:
                c_spd = "-"
            else:
                c_spd = f"${spd:.2f}\\times$"

            lines.append(f"{_config_label(r)} & {c_thr} & {c_ratio} & {c_conv} & {c_spd} \\\\")
        lines.append("\\hline")
        lines.append("\\end{tabular}")
        lines.append("\\end{table}")

        out = Path(f"{tex_prefix}_{payload}.tex")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.append(out)
    return written


def _write_baseline_single_tex(rows: list[dict[str, str]], out_path: Path,
                                payload: str) -> None:
    """4-column table at one payload size:
       Scheme | PE-AONT Throughput | Baseline (k=e) Throughput | Speedup.

    The Baseline column shows the mean throughput of the full-encryption
    baseline (``mode in {full-encryption, full-encryption-full}``) at the
    **same (k, format)** as each PE-AONT row.  This is the true apples-to-
    apples comparison because the full-encryption modes force ``e = k`` on
    the server side: the requested ``e`` values (2, 3, …) all collapse to
    the same effective configuration at a given ``k``, so we pool them with
    an n-weighted mean.

    The Speedup column is then ``pe_mean / baseline_at_same_(k, fmt)``, i.e.
    directly verifiable as the ratio of the two visible throughput columns.
    This replaces the previous global-baseline speedup (averaged over all
    ``(k, e)`` for ``format=json``), which was opaque on per-row inspection.

    Baseline rows themselves are no longer printed as separate body rows —
    their values live in the Baseline column instead.
    """
    size_label = SIZE_LATEX_LABEL.get(payload, payload)
    cell_rows = [r for r in rows if r.get("size_label") == payload]
    if not cell_rows:
        print(f"[warn] no rows at payload={payload}", file=sys.stderr)
        return

    baseline_modes = {"full-encryption", "full-encryption-full"}
    base_rows = [r for r in cell_rows if r.get("mode") in baseline_modes]
    pe_rows   = [r for r in cell_rows if r.get("mode") not in baseline_modes]

    # Per (k, format) baseline mean: n-weighted average over all e (the server
    # forces e = k anyway, so the e-axis duplicates measurements). Falls back
    # to per-format global baseline, then to row-level baseline_mean.
    from collections import defaultdict
    base_by_kfmt_acc: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
    base_by_fmt_acc:  dict[str, list[tuple[float, float]]] = defaultdict(list)
    for r in base_rows:
        m = _f(r, "mean")
        try:
            n = float(r.get("n", 0))
        except (TypeError, ValueError):
            n = 0.0
        if m != m or n <= 0:
            continue
        k_v = r.get("k", "")
        fmt = r.get("format", "")
        base_by_kfmt_acc[(k_v, fmt)].append((m, n))
        base_by_fmt_acc[fmt].append((m, n))

    def _pooled(pairs: list[tuple[float, float]]) -> float | None:
        total_n = sum(n for _, n in pairs)
        if total_n <= 0:
            return None
        return sum(m * n for m, n in pairs) / total_n

    base_by_kfmt = {k: _pooled(v) for k, v in base_by_kfmt_acc.items()}
    base_by_fmt  = {k: _pooled(v) for k, v in base_by_fmt_acc.items()}

    # Sort PE-AONT rows: format first (JSON before File), then by k, then e.
    fmt_order = {"json": 0, "files": 1}
    pe_rows.sort(key=lambda r: (
        fmt_order.get(r.get("format", ""), 99),
        int(r.get("k", 0) or 0),
        int(r.get("e", 0) or 0),
    ))

    lines: list[str] = []
    lines.append(f"% Auto-generated by bench.py latex --type baseline-single (payload {size_label})")
    lines.append("\\begin{table}[h]")
    lines.append("\\centering")
    lines.append(
        f"\\caption{{\\label{{tab:baseline}} PE-AONT vs.\\ full-encryption AONT "
        f"($e = k$) on the same testbed ({size_label}, mean $\\pm$ 95\\,\\% CI "
        f"over $n$ iterations). The Baseline column is the n-weighted mean "
        f"throughput of \\texttt{{full-encryption-full}} at the same "
        f"$(k, \\text{{format}})$; the Speedup column is the PE-AONT mean "
        f"divided by that baseline.}}"
    )
    lines.append("\\begin{tabular}{lccc}")
    lines.append("\\hline")
    lines.append("Scheme & PE-AONT (MB/s) & Baseline $e{=}k$ (MB/s) & Speedup \\\\")
    lines.append("\\hline")

    for r in pe_rows:
        mean = _f(r, "mean")
        ci_half = _f(r, "ci95_half")
        scheme = _config_label_baseline(r)
        k_v = r.get("k", "")
        fmt = r.get("format", "")

        base_mean = base_by_kfmt.get((k_v, fmt))
        if base_mean is None:
            base_mean = base_by_fmt.get(fmt)
        if base_mean is None:
            base_mean = _f(r, "baseline_mean")
            if base_mean != base_mean:
                base_mean = None

        thr_str = f"${mean:.2f} \\pm {ci_half:.2f}$"
        if base_mean is not None and base_mean > 0 and mean == mean:
            base_str = f"${base_mean:.2f}$"
            spd_str = f"${(mean / base_mean):.2f}\\times$"
        else:
            base_str = "-"
            spd_str = "-"
        lines.append(f"{scheme} & {thr_str} & {base_str} & {spd_str} \\\\")

    lines.append("\\hline")
    lines.append("\\end{tabular}")
    lines.append("\\end{table}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_baseline_extended_tex(rows: list[dict[str, str]], out_path: Path) -> None:
    """Wide LaTeX table: one row per (payload, format, k), columns for the
    full-encryption baseline at that exact (k, format, payload) plus one
    PE-AONT (throughput, speed-up) pair per requested ``e`` value.

    Why ``k`` is a row dimension (not a column): the full-encryption baseline
    is itself a function of ``k`` (more peers to distribute to ⇒ more network
    cost ⇒ lower throughput).  Having a single Baseline cell on a row that
    also spans multiple ``k`` columns would force the Speedup column to use
    a different baseline than the one shown — visually inconsistent.

    Baselines per (k, format, payload) are pooled n-weighted across all
    requested ``e`` values for the baseline mode (server forces e=k anyway,
    so requested e is just a measurement duplicate at the same effective
    configuration).
    """
    from collections import defaultdict
    baseline_modes = {"full-encryption", "full-encryption-full"}

    # 1. Pool baseline rows by (k, fmt, size) — n-weighted mean and CI.
    base_acc: dict[tuple[str, str, str], list[tuple[float, float, float]]] = defaultdict(list)
    for r in rows:
        if r.get("mode") not in baseline_modes:
            continue
        m = _f(r, "mean"); ci = _f(r, "ci95_half")
        try:
            n = float(r.get("n", 0))
        except (TypeError, ValueError):
            n = 0.0
        if m != m or n <= 0:
            continue
        base_acc[(r.get("k", ""), r.get("format", ""), r.get("size_label", ""))]\
            .append((m, ci if ci == ci else 0.0, n))

    def _pool_mean_ci(triples: list[tuple[float, float, float]]) -> tuple[float, float]:
        total_n = sum(n for _, _, n in triples)
        if total_n <= 0:
            return (float("nan"), float("nan"))
        mean = sum(m * n for m, _, n in triples) / total_n
        # Pool CI half-width by quadrature (approximation; same scope across pooled groups).
        ci = (sum((c * c) * n for _, c, n in triples) / total_n) ** 0.5
        return (mean, ci)

    base_pooled: dict[tuple[str, str, str], tuple[float, float]] = {
        k: _pool_mean_ci(v) for k, v in base_acc.items()
    }

    # 2. Index PE-AONT rows by (k, e, fmt, size). Track formats + (k, e) seen.
    pe_by: dict[tuple[str, str, str, str], dict[str, str]] = {}
    pe_e: set[int] = set()
    pe_k: set[int] = set()
    formats_seen: list[str] = []
    for r in rows:
        mode = r.get("mode", "")
        fmt = r.get("format", "")
        if fmt and fmt not in formats_seen:
            formats_seen.append(fmt)
        if mode in baseline_modes:
            continue
        try:
            kv = int(r.get("k", "0")); ev = int(r.get("e", "0"))
        except ValueError:
            continue
        pe_by[(str(kv), str(ev), fmt, r.get("size_label", ""))] = r
        pe_k.add(kv); pe_e.add(ev)

    if not pe_by or not base_pooled:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text("% baseline_extended: no rows; nothing to render.\n",
                            encoding="utf-8")
        return

    sorted_k = sorted(pe_k)
    sorted_e = sorted(pe_e)
    # 3 row-label cols (Payload, Path, k) + 1 baseline + 2 per e (throughput, speed-up).
    col_spec = "lll" + "c" + "cc" * len(sorted_e)
    headers = ["Payload", "Path", "$k$", "Full-enc base (MB/s)"]
    for ev in sorted_e:
        headers += [f"PE-AONT $e{{=}}{ev}$ (MB/s)", "speed-up"]

    lines: list[str] = []
    lines.append("% Auto-generated by bench.py latex --type baseline-extended")
    lines.append("\\begin{table}[h]")
    lines.append("\\centering")
    lines.append("\\small")
    lines.append(
        "\\caption{\\label{tab:baseline-extended} PE-AONT vs.\\ full-encryption "
        "AONT ($e = k$) across all payload sizes, content types, and $k$ "
        "values. The Full-enc base column is the n-weighted mean throughput "
        "of the full-encryption baseline at the same $(\\text{payload}, "
        "\\text{format}, k)$; each PE-AONT cell reports mean $\\pm$ 95\\,\\% "
        "CI and the speed-up vs.\\ that row's baseline.}"
    )
    lines.append(f"\\begin{{tabular}}{{{col_spec}}}")
    lines.append("\\hline")
    lines.append(" & ".join(headers) + " \\\\")
    lines.append("\\hline")

    for fmt in formats_seen:
        if fmt in {"json", "files"} and fmt not in formats_seen:
            continue
        first_in_format = True
        for size in PAYLOAD_ORDER:
            for kv in sorted_k:
                base = base_pooled.get((str(kv), fmt, size))
                if base is None:
                    continue
                b_mean, b_ci = base
                row = [
                    SIZE_LATEX_LABEL.get(size, size),
                    FORMAT_LABEL.get(fmt, fmt),
                    f"${kv}$",
                    f"${b_mean:.2f} \\pm {b_ci:.2f}$",
                ]
                for ev in sorted_e:
                    cell = pe_by.get((str(kv), str(ev), fmt, size))
                    if not cell:
                        row += ["-", "-"]
                        continue
                    m = _f(cell, "mean"); ci = _f(cell, "ci95_half")
                    row.append(f"${m:.2f} \\pm {ci:.2f}$")
                    if b_mean and b_mean > 0 and m == m:
                        row.append(f"${(m / b_mean):.2f}\\times$")
                    else:
                        row.append("-")
                lines.append(" & ".join(row) + " \\\\")
                first_in_format = False
            # Light horizontal rule between payload sizes for readability.
            if not first_in_format:
                lines.append("\\hdashline" if False else "")
        lines.append("\\hline")
    lines.append("\\end{tabular}")
    lines.append("\\end{table}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(line for line in lines if line is not None) + "\n",
                        encoding="utf-8")


# ---------- New coherent-comparison tables ----------
#
# All three reuse the same input shape as `_write_variability_tex`: a stats CSV
# row list with (mode, format, k, e, f, size_label, mean, ci95_half, ...).
# They emit ONE .tex file per payload size, similarly to variability_*.tex.

def _write_aes_ceiling_tex(rows: list[dict[str, str]], tex_prefix: str) -> list[Path]:
    """One .tex per payload: each non-AES mode's throughput against the raw
    AES-128-CBC ceiling at the same (payload, format), n-weighted across (k, e).

    The AES baseline does not depend on k/e: it is just AES on the input bytes.
    Rows tagged `aes-baseline` at different (k, e) measure the same operation;
    we pool them per (payload, format) to get a single ceiling per format.

    The ratio column is ``mode_throughput / aes_ceiling``:
      - ratio > 1 → mode encrypts less than full payload (PE-AONT with e<k)
      - ratio ≈ 1 → mode reaches the AES ceiling (impossible to exceed structurally)
      - ratio < 1 → mode adds non-AES overhead (frag + AONT, or full pipeline I/O)
    """
    from collections import defaultdict

    # Bucket rows by payload.
    by_payload: dict[str, list[dict[str, str]]] = {}
    for r in rows:
        by_payload.setdefault(r.get("size_label", ""), []).append(r)

    written: list[Path] = []
    for payload in PAYLOAD_ORDER:
        cell_rows = by_payload.get(payload)
        if not cell_rows:
            continue

        # 1. Pool AES ceiling per format at this payload.
        aes_acc: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for r in cell_rows:
            if r.get("mode") != "aes-baseline":
                continue
            m = _f(r, "mean")
            try:
                n = float(r.get("n", 0))
            except (TypeError, ValueError):
                n = 0.0
            if m == m and n > 0:
                aes_acc[r.get("format", "")].append((m, n))
        aes_ceiling: dict[str, float] = {}
        for fmt, pairs in aes_acc.items():
            tot_n = sum(n for _, n in pairs)
            if tot_n > 0:
                aes_ceiling[fmt] = sum(m * n for m, n in pairs) / tot_n
        if not aes_ceiling:
            continue  # nothing to compare against at this payload

        # 2. Body rows: every non-AES mode, sorted (mode, format, k, e).
        body = [r for r in cell_rows if r.get("mode") != "aes-baseline"]
        body.sort(key=lambda r: (r.get("mode", ""), r.get("format", ""),
                                  int(r.get("k", 0) or 0), int(r.get("e", 0) or 0)))

        size_label = SIZE_LATEX_LABEL.get(payload, payload)
        safe = payload.replace(" ", "")
        lines: list[str] = []
        lines.append("% Auto-generated by bench.py latex --type aes-ceiling")
        lines.append(f"% Payload size: {size_label}")
        lines.append("\\begin{table}[h]")
        lines.append("\\centering")
        lines.append(
            f"\\caption{{\\label{{tab:aes_ceiling_{safe}}} Throughput vs.\\ the "
            f"raw AES-128-CBC ceiling at {size_label}.  The AES ceiling is the "
            f"n-weighted mean of \\texttt{{mode=aes-baseline}} over all "
            f"requested $(k, e)$ at the same payload and format (the AES "
            f"operation does not depend on $k/e$).  Ratio = mode throughput / "
            f"AES ceiling: values above 1 indicate the mode encrypts only a "
            f"fraction of the payload (PE-AONT with $e<k$); values below 1 "
            f"indicate non-AES overhead (fragmentation, AONT XOR, or full-"
            f"pipeline I/O).}}"
        )
        lines.append("\\begin{tabular}{lccc}")
        lines.append("\\hline")
        lines.append(
            "Configuration & AES ceiling (MB/s) & Mode throughput (MB/s) "
            "& Ratio \\\\"
        )
        lines.append("\\hline")
        for r in body:
            fmt = r.get("format", "")
            ceil = aes_ceiling.get(fmt)
            if ceil is None:
                continue
            m = _f(r, "mean"); ci = _f(r, "ci95_half")
            label = _config_label(r)
            thr = f"${m:.2f} \\pm {ci:.2f}$" if m == m else "-"
            if ceil > 0 and m == m:
                ratio_str = f"${(m / ceil):.2f}\\times$"
            else:
                ratio_str = "-"
            lines.append(f"{label} & ${ceil:.2f}$ & {thr} & {ratio_str} \\\\")
        lines.append("\\hline")
        lines.append("\\end{tabular}")
        lines.append("\\end{table}")

        out = Path(f"{tex_prefix}_{payload}.tex")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.append(out)
    return written


def _write_phase_breakdown_tex(p1_rows: list[dict[str, str]],
                                p2_rows: list[dict[str, str]],
                                p3_rows: list[dict[str, str]],
                                p4_rows: list[dict[str, str]],
                                tex_prefix: str) -> list[Path]:
    """One .tex per payload joining the four phase-timing stats CSVs by
    (mode, format, l, e, k, f, size_label).  Shows per-phase absolute means
    (ms) and percentages of the per-row sum, plus the total Core time.

    Only `mode=breakdown` rows are typically present in the four CSVs (the
    Java breakdown endpoint is the only one that returns phaseN_ms fields).
    Other modes show as "-".
    """
    def _key(r: dict[str, str]) -> tuple:
        return (r.get("mode", ""), r.get("format", ""), r.get("l", ""),
                r.get("e", ""), r.get("k", ""), r.get("f", ""),
                r.get("size_label", ""))

    def _index(rows: list[dict[str, str]]) -> dict[tuple, dict[str, str]]:
        return {_key(r): r for r in rows}

    idx1, idx2, idx3, idx4 = _index(p1_rows), _index(p2_rows), _index(p3_rows), _index(p4_rows)
    keys_all = set(idx1) | set(idx2) | set(idx3) | set(idx4)

    by_payload: dict[str, list[tuple]] = {}
    for k in keys_all:
        by_payload.setdefault(k[6], []).append(k)

    written: list[Path] = []
    for payload in PAYLOAD_ORDER:
        ks = by_payload.get(payload)
        if not ks:
            continue
        ks.sort(key=lambda x: (x[0], x[1], int(x[4] or 0), int(x[3] or 0)))

        size_label = SIZE_LATEX_LABEL.get(payload, payload)
        safe = payload.replace(" ", "")
        lines: list[str] = []
        lines.append("% Auto-generated by bench.py latex --type phase-breakdown")
        lines.append(f"% Payload size: {size_label}")
        lines.append("\\begin{table}[h]")
        lines.append("\\centering")
        lines.append("\\small")
        lines.append(
            f"\\caption{{\\label{{tab:phases_{safe}}} Per-phase breakdown of "
            f"the Core algorithm at {size_label}, recorded by the "
            f"\\texttt{{breakdown}} endpoint with nanoTime probes between "
            f"phases.  Phase~1 = block split, Phase~2 = partial AES on $e$ "
            f"fragments, Phase~3 = block assembly, Phase~4 = AONT XOR.  "
            f"Percentages are computed against the per-row sum of the four "
            f"phase means (phase sum $\\approx$ \\texttt{{coreTimeMs}} mean "
            f"with sub-microsecond probe overhead).}}"
        )
        lines.append("\\begin{tabular}{lcccccc}")
        lines.append("\\hline")
        lines.append(
            "Configuration & P1 split (ms / \\%) & P2 AES (ms / \\%) "
            "& P3 assembly (ms / \\%) & P4 AONT (ms / \\%) & $\\sum$ (ms) \\\\"
        )
        lines.append("\\hline")
        for key in ks:
            r1 = idx1.get(key); r2 = idx2.get(key); r3 = idx3.get(key); r4 = idx4.get(key)
            m1 = _f(r1, "mean") if r1 else float("nan")
            m2 = _f(r2, "mean") if r2 else float("nan")
            m3 = _f(r3, "mean") if r3 else float("nan")
            m4 = _f(r4, "mean") if r4 else float("nan")
            vals = [v for v in (m1, m2, m3, m4) if v == v]
            tot = sum(vals) if vals else 0.0
            def _cell(v: float) -> str:
                if v != v or tot <= 0:
                    return "-"
                return f"${v:.3f}$ / ${(100.0 * v / tot):.1f}\\%$"
            mode, fmt, _, e_v, k_v, _, _ = key
            label = _config_label({"mode": mode, "format": fmt, "k": k_v, "e": e_v})
            tot_str = f"${tot:.3f}$" if tot > 0 else "-"
            lines.append(
                f"{label} & {_cell(m1)} & {_cell(m2)} "
                f"& {_cell(m3)} & {_cell(m4)} & {tot_str} \\\\"
            )
        lines.append("\\hline")
        lines.append("\\end{tabular}")
        lines.append("\\end{table}")

        out = Path(f"{tex_prefix}_{payload}.tex")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.append(out)
    return written


def _write_pipeline_overhead_tex(rows: list[dict[str, str]], tex_prefix: str) -> list[Path]:
    """One .tex per payload pairing Core-scope throughput vs Full-pipeline-
    scope throughput at the same (k, e, format).  Two coherent pairs:

      core               vs full                   → PE-AONT pipeline overhead
      full-encryption    vs full-encryption-full   → baseline pipeline overhead

    Overhead factor = Core throughput / Full throughput.  Tells you how many
    times faster the pure algorithm runs without MongoDB save/remove,
    distribution to k peers, and register lookup.  A value of 13× at 10 MB
    means 92 % of the end-to-end time is non-algorithmic (I/O + network).
    """
    PAIRS = [
        ("core",            "full",                  "PE-AONT"),
        ("full-encryption", "full-encryption-full",  "Full-encryption"),
    ]

    # Index rows by (mode, format, k, e, size_label) for fast pair lookup.
    idx: dict[tuple[str, str, str, str, str], dict[str, str]] = {}
    for r in rows:
        idx[(r.get("mode", ""), r.get("format", ""), r.get("k", ""),
             r.get("e", ""), r.get("size_label", ""))] = r

    written: list[Path] = []
    for payload in PAYLOAD_ORDER:
        # Collect pairs present at this payload.
        body: list[tuple[str, dict[str, str], dict[str, str]]] = []
        for core_mode, full_mode, family in PAIRS:
            for (m, fmt, k_v, e_v, sz), r in idx.items():
                if m != core_mode or sz != payload:
                    continue
                full_r = idx.get((full_mode, fmt, k_v, e_v, sz))
                if full_r is None:
                    continue
                body.append((family, r, full_r))
        if not body:
            continue
        body.sort(key=lambda t: (t[0], t[1].get("format", ""),
                                  int(t[1].get("k", 0) or 0),
                                  int(t[1].get("e", 0) or 0)))

        size_label = SIZE_LATEX_LABEL.get(payload, payload)
        safe = payload.replace(" ", "")
        lines: list[str] = []
        lines.append("% Auto-generated by bench.py latex --type pipeline-overhead")
        lines.append(f"% Payload size: {size_label}")
        lines.append("\\begin{table}[h]")
        lines.append("\\centering")
        lines.append(
            f"\\caption{{\\label{{tab:pipeline_overhead_{safe}}} Pipeline "
            f"overhead at {size_label}: Core-scope (algorithm only) throughput "
            f"vs.\\ Full-pipeline (algorithm + MongoDB save/remove + distribute "
            f"to $k$ peers + register lookup) throughput at the same "
            f"$(k, e, \\text{{format}})$.  The Overhead factor is the ratio "
            f"Core/Full: a value of $X\\times$ means the pipeline I/O and "
            f"network make the end-to-end path $X$ times slower than the "
            f"pure algorithm, i.e.\\ $1 - 1/X$ of the end-to-end time is "
            f"non-algorithmic.}}"
        )
        lines.append("\\begin{tabular}{llccc}")
        lines.append("\\hline")
        lines.append(
            "Family & Configuration & Core (MB/s) & Full (MB/s) "
            "& Overhead factor \\\\"
        )
        lines.append("\\hline")
        for family, core_r, full_r in body:
            cm = _f(core_r, "mean"); cci = _f(core_r, "ci95_half")
            fm = _f(full_r, "mean"); fci = _f(full_r, "ci95_half")
            fmt = FORMAT_LABEL.get(core_r.get("format", ""), core_r.get("format", ""))
            kv = core_r.get("k", ""); ev = core_r.get("e", "")
            cfg = f"{fmt} k={kv}, e={ev}"
            c_str = f"${cm:.2f} \\pm {cci:.2f}$" if cm == cm else "-"
            f_str = f"${fm:.2f} \\pm {fci:.2f}$" if fm == fm else "-"
            if cm == cm and fm == fm and fm > 0:
                ov_str = f"${(cm / fm):.1f}\\times$"
            else:
                ov_str = "-"
            lines.append(f"{family} & {cfg} & {c_str} & {f_str} & {ov_str} \\\\")
        lines.append("\\hline")
        lines.append("\\end{tabular}")
        lines.append("\\end{table}")

        out = Path(f"{tex_prefix}_{payload}.tex")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.append(out)
    return written


def cmd_latex(args: argparse.Namespace) -> int:
    csv_path = Path(args.stats_csv)
    if not csv_path.is_file():
        print(f"Not found: {csv_path}", file=sys.stderr)
        return 1
    rows = _load_stats_csv(csv_path)
    if not rows:
        print("Stats CSV is empty.", file=sys.stderr)
        return 1

    # Apply --filter selectors (column=value1,value2 AND-ed across keys).
    if args.filter:
        filters: dict[str, list[str]] = {}
        for f in args.filter:
            if "=" not in f:
                print(f"[warn] ignoring malformed --filter: {f}", file=sys.stderr)
                continue
            k, vs = f.split("=", 1)
            filters[k.strip()] = [v.strip() for v in vs.split(",") if v.strip()]
        def keep(row: dict[str, str]) -> bool:
            for k, vals in filters.items():
                if str(row.get(k, "")) not in vals:
                    return False
            return True
        before = len(rows)
        rows = [r for r in rows if keep(r)]
        print(f"[filter] kept {len(rows)}/{before} rows after {filters}")
        if not rows:
            print("No rows after filtering.", file=sys.stderr)
            return 1

    if args.type == "variability":
        prefix = args.out_prefix or str(csv_path.with_suffix("").as_posix() + "_variability")
        written = _write_variability_tex(rows, prefix)
        print(f"Wrote {len(written)} variability tables:")
        for p in written:
            print(f"  - {p}")
    elif args.type == "baseline-single":
        if not args.payload:
            print("--payload is required for baseline-single (e.g. --payload 10mb)",
                  file=sys.stderr)
            return 2
        if "speedup" not in (rows[0].keys() if rows else []):
            print("Stats CSV lacks `speedup` column. Re-run `bench.py stats` with "
                  "--baseline to generate it.", file=sys.stderr)
            return 2
        out = Path(args.out_path or f"{csv_path.with_suffix('').as_posix()}_baseline_{args.payload}.tex")
        _write_baseline_single_tex(rows, out, args.payload)
        print(f"Wrote {out}")
    elif args.type == "baseline-extended":
        if "speedup" not in (rows[0].keys() if rows else []):
            print("Stats CSV lacks `speedup` column. Re-run `bench.py stats` with "
                  "--baseline to generate it.", file=sys.stderr)
            return 2
        out = Path(args.out_path or f"{csv_path.with_suffix('').as_posix()}_baseline_extended.tex")
        _write_baseline_extended_tex(rows, out)
        print(f"Wrote {out}")
    elif args.type == "aes-ceiling":
        prefix = args.out_prefix or str(csv_path.with_suffix("").as_posix() + "_aes_ceiling")
        written = _write_aes_ceiling_tex(rows, prefix)
        print(f"Wrote {len(written)} AES-ceiling tables:")
        for p in written:
            print(f"  - {p}")
    elif args.type == "pipeline-overhead":
        prefix = args.out_prefix or str(csv_path.with_suffix("").as_posix() + "_pipeline_overhead")
        written = _write_pipeline_overhead_tex(rows, prefix)
        print(f"Wrote {len(written)} pipeline-overhead tables:")
        for p in written:
            print(f"  - {p}")
    elif args.type == "phase-breakdown":
        # The single stats CSV passed in is taken as phase1; the other three
        # phases are looked up by replacing "phase1_split_ms" in the filename.
        # Pass the four CSVs via --filter-csv if your file naming differs.
        base = csv_path.name
        if "phase1" not in base:
            print("[phase-breakdown] Pass the stats_phase1_split_ms.csv as the "
                  "input; phase2/3/4 are auto-resolved from sibling files.",
                  file=sys.stderr)
            return 2
        p1 = rows
        p2_path = csv_path.with_name(base.replace("phase1_split_ms", "phase2_aes_ms"))
        p3_path = csv_path.with_name(base.replace("phase1_split_ms", "phase3_assembly_ms"))
        p4_path = csv_path.with_name(base.replace("phase1_split_ms", "phase4_aont_ms"))
        p2 = _load_stats_csv(p2_path) if p2_path.is_file() else []
        p3 = _load_stats_csv(p3_path) if p3_path.is_file() else []
        p4 = _load_stats_csv(p4_path) if p4_path.is_file() else []
        prefix = args.out_prefix or str(csv_path.with_suffix("").as_posix() + "_phases")
        written = _write_phase_breakdown_tex(p1, p2, p3, p4, prefix)
        print(f"Wrote {len(written)} phase-breakdown tables:")
        for p in written:
            print(f"  - {p}")
    return 0


# ---------- CSV export (legacy compatibility) ----------
#
# The original BENCHMARK/ scripts wrote one CSV per script with a specific
# header that downstream tools depend on (extract_baseline_comparison.py,
# extract_breakdown_analysis.py, plot_baseline_speedup.py, etc.). This command
# splits the JSONL by (mode, format) and emits one CSV per group with the
# exact header expected by each legacy analysis script.

LEGACY_HEADERS = {
    # ramping_json_test_e*.sh
    ("full", "json"): [
        "timestamp", "test_id", "payload_size_str", "payload_size_bytes", "iteration",
        "peaont_process_time_ms", "reconstruction_verification_ms", "total_time_ms",
        "throughput_mb_per_s", "http_status", "validation_result", "object_name", "e_param", "l_param", "k_param", "f_param",
    ],
    # ramping_files_test_e*.sh
    ("full", "files"): [
        "timestamp", "test_id", "file_size_str", "file_size_bytes", "iteration",
        "peaont_process_time_ms", "reconstruction_verification_ms", "total_time_ms",
        "throughput_mb_per_s", "http_status", "validation_result", "object_name", "e_param", "l_param", "k_param", "f_param",
    ],
    # fragmentation_ramping_test_e*.sh + full_encryption_baseline_test.sh
    ("core", "json"): [
        "timestamp", "test_id", "payload_size_str", "payload_size_bytes", "iteration",
        "fragmentation_time_ms", "aont_time_ms", "total_time_ms", "throughput_mb_per_s",
        "fragments_created", "http_status", "object_name", "e_param", "l_param", "k_param", "f_param",
    ],
    ("full-encryption", "json"): [
        "timestamp", "test_id", "payload_size_str", "payload_size_bytes", "iteration",
        "fragmentation_time_ms", "aont_time_ms", "total_time_ms", "throughput_mb_per_s",
        "fragments_created", "http_status", "object_name", "e_param", "l_param", "k_param", "f_param",
    ],
    # file_fragmentation_ramping_test_e*.sh
    ("core", "files"): [
        "timestamp", "test_id", "file_size_str", "file_size_bytes", "iteration",
        "fragmentation_time_ms", "aont_time_ms", "total_time_ms", "throughput_mb_per_s",
        "fragments_created", "http_status", "object_name", "e_param", "l_param", "k_param", "f_param",
    ],
    ("full-encryption", "files"): [
        "timestamp", "test_id", "file_size_str", "file_size_bytes", "iteration",
        "fragmentation_time_ms", "aont_time_ms", "total_time_ms", "throughput_mb_per_s",
        "fragments_created", "http_status", "object_name", "e_param", "l_param", "k_param", "f_param",
    ],
    # core_breakdown_test.sh
    ("breakdown", "json"): [
        "timestamp", "test_id", "payload_size_str", "payload_size_bytes", "iteration",
        "phase1_split_ms", "phase2_aes_ms", "phase3_assembly_ms", "phase4_aont_ms",
        "phase1_pct", "phase2_pct", "phase3_pct", "phase4_pct",
        "total_time_ms", "throughput_mb_per_s", "fragments_created",
        "http_status", "object_name", "e_param", "l_param", "k_param", "f_param",
    ],
    ("breakdown", "files"): [
        "timestamp", "test_id", "file_size_str", "file_size_bytes", "iteration",
        "phase1_split_ms", "phase2_aes_ms", "phase3_assembly_ms", "phase4_aont_ms",
        "phase1_pct", "phase2_pct", "phase3_pct", "phase4_pct",
        "total_time_ms", "throughput_mb_per_s", "fragments_created",
        "http_status", "object_name", "e_param", "l_param", "k_param", "f_param",
    ],
}


def _legacy_row(header: list[str], row: dict[str, Any]) -> list[str]:
    """Map a JSONL row onto the legacy CSV column order."""
    metrics = row.get("server_metrics") or {}
    size_bytes = row.get("size_bytes", 0)
    size_label = row.get("size_label", "")
    iteration = row.get("iteration", 0)
    mode = row.get("mode", "")
    fmt = row.get("format", "")
    test_id = f"{size_label}_iter{iteration}_e{row.get('e','')}"

    process_ms = metrics.get("processingTimeMs", row.get("client_total_ms", 0.0))
    # `coreTimeMs` is the new server-side field for core/breakdown/full-encryption
    # modes; `fragmentationTimeMs` is its legacy (misleading) alias.
    frag_ms = metrics.get("coreTimeMs",
                          metrics.get("fragmentationTimeMs", process_ms))
    aont_ms = metrics.get("aontTimeMs", 0.0)  # always 0 in post-fix responses
    total_ms = metrics.get("totalTimeMs", row.get("total_time_ms") or process_ms)
    if mode == "full" and row.get("total_time_ms") is not None:
        total_ms = row["total_time_ms"]
    throughput = metrics.get("throughputMB_s", metrics.get("throughputMBps", 0.0))
    if total_ms and total_ms > 0:
        throughput = (size_bytes / 1024.0 / 1024.0) / (total_ms / 1000.0)
    fragments_created = metrics.get("fragmentsCreated", 0)

    values = {
        "timestamp": row.get("timestamp_ns", 0),
        "test_id": test_id,
        "payload_size_str": size_label,
        "file_size_str": size_label,
        "payload_size_bytes": size_bytes,
        "file_size_bytes": size_bytes,
        "iteration": iteration,
        "peaont_process_time_ms": f"{process_ms:.2f}",
        "reconstruction_verification_ms": f"{row.get('reconstruction_verification_ms') or 0:.2f}",
        "total_time_ms": f"{total_ms:.2f}",
        "throughput_mb_per_s": f"{throughput:.3f}",
        "http_status": row.get("http_status", 0),
        "validation_result": row.get("validation_result") or "SKIPPED",
        "object_name": row.get("object_name", ""),
        "e_param": row.get("e", ""),
        "l_param": row.get("l", ""),
        "k_param": row.get("k", ""),
        "f_param": row.get("f", ""),
        "fragmentation_time_ms": f"{frag_ms:.2f}",
        "aont_time_ms": f"{aont_ms:.2f}",
        "fragments_created": fragments_created,
        "phase1_split_ms": f"{metrics.get('phase1_split_ms', 0.0):.3f}",
        "phase2_aes_ms": f"{metrics.get('phase2_aes_ms', 0.0):.3f}",
        "phase3_assembly_ms": f"{metrics.get('phase3_assembly_ms', 0.0):.3f}",
        "phase4_aont_ms": f"{metrics.get('phase4_aont_ms', 0.0):.3f}",
        "phase1_pct": f"{metrics.get('phase1_pct', 0.0):.2f}",
        "phase2_pct": f"{metrics.get('phase2_pct', 0.0):.2f}",
        "phase3_pct": f"{metrics.get('phase3_pct', 0.0):.2f}",
        "phase4_pct": f"{metrics.get('phase4_pct', 0.0):.2f}",
    }
    return [str(values.get(col, "")) for col in header]


def cmd_export_csv(args: argparse.Namespace) -> int:
    import csv
    in_path = Path(args.results)
    if not in_path.is_file():
        print(f"Not found: {in_path}", file=sys.stderr)
        return 1
    out_dir = Path(args.out_dir) if args.out_dir else in_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    # Bucket rows by (mode, format).
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for line in in_path.open("r", encoding="utf-8"):
        if not line.strip():
            continue
        row = json.loads(line)
        buckets.setdefault((row["mode"], row["format"]), []).append(row)

    base = in_path.stem  # e.g. bench_20260520_100237
    for key, rows in sorted(buckets.items()):
        mode, fmt = key
        header = LEGACY_HEADERS.get(key)
        if not header:
            print(f"[skip] unknown (mode, format)={key}", file=sys.stderr)
            continue
        out_file = out_dir / f"{base}__{mode}_{fmt}.csv"
        with out_file.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(header)
            for row in rows:
                writer.writerow(_legacy_row(header, row))
        print(f"  wrote {out_file}  ({len(rows)} rows)")
    return 0


# ---------- One-shot report (replaces extract_* + plot_* pipelines) ----------
#
# `bench.py report <results_dir>` takes a directory produced by `bench.py run`
# (containing bench_<TS>.jsonl and optionally bench_<TS>.memory.jsonl), runs
# every relevant stats/latex/export-csv variant, builds the plots, and writes
# a REPORT.md that maps the outputs back to each paper-side question.

REPORT_METRICS = [
    # (csv stem, metric, baseline_filter, mode_subset)
    #   - baseline_filter: rows that constitute the baseline for speed-up
    #   - mode_subset:     restrict the output to comparable modes only
    #                      (apples-to-apples). None = keep every mode.
    ("stats_throughput",                "throughput",                        None, None),
    ("stats_latency_total",             "total_time_ms",                     None, None),
    ("stats_latency_process",           "process_time_ms",                   None, None),
    ("stats_latency_recon",             "reconstruction_verification_ms",    None, None),
    ("stats_phase1_split_ms",           "phase1_split_ms",                   None, None),
    ("stats_phase2_aes_ms",             "phase2_aes_ms",                     None, None),
    ("stats_phase3_assembly_ms",        "phase3_assembly_ms",                None, None),
    ("stats_phase4_aont_ms",            "phase4_aont_ms",                    None, None),
    # Core-level speed-up: comparable scope = no MongoDB, no network.
    ("stats_speedup_core_throughput",   "throughput",
        {"mode": "full-encryption", "format": "json"},
        ["core", "full-encryption", "breakdown"]),
    # Full-pipeline speed-up: comparable scope = full PE-AONT path.
    ("stats_speedup_full_throughput",   "throughput",
        {"mode": "full-encryption-full", "format": "json"},
        ["full", "full-encryption-full"]),
]


def _size_to_bytes(label: str) -> int:
    try:
        return parse_size(label)
    except Exception:
        return 0


def _pretty_size_label(s: str) -> str:
    """Turn '1kb' / '10mb' into '1 kB' / '10 MB' for human-friendly tick labels."""
    s = (s or "").strip().lower()
    for u, pretty in [("kib", " KiB"), ("mib", " MiB"),
                      ("kb", " kB"), ("mb", " MB"), ("gb", " GB"),
                      ("b", " B")]:
        if s.endswith(u):
            num = s[: -len(u)]
            return f"{num}{pretty}".strip()
    return s


def _memory_summary(mem_jsonl: Path) -> list[dict[str, Any]]:
    """Aggregate the per-sample docker stats dump into peak / mean / p95 for
    each container. Skips empty files and the `--` placeholder rows that
    `docker stats` emits when no real container is present yet. Tolerates
    missing fields."""
    from collections import defaultdict
    mem: dict[str, list[float]] = defaultdict(list)
    cpu: dict[str, list[float]] = defaultdict(list)
    for row in _load_jsonl(mem_jsonl):
        c = row.get("container")
        if not c or c.strip() in ("--", "-"):
            continue  # filter the docker-stats placeholder
        if isinstance(row.get("memory_usage_bytes"), (int, float)):
            v = float(row["memory_usage_bytes"])
            if v > 0:  # zero rows come from sampler races; drop them
                mem[c].append(v)
        if isinstance(row.get("cpu_percent"), (int, float)):
            cpu[c].append(float(row["cpu_percent"]))
    out: list[dict[str, Any]] = []
    for c in sorted(mem):
        vs = sorted(mem[c])
        cv = sorted(cpu.get(c, []))
        n = len(vs)
        if n == 0:
            continue
        out.append({
            "container": c,
            "samples": n,
            "mem_peak_bytes": vs[-1],
            "mem_mean_bytes": sum(vs) / n,
            "mem_p95_bytes": _percentile(vs, 95),
            "mem_peak_MB": vs[-1] / 1024 / 1024,
            "mem_mean_MB": (sum(vs) / n) / 1024 / 1024,
            "cpu_peak_pct": cv[-1] if cv else 0,
            "cpu_mean_pct": (sum(cv) / len(cv)) if cv else 0,
        })
    return out


def _memory_summary_per_config(mem_jsonl: Path, main_jsonl: Path) -> list[dict[str, Any]]:
    """Per-configuration memory aggregation.

    Builds a [t_start, t_end] window for each (mode, format, k, e, size_label)
    cell from the main JSONL (start ≈ timestamp_ns − client_total_ms·1e6,
    end = timestamp_ns) and then bins the docker-stats samples into those
    windows. Returns one row per (config × container) with peak / mean / p95.
    """
    from collections import defaultdict

    # 1. Build configuration windows.
    windows: dict[tuple[str, str, str, str, str], list[tuple[int, int]]] = defaultdict(list)
    for row in _load_jsonl(main_jsonl):
        if not isinstance(row, dict):
            continue
        try:
            ts_end = int(row.get("timestamp_ns") or 0)
            dt_ms = float(row.get("client_total_ms") or 0.0)
        except (TypeError, ValueError):
            continue
        if ts_end <= 0 or dt_ms < 0:
            continue
        ts_start = ts_end - int(dt_ms * 1_000_000)
        key = (
            str(row.get("mode", "")),
            str(row.get("format", "")),
            str(row.get("k", "")),
            str(row.get("e", "")),
            str(row.get("size_label", "")),
        )
        windows[key].append((ts_start, ts_end))

    # 2. Sort each window list and merge overlapping intervals.
    merged: dict[tuple[str, str, str, str, str], list[tuple[int, int]]] = {}
    for key, intervals in windows.items():
        intervals.sort()
        out: list[tuple[int, int]] = []
        for s, e in intervals:
            if out and s <= out[-1][1]:
                out[-1] = (out[-1][0], max(out[-1][1], e))
            else:
                out.append((s, e))
        merged[key] = out

    # 3. Load memory samples once, in timestamp order.
    samples: list[tuple[int, str, float, float]] = []
    for row in _load_jsonl(mem_jsonl):
        c = row.get("container")
        if not c or c.strip() in ("--", "-"):
            continue
        ts = row.get("timestamp_ns")
        m = row.get("memory_usage_bytes")
        cp = row.get("cpu_percent")
        if not isinstance(ts, (int, float)):
            continue
        if not isinstance(m, (int, float)) or m <= 0:
            continue
        samples.append((int(ts), c, float(m),
                         float(cp) if isinstance(cp, (int, float)) else 0.0))
    samples.sort(key=lambda x: x[0])

    # 4. Bin samples into config windows. O(W * S) but W and S are small.
    out_rows: list[dict[str, Any]] = []
    for key, intervals in merged.items():
        per_container_mem: dict[str, list[float]] = defaultdict(list)
        per_container_cpu: dict[str, list[float]] = defaultdict(list)
        for ts, c, m, cp in samples:
            for s, e in intervals:
                if s <= ts <= e:
                    per_container_mem[c].append(m)
                    per_container_cpu[c].append(cp)
                    break
                if ts < s:
                    break  # intervals are sorted
        mode, fmt, k_str, e_str, size = key
        for c in sorted(per_container_mem):
            vs = sorted(per_container_mem[c])
            cv = sorted(per_container_cpu[c])
            n = len(vs)
            if n == 0:
                continue
            out_rows.append({
                "mode": mode, "format": fmt, "k": k_str, "e": e_str,
                "size_label": size, "container": c, "samples": n,
                "mem_peak_bytes": vs[-1],
                "mem_mean_bytes": sum(vs) / n,
                "mem_p95_bytes": _percentile(vs, 95),
                "mem_peak_MB": vs[-1] / 1024 / 1024,
                "mem_mean_MB": (sum(vs) / n) / 1024 / 1024,
                "cpu_peak_pct": cv[-1] if cv else 0,
                "cpu_mean_pct": (sum(cv) / len(cv)) if cv else 0,
            })
    return out_rows


def _write_memory_csv(rows: list[dict[str, Any]], out_path: Path) -> None:
    """Writes either the aggregate `_memory_summary` rows (one per container)
    or the per-config `_memory_summary_per_config` rows (one per
    config × container). Schema is auto-detected from the first row's keys."""
    import csv
    if not rows:
        return
    has_config = any(k in rows[0] for k in ("mode", "format", "k", "e", "size_label"))
    if has_config:
        cols = ["mode", "format", "k", "e", "size_label", "container", "samples",
                "mem_peak_bytes", "mem_mean_bytes", "mem_p95_bytes",
                "mem_peak_MB", "mem_mean_MB",
                "cpu_peak_pct", "cpu_mean_pct"]
    else:
        cols = ["container", "samples",
                "mem_peak_bytes", "mem_mean_bytes", "mem_p95_bytes",
                "mem_peak_MB", "mem_mean_MB",
                "cpu_peak_pct", "cpu_mean_pct"]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


# ---- plotting (lazy matplotlib import) ----

def _try_matplotlib():
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        return plt
    except ImportError:
        return None


def _group_for_plot(rows: list[dict[str, Any]], group_keys: list[str]) -> dict[tuple, list[dict[str, Any]]]:
    out: dict[tuple, list[dict[str, Any]]] = {}
    for r in rows:
        key = tuple(r.get(k) for k in group_keys)
        out.setdefault(key, []).append(r)
    for k in out:
        out[k].sort(key=lambda r: _size_to_bytes(r.get("size_label", "")))
    return out


def _plot_throughput_or_latency(rows: list[dict[str, Any]], out_png: Path,
                                 title: str, ylabel: str, log_y: bool = True) -> None:
    plt = _try_matplotlib()
    if plt is None or not rows:
        return
    groups = _group_for_plot(rows, ["mode", "format", "k", "e"])

    # Collect the unique (size_label, size_bytes) pairs that appear in the
    # data so we can use them as human-friendly x-axis ticks instead of
    # matplotlib's automatic log-decade labels.
    size_pairs = sorted(
        {(c["size_label"], _size_to_bytes(c["size_label"]))
         for cells in groups.values() for c in cells
         if _size_to_bytes(c["size_label"]) > 0},
        key=lambda p: p[1],
    )

    fig, ax = plt.subplots(figsize=(9, 5))
    for key, cells in sorted(groups.items()):
        mode, fmt, k_v, e_v = key
        xs = [_size_to_bytes(c["size_label"]) for c in cells]
        ys = [float(c.get("mean") or 0) for c in cells]
        err = [float(c.get("ci95_half") or 0) for c in cells]
        if not any(ys):
            continue
        label = f"{mode}/{fmt} k={k_v} e={e_v}"
        ax.errorbar(xs, ys, yerr=err, marker="o", capsize=3, label=label)
    ax.set_xscale("log")
    if log_y:
        ax.set_yscale("log")
    if size_pairs:
        # Force ticks to fall on the actual sampled payload sizes, in order,
        # with friendly labels (1 kB, 5 kB, …, 10 MB).
        ax.set_xticks([b for _, b in size_pairs])
        ax.set_xticklabels([_pretty_size_label(lbl) for lbl, _ in size_pairs])
        # Drop minor ticks (otherwise log scale draws ~10 of them between
        # consecutive sampled points and clutters the axis).
        ax.set_xticks([], minor=True)
    ax.set_xlabel("payload size")
    ax.set_ylabel(ylabel)
    ax.set_title(title)
    ax.grid(True, which="both", alpha=0.3)
    ax.legend(fontsize=7, loc="best", ncol=2)
    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def _plot_speedup_bars(rows: list[dict[str, Any]], out_png: Path, title: str) -> None:
    """Grouped bar chart of speed-up vs baseline.

    Groups on the x-axis are (k, e, size); within each group the bars are
    side-by-side per (mode, format). Each (mode, format) series gets a
    legend entry — so the same x-tick (e.g. "k=4 e=2 / 1 kB") no longer
    shows up multiple times overlapping different modes."""
    plt = _try_matplotlib()
    if plt is None or not rows:
        return
    rows = [r for r in rows
            if r.get("speedup") is not None and r.get("speedup") == r.get("speedup")]
    if not rows:
        return

    # Index speed-ups as grouped[(k, e, size)][(mode, format)] = value.
    from collections import defaultdict
    grouped: dict[tuple, dict[tuple, float]] = defaultdict(dict)
    series_keys: set[tuple[str, str]] = set()
    for r in rows:
        gk = (int(r["k"]), int(r["e"]), r["size_label"])
        sk = (r["mode"], r["format"])
        grouped[gk][sk] = float(r["speedup"])
        series_keys.add(sk)

    group_keys = sorted(grouped.keys(),
                        key=lambda g: (g[0], g[1], _size_to_bytes(g[2])))
    series_list = sorted(series_keys)
    n_groups, n_series = len(group_keys), len(series_list)
    if n_series == 0:
        return

    # If every group shares the same (k, e) -- i.e. the caller passed a
    # per-configuration CSV -- drop the redundant "k=...,e=..." prefix from
    # the x-axis labels and keep only the payload size.
    unique_ke = {(gk[0], gk[1]) for gk in group_keys}
    single_config = (len(unique_ke) == 1)

    # Bar widths: each group occupies a slot of width 0.85, split evenly
    # among the per-(mode, format) bars.
    slot = 0.85
    width = slot / n_series
    cmap = plt.get_cmap("tab10")

    fig, ax = plt.subplots(figsize=(max(8, n_groups * 0.6), 5))
    for i, sk in enumerate(series_list):
        x_positions = [
            j - slot / 2 + (i + 0.5) * width
            for j in range(n_groups)
        ]
        ys = [grouped[gk].get(sk, 0.0) for gk in group_keys]
        ax.bar(x_positions, ys, width=width, label=f"{sk[0]}/{sk[1]}",
               color=cmap(i % 10), edgecolor="black", linewidth=0.3)

    ax.axhline(1.0, color="black", linestyle="--", linewidth=0.8, label="baseline (1.00×)")
    ax.set_xticks(range(n_groups))
    if single_config:
        tick_labels = [_pretty_size_label(s) for (_, _, s) in group_keys]
        ax.set_xlabel("payload size")
    else:
        tick_labels = [f"k={k},e={e}\n{_pretty_size_label(s)}" for (k, e, s) in group_keys]
    ax.set_xticklabels(tick_labels, rotation=90, fontsize=7)
    ax.set_ylabel("speed-up vs baseline (same payload)")
    ax.set_title(title)
    ax.grid(True, axis="y", alpha=0.3)
    ax.legend(fontsize=8, loc="best", framealpha=0.9)
    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def _plot_phases_stacked(phase_rows: dict[str, list[dict[str, Any]]],
                          out_png: Path, target_mode: str = "breakdown") -> None:
    """Stacked bar chart of phase1..phase4 means per (k, e, size). Expects a
    dict {phase_name: stats_rows}.

    Cells are sorted by (k, e, size_bytes) -- the CSV's native ordering uses
    size_label as a string, which puts '10kb' before '1mb' alphabetically.
    When every cell shares the same (k, e), the x-axis labels drop the
    redundant `k=...,e=...` prefix and show only the payload size.
    """
    plt = _try_matplotlib()
    if plt is None:
        return

    # Build a canonical ordered list of cells from the first phase that has
    # data, then index each phase's values against it. This guarantees that
    # all four phases share the same x-axis even if their CSVs happen to be
    # in slightly different orders.
    canonical: list[tuple] = []
    canonical_seen: set[tuple] = set()
    phase_index: dict[tuple, dict[str, float]] = {}

    for phase_name, rows in phase_rows.items():
        for r in rows:
            if r.get("mode") != target_mode or r.get("format") != "json":
                continue
            cell = (int(r["k"]), int(r["e"]), r["size_label"])
            if cell not in canonical_seen:
                canonical.append(cell)
                canonical_seen.add(cell)
            phase_index.setdefault(cell, {})[phase_name] = float(r.get("mean") or 0)

    if not canonical:
        return

    # Sort by (k, e, size in bytes) so '1 kB' comes before '10 kB', not vice
    # versa.
    canonical.sort(key=lambda c: (c[0], c[1], _size_to_bytes(c[2])))

    unique_ke = {(c[0], c[1]) for c in canonical}
    single_config = (len(unique_ke) == 1)

    if single_config:
        labels = [_pretty_size_label(s) for (_, _, s) in canonical]
    else:
        labels = [f"k={k},e={e}\n{_pretty_size_label(s)}" for (k, e, s) in canonical]

    phase_order = list(phase_rows.keys())
    series_vals: dict[str, list[float]] = {
        p: [phase_index.get(c, {}).get(p, 0.0) for c in canonical]
        for p in phase_order
    }

    fig, ax = plt.subplots(figsize=(max(8, len(canonical) * 0.3), 5))
    bottom = [0.0] * len(canonical)
    colors = ["#4c72b0", "#55a868", "#c44e52", "#8172b2"]
    for color, phase in zip(colors, phase_order):
        vals = series_vals[phase]
        ax.bar(range(len(canonical)), vals, bottom=bottom, label=phase, color=color)
        bottom = [b + v for b, v in zip(bottom, vals)]
    ax.set_xticks(range(len(canonical)))
    ax.set_xticklabels(labels, rotation=90, fontsize=7)
    if single_config:
        ax.set_xlabel("payload size")
    ax.set_ylabel("phase time (ms)")
    ax.set_title("Core-mode per-phase breakdown (mean ms)")
    ax.legend(loc="upper left")
    ax.grid(True, axis="y", alpha=0.3)
    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def _plot_cold_vs_warm(cold_rows: list[dict[str, Any]], warm_rows: list[dict[str, Any]],
                        out_png: Path) -> None:
    plt = _try_matplotlib()
    if plt is None or not cold_rows or not warm_rows:
        return
    # Match by (mode, format, k, e, size_label) and plot ratio bar.
    cold_idx = {(r["mode"], r["format"], r["k"], r["e"], r["size_label"]): float(r["mean"])
                for r in cold_rows if r.get("mean")}
    pairs = []
    for r in warm_rows:
        key = (r["mode"], r["format"], r["k"], r["e"], r["size_label"])
        if key in cold_idx and r.get("mean"):
            pairs.append((key, cold_idx[key], float(r["mean"])))
    if not pairs:
        return
    pairs.sort(key=lambda x: (x[0][0], x[0][1], int(x[0][2]), int(x[0][3]),
                              _size_to_bytes(x[0][4])))
    # If every pair shares the same (k, e), drop the redundant prefix.
    unique_ke = {(int(p[0][2]), int(p[0][3])) for p in pairs}
    single_config = (len(unique_ke) == 1)
    if single_config:
        labels = [f"{k[0]}/{k[1]}\n{_pretty_size_label(k[4])}" for k, _, _ in pairs]
    else:
        labels = [f"{k[0]}/{k[1]} k={k[2]}e={k[3]}\n{_pretty_size_label(k[4])}"
                  for k, _, _ in pairs]
    cold_ms = [c for _, c, _ in pairs]
    warm_ms = [w for _, _, w in pairs]
    n = len(pairs)
    fig, ax = plt.subplots(figsize=(max(8, n * 0.4), 5))
    x = list(range(n))
    ax.bar([i - 0.2 for i in x], cold_ms, width=0.4, label="cold (warmup iter)", color="tab:red")
    ax.bar([i + 0.2 for i in x], warm_ms, width=0.4, label="warm (steady)",       color="tab:green")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, rotation=90, fontsize=6)
    ax.set_ylabel("process time (ms)")
    ax.set_title("Cold-start vs warm-state (process_time_ms)")
    ax.legend()
    ax.grid(True, axis="y", alpha=0.3)
    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def _plot_memory_timeline(mem_jsonl: Path, out_png: Path,
                           container_filter: list[str] | None = None) -> None:
    plt = _try_matplotlib()
    if plt is None or not mem_jsonl.is_file():
        return
    from collections import defaultdict
    series: dict[str, list[tuple[float, float]]] = defaultdict(list)
    t0 = None
    for row in _load_jsonl(mem_jsonl):
        c = row.get("container")
        ts = row.get("timestamp_ns")
        mem = row.get("memory_usage_bytes")
        if c is None or ts is None or not isinstance(mem, (int, float)):
            continue
        if container_filter and c not in container_filter:
            continue
        if t0 is None:
            t0 = ts
        series[c].append(((ts - t0) / 1e9, mem / 1024 / 1024))  # seconds, MB
    if not series:
        return
    fig, ax = plt.subplots(figsize=(10, 5))
    for c, pts in sorted(series.items()):
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        ax.plot(xs, ys, label=c, alpha=0.85)
    ax.set_xlabel("time since first sample (s)")
    ax.set_ylabel("memory usage (MB)")
    ax.set_title("Memory usage over time (docker stats)")
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=7, loc="best", ncol=2)
    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


# ---- the report subcommand itself ----

def _emit_report(rows: list[dict[str, Any]], out_dir: Path,
                  *, mem_jsonl: Path | None, no_plots: bool,
                  label: str = "", echo: bool = True) -> dict[str, Any]:
    """Generate every stats CSV / LaTeX table / plot for `rows` under `out_dir`.

    Returns a small dict with counters so the caller can print a summary
    (used both for the aggregate top-level report and for each per-config
    sub-directory)."""
    csv_dir = out_dir / "csv"
    tex_dir = out_dir / "tables"
    png_dir = out_dir / "plots"
    for d in (out_dir, csv_dir, tex_dir, png_dir):
        d.mkdir(parents=True, exist_ok=True)

    def say(msg: str) -> None:
        if echo:
            print(msg)

    prefix = f"[{label}] " if label else ""
    has_warmup_rows = any(r.get("warmup") for r in rows)
    csv_paths: dict[str, Path] = {}

    # 1. Stats CSVs (per metric + the two baselines).
    for stem, metric, baseline, mode_subset in REPORT_METRICS:
        input_rows = rows
        if mode_subset is not None:
            input_rows = [r for r in rows if r.get("mode") in mode_subset]
        srows = _compute_stats_rows(input_rows, metric,
                                     baseline_filter=baseline,
                                     include_errors=False,
                                     only_validated=False,
                                     include_warmup=False,
                                     only_warmup=False)
        path = csv_dir / f"{stem}.csv"
        _write_stats_csv(srows, path, baseline is not None)
        csv_paths[stem] = path
        say(f"   {prefix}wrote {path.name}  ({len(srows)} rows)")

    # 2. Cold vs warm.
    cold_rows: list[dict[str, Any]] = []
    warm_rows: list[dict[str, Any]] = []
    if has_warmup_rows:
        cold_rows = _compute_stats_rows(rows, "process_time_ms", only_warmup=True)
        warm_rows = _compute_stats_rows(rows, "process_time_ms")
        _write_stats_csv(cold_rows, csv_dir / "stats_cold.csv", False)
        _write_stats_csv(warm_rows, csv_dir / "stats_warm.csv", False)
        say(f"   {prefix}wrote stats_cold.csv ({len(cold_rows)}) / stats_warm.csv ({len(warm_rows)})")

    # 3. Memory summary. The aggregate (one row per container) lives at the
    #    top level only. The per-configuration variant correlates docker-stats
    #    sample timestamps with iteration windows derived from the main JSONL.
    memory_rows: list[dict[str, Any]] = []
    if mem_jsonl is not None:
        memory_rows = _memory_summary(mem_jsonl)
        _write_memory_csv(memory_rows, csv_dir / "stats_memory.csv")
        say(f"   {prefix}wrote stats_memory.csv ({len(memory_rows)} containers)")

        # Per-config memory aggregation: rebuild iteration windows from rows.
        try:
            from collections import defaultdict as _dd
            windows: dict[tuple[str, str, str, str, str], list[tuple[int, int]]] = _dd(list)
            for r in rows:
                ts_end = int(r.get("timestamp_ns") or 0)
                dt_ms = float(r.get("client_total_ms") or 0.0)
                if ts_end <= 0 or dt_ms < 0:
                    continue
                ts_start = ts_end - int(dt_ms * 1_000_000)
                key = (str(r.get("mode", "")), str(r.get("format", "")),
                       str(r.get("k", "")), str(r.get("e", "")),
                       str(r.get("size_label", "")))
                windows[key].append((ts_start, ts_end))

            # Merge overlapping windows per key.
            merged_w: dict[tuple[str, str, str, str, str], list[tuple[int, int]]] = {}
            for key, intervals in windows.items():
                intervals.sort()
                acc: list[tuple[int, int]] = []
                for s, e in intervals:
                    if acc and s <= acc[-1][1]:
                        acc[-1] = (acc[-1][0], max(acc[-1][1], e))
                    else:
                        acc.append((s, e))
                merged_w[key] = acc

            # Load samples once.
            samples: list[tuple[int, str, float, float]] = []
            for mrow in _load_jsonl(mem_jsonl):
                c = mrow.get("container")
                if not c or c.strip() in ("--", "-"):
                    continue
                ts = mrow.get("timestamp_ns")
                mb = mrow.get("memory_usage_bytes")
                cp = mrow.get("cpu_percent")
                if not isinstance(ts, (int, float)):
                    continue
                if not isinstance(mb, (int, float)) or mb <= 0:
                    continue
                samples.append((int(ts), c, float(mb),
                                 float(cp) if isinstance(cp, (int, float)) else 0.0))
            samples.sort(key=lambda x: x[0])

            per_cfg_rows: list[dict[str, Any]] = []
            for key, intervals in merged_w.items():
                pc_mem: dict[str, list[float]] = _dd(list)
                pc_cpu: dict[str, list[float]] = _dd(list)
                # 2-pointer walk: skip samples before first interval start.
                idx = 0
                for s, e in intervals:
                    while idx < len(samples) and samples[idx][0] < s:
                        idx += 1
                    j = idx
                    while j < len(samples) and samples[j][0] <= e:
                        ts_s, c, m, cp = samples[j]
                        pc_mem[c].append(m)
                        pc_cpu[c].append(cp)
                        j += 1
                mode, fmt, k_str, e_str, size = key
                for c in sorted(pc_mem):
                    vs = sorted(pc_mem[c])
                    cv = sorted(pc_cpu[c])
                    n = len(vs)
                    if n == 0:
                        continue
                    per_cfg_rows.append({
                        "mode": mode, "format": fmt, "k": k_str, "e": e_str,
                        "size_label": size, "container": c, "samples": n,
                        "mem_peak_bytes": vs[-1],
                        "mem_mean_bytes": sum(vs) / n,
                        "mem_p95_bytes": _percentile(vs, 95),
                        "mem_peak_MB": vs[-1] / 1024 / 1024,
                        "mem_mean_MB": (sum(vs) / n) / 1024 / 1024,
                        "cpu_peak_pct": cv[-1] if cv else 0,
                        "cpu_mean_pct": (sum(cv) / len(cv)) if cv else 0,
                    })
            if per_cfg_rows:
                _write_memory_csv(per_cfg_rows, csv_dir / "stats_memory_per_config.csv")
                say(f"   {prefix}wrote stats_memory_per_config.csv ({len(per_cfg_rows)} cells)")
        except Exception as ex:
            say(f"   {prefix}[warn] per-config memory aggregation failed: {ex}")

    # 4. LaTeX tables.
    import csv as _csv
    def _read(path: Path) -> list[dict[str, str]]:
        if not path.is_file():
            return []
        with path.open("r", encoding="utf-8") as fh:
            return list(_csv.DictReader(fh))
    thr_rows = _read(csv_paths["stats_throughput"])
    tex_written = 0
    if thr_rows:
        written = _write_variability_tex(thr_rows, str(tex_dir / "variability"))
        tex_written += len(written)
    spd_full = _read(csv_paths["stats_speedup_full_throughput"])
    if spd_full and any(r.get("speedup") for r in spd_full):
        try:
            _write_baseline_extended_tex(spd_full, tex_dir / "baseline_extended.tex")
            tex_written += 1
        except Exception:
            pass
        sizes_present = sorted({r["size_label"] for r in spd_full}, key=_size_to_bytes)
        if sizes_present:
            payload = sizes_present[-1]
            try:
                _write_baseline_single_tex(spd_full, tex_dir / f"baseline_{payload}.tex", payload)
                tex_written += 1
            except Exception:
                pass

    # AES intrinsic ceiling — needs both aes-baseline and non-aes rows in the
    # throughput CSV. Skipped silently if either is absent.
    if thr_rows and any(r.get("mode") == "aes-baseline" for r in thr_rows):
        try:
            written = _write_aes_ceiling_tex(thr_rows, str(tex_dir / "aes_ceiling"))
            tex_written += len(written)
        except Exception:
            pass

    # Pipeline overhead — needs both Core-scope and Full-scope rows at the same
    # (k, e, format). Skipped silently if the sweep didn't include both.
    if thr_rows:
        modes_seen = {r.get("mode") for r in thr_rows}
        has_core_pair = {"core", "full"}.issubset(modes_seen)
        has_full_enc_pair = {"full-encryption", "full-encryption-full"}.issubset(modes_seen)
        if has_core_pair or has_full_enc_pair:
            try:
                written = _write_pipeline_overhead_tex(thr_rows, str(tex_dir / "pipeline_overhead"))
                tex_written += len(written)
            except Exception:
                pass

    # Phase breakdown — needs all 4 stats_phaseN_*.csv files.
    p_paths = (csv_paths.get("stats_phase1_split_ms"),
               csv_paths.get("stats_phase2_aes_ms"),
               csv_paths.get("stats_phase3_assembly_ms"),
               csv_paths.get("stats_phase4_aont_ms"))
    if all(p and p.is_file() for p in p_paths):
        try:
            written = _write_phase_breakdown_tex(_read(p_paths[0]), _read(p_paths[1]),
                                                  _read(p_paths[2]), _read(p_paths[3]),
                                                  str(tex_dir / "phases"))
            tex_written += len(written)
        except Exception:
            pass

    say(f"   {prefix}wrote {tex_written} LaTeX table(s)")

    # 5. Plots (skipped silently if matplotlib is missing).
    n_plots = 0
    if not no_plots:
        plt = _try_matplotlib()
        if plt is not None:
            _plot_throughput_or_latency(thr_rows, png_dir / "throughput_vs_size.png",
                                         title=f"Throughput vs payload size {('('+label+')') if label else ''}",
                                         ylabel="throughput (MB/s)", log_y=True)
            n_plots += 1
            _plot_throughput_or_latency(_read(csv_paths["stats_latency_total"]),
                                         png_dir / "latency_total_vs_size.png",
                                         title=f"End-to-end latency vs payload size {('('+label+')') if label else ''}",
                                         ylabel="latency (ms)", log_y=True)
            n_plots += 1
            _plot_throughput_or_latency(_read(csv_paths["stats_latency_process"]),
                                         png_dir / "latency_process_vs_size.png",
                                         title=f"Server processing time vs payload size {('('+label+')') if label else ''}",
                                         ylabel="ms", log_y=True)
            n_plots += 1
            _plot_speedup_bars(_read(csv_paths["stats_speedup_core_throughput"]),
                                png_dir / "speedup_core.png",
                                title=f"PE-AONT vs full-encryption (core) {('('+label+')') if label else ''}")
            n_plots += 1
            _plot_speedup_bars(_read(csv_paths["stats_speedup_full_throughput"]),
                                png_dir / "speedup_full_pipeline.png",
                                title=f"PE-AONT vs full-encryption (full pipeline) {('('+label+')') if label else ''}")
            n_plots += 1
            phase_csvs = {
                "phase1_split":    _read(csv_paths["stats_phase1_split_ms"]),
                "phase2_aes":      _read(csv_paths["stats_phase2_aes_ms"]),
                "phase3_assembly": _read(csv_paths["stats_phase3_assembly_ms"]),
                "phase4_aont":     _read(csv_paths["stats_phase4_aont_ms"]),
            }
            _plot_phases_stacked(phase_csvs, png_dir / "phases_stacked.png")
            n_plots += 1
            if has_warmup_rows:
                _plot_cold_vs_warm(cold_rows, warm_rows, png_dir / "cold_vs_warm.png")
                n_plots += 1
            if mem_jsonl is not None:
                _plot_memory_timeline(mem_jsonl, png_dir / "memory_over_time.png")
                n_plots += 1
            say(f"   {prefix}wrote {n_plots} plot(s)")
    return {
        "n_rows": len(rows),
        "has_warmup": has_warmup_rows,
        "memory_rows": memory_rows,
        "n_tex": tex_written,
        "n_plots": n_plots,
    }


def cmd_report(args: argparse.Namespace) -> int:
    results_dir = Path(args.results_dir)
    if not results_dir.is_dir():
        print(f"Not a directory: {results_dir}", file=sys.stderr)
        return 1

    candidates = sorted(p for p in results_dir.glob("bench_*.jsonl"))
    main_jsonls = [p for p in candidates if not p.name.endswith(".memory.jsonl")]
    mem_jsonls  = [p for p in candidates if p.name.endswith(".memory.jsonl")]
    if not main_jsonls:
        print(f"No bench_*.jsonl in {results_dir}", file=sys.stderr)
        return 1
    main_jsonl = main_jsonls[-1]
    mem_jsonl  = mem_jsonls[-1] if mem_jsonls else None

    out_dir = results_dir / "report"
    out_dir.mkdir(parents=True, exist_ok=True)
    configs_dir = out_dir / "configs"

    print(f"== bench.py report")
    print(f"   main JSONL  : {main_jsonl}")
    print(f"   memory JSONL: {mem_jsonl or '(none)'}")
    print(f"   out dir     : {out_dir}")

    rows = _load_jsonl(main_jsonl)
    print(f"   loaded {len(rows)} rows")

    # 1. Top-level aggregated report (every mode/format/k/e in one place).
    print(f"   -- aggregated report")
    top_stats = _emit_report(rows, out_dir, mem_jsonl=mem_jsonl,
                              no_plots=args.no_plots, label="all")

    # 2. Per-configuration sub-reports, one (k, e) per directory.
    #    Speeds up paper writing: each sub-dir contains a focused view of a
    #    single configuration, with CSVs filtered to that (k, e), tables and
    #    plots scoped accordingly.
    config_summaries: list[dict[str, Any]] = []
    if not args.no_per_config:
        # Collect unique (k, e) pairs from the raw rows, ignoring warmup ones.
        configs = sorted({(int(r["k"]), int(r["e"])) for r in rows
                          if not r.get("warmup") and r.get("k") is not None
                          and r.get("e") is not None})
        if configs:
            print(f"   -- per-configuration ({len(configs)} sub-reports)")
        for (k_v, e_v) in configs:
            sub = configs_dir / f"k{k_v}_e{e_v}"
            cfg_rows = [r for r in rows if int(r.get("k", -1)) == k_v
                        and int(r.get("e", -1)) == e_v]
            cfg_label = f"k={k_v}, e={e_v}"
            summary = _emit_report(cfg_rows, sub, mem_jsonl=None,
                                    no_plots=args.no_plots, label=cfg_label,
                                    echo=False)
            print(f"     k={k_v} e={e_v}: {summary['n_rows']} rows -> "
                  f"{summary['n_tex']} tables, {summary['n_plots']} plots")
            config_summaries.append({"k": k_v, "e": e_v, **summary})

    # 3. REPORT.md aggregating everything.
    report_md = out_dir / "REPORT.md"
    with report_md.open("w", encoding="utf-8") as fh:
        fh.write(_render_report_md(
            results_dir=results_dir, main_jsonl=main_jsonl, mem_jsonl=mem_jsonl,
            n_rows=top_stats["n_rows"], has_warmup=top_stats["has_warmup"],
            memory_rows=top_stats["memory_rows"],
            config_summaries=config_summaries,
        ))
    print(f"   wrote {report_md.relative_to(results_dir)}")
    print(f"\n== done. Open {out_dir}/REPORT.md for the guided tour.")
    return 0


def _render_report_md(results_dir: Path, main_jsonl: Path, mem_jsonl: Path | None,
                       n_rows: int, has_warmup: bool,
                       memory_rows: list[dict[str, Any]],
                       config_summaries: list[dict[str, Any]] | None = None) -> str:
    lines: list[str] = []
    lines.append(f"# Benchmark report")
    lines.append("")
    lines.append(f"- Source JSONL: `{main_jsonl.name}` ({n_rows} rows)")
    if mem_jsonl is not None:
        lines.append(f"- Memory JSONL: `{mem_jsonl.name}`")
    lines.append(f"- Generated: `{datetime.now().isoformat(timespec='seconds')}`")
    lines.append("")
    lines.append("## Outputs")
    lines.append("")
    lines.append("### CSV statistics (`csv/`)")
    lines.append("")
    lines.append("| File | Metric | Notes |")
    lines.append("|------|--------|-------|")
    lines.append("| `stats_throughput.csv` | throughput (MB/s) | mean, std, CV%, 95% CI, p50/p95/p99, convergence |")
    lines.append("| `stats_latency_total.csv` | total_time_ms | end-to-end latency per cell |")
    lines.append("| `stats_latency_process.csv` | process_time_ms | server-side processing only |")
    lines.append("| `stats_latency_recon.csv` | reconstruction_verification_ms | reconstruction GET (full mode only) |")
    lines.append("| `stats_phase{1..4}_*.csv` | phase{1..4}_ms | per-phase timing (breakdown mode only) |")
    lines.append("| `stats_speedup_core_throughput.csv` | throughput + speedup | PE-AONT vs full-encryption (core) |")
    lines.append("| `stats_speedup_full_throughput.csv` | throughput + speedup | PE-AONT vs full-encryption (full pipeline) |")
    if has_warmup:
        lines.append("| `stats_cold.csv` | process_time_ms (warmup only) | cold-start latency |")
        lines.append("| `stats_warm.csv` | process_time_ms (steady) | warm-state latency |")
    if memory_rows:
        lines.append("| `stats_memory.csv` | docker stats summary | peak / mean / p95 RSS and CPU per container (whole sweep) |")
        lines.append("| `stats_memory_per_config.csv` | docker stats per (mode, format, k, e, size) | peak / mean RSS+CPU correlated to each benchmark cell |")
    lines.append("")

    lines.append("### LaTeX tables (`tables/`)")
    lines.append("")
    lines.append("- `variability_<size>.tex` — one per payload, Configuration × throughput ± 95 % CI × p99/p50 × Δ_conv × **scope-paired Speedup** vs the matching full-encryption baseline at the same (k, format).")
    lines.append("- `baseline_<size>.tex` — 4-column scheme × PE-AONT throughput × Baseline (k=e) throughput × Speedup, at the largest payload.")
    lines.append("- `baseline_extended.tex` — wide matrix (Payload × Path × k) × (e values × throughput × speedup) with per-(payload, format, k) baseline.")
    lines.append("- `aes_ceiling_<size>.tex` — one per payload, every mode vs the raw AES-128-CBC ceiling (pooled n-weighted across k,e). Ratio > 1 ⇒ encrypts only a fraction of the payload (PE-AONT e<k); ratio < 1 ⇒ non-AES overhead present.")
    lines.append("- `pipeline_overhead_<size>.tex` — one per payload, Core-scope vs Full-pipeline-scope throughput at same (k, e, format). Overhead factor = Core / Full = how many times slower the end-to-end path is than the pure algorithm.")
    lines.append("- `phases_<size>.tex` — one per payload, per-phase breakdown of the Core algorithm (split / AES / assembly / AONT XOR) in absolute ms and % of the per-row sum. Available only when the sweep included `mode=breakdown`.")
    lines.append("")
    lines.append("### Plots (`plots/`)")
    lines.append("")
    lines.append("- `throughput_vs_size.png` — line per (mode, format, k, e), log/log axes, 95 % CI error bars.")
    lines.append("- `latency_total_vs_size.png` / `latency_process_vs_size.png` — same axes, latency in ms.")
    lines.append("- `speedup_core.png` / `speedup_full_pipeline.png` — speed-up bar chart per (k, e, size).")
    lines.append("- `phases_stacked.png` — stacked bars of phase1..phase4 per (k, e, size).")
    if has_warmup:
        lines.append("- `cold_vs_warm.png` — paired bars of cold vs steady-state process latency.")
    if mem_jsonl is not None:
        lines.append("- `memory_over_time.png` — RSS per container, time series.")
    lines.append("")

    lines.append("## Quick container memory peaks")
    if memory_rows:
        lines.append("")
        lines.append("| Container | samples | peak (MB) | mean (MB) | peak CPU % | mean CPU % |")
        lines.append("|-----------|---------|-----------|-----------|------------|------------|")
        for r in memory_rows:
            lines.append(f"| {r['container']} | {r['samples']} | "
                          f"{r['mem_peak_MB']:.1f} | {r['mem_mean_MB']:.1f} | "
                          f"{r['cpu_peak_pct']:.1f} | {r['cpu_mean_pct']:.1f} |")
        lines.append("")
    else:
        lines.append("")
        lines.append("(no memory JSONL provided — rerun `bench.py run --mem-sample-secs N` to enable.)")
        lines.append("")

    if config_summaries:
        lines.append("## Per-configuration sub-reports")
        lines.append("")
        lines.append("Each `configs/k<K>_e<E>/` directory contains a focused view of")
        lines.append("a single (k, e) configuration — same layout as the top-level")
        lines.append("(csv/, tables/, plots/), but every CSV/plot is filtered to")
        lines.append("that configuration. Useful when picking which (k, e) to feature")
        lines.append("in a paper figure.")
        lines.append("")
        lines.append("| Configuration | rows | LaTeX tables | plots | folder |")
        lines.append("|---------------|------|--------------|-------|--------|")
        for cs in config_summaries:
            folder = f"configs/k{cs['k']}_e{cs['e']}/"
            lines.append(f"| k={cs['k']}, e={cs['e']} | {cs['n_rows']} | {cs['n_tex']} | {cs['n_plots']} | `{folder}` |")
        lines.append("")

    lines.append("## Reproduce")
    lines.append("")
    lines.append("```bash")
    lines.append(f"./bench.py report {results_dir.name}")
    lines.append("```")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bench", description="PE-AONT LIGHT benchmark runner")
    sub = p.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="Execute a benchmark sweep")
    run.add_argument("--l", dest="l_values", type=parse_int_list, default=[7],
                     help="comma-separated values for PE-AONT l (initial fragment count, default: 7). "
                          "Must satisfy l >= (k-1)*f + 1; increase when sweeping larger k or f.")
    run.add_argument("--e", dest="e_values", type=parse_int_list, default=[2],
                     help="comma-separated values for PE-AONT e (default: 2). Must satisfy e <= k.")
    run.add_argument("--k", dest="k_values", type=parse_int_list, default=[4],
                     help="comma-separated values for PE-AONT k (default: 4). When k > the number "
                          "of physical peers, fragments are distributed round-robin across the "
                          "available peers (some peers will hold more than one fragment).")
    run.add_argument("--f", dest="f_values", type=parse_int_list, default=[2],
                     help="comma-separated values for PE-AONT f (default: 2)")
    run.add_argument("--strict", action="store_true",
                     help="abort the whole sweep if any (l, f, k, e) combo is unrecoverable "
                          "(currently: e > k). Default: skip such combos and run the rest. "
                          "l is always auto-bumped to satisfy the algorithmic constraints.")
    run.add_argument("--mem-sample-secs", type=float, default=0.0,
                     help="if >0, sample `docker stats` every N seconds while the sweep runs, "
                          "and write one JSON Lines row per (container, sample) to "
                          "bench_<timestamp>.memory.jsonl alongside the main JSONL. "
                          "Lets you report peak RSS / CPU / mem%% next to the throughput results.")
    run.add_argument("--mode", dest="modes", type=parse_str_list, default=["full"],
                     help=f"comma-separated modes: {sorted(MODE_ENDPOINTS)} (default: full)")
    run.add_argument("--format", dest="formats", type=parse_str_list, default=["json"],
                     help="comma-separated formats: json,files (default: json)")
    run.add_argument("--sizes", dest="sizes", type=parse_size_list, default=DEFAULT_SIZES,
                     help=f"comma-separated payload sizes (default: {','.join(DEFAULT_SIZES)})")
    run.add_argument("--iterations", type=int, default=30,
                     help="iterations per (size,mode,format,e,k,f) combo (default: 30)")
    run.add_argument("--warmup", type=int, default=3,
                     help="JVM warmup iterations per (e,k,f) combo (default: 3)")
    run.add_argument("--cold-vs-warm", action="store_true",
                     help="record the warmup invocations in the JSONL as well, "
                          "tagging them warmup=true. Lets you isolate the cold-start "
                          "/ JIT-warming effect from the steady-state results.")
    run.add_argument("--delay-ms", dest="delay_ms", type=int, default=2000,
                     help="delay between invocations in ms (default: 2000)")

    run.add_argument("--target-base", default="http://localhost",
                     help="HTTP base of the target node (default: http://localhost)")
    run.add_argument("--target-port", type=int, default=8081,
                     help="HTTP port of the target node (default: 8081 = nodo01)")
    run.add_argument("--target-path", default="/nodo01",
                     help="REST path prefix of the target node (default: /nodo01)")

    run.add_argument("--compose-dir", default=str(Path(__file__).resolve().parent.parent),
                     help="directory containing docker-compose.yml (default: project root)")
    run.add_argument("--env-file", default=None,
                     help="path to a `--env-file` to pass to docker compose. Use this for "
                          "alternate-port profiles (e.g. .env.smoke) or for the k6/k8 "
                          "profiles (e.g. .env.k6).")
    run.add_argument("--compose-profile", action="append", default=[],
                     help="docker compose profile to activate (e.g. k6 to bring up 6 real "
                          "nodes). Repeat the flag for multiple profiles.")
    run.add_argument("--skip-compose", action="store_true",
                     help="don't restart docker compose between sweeps "
                          "(useful when iterating on a single config)")
    run.add_argument("--compose-down-after", action="store_true",
                     help="run `docker compose down` after the sweep finishes")
    run.add_argument("--clean-before-start",
                     action=argparse.BooleanOptionalAction, default=True,
                     help="before the first compose up, run `docker compose down -v --remove-orphans` "
                          "to clear any container/volume left over from a previous sweep. "
                          "Default: on. Use --no-clean-before-start to skip (e.g. when iterating "
                          "against a cluster someone else manages, or with --skip-compose).")
    run.add_argument("--health-timeout", type=float, default=120.0,
                     help="seconds to wait for nodes to become healthy (default: 120)")

    run.add_argument("--out", default="results",
                     help="output directory (default: ./results)")
    run.add_argument("--validate", action=argparse.BooleanOptionalAction, default=True,
                     help="for mode=full: issue a GET after each POST to verify "
                          "the reconstructed payload, measure recon time, and "
                          "record PASSED/FAILED. Use --no-validate to skip "
                          "(faster but won't catch distribution/register bugs).")
    run.set_defaults(func=cmd_run)

    summ = sub.add_parser("summarize", help="Quick stats from a results.jsonl file")
    summ.add_argument("results", help="path to bench_*.jsonl")
    summ.set_defaults(func=cmd_summarize)

    st = sub.add_parser("stats",
        help="Descriptive stats (mean/std/CV/CI95/p50/p95/p99/min/max + "
             "convergence) per (mode, format, e, k, f, size). Replaces "
             "extract_variability.py + extract_baseline_comparison.py from "
             "the original BENCHMARK/ dir.")
    st.add_argument("results", help="path to bench_*.jsonl")
    st.add_argument("--metric", default="throughput",
        choices=["throughput", "total_time_ms", "process_time_ms",
                 "fragmentation_time_ms", "aont_time_ms",
                 "phase1_split_ms", "phase2_aes_ms",
                 "phase3_assembly_ms", "phase4_aont_ms",
                 "reconstruction_verification_ms", "client_total_ms"],
        help="which metric to summarize (default: throughput, MB/s)")
    st.add_argument("--baseline", default=None,
        help="comma-separated selector of the baseline group (e.g. "
             "'mode=full-encryption' or 'mode=core,e=2'). When set, a "
             "`speedup` column is added: cell mean / baseline mean at the "
             "same payload size. Replaces extract_baseline_comparison.py.")
    st.add_argument("--out-csv", default=None,
        help="if set, also write a machine-readable summary CSV.")
    st.add_argument("--include-errors", action="store_true",
        help="include rows with http_status != 200 (default: filtered out)")
    st.add_argument("--only-validated", action="store_true",
        help="for mode=full: keep only rows with validation_result=PASSED "
             "(default: keep all 200s regardless of validation)")
    st.add_argument("--include-warmup", action="store_true",
        help="include warmup rows (from --cold-vs-warm sweeps) in the statistics. "
             "Default: drop them so the headline numbers reflect steady-state only.")
    st.add_argument("--only-warmup", action="store_true",
        help="keep ONLY warmup rows. Useful to characterise the cold-start effect "
             "(typically used with --metric process_time_ms or total_time_ms).")
    st.set_defaults(func=cmd_stats)

    tex = sub.add_parser("latex",
        help="Emit LaTeX table snippets from a stats CSV. Replaces the LaTeX "
             "output of extract_variability.py and extract_baseline_comparison.py.")
    tex.add_argument("stats_csv", help="path to a CSV produced by `bench.py stats --out-csv`")
    tex.add_argument("--type", required=True,
        choices=["variability", "baseline-single", "baseline-extended",
                 "aes-ceiling", "pipeline-overhead", "phase-breakdown"],
        help="variability       = one table per payload size with mean ± CI / p99-p50 / Δ_conv / scope-paired speedup; "
             "baseline-single   = 4-column scheme vs. baseline table at one payload "
             "(requires the stats CSV to come from a --baseline run); "
             "baseline-extended = wide all-payloads matrix with per-(payload, format, k) baseline (also needs --baseline); "
             "aes-ceiling       = one table per payload, each mode's throughput vs the raw AES-128-CBC ceiling; "
             "pipeline-overhead = one table per payload pairing Core-scope vs Full-pipeline-scope throughput at same (k, e, format); "
             "phase-breakdown   = one table per payload joining stats_phase{1..4}_*.csv into ms+% per phase. "
             "Pass stats_phase1_split_ms.csv as input; phase2/3/4 are auto-resolved from sibling filenames.")
    tex.add_argument("--payload", default=None,
        help="payload size to render (only for --type baseline-single, e.g. 10mb)")
    tex.add_argument("--out-prefix", default=None,
        help="(variability) filename prefix; one file is produced per payload "
             "as <prefix>_<size>.tex. Default: derive from stats CSV name.")
    tex.add_argument("--out-path", default=None,
        help="(baseline-single / baseline-extended) destination .tex path. "
             "Default: derive from stats CSV name.")
    tex.add_argument("--filter", action="append", default=[],
        help="restrict the stats CSV before generating the table. Format: "
             "key=val1,val2 (multiple values OR-ed). Repeat the flag to AND "
             "across keys. Example: --filter mode=core,full-encryption "
             "--filter format=json keeps Core+Full-encryption JSON rows only.")
    tex.set_defaults(func=cmd_latex)

    rep = sub.add_parser("report",
        help="One-shot analysis: takes a results directory and produces every "
             "stats CSV, LaTeX table and plot needed to write the paper "
             "(throughput, latency, breakdown, speedup vs full-encryption, "
             "cold-vs-warm, memory footprint). Generates a REPORT.md index.")
    rep.add_argument("results_dir",
        help="directory produced by `bench.py run` (contains bench_<TS>.jsonl)")
    rep.add_argument("--no-plots", action="store_true",
        help="skip the matplotlib plots (useful if the library isn't installed; "
             "all CSVs and LaTeX tables are still produced).")
    rep.add_argument("--no-per-config", action="store_true",
        help="emit only the aggregated top-level report. Default: also emit "
             "one sub-report per (k, e) configuration under report/configs/k<K>_e<E>/.")
    rep.set_defaults(func=cmd_report)

    exp = sub.add_parser("export-csv",
                          help="Convert JSONL results to legacy CSV schemas (one CSV "
                               "per mode+format combo, matching the original ramping_*, "
                               "fragmentation_*, core_breakdown_*, full_encryption_* "
                               "scripts -- so the existing plot_*.py / extract_*.py "
                               "pipelines keep working unchanged).")
    exp.add_argument("results", help="path to bench_*.jsonl")
    exp.add_argument("--out-dir", default=None,
                     help="output directory (default: same as input)")
    exp.set_defaults(func=cmd_export_csv)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
