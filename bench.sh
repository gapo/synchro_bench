#!/usr/bin/env bash
# bench.sh — benchmark all primitives for one (machine × kernel × sched-policy) context.
#
# One invocation = one context session = idle + same-cpu + diff-cpu conditions.
# Run with NO arguments for interactive mode (recommended).
# Pass any flag to use non-interactive / scripting mode.
#
# Non-interactive options:
#   --bench-bin        PATH   synchro_bench binary           (default: ./build/synchro_bench)
#   --bench-affinity   LIST   CPU IDs for benchmark (taskset) (default: unset)
#   --threads          N      single thread count (compat; sets --thread-counts to just N)
#   --thread-counts    LIST   comma-separated thread counts   (default: 2,4,8,16)
#   --iterations       N      iterations per primitive        (default: 1000000)
#   --warmup           N      warmup iterations (discarded)   (default: 100)
#   --session-stem     STEM   base path for the 3 output dirs (required in non-interactive)
#   --kernel-type      STR    e.g. rt, non-rt                 (default: auto-detected)
#   --load-gen-bin     PATH   load_gen binary (omit → idle only)
#   --load-affinity    LIST   CPU IDs for same-cpu load        (default: = bench-affinity)
#   --diff-affinity    LIST   CPU IDs for diff-cpu load        (default: unset)
#   --load-cpu-threads N      spinning load threads            (default: 2)
#   --load-duty-cycle  N      0-100 busy percent per ms        (default: 80)
#   --load-irq-hz      N      SIGUSR1 deliveries/s/thread      (default: 1000)
#   --inter-trial-ns   N      clock-poll duration in ns        (default: 1000)
#   --inter-trial-memset-kb N memset buffer size in KB         (default: 64)
#   --rt-priority      N      SCHED_FIFO priority (requires root/CAP_SYS_NICE)
#   --cpu-freq-mhz     N      pin all CPUs to N MHz, performance governor (requires root)
#
#   Single-condition override (scripting / reproducing one condition only):
#   --outdir           DIR    write to this directory and run --load-condition only
#   --load-condition   STR    idle | same-cpu | diff-cpu       (default: idle)
#
# Output per condition directory:
#   runcontext.json                         platform + variant metadata + timestamp
#   samples_<prim>_<N>t.csv               raw samples
#   samples_<prim>_<N>t_{clock,memset}.csv inter-trial variant samples
#   samples_all.csv                         all samples concatenated
#   summary.csv                             percentile summary (all modes)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

BENCH_BIN="${SCRIPT_DIR}/build/synchro_bench"
BENCH_AFFINITY=""
THREAD_COUNTS=(2 4 8 16)
ITERATIONS=1000000
WARMUP=100

# Session mode (default): one invocation = 3 condition dirs under SESSION_STEM.
SESSION_STEM=""   # e.g. plots/x86_64-mymachine/20260502-180000_rt_sched-fifo80
SESSION_MODE=true # set false when --outdir + --load-condition are used directly

# Single-run override (non-interactive / scripting of one condition).
OUTDIR=""
LOAD_CONDITION="idle"

KERNEL_TYPE=""

LOAD_GEN_BIN=""
LOAD_AFFINITY=""    # same-cpu load CPUs (defaults to BENCH_AFFINITY if unset)
DIFF_AFFINITY=""    # diff-cpu load CPUs
LOAD_CPU_THREADS=2
LOAD_DUTY_CYCLE=80
LOAD_IRQ_HZ=1000

INTER_TRIAL_NS=1000
INTER_TRIAL_MEMSET_KB=64

RT_PRIORITY=""
CPU_FREQ_MHZ=""

INTERACTIVE=false

# ---------------------------------------------------------------------------
# Primitive list — keep in sync with src/main.cpp registry
# ---------------------------------------------------------------------------

# Sleeping primitives are run at all thread counts (scalability sweep).
# Spinning primitives (busy_wait / urcu) are only run at N=2: spinning
# waiters under RT scheduling deadlock on the same CPU as the signaler,
# and their scalability story is different from broadcast-wakeup primitives.
SLEEPING_PRIMITIVES=(condvar pthread_condvar eventfd posix_sem futex)
SPINNING_PRIMITIVES=(busy_wait_atomic userspace_rcu)
PRIMITIVES=("${SLEEPING_PRIMITIVES[@]}" "${SPINNING_PRIMITIVES[@]}")

# ---------------------------------------------------------------------------
# UI helpers
# ---------------------------------------------------------------------------

_hr()      { printf '%.0s─' {1..56}; echo; }
_section() { echo; _hr; printf '  %s\n' "$1"; _hr; echo; }

