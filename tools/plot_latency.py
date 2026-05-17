"""
plot_latency.py — offline latency plot generator for synchro_bench CSV outputs.

Each --run directory must contain:
    samples_all.csv   (primitive,n_threads,iteration,latency_ns)
    runcontext.json   (from collect_runcontext.sh)
    summary.csv       (optional — enables summary bar chart)

Usage (single run):
    python3 plot_latency.py --run plots/non-rt_idle --outdir plots/out/

Usage (multi-variant overlay):
    python3 plot_latency.py \\
        --run plots/non-rt_idle \\
        --run plots/rt_idle \\
        --outdir plots/out/

Usage (load-comparison subset, distinct output names):
    python3 plot_latency.py \\
        --run plots/non-rt_idle \\
        --run plots/non-rt_same-cpu \\
        --run plots/non-rt_diff-cpu \\
        --out-suffix _load \\
        --outdir plots/out/

Runs sharing the same (arch, machine_id) are grouped into one output
subdirectory under --outdir; their variants become overlaid series on the
same axes. Runs with different platforms go to separate subdirectories.
"""

import argparse
import csv
import json
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker as ticker
from matplotlib.patches import Patch
import numpy as np

try:
    import pandas as _pd
    _HAVE_PANDAS = True
except ImportError:
    _HAVE_PANDAS = False


PALETTE = ["#3A86FF", "#FF6B35", "#8AC926", "#FF006E", "#FFBE0B", "#9B5DE5"]

# Primitive order for the violin chart: spinning first (lowest latency), then
# sleeping primitives ordered roughly by typical idle p50.
VIOLIN_PRIMITIVE_ORDER = [
    "busy_wait_atomic",
    "userspace_rcu",
    "futex",
    "condvar",
    "pthread_condvar",
    "eventfd",
    "posix_sem",
]

VIOLIN_PRIMITIVE_LABELS = {
    "busy_wait_atomic": "busy_wait\natomic",
    "userspace_rcu":    "userspace\nrcu",
    "futex":            "futex",
    "condvar":          "condvar",
    "pthread_condvar":  "pthread\ncondvar",
    "eventfd":          "eventfd",
    "posix_sem":        "posix_sem",
}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args():
    p = argparse.ArgumentParser(
        description="Generate latency plots from synchro_bench run directories.")
    p.add_argument("--run", action="append", required=True, metavar="DIR",
                   help="Run directory containing samples_all.csv + runcontext.json "
                        "(repeat to overlay multiple variants)")
    p.add_argument("--outdir", default="plots/out",
                   help="Root output directory (default: plots/out)")
    p.add_argument("--out-suffix", default="",
                   help="Suffix appended to output filenames before .png "
                        "(e.g. '_load' → condvar_2t_log_histogram_load.png)")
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


_MAX_SAMPLES_PER_GROUP = 200_000   # cap per (primitive, n_threads) — enough for any plot
_CHUNK_ROWS            = 2_000_000


