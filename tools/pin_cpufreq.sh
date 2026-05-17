#!/usr/bin/env bash
# pin_cpufreq.sh — pin CPU governor and frequency for reproducible benchmarks.
#
# Must be run as root (or via sudo).  Saves the current per-CPU settings so
# they can be restored exactly afterwards.
#
# Usage:
#   sudo ./tools/pin_cpufreq.sh --governor performance --cpu-freq-mhz 3600
#   sudo ./tools/pin_cpufreq.sh --restore
#
# Options:
#   --governor    STR   scaling governor to apply (e.g. performance, powersave)
#   --cpu-freq-mhz N   pin both scaling_min_freq and scaling_max_freq to N MHz
#   --restore           restore settings saved by the last pin invocation
#   --status            print current governor and effective frequency for each CPU
#   --save-file   PATH  where to save/load settings (default: /tmp/cpufreq_save_synchro.sh)
#
# Recommended for equalized RT vs non-RT comparisons on this machine:
#   sudo ./tools/pin_cpufreq.sh --governor performance --cpu-freq-mhz 3600
#
# Why 3600 MHz?  The RT kernel caps at its base clock (3600 MHz on the Ryzen 7
# 3700X) and disables boost for determinism.  Pinning the non-RT run to the
# same frequency removes clock-speed as a confounder.
#
# Why "performance"?  It prevents the governor from scaling down between
# iterations, which would add latency jitter unrelated to the primitive.
# "schedutil" and "powersave" both allow frequency dips on idle micro-gaps.

set -euo pipefail

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

GOVERNOR=""
CPU_FREQ_MHZ=0
DO_RESTORE=false
DO_STATUS=false
SAVE_FILE="/tmp/cpufreq_save_synchro.sh"

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

while [[ $# -gt 0 ]]; do
    case "$1" in
        --governor)      GOVERNOR="$2";      shift 2 ;;
        --cpu-freq-mhz)  CPU_FREQ_MHZ="$2";  shift 2 ;;
        --restore)       DO_RESTORE=true;    shift   ;;
        --status)        DO_STATUS=true;     shift   ;;
        --save-file)     SAVE_FILE="$2";     shift 2 ;;
        *) echo "Unknown option: $1" >&2
           echo "Usage: $0 [--governor STR] [--cpu-freq-mhz N] [--restore] [--status]" >&2
           exit 1 ;;
    esac
done

# ---------------------------------------------------------------------------
# Root check
# ---------------------------------------------------------------------------

if [[ $EUID -ne 0 ]]; then
    echo "Error: must be run as root (use sudo)." >&2
    exit 1
fi

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

cpufreq_dirs() {
    # Enumerate cpufreq directories for online CPUs only.
    for d in /sys/devices/system/cpu/cpu[0-9]*/cpufreq; do
        [[ -d "$d" ]] && echo "$d"
    done
}

read_field() {
    local file="$1"
    [[ -r "$file" ]] && cat "$file" || echo ""
}

# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

if $DO_STATUS; then
    printf "%-8s %-14s %-16s %-16s\n" "CPU" "governor" "scaling_max_freq" "scaling_min_freq"
    for d in $(cpufreq_dirs); do
        cpu=$(basename "$(dirname "$d")")
        gov=$(read_field "${d}/scaling_governor")
        max_khz=$(read_field "${d}/scaling_max_freq")
        min_khz=$(read_field "${d}/scaling_min_freq")
        max_mhz=$(( (max_khz + 500) / 1000 ))
        min_mhz=$(( (min_khz + 500) / 1000 ))
        printf "%-8s %-14s %-16s %-16s\n" \
            "$cpu" "$gov" "${max_mhz} MHz" "${min_mhz} MHz"
    done
    exit 0
fi

# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------