_ask() {
    local _msg="$1" _def="$2" _var="$3" _reply
    printf '  %-26s [%s]: ' "$_msg" "$_def"
    IFS= read -r _reply </dev/tty
    printf -v "$_var" '%s' "${_reply:-$_def}"
}

_ask_yn() {
    local _msg="$1" _def="$2" _var="$3" _reply _hint
    [[ "$_def" =~ ^[Yy] ]] && _hint="Y/n" || _hint="y/N"
    printf '  %s [%s]: ' "$_msg" "$_hint"
    IFS= read -r _reply </dev/tty
    _reply="${_reply:-$_def}"
    [[ "$_reply" =~ ^[Yy] ]] && printf -v "$_var" 'y' || printf -v "$_var" 'n'
}

_ask_choice() {
    local _def="$1" _var="$2" _reply
    printf '  Choice [%s]: ' "$_def"
    IFS= read -r _reply </dev/tty
    printf -v "$_var" '%s' "${_reply:-$_def}"
}

# ---------------------------------------------------------------------------
# JSON + directory helpers
# ---------------------------------------------------------------------------

_json_str() {
    local file="$1" key="$2"
    grep "\"${key}\"" "$file" 2>/dev/null \
        | sed 's/.*"[^"]*":[[:space:]]*"\(.*\)"[[:space:]]*,\{0,1\}[[:space:]]*$/\1/' \
        | head -1
}

_fmt_ts() {
    local ts="$1"
    if [[ "$ts" =~ ^[0-9]{8}-[0-9]{6}$ ]]; then
        printf '%s-%s-%s %s:%s' \
            "${ts:0:4}" "${ts:4:2}" "${ts:6:2}" "${ts:9:2}" "${ts:11:2}"
    else
        printf '%s' "$ts"
    fi
}

# ---------------------------------------------------------------------------
# System probe
# ---------------------------------------------------------------------------

