"""
plot_comparison.py — side-by-side latency comparison across variants.

Each --run directory must contain:
    summary.csv       (primitive,n_threads,n_samples,min_us,...,stddev_us)
    runcontext.json   (from collect_runcontext.sh)

Runs sharing the same (arch, machine_id) are grouped into one set of
comparison plots written to <outdir>/<arch>-<machine_id>/.
The first --run in each platform group is the baseline for the delta heatmap.

Produces per platform group:
    comparison_p99.png       — grouped bar: p99 across primitives × variants
    comparison_p999.png      — same for p99.9
    comparison_max.png       — same for max (log scale)
    comparison_stddev.png    — same for stddev
    comparison_heatmap.png   — % change vs baseline variant (skipped if only 1 variant)

Usage:
    python3 tools/plot_comparison.py \\
        --run plots/non-rt_idle \\
        --run plots/non-rt_same-cpu \\
        --run plots/non-rt_diff-cpu \\
        --run plots/rt_idle \\
        --outdir plots/out/
"""

import argparse
import csv
import json
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


PALETTE = ["#3A86FF", "#FF6B35", "#8AC926", "#FF006E", "#FFBE0B", "#9B5DE5"]

PRIMITIVE_ORDER = [
    "condvar",
    "pthread_condvar",
    "eventfd",
    "posix_sem",
    "futex",
    "busy_wait_atomic",
    "userspace_rcu",
]