def load_samples(path):
    """Load samples CSV into {primitive: {n_threads: np.array(latency_ns)}}.

    Caps each (primitive, n_threads) group at _MAX_SAMPLES_PER_GROUP rows so
    large runs (tens of millions of iterations) don't exhaust RAM.  Uses pandas
    chunked reading when available for fast I/O; falls back to csv.DictReader.
    """
    if _HAVE_PANDAS:
        groups = {}    # (prim, nt) -> list of arrays
        counts = {}    # (prim, nt) -> total rows collected so far
        try:
            reader = _pd.read_csv(
                path,
                usecols=["primitive", "n_threads", "latency_ns"],
                dtype={"n_threads": "int32", "latency_ns": "int64"},
                chunksize=_CHUNK_ROWS,
            )
            for chunk in reader:
                # Early exit once every group is full — avoids reading the
                # tail of very large files once we have enough samples.
                saturated = all(counts.get(k, 0) >= _MAX_SAMPLES_PER_GROUP
                                for k in counts) and counts
                if saturated:
                    # Check whether any new (prim, nt) key could appear.
                    new_keys = set(zip(chunk["primitive"], chunk["n_threads"])) - set(counts)
                    if not new_keys:
                        break

                for (prim, nt), grp in chunk.groupby(
                        ["primitive", "n_threads"], sort=False):
                    key = (str(prim), int(nt))
                    n_have = counts.get(key, 0)
                    if n_have >= _MAX_SAMPLES_PER_GROUP:
                        continue
                    need = _MAX_SAMPLES_PER_GROUP - n_have
                    vals = grp["latency_ns"].to_numpy()[:need]
                    groups.setdefault(key, []).append(vals)
                    counts[key] = n_have + len(vals)

        except Exception as e:
            sys.exit(f"ERROR: cannot read {path}: {e}")

        if not groups:
            sys.exit(f"ERROR: {path} contains no data rows.")

        data = {}
        for (prim, nt), arrays in groups.items():
            data.setdefault(prim, {})[nt] = np.concatenate(arrays)
        return data

    # Fallback: pure stdlib (slow for large files)
    required = {"primitive", "n_threads", "iteration", "latency_ns"}
    data = {}
    counts_fb = {}
    try:
        with open(path, newline="") as f:
            reader = csv.DictReader(f)
            cols = set(reader.fieldnames or [])
            if not required.issubset(cols):
                sys.exit(f"ERROR: {path} missing columns. Expected: {required}, got: {cols}")
            for row in reader:
                prim = row["primitive"]
                nt   = int(row["n_threads"])
                key  = (prim, nt)
                if counts_fb.get(key, 0) >= _MAX_SAMPLES_PER_GROUP:
                    continue
                lat  = int(row["latency_ns"])
                data.setdefault(prim, {}).setdefault(nt, []).append(lat)
                counts_fb[key] = counts_fb.get(key, 0) + 1
    except OSError as e:
        sys.exit(f"ERROR: cannot read {path}: {e}")
    if not data:
        sys.exit(f"ERROR: {path} contains no data rows.")
    for prim in data:
        for nt in data[prim]:
            data[prim][nt] = np.array(data[prim][nt], dtype=np.int64)
    return data


def load_summary(path):
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            rows.append({
                "primitive": row["primitive"],
                "n_threads": int(row["n_threads"]),
                "n_samples": int(row["n_samples"]),
                "min_us":    float(row["min_us"]),
                "mean_us":   float(row["mean_us"]),
                "p50_us":    float(row["p50_us"]),
                "p95_us":    float(row["p95_us"]),
                "p99_us":    float(row["p99_us"]),
                "p999_us":   float(row["p999_us"]),
                "max_us":    float(row["max_us"]),
                "stddev_us": float(row["stddev_us"]),
            })
    return rows


def load_run(run_dir):
    ctx     = load_runcontext(os.path.join(run_dir, "runcontext.json"))
    samples = load_samples(os.path.join(run_dir, "samples_all.csv"))
    summary = load_summary(os.path.join(run_dir, "summary.csv"))
    return ctx, samples, summary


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


# ---------------------------------------------------------------------------
# Footer helpers
# ---------------------------------------------------------------------------

def _add_footer(fig, text):
    fig.text(0.5, 0.01, text, ha="center", va="bottom",
             fontsize=6.5, color="#555555", style="italic")


def _tight_layout_with_footer(fig, footer):
    bottom = 0.06 if footer else 0.0
    fig.tight_layout(rect=[0, bottom, 1, 1])
    if footer:
        _add_footer(fig, footer)


def _run_footer(runs):
    """Single oneliner for one variant; platform-only footer for multiple."""
    if len(runs) == 1:
        return runs[0][0].get("oneliner")
    return _platform_footer(runs[0][0])


# ---------------------------------------------------------------------------
# Plot: time series
# ---------------------------------------------------------------------------