probe_system() {
    ARCH=$(uname -m)
    MACHINE=$(uname -n)
    KERNEL_VERSION=$(uname -r)

    if echo "$KERNEL_VERSION" | grep -qi '\brt\b'; then
        KERNEL_TYPE="rt"
    else
        KERNEL_TYPE="non-rt"
    fi

    N_CPUS=$(grep -c '^processor' /proc/cpuinfo 2>/dev/null || nproc || echo 0)
    CPU_MODEL=$(grep -m1 -E "^(model name|Model name)" /proc/cpuinfo 2>/dev/null \
        | sed 's/^[^:]*:[[:space:]]*//' | tr -s ' ' | head -1 || true)
    [[ -z "$CPU_MODEL" ]] && CPU_MODEL="unknown"

    local max_khz
    max_khz=$(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq 2>/dev/null \
           || cat /sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq 2>/dev/null \
           || echo "")
    [[ "$max_khz" =~ ^[0-9]+$ ]] \
        && CPU_MAX_FREQ_MHZ=$(( (max_khz + 500) / 1000 )) \
        || CPU_MAX_FREQ_MHZ="?"

    CPU_GOVERNOR=$(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor \
                2>/dev/null || echo "unknown")

    RT_CAPABLE=false
    if chrt -f 1 true 2>/dev/null; then
        RT_CAPABLE=true
    elif [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
        RT_CAPABLE=true
    fi

    TASKSET_AVAILABLE=false
    command -v taskset &>/dev/null && TASKSET_AVAILABLE=true

    [[ -x "${SCRIPT_DIR}/build/synchro_bench" ]] \
        && BENCH_BIN="${SCRIPT_DIR}/build/synchro_bench"

    LOAD_GEN_BIN_DETECTED=""
    [[ -x "${SCRIPT_DIR}/build/load_gen/load_gen" ]] \
        && LOAD_GEN_BIN_DETECTED="${SCRIPT_DIR}/build/load_gen/load_gen"

    MACHINE_DIR="plots/${ARCH}-${MACHINE}"
}

# ---------------------------------------------------------------------------
# Session listing
#
# A "session" is a group of condition directories sharing the same stem:
#   STEM_idle/  STEM_same-cpu/  STEM_diff-cpu/
# Old-style flat directories (no condition suffix) appear as single entries.
# ---------------------------------------------------------------------------

list_sessions() {
    SESSION_STEMS=()
    SESSION_TIMESTAMPS=()
    SESSION_LABELS=()
    SESSION_COND_COUNTS=()   # human-readable condition summary e.g. "idle · same-cpu"

    [[ -d "$MACHINE_DIR" ]] || return 0

    local _seen_file
    _seen_file=$(mktemp)

    local dir base ts stem cond label count cond_list
    while IFS= read -r dir; do
        [[ -f "${dir}/runcontext.json" ]] || continue
        base=$(basename "$dir")
        ts="${base%%_*}"

        # Derive session stem by stripping known condition suffix.
        stem="$dir"
        for cond in idle same-cpu diff-cpu; do
            if [[ "$base" == *_${cond} ]]; then
                stem="${MACHINE_DIR}/${base%_${cond}}"
                break
            fi
        done

        grep -qxF "$stem" "$_seen_file" && continue
        echo "$stem" >> "$_seen_file"

        # Count and list conditions present for this stem.
        count=0; cond_list=""
        for cond in idle same-cpu diff-cpu; do
            if [[ -f "${stem}_${cond}/runcontext.json" ]]; then
                count=$(( count + 1 ))
                cond_list+="${cond_list:+ · }${cond}"
            fi
        done
        # Old-style flat dir (no condition suffix): count it as one.
        if [[ "$stem" == "$dir" && -f "${dir}/runcontext.json" ]]; then
            count=1
            cond_list=$(_json_str "${dir}/runcontext.json" "load_condition" \
                     2>/dev/null || echo "?")
        fi

        # Label from the idle run, falling back to whatever we have.
        label=""
        [[ -f "${stem}_idle/runcontext.json" ]] \
            && label=$(_json_str "${stem}_idle/runcontext.json" "label")
        [[ -z "$label" && -f "${dir}/runcontext.json" ]] \
            && label=$(_json_str "${dir}/runcontext.json" "label")

        SESSION_STEMS+=("$stem")
        SESSION_TIMESTAMPS+=("$ts")
        SESSION_LABELS+=("${label:-unknown}")
        SESSION_COND_COUNTS+=("${cond_list:-?}")
    done < <(find "$MACHINE_DIR" -maxdepth 1 -mindepth 1 -type d 2>/dev/null | sort)

    rm -f "$_seen_file"
}

# ---------------------------------------------------------------------------
# Interactive mode
# ---------------------------------------------------------------------------

interactive_mode() {
    probe_system

    # ── Banner ───────────────────────────────────────────────────────────────
    echo
    echo '╔══════════════════════════════════════════════════════╗'
    echo '║      synchro_bench — interactive benchmarking        ║'
    echo '╚══════════════════════════════════════════════════════╝'
    echo
    printf '  Machine   : %s  (%s)\n' "$MACHINE" "$ARCH"
    printf '  Kernel    : %s' "$KERNEL_VERSION"
    [[ "$KERNEL_TYPE" == "rt" ]] \
        && printf '  →  ★ RT\n' || printf '  →  non-RT\n'
    printf '  CPUs      : %s  ×%s  @ %s MHz max\n' \
        "$CPU_MODEL" "$N_CPUS" "$CPU_MAX_FREQ_MHZ"
    printf '  Governor  : %s\n' "$CPU_GOVERNOR"
    $RT_CAPABLE \
        && printf '  RT sched  : available\n' \
        || printf '  RT sched  : not available (requires root or CAP_SYS_NICE)\n'

    if [[ ! -x "$BENCH_BIN" ]]; then
        echo
        printf '  ✗ bench binary not found: %s\n' "$BENCH_BIN"
        echo   '    Build first: cmake -B build && cmake --build build -j$(nproc)'
        exit 1
    fi
    printf '  bench bin : %s\n' "$BENCH_BIN"

    # ── Run parameters ───────────────────────────────────────────────────────
    _section "Run parameters"

    local _tc_default; _tc_default="$(IFS=','; echo "${THREAD_COUNTS[*]}")"
    local _tc_str
    _ask "Thread counts (comma-sep)" "$_tc_default" _tc_str
    IFS=',' read -ra THREAD_COUNTS <<< "$_tc_str"
    _ask "Iterations" "$ITERATIONS" ITERATIONS
    _ask "Warmup"     "$WARMUP"     WARMUP

    # ── CPU configuration ────────────────────────────────────────────────────
    _section "CPU configuration"

    if [[ -n "$LOAD_GEN_BIN_DETECTED" ]]; then
        SESSION_MODE=true
        LOAD_GEN_BIN="$LOAD_GEN_BIN_DETECTED"
        printf '  load_gen : %s  ✓\n\n' "$LOAD_GEN_BIN_DETECTED"
        printf '  This session runs all 3 load conditions:\n'
        printf '    idle  ·  same-cpu  ·  diff-cpu\n\n'

        local _def_bench _def_diff
        if (( N_CPUS >= 4 )); then
            _def_bench="0,1"; _def_diff="2,3"
        else
            _def_bench="0"; _def_diff="1"
        fi

        if $TASKSET_AVAILABLE; then
            _ask "Benchmark CPUs (taskset)" "$_def_bench" BENCH_AFFINITY
            printf '  └─ also the target CPUs for same-cpu load\n\n'
        else
            printf '  (taskset not found — benchmark CPU pinning skipped)\n\n'
            BENCH_AFFINITY=""
        fi
        _ask "Other CPUs (diff-cpu load)" "$_def_diff" DIFF_AFFINITY
        _ask "Load threads"               "2"          LOAD_CPU_THREADS
        _ask "Duty cycle %"               "80"         LOAD_DUTY_CYCLE
        _ask "IRQ Hz"                     "1000"       LOAD_IRQ_HZ
    else
        SESSION_MODE=false
        LOAD_GEN_BIN=""
        printf '  load_gen not found — idle run only\n'
        printf '  Build it: cmake --build build -j$(nproc)\n'
    fi

    # ── CPU frequency pinning ─────────────────────────────────────────────────
    _section "CPU frequency pinning"

    printf '  Current: %s MHz  (%s governor)\n\n' "$CPU_MAX_FREQ_MHZ" "$CPU_GOVERNOR"
    printf '  Pinning sets governor=performance and locks scaling_min/max_freq\n'
    printf '  to the same value, preventing frequency dips between iterations.\n'
    printf '  Requires root (sudo is used automatically if needed).\n\n'
    printf '  Enter MHz to pin (e.g. %s), or leave blank to skip:\n' "$CPU_MAX_FREQ_MHZ"

    local _freq_reply
    _ask "Pin freq MHz" "" _freq_reply
    if [[ "$_freq_reply" =~ ^[0-9]+$ ]]; then
        CPU_FREQ_MHZ="$_freq_reply"
    else
        CPU_FREQ_MHZ=""
    fi

    # ── RT scheduling ─────────────────────────────────────────────────────────
    _section "RT scheduling"

    if $RT_CAPABLE; then
        printf '  1)  none        SCHED_OTHER — default Linux scheduling\n'
        printf '  2)  SCHED_FIFO  RT isolation — preempts SCHED_OTHER load\n'
        echo
        local _rt
        _ask_choice "1" _rt
        if [[ "$_rt" == "2" ]]; then
            _ask "Priority" "80" RT_PRIORITY
        else
            RT_PRIORITY=""
        fi
    else
        printf '  SCHED_FIFO not available — running as SCHED_OTHER\n'
        RT_PRIORITY=""
    fi

    # ── Output ────────────────────────────────────────────────────────────────
    _section "Output"

    list_sessions
    printf '  Machine: %s/\n\n' "$MACHINE_DIR"

    local _i
    for _i in "${!SESSION_STEMS[@]}"; do
        printf '  %d)  %s  %s  [%s]\n' \
            "$(( _i + 1 ))" \
            "$(_fmt_ts "${SESSION_TIMESTAMPS[$_i]}")" \
            "${SESSION_LABELS[$_i]}" \
            "${SESSION_COND_COUNTS[$_i]}"
    done
    printf '  n)  New session\n'
    echo

    local _sc
    _ask_choice "n" _sc

    local _rts
    _rts=$(date +%Y%m%d-%H%M%S)

    local _sched_tag
    [[ -n "$RT_PRIORITY" ]] \
        && _sched_tag="sched-fifo${RT_PRIORITY}" || _sched_tag="sched-other"
    local _suggested="${KERNEL_TYPE}_${_sched_tag}"

    if [[ "$_sc" == "n" || "$_sc" == "N" || ! "$_sc" =~ ^[0-9]+$ ]]; then
        local _sname
        _ask "Session name" "$_suggested" _sname
        SESSION_STEM="${MACHINE_DIR}/${_rts}_${_sname}"
    else
        local _idx=$(( _sc - 1 ))
        if (( _idx >= 0 && _idx < _i+1 )); then
            SESSION_STEM="${SESSION_STEMS[$_idx]}"
            # Warn about existing data in any of the 3 condition dirs.
            local _existing=()
            for _c in idle same-cpu diff-cpu; do
                [[ -f "${SESSION_STEM}_${_c}/runcontext.json" ]] \
                    && _existing+=("${SESSION_STEM}_${_c}/")
            done
            # Also handle old-style flat dir (stem == dir).
            [[ -f "${SESSION_STEM}/runcontext.json" ]] \
                && _existing+=("${SESSION_STEM}/")
            if [[ ${#_existing[@]} -gt 0 ]]; then
                echo
                printf '  ⚠  Existing data will be replaced:\n'
                for _e in "${_existing[@]}"; do printf '     %s\n' "$_e"; done
                echo
                local _ow
                _ask_yn "Overwrite?" "N" _ow
                if [[ "$_ow" != "y" ]]; then
                    local _sname
                    _ask "Session name" "$_suggested" _sname
                    SESSION_STEM="${MACHINE_DIR}/${_rts}_${_sname}"
                fi
            fi
        else
            printf '  Invalid choice — creating new session.\n'
            SESSION_STEM="${MACHINE_DIR}/${_rts}_${_suggested}"
        fi
    fi

    # Show the directories that will be written.
    echo
    if $SESSION_MODE; then
        for _c in idle same-cpu diff-cpu; do
            printf '  → %s_%s/\n' "$SESSION_STEM" "$_c"
        done
    else
        printf '  → %s_idle/\n' "$SESSION_STEM"
    fi

    # ── Confirmation ──────────────────────────────────────────────────────────
    _section "Summary"

    printf '  Machine     : %s  (%s)\n' "$MACHINE" "$ARCH"
    printf '  Kernel      : %s  —  %s\n' "$KERNEL_TYPE" "$KERNEL_VERSION"
    [[ -n "$RT_PRIORITY" ]] \
        && printf '  Scheduling  : SCHED_FIFO priority %s\n' "$RT_PRIORITY" \
        || printf '  Scheduling  : SCHED_OTHER\n'
    [[ -n "$CPU_FREQ_MHZ" ]] \
        && printf '  CPU freq    : %s MHz  (performance governor, pinned)\n' "$CPU_FREQ_MHZ" \
        || printf '  CPU freq    : governor-managed  (%s)\n' "$CPU_GOVERNOR"
    printf '  Thread counts: %s\n' "$(IFS=','; echo "${THREAD_COUNTS[*]}")"
    printf '  Iterations  : %s  /  warmup %s\n' "$ITERATIONS" "$WARMUP"
    if $SESSION_MODE; then
        printf '  Conditions  : idle · same-cpu · diff-cpu\n'
        [[ -n "$BENCH_AFFINITY" ]] && printf '  Bench CPUs  : %s\n' "$BENCH_AFFINITY"
        printf '  Load setup  : same-cpu → %s   diff-cpu → %s   %s%% duty · %s IRQ/s\n' \
            "${BENCH_AFFINITY:-float}" "${DIFF_AFFINITY:-float}" \
            "$LOAD_DUTY_CYCLE" "$LOAD_IRQ_HZ"
    else
        printf '  Condition   : idle only\n'
    fi
    printf '  Session     : %s_*/\n' "$SESSION_STEM"
    echo
    _hr
    echo

    local _go
    _ask_yn "Run?" "Y" _go
    [[ "$_go" == "y" ]] || { printf '\n  Aborted.\n\n'; exit 0; }
    echo
}

# ---------------------------------------------------------------------------
# CPU frequency pinning lifecycle
# ---------------------------------------------------------------------------

PIN_CPUFREQ_SAVE="/tmp/cpufreq_save_synchro_bench_$$.sh"
PIN_CPUFREQ_SCRIPT="${SCRIPT_DIR}/tools/pin_cpufreq.sh"

_cpufreq_sudo() {
    if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
        "$PIN_CPUFREQ_SCRIPT" "$@"
    else
        sudo "$PIN_CPUFREQ_SCRIPT" "$@"
    fi
}

pin_cpufreq() {
    [[ -z "$CPU_FREQ_MHZ" ]] && return 0
    if [[ ! -x "$PIN_CPUFREQ_SCRIPT" ]]; then
        echo "[bench.sh] ERROR: pin_cpufreq.sh not found at ${PIN_CPUFREQ_SCRIPT}" >&2
        exit 1
    fi
    echo "[bench.sh] Pinning CPU frequency: ${CPU_FREQ_MHZ} MHz (performance governor)"
    _cpufreq_sudo \
        --governor     performance \
        --cpu-freq-mhz "$CPU_FREQ_MHZ" \
        --save-file    "$PIN_CPUFREQ_SAVE"
}

unpin_cpufreq() {
    [[ -z "$CPU_FREQ_MHZ" ]] && return 0
    [[ ! -f "$PIN_CPUFREQ_SAVE" ]] && return 0
    echo "[bench.sh] Restoring CPU frequency settings..."
    _cpufreq_sudo --restore --save-file "$PIN_CPUFREQ_SAVE"
}

# ---------------------------------------------------------------------------
# load_gen lifecycle
# ---------------------------------------------------------------------------

LOAD_GEN_PID_FILE="/tmp/synchro_bench_load_gen_$$.pid"

stop_load_gen() {
    if [[ -f "$LOAD_GEN_PID_FILE" ]]; then
        local pid
        pid=$(cat "$LOAD_GEN_PID_FILE")
        echo "[bench.sh] Stopping load_gen (pid=${pid})"
        kill "$pid" 2>/dev/null || true
        rm -f "$LOAD_GEN_PID_FILE"
    fi
}

trap 'stop_load_gen; unpin_cpufreq' EXIT

# start_load_gen AFFINITY — affinity overrides LOAD_AFFINITY global.
start_load_gen() {
    local _aff="${1:-$LOAD_AFFINITY}"
    local _aff_args=()
    [[ -n "$_aff" ]] && _aff_args=(--cpu-affinity "$_aff")

    echo "[bench.sh] Starting load_gen: threads=${LOAD_CPU_THREADS}" \
         "duty=${LOAD_DUTY_CYCLE}% irq=${LOAD_IRQ_HZ}Hz${_aff:+ affinity=${_aff}}"

    "$LOAD_GEN_BIN" \
        --cpu-threads    "$LOAD_CPU_THREADS" \
        "${_aff_args[@]}"                   \
        --cpu-duty-cycle "$LOAD_DUTY_CYCLE" \
        --irq-hz         "$LOAD_IRQ_HZ"     \
        --pid-file       "$LOAD_GEN_PID_FILE" &

    local retries=20
    while [[ ! -f "$LOAD_GEN_PID_FILE" ]] && (( retries-- > 0 )); do
        sleep 0.1
    done
    if [[ ! -f "$LOAD_GEN_PID_FILE" ]]; then
        echo "[bench.sh] ERROR: load_gen did not start — aborting." >&2
        exit 1
    fi
    echo "[bench.sh] load_gen running (pid=$(cat "$LOAD_GEN_PID_FILE"))"
}

# ---------------------------------------------------------------------------
# Entry point: interactive (no args) or non-interactive (any flag)
# ---------------------------------------------------------------------------

if [[ $# -eq 0 ]]; then
    INTERACTIVE=true
    interactive_mode
else
    _load_condition_explicit=false
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --bench-bin)             BENCH_BIN="$2";             shift 2 ;;
            --bench-affinity)        BENCH_AFFINITY="$2";        shift 2 ;;
            --threads)               THREAD_COUNTS=("$2");                     shift 2 ;;
            --thread-counts)         IFS=',' read -ra THREAD_COUNTS <<< "$2"; shift 2 ;;
            --iterations)            ITERATIONS="$2";            shift 2 ;;
            --warmup)                WARMUP="$2";                shift 2 ;;
            --session-stem)          SESSION_STEM="$2";          shift 2 ;;
            --kernel-type)           KERNEL_TYPE="$2";           shift 2 ;;
            --load-gen-bin)          LOAD_GEN_BIN="$2";          shift 2 ;;
            --load-affinity)         LOAD_AFFINITY="$2";         shift 2 ;;
            --diff-affinity)         DIFF_AFFINITY="$2";         shift 2 ;;
            --load-cpu-threads)      LOAD_CPU_THREADS="$2";      shift 2 ;;
            --load-duty-cycle)       LOAD_DUTY_CYCLE="$2";       shift 2 ;;
            --load-irq-hz)           LOAD_IRQ_HZ="$2";           shift 2 ;;
            --inter-trial-ns)        INTER_TRIAL_NS="$2";        shift 2 ;;
            --inter-trial-memset-kb) INTER_TRIAL_MEMSET_KB="$2"; shift 2 ;;
            --rt-priority)           RT_PRIORITY="$2";           shift 2 ;;
            --cpu-freq-mhz)          CPU_FREQ_MHZ="$2";          shift 2 ;;
            # Single-condition override (backward compat / scripting one condition).
            --outdir)                OUTDIR="$2";                shift 2 ;;
            --load-condition)        LOAD_CONDITION="$2"; _load_condition_explicit=true; shift 2 ;;
            *) echo "[bench.sh] Unknown option: $1" >&2; exit 1 ;;
        esac
    done

    # Determine mode: session or single-condition.
    if [[ -n "$OUTDIR" ]]; then
        # Explicit --outdir → single-condition override (backward compat).
        SESSION_MODE=false
    elif [[ -n "$SESSION_STEM" ]]; then
        # Session stem provided → session mode.
        SESSION_MODE=true
    elif [[ -n "$LOAD_GEN_BIN" && "$_load_condition_explicit" == false ]]; then
        # load_gen provided without explicit condition → session mode.
        # SESSION_STEM must also be provided.
        SESSION_MODE=true
        if [[ -z "$SESSION_STEM" ]]; then
            echo "[bench.sh] ERROR: --session-stem is required in session mode." >&2
            echo "[bench.sh] Run with no arguments for interactive mode." >&2
            exit 1
        fi
    else
        # Fallback: single idle run.
        SESSION_MODE=false
        if [[ -z "$OUTDIR" ]]; then
            echo "[bench.sh] ERROR: --outdir or --session-stem is required in non-interactive mode." >&2
            echo "[bench.sh] Run with no arguments for interactive mode." >&2
            exit 1
        fi
    fi
