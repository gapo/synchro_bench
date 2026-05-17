"""
plot_scalability.py — thread-count scalability curves for synchro_bench.

For each --run directory, scans for samples_<prim>_<N>t.csv files produced
by the multi-thread sweep in bench.sh (sleeping primitives, N = 2 / 4 / 8 / 16).

Skips a run directory silently if only N=2 data is present.

For each run directory that has multi-thread data, produces two PNGs in
<outdir>/<arch>-<machine_id>/:

    scalability_p50_<variant>.png
    scalability_p99_<variant>.png

Each chart:
    x-axis : thread count (discrete)
    y-axis : latency µs, log scale
    solid  : last-wakeup  (max latency across all waiters per iteration)
    dashed : first-wakeup (min latency across all waiters per iteration)
    colour : one per sleeping primitive

Usage:
    python3 tools/plot_scalability.py \\
        --run plots/x86_64-mymachine/20260512_non-rt_sched-other_idle \\
        --run plots/x86_64-mymachine/20260512_rt_sched-fifo80_idle \\
        --outdir plots/out
"""

import argparse
import csv
import glob
import json
import os
import re
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


SLEEPING_PRIMITIVES = ["condvar", "pthread_condvar", "eventfd", "posix_sem", "futex"]

PRIMITIVE_LABELS = {
    "condvar":        "condvar",
    "pthread_condvar": "pthread_condvar",
    "eventfd":        "eventfd",
    "posix_sem":      "posix_sem",
    "futex":          "futex",
}