def plot_timeseries(runs, outdir):
    all_keys = set()
    for ctx, samples, _ in runs:
        for prim, nt_map in samples.items():
            for nt in nt_map:
                all_keys.add((prim, nt))

    footer = _run_footer(runs)

    for prim, nt in sorted(all_keys):
        active = [(ctx, s, summ) for ctx, s, summ in runs
                  if prim in s and nt in s[prim]]
        if not active:
            continue
        multi = len(active) > 1

        fig, ax = plt.subplots(figsize=(12, 4), dpi=150)
        y_top = 0.0

        for i, (ctx, samples, _) in enumerate(active):
            color     = PALETTE[i % len(PALETTE)]
            var_label = ctx["label"]

            latency_ns = samples[prim][nt]
            latency_us = latency_ns / 1000.0
            iterations = np.arange(len(latency_us))

            p50     = float(np.percentile(latency_us, 50))
            p99     = float(np.percentile(latency_us, 99))
            max_val = float(latency_us.max())
            clip_at = 3.0 * p99
            clip    = max_val > clip_at

            y_top = max(y_top, clip_at * 1.22 if clip else max_val * 1.10)

            # In multi-variant mode add a legend entry only for the main line
            # (variant label). Single-run mode needs no legend at all.
            line_label = var_label if multi else None
            ax.plot(iterations, latency_us,
                    linewidth=0.5, alpha=0.7, color=color, label=line_label)

            ax.axhline(p50, color=color, linestyle="--", linewidth=1.0, alpha=0.7)
            ax.axhline(p99, color=color, linestyle="-.", linewidth=1.0, alpha=0.9)

            # Inline annotations on the right edge — no legend needed.
            pfx = f"{var_label}\n" if multi else ""
            y_transform = ax.get_yaxis_transform()
            ax.text(0.992, p50, f"{pfx}p50 = {p50:.2f} µs",
                    transform=y_transform, ha="right", va="bottom",
                    fontsize=6.5, color=color, alpha=0.85)
            ax.text(0.992, p99, f"{pfx}p99 = {p99:.2f} µs",
                    transform=y_transform, ha="right", va="bottom",
                    fontsize=6.5, color=color)

            if clip:
                ax.axhline(clip_at, color=color, linestyle=":", linewidth=0.8,
                           alpha=0.5)
                ax.text(0.992, clip_at, f"clip = {clip_at:.1f} µs",
                        transform=y_transform, ha="right", va="top",
                        fontsize=6, color=color, alpha=0.6)

                clipped_mask  = latency_us > clip_at
                clipped_iters = iterations[clipped_mask]
                clipped_vals  = latency_us[clipped_mask]
                n_clipped     = int(clipped_mask.sum())

                ax.scatter(
                    clipped_iters,
                    np.full(n_clipped, clip_at),
                    marker="v", color=color,
                    s=28, zorder=6, alpha=0.85, linewidths=0,
                )

                if n_clipped <= 5:
                    for xi, vi in zip(clipped_iters, clipped_vals):
                        ax.annotate(
                            f"{vi:.0f} µs",
                            xy=(xi, clip_at),
                            xytext=(0, 5), textcoords="offset points",
                            ha="center", va="bottom",
                            fontsize=6.5, color=color,
                        )
                else:
                    ax.text(
                        0.008, 0.97 - i * 0.08,
                        f"{n_clipped} outliers clipped  (max = {max_val:.0f} µs)",
                        transform=ax.transAxes,
                        ha="left", va="top",
                        fontsize=7, color=color,
                    )

        if y_top > 0:
            ax.set_ylim(0, y_top)

        ax.set_xlabel("Iteration")
        ax.set_ylabel("Latency (µs)")
        ax.set_title(f"{prim}  ({nt} threads) — Latency Time Series")
        ax.grid(True, axis="y", linestyle="--", alpha=0.4)
        if multi:
            ax.legend(loc="upper left", fontsize=7, framealpha=0.7)

        _tight_layout_with_footer(fig, footer)
        out = os.path.join(outdir, f"{prim}_{nt}t_timeseries.png")
        fig.savefig(out)
        plt.close(fig)
        print(f"  Saved: {out}")


# ---------------------------------------------------------------------------
# Plot: log-scale histogram
# ---------------------------------------------------------------------------