fi

# ---------------------------------------------------------------------------
# run_one — run a single primitive in a single inter-trial mode.
# Depends on globals: OUTDIR, SUMMARY_CSV, SUMMARY_INITIALIZED, THREAD_COUNTS,
#                     ITERATIONS, WARMUP, INTER_TRIAL_NS, INTER_TRIAL_MEMSET_KB,
#                     RT_PRIORITY, BENCH_AFFINITY, BENCH_BIN,
#                     PRIMITIVES, SLEEPING_PRIMITIVES.
# ---------------------------------------------------------------------------

SUMMARY_CSV=""
SUMMARY_INITIALIZED=false

run_one() {
    local prim="$1" suffix="$2" itw_ns="$3" itw_kb="$4" n="$5"

    local samples_csv="${OUTDIR}/samples_${prim}_${n}t${suffix:+_${suffix}}.csv"

    local itw_args=()
    [[ "$itw_ns" -gt 0 ]] && itw_args+=(--inter-trial-ns        "$itw_ns")
    [[ "$itw_kb" -gt 0 ]] && itw_args+=(--inter-trial-memset-kb "$itw_kb")

    local rt_args=()
    [[ -n "$RT_PRIORITY" ]] && rt_args=(--rt-priority "$RT_PRIORITY")

    # Apply CPU affinity only at N=2; higher thread counts run unpinned so
    # the OS places the extra threads freely across available cores.
    local bench_prefix=()
    if [[ "$n" -eq 2 && -n "$BENCH_AFFINITY" ]] && command -v taskset &>/dev/null; then
        bench_prefix=(taskset -c "$BENCH_AFFINITY")
    fi

    echo "[bench.sh]   ${prim}_${n}t${suffix:+_${suffix}}"

    local tmp_summary
    tmp_summary=$(mktemp)
    rm -f "$tmp_summary"

    "${bench_prefix[@]}" "$BENCH_BIN" \
        --primitive  "$prim"          \
        --threads    "$n"             \
        --iterations "$ITERATIONS"    \
        --warmup     "$WARMUP"        \
        "${itw_args[@]}"              \
        "${rt_args[@]}"               \
        --output     "$samples_csv"   \
        --summary    "$tmp_summary"

    [[ -n "$suffix" ]] && sed -i "s/^${prim},/${prim}_${suffix},/g" "$samples_csv"

    if ! $SUMMARY_INITIALIZED; then
        head -1 "$tmp_summary" > "$SUMMARY_CSV"
        SUMMARY_INITIALIZED=true
    fi
    local row
    row=$(tail -1 "$tmp_summary")
    [[ -n "$suffix" ]] && row="${row/$prim/${prim}_${suffix}}"
    echo "$row" >> "$SUMMARY_CSV"

    rm -f "$tmp_summary"
}