PRIMITIVE_LABELS = {
    "condvar":          "condvar",
    "pthread_condvar":  "pthread\ncondvar",
    "eventfd":          "eventfd",
    "posix_sem":        "posix_sem",
    "futex":            "futex",
    "busy_wait_atomic": "busy_wait\natomic",
    "userspace_rcu":    "userspace\nrcu",
}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args():
    p = argparse.ArgumentParser(
        description="Generate comparison plots from synchro_bench run directories.")
    p.add_argument("--run", action="append", required=True, metavar="DIR",
                   help="Run directory containing summary.csv + runcontext.json "
                        "(repeat for multiple variants; first is heatmap baseline)")
    p.add_argument("--outdir", default="plots/out",
                   help="Root output directory (default: plots/out)")
    p.add_argument("--n-threads", type=int, nargs="+", metavar="N",
                   help="Thread counts to plot (default: all found in summary.csv)")
    return p.parse_args()


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def load_runcontext(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        sys.exit(f"ERROR: cannot read {path}: {e}")


def load_summary(path):
    """Returns {n_threads: {primitive: stats}}."""
    rows = {}
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            n = int(row["n_threads"])
            rows.setdefault(n, {})[row["primitive"]] = {
                "p50_us":    float(row["p50_us"]),
                "p95_us":    float(row["p95_us"]),
                "p99_us":    float(row["p99_us"]),
                "p999_us":   float(row["p999_us"]),
                "max_us":    float(row["max_us"]),
                "stddev_us": float(row["stddev_us"]),
            }
    return rows


def load_run(run_dir):
    ctx     = load_runcontext(os.path.join(run_dir, "runcontext.json"))
    summary = load_summary(os.path.join(run_dir, "summary.csv"))
    return ctx, summary


# ---------------------------------------------------------------------------
# Grouping helpers
# ---------------------------------------------------------------------------

def platform_key(ctx):
    p = ctx["platform"]
    return (p["arch"], p["machine_id"])


def platform_subdir(ctx):
    p = ctx["platform"]
    return f"{p['arch']}-{p['machine_id']}"


def _platform_footer(ctx):
    p = ctx["platform"]
    parts = [p["arch"], p.get("cpu_model", ""), f"{p.get('n_cpus', '?')} cores"]
    mhz = p.get("cpu_max_freq_mhz")
    if mhz:
        parts.append(f"{mhz} MHz max")
    return "  |  ".join(filter(None, parts))


def _add_footer(fig, text):
    if text:
        fig.text(0.5, 0.01, text, ha="center", va="bottom",
                 fontsize=6.5, color="#555555", style="italic")


# ---------------------------------------------------------------------------
# Comparison bar charts
# ---------------------------------------------------------------------------

def make_comparison_chart(runs, metric_key, metric_label, title_suffix,
                          outpath, footer, log_scale=False, n_threads=2):
    n_prims    = len(PRIMITIVE_ORDER)
    n_variants = len(runs)
    w          = 0.70 / n_variants
    group_w    = 1.0

    x = np.arange(n_prims) * group_w

    fig, ax = plt.subplots(figsize=(13, 5), dpi=150)

    for ci, (ctx, data) in enumerate(runs):
        color  = PALETTE[ci % len(PALETTE)]
        label  = ctx["label"]
        vals   = [data.get(prim, {}).get(metric_key, 0.0) for prim in PRIMITIVE_ORDER]
        offset = (ci - (n_variants - 1) / 2.0) * w

        bars = ax.bar(x + offset, vals, width=w, label=label,
                      color=color, alpha=0.88)

        for bar, val in zip(bars, vals):
            if val == 0:
                continue
            ax.text(
                bar.get_x() + bar.get_width() / 2,
                bar.get_height() * (1.03 if not log_scale else 1.15),
                f"{val:.1f}",
                ha="center", va="bottom", fontsize=6, color="#333333",
            )

    ax.set_xticks(x)
    ax.set_xticklabels(
        [PRIMITIVE_LABELS.get(p, p) for p in PRIMITIVE_ORDER], fontsize=9)
    ax.set_ylabel(f"{metric_label} (µs)" + (" [log scale]" if log_scale else ""))
    ax.set_title(f"Latency {title_suffix} — variant comparison  ({n_threads}t)")
    ax.legend(loc="upper right", fontsize=9, framealpha=0.85)
    ax.yaxis.grid(True, linestyle="--", alpha=0.4)
    ax.set_axisbelow(True)
    if log_scale:
        ax.set_yscale("log")

    bottom = 0.06 if footer else 0.02
    fig.tight_layout(rect=[0, bottom, 1, 1])
    _add_footer(fig, footer)
    fig.savefig(outpath)
    plt.close(fig)
    print(f"  Saved: {outpath}")


# ---------------------------------------------------------------------------
# Delta heatmap (% change vs first run = baseline)
# ---------------------------------------------------------------------------

def make_delta_heatmap(runs, outpath, footer):
    if len(runs) < 2:
        print("INFO: only one variant in this platform group, skipping delta heatmap.")
        return

    metrics = [
        ("p50_us",  "p50"),
        ("p99_us",  "p99"),
        ("p999_us", "p99.9"),
        ("max_us",  "max"),
    ]

    baseline_ctx, baseline_data = runs[0]
    non_baseline = runs[1:]

    prim_labels = [PRIMITIVE_LABELS.get(p, p).replace("\n", " ")
                   for p in PRIMITIVE_ORDER]

    col_specs  = []
    col_labels = []
    for ctx, data in non_baseline:
        for mk, ml in metrics:
            col_specs.append((ctx, data, mk))
            col_labels.append(f"{ctx['label']}\n{ml}")

    mat = np.zeros((len(PRIMITIVE_ORDER), len(col_specs)))
    for ci, (ctx, data, mk) in enumerate(col_specs):
        for ri, prim in enumerate(PRIMITIVE_ORDER):
            base = baseline_data.get(prim, {}).get(mk, 0.0)
            cmp  = data.get(prim, {}).get(mk, 0.0)
            if base > 0:
                mat[ri, ci] = (cmp - base) / base * 100.0

    fig_w = max(13, 2.5 * len(col_specs))
    fig, ax = plt.subplots(figsize=(fig_w, 4.5), dpi=150)

    lim = 200
    im  = ax.imshow(mat, cmap="RdYlGn_r", vmin=-lim, vmax=lim, aspect="auto")

    ax.set_xticks(range(len(col_labels)))
    ax.set_xticklabels(col_labels, fontsize=8)
    ax.set_yticks(range(len(prim_labels)))
    ax.set_yticklabels(prim_labels, fontsize=9)

    for ri in range(mat.shape[0]):
        for ci in range(mat.shape[1]):
            v = mat[ri, ci]
            ax.text(ci, ri, f"{v:+.0f}%", ha="center", va="center",
                    fontsize=7.5,
                    color="black" if abs(v) < 100 else "white",
                    fontweight="bold" if abs(v) >= 50 else "normal")

    cbar = fig.colorbar(im, ax=ax, fraction=0.03, pad=0.01)
    cbar.set_label("% change vs baseline\n(red = worse)", fontsize=7)
    ax.set_title(f"% change vs baseline: {baseline_ctx['label']}")

    bottom = 0.08 if footer else 0.02
    fig.tight_layout(rect=[0, bottom, 1, 1])
    _add_footer(fig, footer)
    fig.savefig(outpath)
    plt.close(fig)
    print(f"  Saved: {outpath}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    args = parse_args()
    os.makedirs(args.outdir, exist_ok=True)

    runs_raw = [load_run(d) for d in args.run]

    # Group by platform key → separate subdirectory per platform.
    groups = {}
    for ctx, all_summaries in runs_raw:
        key = platform_key(ctx)
        groups.setdefault(key, []).append((ctx, all_summaries))

    for key, group_runs in groups.items():
        subdir = os.path.join(args.outdir, platform_subdir(group_runs[0][0]))
        os.makedirs(subdir, exist_ok=True)
        print(f"\n--- Platform: {key[0]}/{key[1]} → {subdir} ---")

        foot = _platform_footer(group_runs[0][0])

        # Determine which thread counts to produce charts for.
        all_ns = sorted({n for _, summaries in group_runs for n in summaries})
        if args.n_threads:
            all_ns = [n for n in all_ns if n in args.n_threads]

        for n in all_ns:
            # Build per-thread-count runs list: substitute summary for this n.
            nt_runs = [(ctx, summaries.get(n, {})) for ctx, summaries in group_runs]
            # Skip if no run has any data at this thread count.
            if not any(d for _, d in nt_runs):
                continue

            suffix = f"_{n}t"
            print(f"  [{n}t]")

            make_comparison_chart(
                nt_runs, "p99_us", "p99", "p99",
                os.path.join(subdir, f"comparison_p99{suffix}.png"), foot,
                n_threads=n)
            make_comparison_chart(
                nt_runs, "p999_us", "p99.9", "p99.9",
                os.path.join(subdir, f"comparison_p999{suffix}.png"), foot,
                n_threads=n)
            make_comparison_chart(
                nt_runs, "max_us", "Max", "Max",
                os.path.join(subdir, f"comparison_max{suffix}.png"), foot,
                log_scale=True, n_threads=n)
            make_comparison_chart(
                nt_runs, "stddev_us", "Stddev", "Stddev",
                os.path.join(subdir, f"comparison_stddev{suffix}.png"), foot,
                n_threads=n)
            make_delta_heatmap(
                nt_runs,
                os.path.join(subdir, f"comparison_heatmap{suffix}.png"), foot)


if __name__ == "__main__":
    main()