if $DO_RESTORE; then
    if [[ ! -f "$SAVE_FILE" ]]; then
        echo "Error: save file not found: ${SAVE_FILE}" >&2
        echo "Nothing to restore — was pin_cpufreq.sh run first?" >&2
        exit 1
    fi
    echo "Restoring CPU settings from: ${SAVE_FILE}"
    source "$SAVE_FILE"
    echo "Done. Current status:"
    "$0" --status
    rm -f "$SAVE_FILE"
    exit 0
fi

# ---------------------------------------------------------------------------
# Validate pin arguments
# ---------------------------------------------------------------------------

if [[ -z "$GOVERNOR" && "$CPU_FREQ_MHZ" -eq 0 ]]; then
    echo "Error: specify at least --governor or --cpu-freq-mhz (or --restore / --status)." >&2
    exit 1
fi

if [[ -n "$GOVERNOR" ]]; then
    avail=$(read_field "/sys/devices/system/cpu/cpu0/cpufreq/scaling_available_governors")
    if [[ -n "$avail" ]] && ! echo "$avail" | grep -qw "$GOVERNOR"; then
        echo "Error: governor '${GOVERNOR}' not available. Available: ${avail}" >&2
        exit 1
    fi
fi

if [[ "$CPU_FREQ_MHZ" -gt 0 ]]; then
    hw_max_khz=$(read_field "/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
    hw_min_khz=$(read_field "/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_min_freq")
    req_khz=$((CPU_FREQ_MHZ * 1000))
    if [[ -n "$hw_max_khz" && "$req_khz" -gt "$hw_max_khz" ]]; then
        echo "Error: requested ${CPU_FREQ_MHZ} MHz exceeds hardware max $((hw_max_khz/1000)) MHz." >&2
        exit 1
    fi
    if [[ -n "$hw_min_khz" && "$req_khz" -lt "$hw_min_khz" ]]; then
        echo "Error: requested ${CPU_FREQ_MHZ} MHz is below hardware min $((hw_min_khz/1000)) MHz." >&2
        exit 1
    fi
fi

# ---------------------------------------------------------------------------
# Save current settings
# ---------------------------------------------------------------------------

echo "Saving current CPU settings to: ${SAVE_FILE}"

{
    echo "#!/usr/bin/env bash"
    echo "# Auto-generated by pin_cpufreq.sh — do not edit."
    echo ""
    for d in $(cpufreq_dirs); do
        gov=$(read_field "${d}/scaling_governor")
        max_khz=$(read_field "${d}/scaling_max_freq")
        min_khz=$(read_field "${d}/scaling_min_freq")
        echo "echo '${max_khz}' > '${d}/scaling_max_freq'"
        echo "echo '${min_khz}' > '${d}/scaling_min_freq'"
        echo "echo '${gov}'     > '${d}/scaling_governor'"
    done
    echo "echo 'Restored.'"
} > "$SAVE_FILE"
chmod +x "$SAVE_FILE"

# ---------------------------------------------------------------------------
# Apply governor
# ---------------------------------------------------------------------------

if [[ -n "$GOVERNOR" ]]; then
    echo "Setting governor: ${GOVERNOR}"
    for d in $(cpufreq_dirs); do
        echo "$GOVERNOR" > "${d}/scaling_governor"
    done
fi

# ---------------------------------------------------------------------------
# Pin frequency
# ---------------------------------------------------------------------------

if [[ "$CPU_FREQ_MHZ" -gt 0 ]]; then
    FREQ_KHZ=$((CPU_FREQ_MHZ * 1000))
    echo "Pinning frequency: ${CPU_FREQ_MHZ} MHz (${FREQ_KHZ} kHz)"
    for d in $(cpufreq_dirs); do
        # Set max first (avoids max < current_min if lowering), then min.
        echo "$FREQ_KHZ" > "${d}/scaling_max_freq"
        echo "$FREQ_KHZ" > "${d}/scaling_min_freq"
    done
fi

# ---------------------------------------------------------------------------
# Confirm
# ---------------------------------------------------------------------------

echo ""
echo "Applied. Current status:"
"$0" --status --save-file "$SAVE_FILE"
echo ""
echo "To restore:  sudo $0 --restore"