def plot_log_histogram(runs, outdir, out_suffix=""):
    all_keys = set()
    for ctx, samples, _ in runs:
        for prim, nt_map in samples.items():
            for nt in nt_map:
                all_keys.add((prim, nt))

    footer = _run_footer(runs)

    for prim, nt in sorted(all_keys):
        active = [(ctx, s, summ) for ctx, s, summ in runs
                  if prim in s and nt in s[prim]]
        if not active:
            continue
        multi = len(active) > 1

        # X-axis: clip so the bulk of the distribution fills the axis.
        # Ensure p99.9 is visible by taking the larger of 5×p99 and 1.1×p99.9.
        clip_x = max(
            max(5.0  * float(np.percentile(s[prim][nt] / 1000.0, 99)),
                1.05 * float(np.percentile(s[prim][nt] / 1000.0, 99.9)))
            for _, s, _ in active
        )

        fig, ax = plt.subplots(figsize=(8, 5), dpi=150)

        n_clipped_total = 0
        for i, (ctx, samples, _) in enumerate(active):
            color     = PALETTE[i % len(PALETTE)]
            var_label = ctx["label"]
            lat_us    = samples[prim][nt] / 1000.0

            p50  = float(np.percentile(lat_us, 50))
            p99  = float(np.percentile(lat_us, 99))
            p999 = float(np.percentile(lat_us, 99.9))

            plot_data = np.clip(lat_us, 0, clip_x)
            n_clipped = int(np.sum(lat_us > clip_x))
            n_clipped_total += n_clipped

            ax.hist(plot_data, bins=120, color=color,
                    alpha=0.5 if multi else 0.72, edgecolor="none",
                    label=var_label if multi else None)

            if multi:
                ax.axvline(p50,  color=color, linestyle=":",   linewidth=1.2,
                           label=f"{var_label}  p50={p50:.2f}  p99={p99:.2f}  p99.9={p999:.2f} µs")
                ax.axvline(p99,  color=color, linestyle="--",  linewidth=1.5)
                ax.axvline(p999, color=color, linestyle="-.",  linewidth=1.0, alpha=0.8)
            else:
                vlines = [
                    (p50,  "#2EC4B6", f"p50 = {p50:.2f} µs"),
                    (p99,  "#FF006E", f"p99 = {p99:.2f} µs"),
                    (p999, "#FFBE0B", f"p99.9 = {p999:.2f} µs"),
                ]
                for val, c, lbl in vlines:
                    ax.axvline(val, color=c, linestyle="--", linewidth=1.5, label=lbl)
                    ax.text(val, 0.98, f" {lbl}",
                            transform=ax.get_xaxis_transform(),
                            va="top", rotation=90, fontsize=7, color=c)

        ax.set_yscale("log")
        ax.yaxis.set_major_formatter(ticker.LogFormatter(labelOnlyBase=False))
        ax.yaxis.set_minor_locator(ticker.LogLocator(subs="auto"))
        ax.grid(True, which="major", axis="y", linestyle="--", alpha=0.4)
        ax.grid(True, which="minor", axis="y", linestyle=":",  alpha=0.2)
        ax.set_ylim(bottom=0.8)

        clipped_note = (
            f"  [{n_clipped_total} outliers beyond {clip_x:.1f} µs hidden]"
            if n_clipped_total > 0 else ""
        )
        ax.set_xlabel(f"Latency (µs){clipped_note}")
        ax.set_ylabel("Count  [log scale]")
        ax.set_title(f"{prim}  ({nt} threads) — Latency Distribution (log y)")
        if multi:
            ax.legend(loc="upper right", fontsize=7.5, framealpha=0.85)

        _tight_layout_with_footer(fig, footer)
        out = os.path.join(outdir, f"{prim}_{nt}t_log_histogram{out_suffix}.png")
        fig.savefig(out)
        plt.close(fig)
        print(f"  Saved: {out}")


# ---------------------------------------------------------------------------
# Plot: violin — all primitives side by side
# ---------------------------------------------------------------------------