# ---------------------------------------------------------------------------
# run_condition — run all primitives for one load condition.
# Sets OUTDIR, SUMMARY_CSV, SUMMARY_INITIALIZED before calling run_one.
# ---------------------------------------------------------------------------

run_condition() {
    local _cond="$1"

    # Derive output directory.
    local _outdir
    if $SESSION_MODE; then
        _outdir="${SESSION_STEM}_${_cond}"
    else
        _outdir="$OUTDIR"
    fi

    # Set globals for run_one.
    OUTDIR="$_outdir"
    SUMMARY_CSV="${_outdir}/summary.csv"
    SUMMARY_INITIALIZED=false

    mkdir -p "$_outdir"
    rm -f "$SUMMARY_CSV"

    echo
    echo "[bench.sh] ════ condition: ${_cond} ══════════════════════════════"
    echo "[bench.sh] Output → ${_outdir}/"
    echo "[bench.sh] Collecting run context..."

    local _kt_arg=()
    [[ -n "$KERNEL_TYPE" ]] && _kt_arg=(--kernel-type "$KERNEL_TYPE")

    local _sched_policy="sched-other"
    [[ -n "$RT_PRIORITY" ]] && _sched_policy="sched-fifo:${RT_PRIORITY}"

    "${SCRIPT_DIR}/tools/collect_runcontext.sh" \
        --outdir         "$_outdir"         \
        "${_kt_arg[@]}"                     \
        --load-condition "$_cond"           \
        --sched-policy   "$_sched_policy"   \
        --timestamp      "$(date +%Y-%m-%dT%H:%M:%S)"

    # Start load_gen with the appropriate CPU affinity for this condition.
    if [[ "$_cond" == "same-cpu" && -n "$LOAD_GEN_BIN" ]]; then
        start_load_gen "${LOAD_AFFINITY:-$BENCH_AFFINITY}"
    elif [[ "$_cond" == "diff-cpu" && -n "$LOAD_GEN_BIN" ]]; then
        start_load_gen "$DIFF_AFFINITY"
    fi

    # Run all thread counts × primitives × 3 inter-trial modes.
    # Sleeping primitives run at every thread count; spinning primitives at N=2 only.
    for _n in "${THREAD_COUNTS[@]}"; do
        local _run_prims
        if [[ "$_n" -eq 2 ]]; then
            _run_prims=("${PRIMITIVES[@]}")
        else
            _run_prims=("${SLEEPING_PRIMITIVES[@]}")
        fi
        echo "[bench.sh] Running ${#_run_prims[@]} primitives × 3 inter-trial modes" \
             "at ${_n} threads..."
        for _prim in "${_run_prims[@]}"; do
            run_one "$_prim" ""       0                    0                        "$_n"
            run_one "$_prim" "clock"  "$INTER_TRIAL_NS"    0                        "$_n"
            run_one "$_prim" "memset" 0                    "$INTER_TRIAL_MEMSET_KB" "$_n"
        done
    done

    # Concatenate all sample files (all thread counts, in order).
    echo "[bench.sh] Concatenating → ${_outdir}/samples_all.csv"
    local _header_written=false
    for _n in "${THREAD_COUNTS[@]}"; do
        local _concat_prims
        if [[ "$_n" -eq 2 ]]; then
            _concat_prims=("${PRIMITIVES[@]}")
        else
            _concat_prims=("${SLEEPING_PRIMITIVES[@]}")
        fi
        for _p in "${_concat_prims[@]}"; do
            for _s in "" "clock" "memset"; do
                local _f="${_outdir}/samples_${_p}_${_n}t${_s:+_${_s}}.csv"
                [[ -f "$_f" ]] || continue
                if ! $_header_written; then
                    head -1 "$_f" > "${_outdir}/samples_all.csv"
                    _header_written=true
                fi
                tail -n +2 "$_f" >> "${_outdir}/samples_all.csv"
            done
        done
    done

    # Stop load_gen if it was started for this condition.
    stop_load_gen
}

