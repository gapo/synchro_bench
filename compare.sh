#!/usr/bin/env bash
# compare.sh — generate plots from one or more bench.sh run directories.
#
# Runs both plot_latency.py (per-primitive timeseries + histograms) and
# plot_comparison.py (cross-variant bar charts + delta heatmap).
#
# Runs sharing the same (arch, machine_id) are grouped into one output
# subdirectory; their variants are overlaid as separate series.
# Runs with different platforms produce separate subdirectories.
#
# The first run (from --parent scan or explicit --run) is the baseline for
# the delta heatmap.
#
# Usage:
#   ./compare.sh --parent DIR [--outdir DIR]
#   ./compare.sh --run DIR [--run DIR ...] [--outdir DIR]
#
# Options:
#   --parent DIR   scan DIR for immediate subdirs containing runcontext.json
#                  and add them all as runs (sorted alphabetically = chronologically,
#                  since bench.sh names dirs with a timestamp prefix)
#   --run    DIR   explicit run directory (repeat for multiple variants)
#   --outdir DIR   root output directory for PNGs (default: plots/out)
#
# --parent and --run are composable: parent-discovered dirs come first (and
# therefore become the heatmap baseline), then explicit --run dirs are appended.
# To override the baseline, list an explicit --run first, then --parent.
#
# Examples:
#   # Auto-discover all runs under a machine parent dir (typical usage):
#   ./compare.sh --parent plots/x86_64-darkBaseArch --outdir plots/out
#
#   # Single explicit run — timeseries + histograms only:
#   ./compare.sh --run plots/non-rt_idle --outdir plots/out
#
#   # Override baseline: explicit run becomes first, parent fills the rest:
#   ./compare.sh \
#       --run plots/x86_64-darkBaseArch/20260502-214310_non-rt_sched-other_idle \
#       --parent plots/x86_64-darkBaseArch \
#       --outdir plots/out
#
# Output:
#   <outdir>/<arch>-<machine_id>/
#       <prim>_<N>t_timeseries.png
#       <prim>_<N>t_histogram.png
#       summary_p50_p95_p99.png
#       comparison_p99.png
#       comparison_p999.png
#       comparison_max.png
#       comparison_stddev.png
#       comparison_heatmap.png    (skipped if only one variant)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
RUN_DIRS=()
PARENT_DIR=""
OUTDIR="plots/out"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --run)    RUN_DIRS+=("$2"); shift 2 ;;
        --parent) PARENT_DIR="$2"; shift 2 ;;
        --outdir) OUTDIR="$2";     shift 2 ;;
        *) echo "[compare.sh] Unknown option: $1" >&2; exit 1 ;;
    esac
done

# Expand --parent: find immediate subdirs containing runcontext.json, sorted.
if [[ -n "$PARENT_DIR" ]]; then
    if [[ ! -d "$PARENT_DIR" ]]; then
        echo "[compare.sh] ERROR: --parent directory not found: $PARENT_DIR" >&2
        exit 1
    fi
    mapfile -t _found < <(
        for d in "$PARENT_DIR"/*/; do
            [[ -f "${d}runcontext.json" ]] && printf '%s\n' "${d%/}"
        done | sort
    )
    if [[ ${#_found[@]} -eq 0 ]]; then
        echo "[compare.sh] ERROR: no run dirs with runcontext.json found under $PARENT_DIR" >&2
        exit 1
    fi
    RUN_DIRS=("${_found[@]}" "${RUN_DIRS[@]}")
fi

if [[ ${#RUN_DIRS[@]} -eq 0 ]]; then
    echo "Usage: $0 --parent DIR [--outdir DIR]" >&2
    echo "       $0 --run DIR [--run DIR ...] [--outdir DIR]" >&2
    exit 1
fi

# Build the repeated --run args for Python scripts.
RUN_ARGS=()
for dir in "${RUN_DIRS[@]}"; do
    if [[ ! -f "${dir}/runcontext.json" ]]; then
        echo "[compare.sh] ERROR: ${dir}/runcontext.json not found — was bench.sh run?" >&2
        exit 1
    fi
    RUN_ARGS+=(--run "$dir")
done

echo "[compare.sh] Run dirs (${#RUN_DIRS[@]}):"
for dir in "${RUN_DIRS[@]}"; do
    echo "  $dir"
done
echo "[compare.sh] Output: ${OUTDIR}/"

echo ""
echo "[compare.sh] Generating per-primitive plots..."
python3 "${SCRIPT_DIR}/tools/plot_latency.py" \
    "${RUN_ARGS[@]}" \
    --outdir "$OUTDIR"

echo ""
echo "[compare.sh] Generating comparison charts..."
python3 "${SCRIPT_DIR}/tools/plot_comparison.py" \
    "${RUN_ARGS[@]}" \
    --outdir "$OUTDIR"

echo ""
echo "[compare.sh] Generating scalability charts..."
python3 "${SCRIPT_DIR}/tools/plot_scalability.py" \
    "${RUN_ARGS[@]}" \
    --outdir "$OUTDIR"

echo ""
echo "[compare.sh] Done. PNGs written to ${OUTDIR}/"
echo "[compare.sh] To sync: cp ${OUTDIR}/*/*.png ../presentation/public/"