def plot_violin(runs, outdir, out_suffix=""):
    """One violin per primitive per variant, all on a single log-y axis.

    Spinning and sleeping primitives span different latency regimes, so log
    scale is essential for a meaningful side-by-side comparison.
    """
    all_nt = set()
    for _, samples, _ in runs:
        for prim, nt_map in samples.items():
            for nt in nt_map:
                all_nt.add(nt)

    footer = _run_footer(runs)

    for nt in sorted(all_nt):
        # Only include primitives that appear in at least one run.
        prims = [p for p in VIOLIN_PRIMITIVE_ORDER
                 if any(p in s and nt in s[p] for _, s, _ in runs)]
        if not prims:
            continue

        n_prims    = len(prims)
        n_variants = len(runs)
        multi      = n_variants > 1

        # Group spacing: each primitive occupies 1.0 unit on the x-axis;
        # multiple variants are spread symmetrically within that unit.
        group_gap    = 1.0
        violin_width = min(0.30, 0.70 / n_variants)
        variant_step = violin_width + 0.04

        fig, ax = plt.subplots(figsize=(max(9, 1.6 * n_prims), 6), dpi=150)

        legend_patches = []

        for vi, (ctx, samples, _) in enumerate(runs):
            color  = PALETTE[vi % len(PALETTE)]
            label  = ctx["label"]
            offset = (vi - (n_variants - 1) / 2.0) * variant_step

            positions = [i * group_gap + offset for i in range(n_prims)]
            dataset   = []
            valid_pos = []
            valid_prims = []

            for pi, prim in enumerate(prims):
                if prim not in samples or nt not in samples[prim]:
                    continue
                lat_us = samples[prim][nt] / 1000.0
                # Clip at 5×p99 so extreme outliers don't distort the KDE.
                p99 = float(np.percentile(lat_us, 99))
                lat_clipped = np.clip(lat_us, 1e-3, 5.0 * p99)
                dataset.append(lat_clipped)
                valid_pos.append(positions[pi])
                valid_prims.append(prim)

            if not dataset:
                continue

            parts = ax.violinplot(
                dataset, positions=valid_pos,
                widths=violin_width,
                showmeans=False, showmedians=False, showextrema=False,
            )
            for body in parts["bodies"]:
                body.set_facecolor(color)
                body.set_alpha(0.45 if multi else 0.60)
                body.set_edgecolor(color)
                body.set_linewidth(0.8)

            # Overlay p50 (circle) and p99 (tick) markers.
            for pos, prim in zip(valid_pos, valid_prims):
                lat_us = samples[prim][nt] / 1000.0
                p50 = float(np.percentile(lat_us, 50))
                p99 = float(np.percentile(lat_us, 99))
                ax.scatter([pos], [p50], s=35, color=color, zorder=6,
                           marker="o", edgecolors="white", linewidths=0.8)
                ax.hlines(p99, pos - violin_width * 0.4, pos + violin_width * 0.4,
                          colors=color, linewidths=1.8, zorder=6)

            if multi:
                legend_patches.append(Patch(facecolor=color, alpha=0.6, label=label))

        ax.set_yscale("log")
        ax.yaxis.set_major_formatter(ticker.LogFormatter(labelOnlyBase=False))
        ax.yaxis.set_minor_locator(ticker.LogLocator(subs="auto"))
        ax.grid(True, which="major", axis="y", linestyle="--", alpha=0.4)
        ax.grid(True, which="minor", axis="y", linestyle=":",  alpha=0.2)
        ax.set_axisbelow(True)

        group_centers = [i * group_gap for i in range(n_prims)]
        ax.set_xticks(group_centers)
        ax.set_xticklabels(
            [VIOLIN_PRIMITIVE_LABELS.get(p, p) for p in prims], fontsize=9)
        ax.set_xlim(-0.6, (n_prims - 1) * group_gap + 0.6)
        ax.set_ylabel("Latency (µs)  [log scale]")
        ax.set_title(f"Latency Distribution — All Primitives ({nt} threads)")

        # Legend: variant colours + marker explanation.
        marker_patches = [
            plt.Line2D([0], [0], marker="o", color="w", markerfacecolor="gray",
                       markersize=7, label="p50"),
            plt.Line2D([0], [0], color="gray", linewidth=2, label="p99"),
        ]
        all_handles = legend_patches + marker_patches
        if all_handles:
            ax.legend(handles=all_handles, loc="upper left", fontsize=8,
                      framealpha=0.85)

        _tight_layout_with_footer(fig, footer)
        out = os.path.join(outdir, f"violin_all_{nt}t{out_suffix}.png")
        fig.savefig(out)
        plt.close(fig)
        print(f"  Saved: {out}")


# ---------------------------------------------------------------------------
# Plot: load-condition bar chart — p50 / p99 / max per condition × sched policy
# ---------------------------------------------------------------------------

_LOAD_ORDER  = ["idle", "diff-cpu", "same-cpu"]
_SCHED_ORDER = ["sched-other", "sched-fifo"]   # non-RT first, then RT
_COLOR_NONRT = "#FF6B35"
_COLOR_RT    = "#3A86FF"

# (metric_key, short_label, alpha, hatch)
_LOAD_BAR_METRICS = [
    ("p50_us", "p50", 0.40, ""),
    ("p99_us", "p99", 0.88, ""),
    ("max_us", "max", 0.50, "///"),
]


def _run_sched_key(ctx):
    sp = ctx.get("variant", {}).get("sched_policy", "sched-other")
    return "sched-fifo" if sp.startswith("sched-fifo") else "sched-other"


def _run_load_cond(ctx):
    return ctx.get("variant", {}).get("load_condition", "idle")