# ---------------------------------------------------------------------------
# Execute: session (3 conditions) or single-condition.
# ---------------------------------------------------------------------------

pin_cpufreq

if $SESSION_MODE; then
    _conditions=(idle)
    [[ -n "$LOAD_GEN_BIN" ]] && _conditions+=(same-cpu diff-cpu)
    _n_cond=${#_conditions[@]}
    for _ci in "${!_conditions[@]}"; do
        echo
        echo "[bench.sh] ── Run $(( _ci + 1 ))/${_n_cond} ──────────────────────────────────────────"
        run_condition "${_conditions[$_ci]}"
    done
else
    run_condition "$LOAD_CONDITION"
fi

# ---------------------------------------------------------------------------
# Done
# ---------------------------------------------------------------------------

echo
echo "[bench.sh] ════ Done ══════════════════════════════════════════════"
echo

if $SESSION_MODE; then
    echo "[bench.sh] Session directories:"
    for _c in idle same-cpu diff-cpu; do
        printf '  %s_%s/\n' "$SESSION_STEM" "$_c"
    done
else
    printf '  %s/\n' "$OUTDIR"
fi
echo

if $INTERACTIVE; then
    # Refresh session list and emit a ready-to-paste compare command.
    list_sessions
    if [[ ${#SESSION_STEMS[@]} -gt 0 ]]; then
        echo "[bench.sh] Compare command (all sessions on this machine):"
        printf '  ./compare.sh'
        for _stem in "${SESSION_STEMS[@]}"; do
            for _c in idle same-cpu diff-cpu; do
                [[ -d "${_stem}_${_c}" ]] && printf ' \\\n      --run %s_%s' "$_stem" "$_c"
            done
            # Handle old-style flat dirs.
            [[ -f "${_stem}/runcontext.json" && ! -d "${_stem}_idle" ]] \
                && printf ' \\\n      --run %s' "$_stem"
        done
        printf ' \\\n      --outdir plots/out\n'
    fi
    echo
else
    if $SESSION_MODE; then
        echo "[bench.sh] To plot:"
        printf '  ./compare.sh'
        for _c in idle same-cpu diff-cpu; do
            printf ' \\\n      --run %s_%s' "$SESSION_STEM" "$_c"
        done
        printf ' \\\n      --outdir plots/out\n'
    else
        echo "[bench.sh] To plot: ./compare.sh --run ${OUTDIR} [--run <other>...] --outdir plots/out"
    fi
fi
