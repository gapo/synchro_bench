"""
plot_story.py — focused presentation-quality story charts for synchro_bench.

Each --run directory must contain summary.csv + runcontext.json.
story_futex_fastpath.png also requires samples_all.csv in the RT-idle run dir.

Produces 5 PNGs per platform group:
    story_rt_vs_nonrt.png       — p50 + p99 by primitive: RT-idle vs nRT-idle
                                  (sleeping primitives only)
    story_same_cpu_disaster.png — p99 by primitive: RT-same | nRT-idle | nRT-same (log)
                                  (sleeping primitives only)
    story_rt_shield.png         — p99 vs load condition: RT vs non-RT, line chart
                                  (sleeping primitives only)
    story_futex_fastpath.png    — futex latency histogram under RT+idle
    story_urcu_surprise.png     — userspace_rcu p99 + max across RT/non-RT conditions (log)

Usage:
    python3 tools/plot_story.py \\
        --run plots/x86_64-darkBaseArch/20260503-201449_rt_sched-fifo80_idle \\
        --run plots/x86_64-darkBaseArch/20260503-201449_rt_sched-fifo80_same-cpu \\
        --run plots/x86_64-darkBaseArch/20260503-201449_rt_sched-fifo80_diff-cpu \\
        --run plots/x86_64-darkBaseArch/20260503-195700_non-rt_sched-other_idle \\
        --run plots/x86_64-darkBaseArch/20260503-195700_non-rt_sched-other_same-cpu \\
        --run plots/x86_64-darkBaseArch/20260503-195700_non-rt_sched-other_diff-cpu \\
        --outdir plots/story_out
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
import numpy as np


PALETTE = ["#3A86FF", "#FF6B35", "#8AC926", "#FF006E", "#FFBE0B", "#9B5DE5"]

COLOR_RT   = "#3A86FF"   # blue  — RT + SCHED_FIFO
COLOR_NRT  = "#FF6B35"   # orange — non-RT idle baseline
COLOR_SAME = "#FF006E"   # red   — non-RT same-cpu (disaster)

# Sleeping primitives for charts 1-3 (urcu has a fundamentally different profile)
STORY_SLEEPING_PRIMS = ["condvar", "pthread_condvar", "eventfd", "posix_sem", "futex"]
STORY_SPINNING_PRIMS = ["busy_wait_atomic", "userspace_rcu"]

# Full order used by charts that explicitly cover all primitives
PRIMITIVE_ORDER = STORY_SLEEPING_PRIMS + STORY_SPINNING_PRIMS

PRIMITIVE_LABELS = {
    "condvar":           "condvar",
    "pthread_condvar":   "pthread\ncondvar",
    "eventfd":           "eventfd",
    "posix_sem":         "posix_sem",
    "futex":             "futex",
    "busy_wait_atomic":  "busy_wait\natomic",
    "userspace_rcu":     "userspace\nrcu",
}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args():
    p = argparse.ArgumentParser(
        description="Generate story charts from synchro_bench run directories.")
    p.add_argument("--run", action="append", required=True, metavar="DIR")
    p.add_argument("--outdir", default="plots/story_out")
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
    """Load 2-thread baseline from summary.csv.

    When a run contains multiple thread counts (2, 4, 8, 16), keep only the
    row with the minimum n_threads per primitive so all story charts that
    compare primitives at baseline always use 2t data.
    """
    if not os.path.exists(path):
        return {}
    rows = {}
    min_nt = {}
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            prim = row["primitive"]
            nt   = int(row["n_threads"])
            if prim not in min_nt or nt < min_nt[prim]:
                min_nt[prim] = nt
                rows[prim] = {
                    "p50_us":    float(row["p50_us"]),
                    "p95_us":    float(row["p95_us"]),
                    "p99_us":    float(row["p99_us"]),
                    "p999_us":   float(row["p999_us"]),
                    "max_us":    float(row["max_us"]),
                    "stddev_us": float(row["stddev_us"]),
                }
    return rows


def load_summary_mt(path):
    """Load summary.csv with multi-thread support.
    Returns { (primitive, n_threads): {metric: float} }"""
    if not os.path.exists(path):
        return {}
    rows = {}
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            prim = row["primitive"]
            nt   = int(row["n_threads"])
            rows[(prim, nt)] = {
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


def load_samples_primitive(run_dir, primitive):
    path = os.path.join(run_dir, "samples_all.csv")
    samples = []
    try:
        with open(path, newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row["primitive"] == primitive:
                    samples.append(int(row["latency_ns"]))
    except OSError as e:
        sys.exit(f"ERROR: cannot read {path}: {e}")
    return np.array(samples, dtype=np.int64)


# ---------------------------------------------------------------------------
# Grouping / classification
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


def classify_run(ctx):
    """Return (kernel_type, load_condition)."""
    v = ctx["variant"]
    return v.get("kernel_type", "non-rt"), v.get("load_condition", "idle")


def find_run(runs, kernel_type, load_condition):
    """Return (ctx, summary, run_dir) or None."""
    for ctx, summary, run_dir in runs:
        kt, lc = classify_run(ctx)
        if kt == kernel_type and lc == load_condition:
            return ctx, summary, run_dir
    return None


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _label_bars(ax, bars, vals, log_scale=False):
    for bar, v in zip(bars, vals):
        if v <= 0:
            continue
        if v >= 1000:
            text = f"{v/1000:.0f}k"
        elif v >= 10:
            text = f"{v:.0f}"
        elif v >= 1:
            text = f"{v:.1f}"
        else:
            text = f"{v:.2f}"
        y = bar.get_height() * (1.15 if log_scale else 1.03)
        ax.text(bar.get_x() + bar.get_width() / 2, y, text,
                ha="center", va="bottom", fontsize=6.5, color="#333333")


# ---------------------------------------------------------------------------
# Chart 1 — story_rt_vs_nonrt.png
# Sleeping primitives only — urcu's RT degradation would break the narrative.
# ---------------------------------------------------------------------------

def plot_rt_vs_nonrt(runs, outdir, footer):
    rt  = find_run(runs, "rt",     "idle")
    nrt = find_run(runs, "non-rt", "idle")
    if not rt or not nrt:
        print("INFO: story_rt_vs_nonrt needs RT-idle + non-RT-idle; skipping.")
        return

    prims  = [p for p in STORY_SLEEPING_PRIMS if p in rt[1] or p in nrt[1]]
    labels = [PRIMITIVE_LABELS.get(p, p) for p in prims]
    n      = len(prims)

    group_gap = 1.8
    x_p50 = np.arange(n, dtype=float)
    x_p99 = x_p50 + n + group_gap
    w = 0.38

    def vals(summary, metric):
        return np.array([summary.get(p, {}).get(metric, 0.0) for p in prims])

    rt_p50  = vals(rt[1],  "p50_us")
    nrt_p50 = vals(nrt[1], "p50_us")
    rt_p99  = vals(rt[1],  "p99_us")
    nrt_p99 = vals(nrt[1], "p99_us")

    fig, ax = plt.subplots(figsize=(13, 5), dpi=150)

    b_rt_p50  = ax.bar(x_p50 - w/2, rt_p50,  width=w, color=COLOR_RT,  alpha=0.9,
                       label="RT kernel + SCHED_FIFO:80 (idle)")
    b_nrt_p50 = ax.bar(x_p50 + w/2, nrt_p50, width=w, color=COLOR_NRT, alpha=0.9,
                       label="Standard kernel SCHED_OTHER (idle)")
    b_rt_p99  = ax.bar(x_p99 - w/2, rt_p99,  width=w, color=COLOR_RT,  alpha=0.9)
    b_nrt_p99 = ax.bar(x_p99 + w/2, nrt_p99, width=w, color=COLOR_NRT, alpha=0.9)

    for bars, vals_ in [(b_rt_p50, rt_p50), (b_nrt_p50, nrt_p50),
                        (b_rt_p99, rt_p99),  (b_nrt_p99, nrt_p99)]:
        _label_bars(ax, bars, vals_)

    # Annotate futex if it shows a fast-path signal (mean << p50)
    if "futex" in prims:
        fi = prims.index("futex")
        rt_summary = rt[1].get("futex", {})
        rt_min = rt_summary.get("p50_us", 999)
        if rt_min < 0.5:
            bar = b_rt_p50[fi]
            ax.annotate(
                f"{rt_min*1000:.0f} ns fast path",
                xy=(bar.get_x() + bar.get_width() / 2, rt_min + 0.05),
                xytext=(bar.get_x() - 1.2, 2.8),
                fontsize=8, color=COLOR_RT, fontweight="bold",
                arrowprops=dict(arrowstyle="->", color=COLOR_RT, lw=1.3),
            )

    all_x    = np.concatenate([x_p50, x_p99])
    all_lbl  = labels + labels
    ax.set_xticks(all_x)
    ax.set_xticklabels(all_lbl, fontsize=8.5)

    for gx, gtitle in [(np.mean(x_p50), "p50  (median)"), (np.mean(x_p99), "p99")]:
        ax.text(gx, -0.085, gtitle,
                transform=ax.get_xaxis_transform(),
                ha="center", va="top", fontsize=10, fontweight="bold",
                color="#333333", clip_on=False)

    y_max = max(nrt_p99.max(), rt_p99.max())
    ax.set_ylim(0, y_max * 1.30)
    ax.set_ylabel("Latency (µs)")
    ax.set_title("RT + SCHED_FIFO:80 vs Standard Kernel — 2 threads, idle, 1M iterations\n"
                 "(userspace_rcu excluded — see story_urcu_surprise.png)")
    ax.legend(loc="upper left", fontsize=9, framealpha=0.9)
    ax.yaxis.grid(True, linestyle="--", alpha=0.4)
    ax.set_axisbelow(True)

    fig.tight_layout(rect=[0, 0.10, 1, 1])
    _add_footer(fig, footer)
    out = os.path.join(outdir, "story_rt_vs_nonrt.png")
    fig.savefig(out)
    plt.close(fig)
    print(f"  Saved: {out}")


# ---------------------------------------------------------------------------
# Chart 2 — story_same_cpu_disaster.png
# Sleeping primitives only — urcu doesn't suffer the scheduler-timeslice wall.
# ---------------------------------------------------------------------------

def plot_same_cpu_disaster(runs, outdir, footer):
    rt_same  = find_run(runs, "rt",     "same-cpu")
    nrt_idle = find_run(runs, "non-rt", "idle")
    nrt_same = find_run(runs, "non-rt", "same-cpu")

    missing = [nm for nm, r in [("RT same-cpu", rt_same),
                                 ("non-RT idle", nrt_idle),
                                 ("non-RT same-cpu", nrt_same)] if r is None]
    if missing:
        print(f"INFO: story_same_cpu_disaster needs {missing}; skipping.")
        return

    prims  = [p for p in STORY_SLEEPING_PRIMS if p in nrt_same[1]]
    labels = [PRIMITIVE_LABELS.get(p, p) for p in prims]
    n      = len(prims)
    x      = np.arange(n, dtype=float)
    w      = 0.26

    def g(summary):
        return np.array([summary.get(p, {}).get("p99_us", 0.0) for p in prims])

    v_rt   = g(rt_same[1])
    v_nrti = g(nrt_idle[1])
    v_nrts = g(nrt_same[1])

    fig, ax = plt.subplots(figsize=(12, 5), dpi=150)

    b1 = ax.bar(x - w,  v_rt,   width=w, color=COLOR_RT,   alpha=0.9,
                label="RT + SCHED_FIFO:80 · same-cpu load")
    b2 = ax.bar(x,      v_nrti, width=w, color=COLOR_NRT,  alpha=0.9,
                label="non-RT · idle (no load)")
    b3 = ax.bar(x + w,  v_nrts, width=w, color=COLOR_SAME, alpha=0.9,
                label="non-RT · same-cpu load  ←  disaster")

    for bars, vals_ in [(b1, v_rt), (b2, v_nrti), (b3, v_nrts)]:
        _label_bars(ax, bars, vals_, log_scale=True)

    ax.axhline(10, color="#888888", linestyle="--", linewidth=1.0, alpha=0.7)
    ax.text(n - 0.4, 13, "10 µs reference", ha="right", fontsize=7.5, color="#666")

    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=9)
    ax.set_yscale("log")
    ax.yaxis.set_major_formatter(ticker.FuncFormatter(lambda v, _: f"{v:g}"))
    ax.set_ylabel("p99 Latency (µs) — log scale")
    ax.set_title("Same-CPU Load: p99 Latency — RT shields, non-RT collapses\n"
                 "(sleeping primitives; userspace_rcu immune to scheduler-timeslice wall — see story_urcu_surprise.png)")
    ax.legend(loc="upper left", fontsize=9, framealpha=0.9)
    ax.yaxis.grid(True, which="both", linestyle="--", alpha=0.4)
    ax.set_axisbelow(True)

    fig.tight_layout(rect=[0, 0.06, 1, 1])
    _add_footer(fig, footer)
    out = os.path.join(outdir, "story_same_cpu_disaster.png")
    fig.savefig(out)
    plt.close(fig)
    print(f"  Saved: {out}")


# ---------------------------------------------------------------------------
# Chart 3 — story_rt_shield.png
# Sleeping primitives only — urcu's RT line rises rather than flattening.
# ---------------------------------------------------------------------------

def plot_rt_shield(runs, outdir, footer):
    """Grouped bar chart: load condition on x-axis, RT vs non-RT bars side by side.
    Uses median p99 across all sleeping primitives so the chart shows the
    kernel/scheduler effect rather than primitive differences."""
    cond_order  = ["idle", "diff-cpu", "same-cpu"]
    cond_labels = ["idle\n(no load)", "diff-cpu\n(load, other CPUs)", "same-cpu\n(load, same CPUs)"]

    needed = [("rt", lc) for lc in cond_order] + [("non-rt", lc) for lc in cond_order]
    found  = {(kt, lc): find_run(runs, kt, lc) for kt, lc in needed}
    missing = [(kt, lc) for (kt, lc), r in found.items() if r is None]
    if missing:
        print(f"INFO: story_rt_shield needs {missing}; skipping.")
        return

    def median_p99(summary):
        vals = [summary.get(p, {}).get("p99_us", 0.0)
                for p in STORY_SLEEPING_PRIMS if p in summary]
        return float(np.median(vals)) if vals else 0.0

    rt_vals  = [median_p99(found[("rt",     lc)][1]) for lc in cond_order]
    nrt_vals = [median_p99(found[("non-rt", lc)][1]) for lc in cond_order]

    n = len(cond_order)
    x = np.arange(n, dtype=float)
    w = 0.35

    fig, ax = plt.subplots(figsize=(10, 5.5), dpi=150)

    # RT bars — all blue
    b_rt = ax.bar(x - w / 2, rt_vals, width=w, color=COLOR_RT, alpha=0.9,
                  label="RT kernel + SCHED_FIFO:80")
    _label_bars(ax, b_rt, rt_vals, log_scale=True)

    # non-RT bars — orange for idle/diff-cpu, disaster red for same-cpu
    nrt_colors = [COLOR_NRT, COLOR_NRT, COLOR_SAME]
    for i, (xi, v, c) in enumerate(zip(x + w / 2, nrt_vals, nrt_colors)):
        lbl = ("Standard kernel (SCHED_OTHER)" if i == 0
               else ("non-RT · same-cpu ← disaster" if c == COLOR_SAME else None))
        b = ax.bar(xi, v, width=w, color=c, alpha=0.9, label=lbl)
        _label_bars(ax, b, [v], log_scale=True)

    ax.set_yscale("log")
    ax.yaxis.set_major_formatter(ticker.FuncFormatter(lambda v, _: f"{v:g}"))
    ax.set_ylabel("p99 Latency (µs) — log scale")
    ax.set_xticks(x)
    ax.set_xticklabels(cond_labels, fontsize=10)
    ax.set_title(
        "RT Isolates You from the Scheduler\n"
        "Median p99 across sleeping primitives (condvar, pthread_condvar, eventfd, posix_sem, futex)"
        " — 2 threads, 1 M iterations",
        fontsize=10,
    )
    ax.legend(loc="upper left", fontsize=9, framealpha=0.9)
    ax.yaxis.grid(True, which="both", linestyle="--", alpha=0.4)
    ax.set_axisbelow(True)

    fig.tight_layout(rect=[0, 0.06, 1, 1])
    _add_footer(fig, footer)
    out = os.path.join(outdir, "story_rt_shield.png")
    fig.savefig(out)
    plt.close(fig)
    print(f"  Saved: {out}")


# ---------------------------------------------------------------------------
# Chart 4 — story_futex_fastpath.png
# ---------------------------------------------------------------------------

def plot_futex_fastpath(runs, outdir, footer):
    rt_run = find_run(runs, "rt", "idle")
    if rt_run is None:
        print("INFO: story_futex_fastpath needs RT-idle run; skipping.")
        return

    run_dir = rt_run[2]
    print(f"  Loading futex samples from {run_dir} ...")
    raw_ns = load_samples_primitive(run_dir, "futex")
    if len(raw_ns) == 0:
        print("INFO: no futex samples found; skipping.")
        return

    lat_us   = raw_ns / 1000.0
    p50      = float(np.percentile(lat_us, 50))
    p99      = float(np.percentile(lat_us, 99))
    lat_min  = float(np.min(lat_us))
    clip_at  = 15.0
    plot_dat = lat_us[lat_us <= clip_at]
    n_clip   = int(np.sum(lat_us > clip_at))

    fig, ax = plt.subplots(figsize=(9, 5), dpi=150)

    counts, _, _ = ax.hist(plot_dat, bins=250, color=COLOR_RT, alpha=0.82, edgecolor="none")
    peak_height  = float(counts.max())

    ax.axvline(p50, color="#FF9F1C", linestyle="--", linewidth=1.8,
               label=f"p50 = {p50:.3f} µs")
    ax.axvline(p99, color="#FF006E", linestyle="--", linewidth=1.8,
               label=f"p99 = {p99:.2f} µs")

    # Annotate the fast-path peak near 0 (always — show actual min even if rare)
    near_zero = float(np.sum(lat_us < 0.5)) / len(lat_us) * 100
    ax.annotate(
        f"Fast path exists: min = {lat_min*1000:.0f} ns\n"
        f"({near_zero:.1f}% of samples < 500 ns)",
        xy=(lat_min + 0.05, peak_height * 0.5),
        xytext=(3.5, peak_height * 0.82),
        fontsize=8, color="#1a3d6e", fontweight="bold",
        arrowprops=dict(arrowstyle="->", color="#1a3d6e", lw=1.3),
    )

    # Annotate the main kernel-path hump
    ax.annotate(
        f"Kernel path dominates\n(p50 = {p50:.2f} µs)",
        xy=(p50, peak_height * 0.5),
        xytext=(6.5, peak_height * 0.50),
        fontsize=8, color="#1a3d6e",
        arrowprops=dict(arrowstyle="->", color="#1a3d6e", lw=1.3),
    )

    xlabel = (f"Latency (µs)  [clipped at {clip_at:.0f} µs — {n_clip} outliers hidden]"
              if n_clip else "Latency (µs)")
    ax.set_xlabel(xlabel)
    ax.set_ylabel("Sample count")
    ax.set_xlim(0, clip_at)
    ax.set_title("futex — RT kernel + SCHED_FIFO:80 + idle  (2 threads, 1M iterations)")
    ax.legend(loc="upper right", fontsize=9)
    ax.yaxis.grid(True, linestyle="--", alpha=0.4)
    ax.set_axisbelow(True)

    fig.tight_layout(rect=[0, 0.06, 1, 1])
    _add_footer(fig, footer)
    out = os.path.join(outdir, "story_futex_fastpath.png")
    fig.savefig(out)
    plt.close(fig)
    print(f"  Saved: {out}")


# ---------------------------------------------------------------------------
# Chart 5 — story_urcu_surprise.png
#
# userspace_rcu inverts the RT narrative:
#   • non-RT: p99 ≈ 130 ns — fastest primitive by 20×
#   • RT: p99 = 2.6–3.2 µs + max = 36,000–48,000 µs (grace-period stall)
#
# Two metric groups (p99, max) × all available conditions, log scale.
# ---------------------------------------------------------------------------

def plot_urcu_surprise(runs, outdir, footer):
    PRIM = "userspace_rcu"

    cond_specs = [
        ("non-rt", "idle",     "non-RT\nidle",     COLOR_NRT,  0.9),
        ("non-rt", "diff-cpu", "non-RT\ndiff-cpu", "#FFBE0B",  0.85),
        ("non-rt", "same-cpu", "non-RT\nsame-cpu", "#8AC926",  0.85),
        ("rt",     "idle",     "RT\nidle",          COLOR_RT,   0.9),
        ("rt",     "diff-cpu", "RT\ndiff-cpu",      "#9B5DE5",  0.85),
        ("rt",     "same-cpu", "RT\nsame-cpu",      COLOR_SAME, 0.9),
    ]

    available = []
    for kt, lc, label, color, alpha in cond_specs:
        r = find_run(runs, kt, lc)
        if r and PRIM in r[1]:
            available.append((label, color, alpha, r[1][PRIM]))

    if not available:
        print(f"INFO: story_urcu_surprise: no userspace_rcu data found; skipping.")
        return

    labels = [a[0] for a in available]
    colors = [a[1] for a in available]
    alphas = [a[2] for a in available]
    p99s   = np.array([a[3]["p99_us"]  for a in available])
    maxs   = np.array([a[3]["max_us"]  for a in available])

    n         = len(available)
    group_gap = 1.5
    x_p99 = np.arange(n, dtype=float)
    x_max = x_p99 + n + group_gap
    w = 0.65

    fig, ax = plt.subplots(figsize=(13, 5.5), dpi=150)

    for i, (xg, metric_vals, grp) in enumerate([(x_p99, p99s, "p99"), (x_max, maxs, "max")]):
        for j, (xv, v, color, alpha) in enumerate(zip(xg, metric_vals, colors, alphas)):
            bar = ax.bar(xv, v, width=w, color=color, alpha=alpha,
                         label=(labels[j] if i == 0 else None))
            _label_bars(ax, bar, [v], log_scale=True)

    # Horizontal reference lines
    ax.axhline(0.13,   color="#888", linestyle=":",  linewidth=1.0, alpha=0.8)
    ax.axhline(3.0,    color="#888", linestyle="--", linewidth=1.0, alpha=0.7)
    ax.axhline(10_000, color="#c00", linestyle="--", linewidth=1.2, alpha=0.8)

    ax.text(x_p99[-1] + w * 0.6, 0.17,      "non-RT p99 floor ≈ 0.13 µs",
            fontsize=7, color="#555")
    ax.text(x_p99[-1] + w * 0.6, 4.0,       "RT p99 ceiling ≈ 3 µs",
            fontsize=7, color="#555")
    ax.text(x_max[-1] + w * 0.6, 13_000,    "10 ms — grace-period stall zone",
            fontsize=7, color="#c00")

    # Callout on the largest max bar
    worst_j = int(np.argmax(maxs))
    worst_bar_x = x_max[worst_j]
    ax.annotate(
        f"SCHED_FIFO spinner\nmonopolizes CPU\n→ {maxs[worst_j]/1000:.0f} ms outlier",
        xy=(worst_bar_x, maxs[worst_j]),
        xytext=(worst_bar_x - 2.2, maxs[worst_j] * 0.25),
        fontsize=8, color="#880000", fontweight="bold",
        arrowprops=dict(arrowstyle="->", color="#880000", lw=1.4),
    )

    ax.set_yscale("log")
    ax.yaxis.set_major_formatter(ticker.FuncFormatter(
        lambda v, _: f"{v/1000:.0f}k µs" if v >= 1000 else f"{v:g} µs"))

    all_x   = np.concatenate([x_p99, x_max])
    all_lbl = labels + labels
    ax.set_xticks(all_x)
    ax.set_xticklabels(all_lbl, fontsize=8)

    for gx, gtitle in [(np.mean(x_p99), "p99"), (np.mean(x_max), "max (worst case)")]:
        ax.text(gx, -0.08, gtitle,
                transform=ax.get_xaxis_transform(),
                ha="center", va="top", fontsize=10, fontweight="bold",
                color="#333333", clip_on=False)

    ax.set_ylabel("Latency (log scale)")
    ax.set_title(
        "userspace_rcu — spinning ≠ RT-safe\n"
        "Fastest at idle (never enters kernel) · Rare extreme outlier under SCHED_FIFO:80 (CPU monopoly)"
    )
    ax.legend(loc="upper left", fontsize=8.5, framealpha=0.9, ncol=2)
    ax.yaxis.grid(True, which="both", linestyle="--", alpha=0.35)
    ax.set_axisbelow(True)

    fig.tight_layout(rect=[0, 0.10, 1, 1])
    _add_footer(fig, footer)
    out = os.path.join(outdir, "story_urcu_surprise.png")
    fig.savefig(out)
    plt.close(fig)
    print(f"  Saved: {out}")


# ---------------------------------------------------------------------------
# Chart 6 — story_scalability.png
# Side-by-side: non-RT idle (left) vs RT idle (right).
# p99 vs thread count (2→4→8→16) for all sleeping primitives.
# ---------------------------------------------------------------------------

def plot_scalability_story(runs, outdir, footer):
    """Single-platform scalability chart — used as fallback when only one arch is present."""
    rt_run  = find_run(runs, "rt",     "idle")
    nrt_run = find_run(runs, "non-rt", "idle")
    if not rt_run or not nrt_run:
        print("INFO: plot_scalability_story needs RT-idle + non-RT-idle; skipping.")
        return

    rt_mt  = load_summary_mt(os.path.join(rt_run[2],  "summary.csv"))
    nrt_mt = load_summary_mt(os.path.join(nrt_run[2], "summary.csv"))

    thread_counts = [2, 4, 8, 16]
    prims  = STORY_SLEEPING_PRIMS
    colors = PALETTE[:len(prims)]

    rt_counts  = sorted({nt for (p, nt) in rt_mt  if p in prims})
    nrt_counts = sorted({nt for (p, nt) in nrt_mt if p in prims})
    usable = sorted(set(rt_counts) & set(nrt_counts) & set(thread_counts))
    if len(usable) < 3:
        print("INFO: plot_scalability_story: insufficient multi-thread data; skipping.")
        return

    _draw_scalability_panels(
        panels=[
            ("Standard kernel — SCHED_OTHER", nrt_mt),
            ("RT kernel — SCHED_FIFO:80",     rt_mt),
        ],
        arm64_panels=None,
        prims=prims, colors=colors, usable=usable,
        outdir=outdir, footer=footer,
    )


def _draw_scalability_panels(panels, arm64_panels, prims, colors, usable, outdir, footer):
    """Shared rendering for scalability charts.

    panels      : [(title, mt_data), ...] for the primary arch (solid lines)
    arm64_panels: [(title, mt_data), ...] matched to panels, or None
    usable      : sorted list of thread counts for primary arch x-axis
    """
    from matplotlib.lines import Line2D

    fig, axes = plt.subplots(1, len(panels), figsize=(13, 5.5), dpi=150,
                             sharey=True, gridspec_kw={"wspace": 0.06})
    if len(panels) == 1:
        axes = [axes]

    for ai, (ax, (title, mt_data)) in enumerate(zip(axes, panels)):
        arm64_mt = arm64_panels[ai][1] if arm64_panels else None

        for ci, prim in enumerate(prims):
            color = colors[ci]
            lbl   = PRIMITIVE_LABELS.get(prim, prim).replace("\n", " ")

            # Primary arch — solid lines, all usable thread counts
            pts = [(nt, mt_data[(prim, nt)]["p99_us"])
                   for nt in usable if (prim, nt) in mt_data]
            if len(pts) >= 2:
                xs, ys = zip(*pts)
                ax.plot(xs, ys, marker="o", linewidth=2.2, markersize=6,
                        color=color, linestyle="-", label=lbl)

            # Secondary arch — dashed lines, may stop at fewer thread counts
            if arm64_mt:
                arm64_counts = sorted({nt for (p, nt) in arm64_mt if p == prim})
                pts2 = [(nt, arm64_mt[(prim, nt)]["p99_us"])
                        for nt in arm64_counts if (prim, nt) in arm64_mt]
                if len(pts2) >= 2:
                    xs2, ys2 = zip(*pts2)
                    ax.plot(xs2, ys2, marker="s", linewidth=1.5, markersize=5,
                            color=color, linestyle="--", alpha=0.75)

        ax.set_title(title, fontsize=11, fontweight="bold", pad=8)
        ax.set_xlabel("Thread count  (1 signaler + N−1 waiters)", fontsize=9)
        ax.set_yscale("log")
        ax.yaxis.set_major_formatter(ticker.FuncFormatter(lambda v, _: f"{v:g}"))

        # Show all thread counts that appear in either arch on x-axis
        arm64_counts = {nt for (p, nt) in arm64_mt if p in prims} if arm64_mt else set()
        shown = sorted(set(usable) | arm64_counts)
        ax.set_xticks(shown)
        ax.set_xticklabels([str(n) for n in shown])
        ax.yaxis.grid(True, which="both", linestyle="--", alpha=0.4)
        ax.xaxis.grid(True, linestyle=":", alpha=0.3)
        ax.set_axisbelow(True)

        prim_legend = ax.legend(loc="upper left", fontsize=8.5, framealpha=0.9)
        ax.add_artist(prim_legend)

        if arm64_mt and ai == 0:
            arch_handles = [
                Line2D([0], [0], color="grey", linewidth=2.2, linestyle="-",
                       marker="o", markersize=5, label="x86_64 (2→16t)"),
                Line2D([0], [0], color="grey", linewidth=1.5, linestyle="--",
                       marker="s", markersize=4, alpha=0.75, label="arm64 (2→4t)"),
            ]
            ax.legend(handles=arch_handles, loc="lower right", fontsize=8,
                      framealpha=0.9)

    axes[0].set_ylabel("p99 Latency (µs) — log scale", fontsize=10)
    axes[-1].tick_params(axis="y", labelleft=False)

    fig.suptitle(
        "Multi-waiter Latency — p99 vs Thread Count · idle · 1 M samples per count",
        fontsize=12,
    )
    fig.subplots_adjust(left=0.09, right=0.97, top=0.88, bottom=0.18, wspace=0.06)
    _add_footer(fig, footer)
    out = os.path.join(outdir, "story_scalability.png")
    fig.savefig(out)
    plt.close(fig)
    print(f"  Saved: {out}")


# ---------------------------------------------------------------------------
# Cross-architecture charts (generated when ≥ 2 platforms are present)
# ---------------------------------------------------------------------------

ARCH_COLORS = {
    "x86_64":  "#3A86FF",
    "aarch64": "#FF6B35",
}
ARCH_LABELS = {
    "x86_64":  "x86_64 · AMD Ryzen 7 3700X (16t · 3600 MHz)",
    "aarch64": "arm64 · Cortex-A72 (4t · 1500 MHz)",
}


_CROSSARCH_BARS = [
    # (arch,     kernel_type, color,     label,        alpha)
    ("x86_64",  "non-rt",   "#88b4ff", "x86_64  nRT", 0.92),
    ("x86_64",  "rt",       "#1a5cb8", "x86_64  RT",  0.92),
    ("aarch64", "non-rt",   "#ffb380", "arm64   nRT",  0.92),
    ("aarch64", "rt",       "#cc3300", "arm64   RT",   0.92),
]
_CROSSARCH_COND_ORDER  = ["idle", "diff-cpu", "same-cpu"]
_CROSSARCH_COND_LABELS = ["idle\n(no load)", "diff-cpu\n(other CPUs)", "same-cpu\n(same CPUs)"]


def plot_crossarch_load_per_primitive(groups, outdir):
    """Condition-grouped load chart per sleeping primitive across both architectures.

    3 groups (idle | diff-cpu | same-cpu), 4 bars each:
    x86_64 nRT | x86_64 RT | arm64 nRT | arm64 RT
    """
    # Build lookup: (arch, kernel_type, load_condition) -> {primitive: metrics}
    data = {}
    for key, group in groups.items():
        arch = key[0]
        for ctx, summary, run_dir in group:
            kt = ctx["variant"].get("kernel_type", "non-rt")
            lc = ctx["variant"].get("load_condition", "idle")
            data[(arch, kt, lc)] = summary

    n_groups = len(_CROSSARCH_COND_ORDER)
    n_bars   = len(_CROSSARCH_BARS)
    w        = 0.17
    gap      = 0.04
    x        = np.arange(n_groups, dtype=float)
    # Centre the 4 bars symmetrically around each group position.
    offsets  = np.array([(-1.5 + i) * (w + gap) for i in range(n_bars)])

    for prim in STORY_SLEEPING_PRIMS:
        fig, ax = plt.subplots(figsize=(11, 5.5), dpi=150)

        for bi, (arch, kt, color, label, alpha) in enumerate(_CROSSARCH_BARS):
            for gi, lc in enumerate(_CROSSARCH_COND_ORDER):
                v = data.get((arch, kt, lc), {}).get(prim, {}).get("p99_us", 0.0)
                if v <= 0:
                    continue
                b = ax.bar(x[gi] + offsets[bi], v, width=w, color=color, alpha=alpha,
                           label=label if gi == 0 else None)
                _label_bars(ax, b, [v], log_scale=True)

        ax.set_xticks(x)
        ax.set_xticklabels(_CROSSARCH_COND_LABELS, fontsize=10)
        ax.set_yscale("log")
        ax.yaxis.set_major_formatter(ticker.FuncFormatter(lambda v, _: f"{v:g}"))
        ax.set_ylabel("p99 Latency (µs) — log scale")
        ax.set_title(
            f"`{prim}` — p99 Under Load · x86_64 vs arm64 · 2 threads · 1 M samples",
            fontsize=11,
        )
        ax.legend(fontsize=9, framealpha=0.9, ncol=2, loc="upper left")
        ax.yaxis.grid(True, which="both", linestyle="--", alpha=0.4)
        ax.set_axisbelow(True)

        fig.tight_layout(rect=[0, 0.06, 1, 1])
        _add_footer(fig, "x86_64: AMD Ryzen 7 3700X · 16 cores · 3600 MHz  |  arm64: Cortex-A72 · 4 cores · 1500 MHz")
        out = os.path.join(outdir, f"crossarch_load_{prim}_2t.png")
        fig.savefig(out)
        plt.close(fig)
        print(f"  Saved: {out}")


def plot_crossarch_scalability(groups, outdir):
    """Scalability chart with arm64 dashed overlay when both platforms present."""
    thread_counts = [2, 4, 8, 16]
    prims  = STORY_SLEEPING_PRIMS
    colors = PALETTE[:len(prims)]

    # Find x86_64 (primary — solid lines)
    x86_group = groups.get(("x86_64", "darkBaseArch")) or next(
        (g for k, g in groups.items() if k[0] == "x86_64"), None)
    if not x86_group:
        print("INFO: plot_crossarch_scalability: no x86_64 group; skipping.")
        return

    x86_rt  = find_run(x86_group, "rt",     "idle")
    x86_nrt = find_run(x86_group, "non-rt", "idle")
    if not x86_rt or not x86_nrt:
        print("INFO: plot_crossarch_scalability: x86_64 RT+nRT idle needed; skipping.")
        return

    x86_rt_mt  = load_summary_mt(os.path.join(x86_rt[2],  "summary.csv"))
    x86_nrt_mt = load_summary_mt(os.path.join(x86_nrt[2], "summary.csv"))

    rt_counts  = sorted({nt for (p, nt) in x86_rt_mt  if p in prims})
    nrt_counts = sorted({nt for (p, nt) in x86_nrt_mt if p in prims})
    usable = sorted(set(rt_counts) & set(nrt_counts) & set(thread_counts))
    if len(usable) < 3:
        print("INFO: plot_crossarch_scalability: insufficient x86_64 multi-thread data; skipping.")
        return

    # Find arm64 (secondary — dashed overlay, optional)
    arm64_group = next(
        (g for k, g in groups.items() if k[0] == "aarch64"), None)
    arm64_panels = None
    if arm64_group:
        a64_nrt = find_run(arm64_group, "non-rt", "idle")
        a64_rt  = find_run(arm64_group, "rt",     "idle")
        if a64_nrt and a64_rt:
            arm64_panels = [
                ("nrt", load_summary_mt(os.path.join(a64_nrt[2], "summary.csv"))),
                ("rt",  load_summary_mt(os.path.join(a64_rt[2],  "summary.csv"))),
            ]

    footer = "x86_64: AMD Ryzen 7 3700X · 16 cores · 3600 MHz  |  arm64: Cortex-A72 · 4 cores · 1500 MHz"

    _draw_scalability_panels(
        panels=[
            ("Standard kernel — SCHED_OTHER", x86_nrt_mt),
            ("RT kernel — SCHED_FIFO:80",     x86_rt_mt),
        ],
        arm64_panels=arm64_panels,
        prims=prims, colors=colors, usable=usable,
        outdir=outdir, footer=footer,
    )


def plot_cross_arch_idle(groups, outdir):
    """Per-primitive idle p99: one bar per arch, side by side."""
    arch_data = {}
    for key, group in groups.items():
        r = find_run(group, "non-rt", "idle")
        if r:
            arch_data[key[0]] = r[1]

    if len(arch_data) < 2:
        print("INFO: plot_cross_arch_idle: need ≥2 platforms with non-RT idle data; skipping.")
        return

    prims  = STORY_SLEEPING_PRIMS
    labels = [PRIMITIVE_LABELS.get(p, p).replace("\n", " ") for p in prims]
    archs  = sorted(arch_data.keys())
    n      = len(prims)
    w      = 0.35
    x      = np.arange(n, dtype=float)

    fig, ax = plt.subplots(figsize=(12, 5), dpi=150)

    for ai, arch in enumerate(archs):
        offset = (ai - 0.5) * w
        vals   = [arch_data[arch].get(p, {}).get("p99_us", 0.0) for p in prims]
        bars   = ax.bar(x + offset, vals, width=w, alpha=0.9,
                        color=ARCH_COLORS.get(arch, PALETTE[ai]),
                        label=ARCH_LABELS.get(arch, arch))
        _label_bars(ax, bars, vals)

    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=9)
    ax.set_ylabel("p99 Latency (µs)")
    ax.set_ylim(bottom=0)
    ax.set_title("Idle Baseline — p99 per Primitive · non-RT · SCHED_OTHER · 2 threads · 1 M samples",
                 fontsize=11)
    ax.legend(fontsize=9, framealpha=0.9)
    ax.yaxis.grid(True, linestyle="--", alpha=0.4)
    ax.set_axisbelow(True)

    fig.tight_layout(rect=[0, 0.04, 1, 1])
    out = os.path.join(outdir, "story_cross_arch_idle.png")
    fig.savefig(out)
    plt.close(fig)
    print(f"  Saved: {out}")


def plot_cross_arch_same_cpu_wall(groups, outdir):
    """Median p99 idle vs same-cpu per architecture — shows the scheduler wall
    magnitude is wall-clock time, not CPU-clock-dependent."""
    arch_data = {}
    for key, group in groups.items():
        r_idle = find_run(group, "non-rt", "idle")
        r_same = find_run(group, "non-rt", "same-cpu")
        if r_idle and r_same:
            arch_data[key[0]] = (r_idle[1], r_same[1])

    if len(arch_data) < 2:
        print("INFO: plot_cross_arch_same_cpu_wall: need ≥2 platforms; skipping.")
        return

    def med_p99(summary):
        vals = [summary.get(p, {}).get("p99_us", 0.0)
                for p in STORY_SLEEPING_PRIMS if p in summary]
        return float(np.median(vals)) if vals else 0.0

    archs      = sorted(arch_data.keys())
    idle_vals  = [med_p99(arch_data[a][0]) for a in archs]
    same_vals  = [med_p99(arch_data[a][1]) for a in archs]
    x          = np.arange(len(archs), dtype=float)
    w          = 0.35

    fig, ax = plt.subplots(figsize=(8, 5), dpi=150)

    b_idle = ax.bar(x - w/2, idle_vals, width=w, color="#3A86FF", alpha=0.9,
                    label="idle (no load)")
    b_same = ax.bar(x + w/2, same_vals, width=w, color=COLOR_SAME, alpha=0.9,
                    label="same-cpu load  ← disaster")
    _label_bars(ax, b_idle, idle_vals, log_scale=True)
    _label_bars(ax, b_same, same_vals, log_scale=True)

    ax.set_xticks(x)
    ax.set_xticklabels([ARCH_LABELS.get(a, a) for a in archs], fontsize=9)
    ax.set_yscale("log")
    ax.yaxis.set_major_formatter(ticker.FuncFormatter(lambda v, _: f"{v:g}"))
    ax.set_ylabel("Median p99 Latency (µs) — log scale\n(sleeping primitives)")
    ax.set_title("The Scheduler Wall Is Architecture-Independent\n"
                 "non-RT · SCHED_OTHER · 2 threads · 1 M samples",
                 fontsize=11)
    ax.legend(fontsize=9, framealpha=0.9)
    ax.yaxis.grid(True, which="both", linestyle="--", alpha=0.4)
    ax.set_axisbelow(True)

    fig.tight_layout(rect=[0, 0.04, 1, 1])
    out = os.path.join(outdir, "story_cross_arch_same_cpu_wall.png")
    fig.savefig(out)
    plt.close(fig)
    print(f"  Saved: {out}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    args = parse_args()
    os.makedirs(args.outdir, exist_ok=True)

    all_runs = []
    for d in args.run:
        ctx, summary = load_run(d)
        all_runs.append((ctx, summary, d))

    groups = {}
    for entry in all_runs:
        key = platform_key(entry[0])
        groups.setdefault(key, []).append(entry)

    for key, group in groups.items():
        subdir = os.path.join(args.outdir, platform_subdir(group[0][0]))
        os.makedirs(subdir, exist_ok=True)
        print(f"\n--- Platform: {key[0]}/{key[1]} → {subdir} ---")
        foot = _platform_footer(group[0][0])

        plot_rt_vs_nonrt(group, subdir, foot)
        plot_same_cpu_disaster(group, subdir, foot)
        plot_rt_shield(group, subdir, foot)
        plot_futex_fastpath(group, subdir, foot)
        plot_urcu_surprise(group, subdir, foot)
        # Single-platform scalability only when no cross-arch run will override it
        if len(groups) < 2:
            plot_scalability_story(group, subdir, foot)

    if len(groups) >= 2:
        cross_dir = os.path.join(args.outdir, "cross-arch")
        os.makedirs(cross_dir, exist_ok=True)
        print(f"\n--- Cross-arch charts → {cross_dir} ---")
        plot_crossarch_scalability(groups, cross_dir)
        plot_cross_arch_idle(groups, cross_dir)
        plot_cross_arch_same_cpu_wall(groups, cross_dir)
        plot_crossarch_load_per_primitive(groups, cross_dir)


if __name__ == "__main__":
    main()