def plot_load_bars(runs, outdir, out_suffix=""):
    """Per-primitive p50/p99/max bars across all load conditions × scheduling policy.

    X-axis: 6 condition slots — non-RT (idle, diff-cpu, same-cpu) | RT (idle, diff-cpu, same-cpu).
    Y-axis: log scale — handles the ~100× range between idle and same-cpu without RT.
    Three clustered bars per slot: p50 (light), p99 (solid), max (hatched).
    """
    # Build lookup: (sched_key, load_condition) -> {primitive -> summary_row}
    run_map = {}
    for ctx, _, summary_rows in runs:
        sk  = _run_sched_key(ctx)
        lc  = _run_load_cond(ctx)
        run_map[(sk, lc)] = {r["primitive"]: r for r in summary_rows}

    # Collect all (primitive, n_threads) combos present in any run.
    all_keys = set()
    for _, _, summary_rows in runs:
        for r in summary_rows:
            all_keys.add((r["primitive"], r["n_threads"]))

    if not all_keys:
        return

    footer = _run_footer(runs)

    # Slot positions: 0,1,2 = non-RT; 3.8,4.8,5.8 = RT (wider gap for visual separation).
    slot_positions = [0.0, 1.0, 2.0, 3.8, 4.8, 5.8]
    slots = [(sk, lc) for sk in _SCHED_ORDER for lc in _LOAD_ORDER]

    bar_w   = 0.20
    offsets = [-bar_w, 0.0, bar_w]   # p50, p99, max

    for prim, nt in sorted(all_keys):
        # Skip if no condition has data for this (prim, nt).
        if not any(run_map.get(k, {}).get(prim) for k in slots):
            continue

        fig, ax = plt.subplots(figsize=(11, 5), dpi=150)

        x_labels = []
        for (sk, lc), gpos in zip(slots, slot_positions):
            stats = run_map.get((sk, lc), {}).get(prim)
            color = _COLOR_RT if sk == "sched-fifo" else _COLOR_NONRT
            x_labels.append(lc)

            if stats is None:
                continue

            for (mk, mlabel, alpha, hatch), offset in zip(_LOAD_BAR_METRICS, offsets):
                val = stats.get(mk, 0.0)
                if val <= 0:
                    continue
                ax.bar(gpos + offset, val, width=bar_w,
                       color=color, alpha=alpha, hatch=hatch,
                       edgecolor=color, linewidth=0.5)

            # Annotate only p99 (the key metric) to keep the slide readable.
            p99_val = stats.get("p99_us", 0.0)
            if p99_val > 0:
                ax.text(gpos, p99_val * 1.25, f"{p99_val:.1f}",
                        ha="center", va="bottom", fontsize=6.5,
                        color=color, fontweight="bold")

        # Separator between non-RT and RT groups.
        sep_x = (slot_positions[2] + slot_positions[3]) / 2
        ax.axvline(sep_x, color="#666666", linestyle="--", linewidth=0.9, alpha=0.6)

        # Group header labels (placed via axis-fraction transform).
        mid_nonrt = (slot_positions[0] + slot_positions[2]) / 2
        mid_rt    = (slot_positions[3] + slot_positions[5]) / 2
        x_range   = slot_positions[-1] - slot_positions[0] + 1.0
        ax.text((mid_nonrt - slot_positions[0] + 0.5) / (x_range),
                1.02, "non-RT", transform=ax.transAxes,
                ha="center", va="bottom", fontsize=10,
                color=_COLOR_NONRT, fontweight="bold")
        ax.text((mid_rt - slot_positions[0] + 0.5) / (x_range),
                1.02, "RT · SCHED_FIFO", transform=ax.transAxes,
                ha="center", va="bottom", fontsize=10,
                color=_COLOR_RT, fontweight="bold")

        ax.set_yscale("log")
        ax.yaxis.set_major_formatter(ticker.LogFormatter(labelOnlyBase=False))
        ax.yaxis.set_minor_locator(ticker.LogLocator(subs="auto"))
        ax.grid(True, which="major", axis="y", linestyle="--", alpha=0.4)
        ax.grid(True, which="minor", axis="y", linestyle=":",  alpha=0.2)
        ax.set_axisbelow(True)
        ax.set_xlim(slot_positions[0] - 0.5, slot_positions[-1] + 0.5)
        ax.set_xticks(slot_positions)
        ax.set_xticklabels(x_labels, fontsize=9)
        ax.set_ylabel("Latency (µs)  [log scale]")
        ax.set_title(f"{prim}  ({nt} threads) — Load Condition vs Scheduling Policy")

        # Metric legend.
        legend_handles = [
            Patch(facecolor="gray", alpha=0.40, label="p50"),
            Patch(facecolor="gray", alpha=0.88, label="p99  (annotated)"),
            Patch(facecolor="gray", alpha=0.50, hatch="///",
                  edgecolor="gray", label="max"),
        ]
        ax.legend(handles=legend_handles, loc="upper left", fontsize=8,
                  framealpha=0.85)

        _tight_layout_with_footer(fig, footer)
        out = os.path.join(outdir, f"{prim}_{nt}t_load_bars{out_suffix}.png")
        fig.savefig(out, bbox_inches="tight")
        plt.close(fig)
        print(f"  Saved: {out}")


