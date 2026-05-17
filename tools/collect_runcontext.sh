#!/usr/bin/env bash
# collect_runcontext.sh — capture system characteristics as a RunContext.
# Writes runcontext.json into --outdir. No Python required.
# Safe on any Linux (x86_64 or arm64); missing sysfs entries emit null/unknown.
#
# Usage:
#   collect_runcontext.sh --outdir DIR [--kernel-type STR] [--load-condition STR]
#                         [--inter-trial STR] [--sched-policy STR] [--timestamp STR]
#
# Options:
#   --outdir           DIR   directory to write runcontext.json into (required)
#   --kernel-type      STR   e.g. rt, non-rt, custom-* (default: auto-detected)
#   --load-condition   STR   e.g. idle, same-cpu, diff-cpu (default: idle)
#   --inter-trial      STR   e.g. none, clock-1000ns, memset-64kb (default: none)
#   --sched-policy     STR   e.g. sched-other, sched-fifo:80 (default: sched-other)
#   --timestamp        STR   ISO-8601 timestamp (default: current time)

set -euo pipefail

OUTDIR=""
KERNEL_TYPE=""
LOAD_CONDITION="idle"
INTER_TRIAL="none"
SCHED_POLICY="sched-other"
TIMESTAMP=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --outdir)         OUTDIR="$2";         shift 2 ;;
        --kernel-type)    KERNEL_TYPE="$2";     shift 2 ;;
        --load-condition) LOAD_CONDITION="$2";  shift 2 ;;
        --inter-trial)    INTER_TRIAL="$2";     shift 2 ;;
        --sched-policy)   SCHED_POLICY="$2";    shift 2 ;;
        --timestamp)      TIMESTAMP="$2";       shift 2 ;;
        *) echo "Unknown option: $1" >&2; exit 1 ;;
    esac
done

[[ -z "$TIMESTAMP" ]] && TIMESTAMP=$(date +%Y-%m-%dT%H:%M:%S)

if [[ -z "$OUTDIR" ]]; then
    echo "Usage: $0 --outdir DIR [--kernel-type STR] [--load-condition STR]" >&2
    exit 1
fi

mkdir -p "$OUTDIR"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Escape a string for embedding inside a JSON double-quoted value.
_js() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }

# Read first line of a file, stripping all whitespace. Emit default if unreadable.
_rf() {
    local path="$1" default="${2:-unknown}"
    if [[ -r "$path" ]]; then
        head -1 "$path" | tr -d '[:space:]'
    else
        printf '%s' "$default"
    fi
}

# Convert a kHz integer string to MHz (rounded). Emit JSON null if not a number.
_khz_to_mhz() {
    local k="$1"
    if [[ "$k" =~ ^[0-9]+$ ]]; then
        echo $(( (k + 500) / 1000 ))
    else
        echo null
    fi
}

# ---------------------------------------------------------------------------
# Platform dimensions
# ---------------------------------------------------------------------------

ARCH=$(uname -m)
MACHINE_ID=$(uname -n)
KERNEL_VERSION=$(uname -r)

# CPU model — "model name" on x86, "Model name" on arm64
CPU_MODEL=$(grep -m1 -E "^(model name|Model name)\s*:" /proc/cpuinfo 2>/dev/null \
            | sed 's/^[^:]*:\s*//' | tr -s ' ' | tr -d '\n' || true)
[[ -z "$CPU_MODEL" ]] && CPU_MODEL="unknown"

# CPU count
N_CPUS=$(grep -c '^processor' /proc/cpuinfo 2>/dev/null || nproc || echo 0)

# Effective max frequency — scaling_max_freq reflects any pinning done by
# pin_cpufreq.sh; fall back to cpuinfo_max_freq (hardware ceiling) if absent.
MAX_KHZ=$(_rf "/sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq" "")
[[ -z "$MAX_KHZ" ]] && MAX_KHZ=$(_rf "/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq" "")
CPU_MAX_FREQ_MHZ=$(_khz_to_mhz "$MAX_KHZ")

# ---------------------------------------------------------------------------
# Variant dimensions
# ---------------------------------------------------------------------------

# Auto-detect kernel type from release string if not supplied
if [[ -z "$KERNEL_TYPE" ]]; then
    if echo "$KERNEL_VERSION" | grep -qi '\brt\b'; then
        KERNEL_TYPE="rt"
    else
        KERNEL_TYPE="non-rt"
    fi
fi

CPU_GOVERNOR=$(_rf "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor" "unknown")

# ---------------------------------------------------------------------------
# Derived fields
# ---------------------------------------------------------------------------

LABEL="${KERNEL_TYPE} · ${LOAD_CONDITION} · ${SCHED_POLICY} · ${CPU_GOVERNOR}"
[[ "$INTER_TRIAL" != "none" ]] && LABEL+=" · ${INTER_TRIAL}"

ONELINER="${ARCH}  |  ${CPU_MODEL}  |  ${N_CPUS} cores"
[[ "$CPU_MAX_FREQ_MHZ" != "null" ]] && ONELINER+="  |  ${CPU_MAX_FREQ_MHZ} MHz max"
ONELINER+="  |  ${LABEL}"

# ---------------------------------------------------------------------------
# Write runcontext.json
# ---------------------------------------------------------------------------

OUT="${OUTDIR}/runcontext.json"

cat > "$OUT" <<EOF
{
  "timestamp": "$(_js "$TIMESTAMP")",
  "platform": {
    "arch":             "$(_js "$ARCH")",
    "machine_id":       "$(_js "$MACHINE_ID")",
    "cpu_model":        "$(_js "$CPU_MODEL")",
    "n_cpus":           ${N_CPUS},
    "cpu_max_freq_mhz": ${CPU_MAX_FREQ_MHZ}
  },
  "variant": {
    "kernel_type":    "$(_js "$KERNEL_TYPE")",
    "kernel_version": "$(_js "$KERNEL_VERSION")",
    "cpu_governor":   "$(_js "$CPU_GOVERNOR")",
    "load_condition": "$(_js "$LOAD_CONDITION")",
    "sched_policy":   "$(_js "$SCHED_POLICY")",
    "inter_trial":    "$(_js "$INTER_TRIAL")"
  },
  "label":    "$(_js "$LABEL")",
  "oneliner": "$(_js "$ONELINER")"
}
EOF

echo "  Saved: ${OUT}"
echo "  ${ONELINER}"