PALETTE = ["#3A86FF", "#FF6B35", "#8AC926", "#FF006E", "#FFBE0B"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args():
    p = argparse.ArgumentParser(
        description="Generate thread-count scalability plots from synchro_bench runs.")
    p.add_argument("--run", action="append", required=True, metavar="DIR")
    p.add_argument("--outdir", default="plots/out")
    return p.parse_args()


# ---------------------------------------------------------------------------
# runcontext helpers
# ---------------------------------------------------------------------------

def load_runcontext(run_dir):
    path = os.path.join(run_dir, "runcontext.json")
    with open(path) as f:
        return json.load(f)


def platform_key(ctx):
    p = ctx.get("platform", {})
    return f"{p.get('arch', '?')}-{p.get('machine_id', '?')}"


def variant_label(ctx):
    v = ctx.get("variant", {})
    parts = []
    kt = v.get("kernel_type", "")
    if kt:
        parts.append(kt)
    sp = v.get("sched_policy", "")
    if sp:
        parts.append(sp)
    lc = v.get("load_condition", "idle")
    if lc:
        parts.append(lc)
    return " · ".join(parts) if parts else "unknown"


def variant_filestem(ctx):
    """Filename-safe variant identifier derived from runcontext.json."""
    v = ctx.get("variant", {})
    parts = []
    kt = v.get("kernel_type", "")
    if kt:
        parts.append(kt)
    sp = v.get("sched_policy", "")
    if sp:
        parts.append(sp.replace(":", "-"))
    lc = v.get("load_condition", "idle")
    if lc:
        parts.append(lc)
    stem = "_".join(parts) if parts else "unknown"
    return re.sub(r"[^A-Za-z0-9._-]", "_", stem)


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def load_scalability_data(run_dir):
    """
    Scan run_dir for samples_<prim>_<N>t.csv (no inter-trial suffix).
    Returns dict: { (prim, N): {"first_ns": [...], "last_ns": [...]} }

    Per-iteration first/last wakeup is computed by grouping every (N-1)
    consecutive rows — which is the insertion order written by bench_*.cpp:
    outer loop = iteration, inner loop = waiter index.
    """
    pattern = os.path.join(run_dir, "samples_*_*t.csv")
    result = {}

    for filepath in sorted(glob.glob(pattern)):
        basename = os.path.basename(filepath)
        # Only bare files (no _clock / _memset suffix) for the scalability sweep.
        m = re.match(r"samples_([a-z_]+)_(\d+)t\.csv$", basename)
        if not m:
            continue
        prim = m.group(1)
        n = int(m.group(2))

        if prim not in SLEEPING_PRIMITIVES:
            continue

        n_waiters = n - 1
        if n_waiters < 1:
            continue

        latencies = []
        try:
            with open(filepath, newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    latencies.append(int(row["latency_ns"]))
        except Exception as e:
            print(f"[plot_scalability] Warning: cannot read {filepath}: {e}",
                  file=sys.stderr)
            continue

        if not latencies:
            continue

        # Truncate to a multiple of n_waiters in case of partial writes.
        remainder = len(latencies) % n_waiters
        if remainder:
            latencies = latencies[:-remainder]

        first_ns = []
        last_ns = []
        for i in range(0, len(latencies), n_waiters):
            chunk = latencies[i:i + n_waiters]
            first_ns.append(min(chunk))
            last_ns.append(max(chunk))

        result[(prim, n)] = {"first_ns": first_ns, "last_ns": last_ns}

    return result


def _percentile(data, p):
    if not data:
        return None
    arr = sorted(data)
    idx = int(round(p / 100.0 * (len(arr) - 1)))
    return arr[min(idx, len(arr) - 1)] / 1000.0  # ns → µs


# ---------------------------------------------------------------------------
# Plotting
# ---------------------------------------------------------------------------

def plot_one(data, variant_lbl, pctile, outpath):
    """
    data   : { (prim, N): {"first_ns": [...], "last_ns": [...]} }
    pctile : 50 or 99
    """
    # Collect all thread counts present in data.
    all_ns = sorted({n for (_, n) in data.keys()})
    if len(all_ns) < 2:
        return  # Nothing interesting to plot without at least 2 points.

    fig, ax = plt.subplots(figsize=(8, 5))
    ax.set_title(f"Scalability — p{pctile}  ·  {variant_lbl}", fontsize=11, fontweight="bold")
    ax.set_xlabel("Thread count  (1 signaler + N−1 waiters)", fontsize=10)
    ax.set_ylabel("Latency (µs)", fontsize=10)
    ax.set_yscale("log")
    ax.set_xticks(all_ns)
    ax.set_xticklabels([str(n) for n in all_ns])
    ax.grid(True, which="both", linestyle=":", alpha=0.45)

    legend_handles = []
    for ci, prim in enumerate(SLEEPING_PRIMITIVES):
        color = PALETTE[ci % len(PALETTE)]
        label = PRIMITIVE_LABELS.get(prim, prim)

        ns_pts, first_pts, last_pts = [], [], []
        for n in all_ns:
            key = (prim, n)
            if key not in data:
                continue
            fv = _percentile(data[key]["first_ns"], pctile)
            lv = _percentile(data[key]["last_ns"],  pctile)
            if fv is None or lv is None:
                continue
            ns_pts.append(n)
            first_pts.append(fv)
            last_pts.append(lv)

        if not ns_pts:
            continue

        h_last, = ax.plot(ns_pts, last_pts, color=color, linestyle="-",
                          marker="o", linewidth=1.8, markersize=5)
        ax.plot(ns_pts, first_pts, color=color, linestyle="--",
                marker="s", linewidth=1.2, markersize=4, alpha=0.75)
        legend_handles.append((h_last, label))

    if not legend_handles:
        plt.close(fig)
        return

    # Two-column legend: solid = last wakeup, dashed = first wakeup.
    from matplotlib.lines import Line2D
    style_last  = Line2D([0], [0], color="grey", linestyle="-",  linewidth=1.8, marker="o", markersize=4)
    style_first = Line2D([0], [0], color="grey", linestyle="--", linewidth=1.2, marker="s", markersize=4, alpha=0.75)

    prim_handles = [h for h, _ in legend_handles]
    prim_labels  = [l for _, l in legend_handles]

    leg1 = ax.legend(prim_handles, prim_labels,
                     title="primitive", loc="upper left", fontsize=8,
                     title_fontsize=8, framealpha=0.85)
    ax.add_artist(leg1)
    ax.legend([style_last, style_first], ["last wakeup", "first wakeup"],
              loc="lower right", fontsize=8, framealpha=0.85)

    plt.tight_layout()
    os.makedirs(os.path.dirname(outpath), exist_ok=True)
    fig.savefig(outpath, dpi=150, bbox_inches="tight")
    plt.close(fig)
    print(f"[plot_scalability] → {outpath}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    args = parse_args()
    produced = 0

    for run_dir in args.run:
        ctx_path = os.path.join(run_dir, "runcontext.json")
        if not os.path.isfile(ctx_path):
            print(f"[plot_scalability] Warning: no runcontext.json in {run_dir} — skipped",
                  file=sys.stderr)
            continue

        try:
            ctx = load_runcontext(run_dir)
        except Exception as e:
            print(f"[plot_scalability] Warning: cannot parse {ctx_path}: {e}", file=sys.stderr)
            continue

        data = load_scalability_data(run_dir)

        # Need at least two distinct thread counts to draw a curve.
        thread_counts = sorted({n for (_, n) in data.keys()})
        if len(thread_counts) < 2:
            continue

        plat   = platform_key(ctx)
        vlbl   = variant_label(ctx)
        vstem  = variant_filestem(ctx)
        plat_dir = os.path.join(args.outdir, plat)

        for pctile in (50, 99):
            outpath = os.path.join(plat_dir, f"scalability_p{pctile}_{vstem}.png")
            plot_one(data, vlbl, pctile, outpath)
            produced += 1

    if produced == 0:
        print("[plot_scalability] No multi-thread scalability data found "
              "(need samples_<prim>_<N>t.csv at N > 2).")


if __name__ == "__main__":
    main()