# ---------------------------------------------------------------------------
# Plot: summary bar chart (one subplot row per variant)
# ---------------------------------------------------------------------------

def plot_summary_bars(runs, outdir):
    all_keys = []
    seen = set()
    for _, _, summary_rows in runs:
        for r in summary_rows:
            k = (r["primitive"], r["n_threads"])
            if k not in seen:
                all_keys.append(k)
                seen.add(k)
    if not all_keys:
        return

    n_variants = len(runs)
    fig_w = max(6, 2.5 * len(all_keys))
    fig, axes = plt.subplots(n_variants, 1,
                             figsize=(fig_w, 4 * n_variants),
                             dpi=150, squeeze=False)

    BAR_SPECS = [("p50", "p50_us", -1), ("p95", "p95_us", 0), ("p99", "p99_us", +1)]
    w = 0.25

    for row_idx, (ctx, _, summary_rows) in enumerate(runs):
        ax    = axes[row_idx][0]
        color = PALETTE[row_idx % len(PALETTE)]
        alphas = [0.55, 0.78, 1.00]
        by_key = {(r["primitive"], r["n_threads"]): r for r in summary_rows}
        x      = np.arange(len(all_keys))
        labels = [f"{prim} ({nt}t)" for prim, nt in all_keys]

        for (lbl, key, pos), alpha in zip(BAR_SPECS, alphas):
            vals = np.array([by_key.get(k, {}).get(key, 0.0) for k in all_keys])
            bars = ax.bar(x + pos * w, vals, width=w,
                          color=color, alpha=alpha, label=lbl)
            for bar, h in zip(bars, vals):
                if h > 0:
                    ax.text(bar.get_x() + bar.get_width() / 2, h + 0.5,
                            f"{h:.1f}", ha="center", va="bottom", fontsize=6)

        ax.set_xticks(x)
        ax.set_xticklabels(labels, rotation=20, ha="right", fontsize=9)
        ax.set_ylabel("Latency (µs)")
        ax.set_title(f"Latency Summary — p50 / p95 / p99  [{ctx['label']}]")
        ax.legend(loc="upper left", fontsize=9)
        ax.yaxis.grid(True, linestyle="--", alpha=0.4)
        ax.set_axisbelow(True)

    footer = _platform_footer(runs[0][0])
    bottom = 0.06 if footer else 0.0
    fig.tight_layout(rect=[0, bottom, 1, 1])
    if footer:
        _add_footer(fig, footer)

    out = os.path.join(outdir, "summary_p50_p95_p99.png")
    fig.savefig(out)
    plt.close(fig)
    print(f"  Saved: {out}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    args = parse_args()
    os.makedirs(args.outdir, exist_ok=True)

    runs_raw = [load_run(d) for d in args.run]

    # Group by platform key → separate subdirectory per platform
    groups = {}
    for ctx, samples, summary in runs_raw:
        key = platform_key(ctx)
        groups.setdefault(key, []).append((ctx, samples, summary))

    suffix = args.out_suffix

    for key, group_runs in groups.items():
        subdir = os.path.join(args.outdir, platform_subdir(group_runs[0][0]))
        os.makedirs(subdir, exist_ok=True)
        print(f"\n--- Platform: {key[0]}/{key[1]} → {subdir} ---")

        plot_timeseries(group_runs, subdir)
        plot_log_histogram(group_runs, subdir, out_suffix=suffix)
        plot_violin(group_runs, subdir, out_suffix=suffix)
        plot_load_bars(group_runs, subdir, out_suffix=suffix)

        if any(summary for _, _, summary in group_runs):
            plot_summary_bars(group_runs, subdir)
        else:
            print("INFO: no summary.csv found in any run dir, skipping bar chart.")


if __name__ == "__main__":
    main()
