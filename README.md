# synchro_bench

Benchmark suite measuring signal-to-wakeup latency of Linux thread synchronization primitives. Targets x86_64 and arm64, standard and PREEMPT_RT kernels.

Companion to the ELC 2026 talk "Microseconds Matter: Benchmarking Thread Synchronization".

## Primitives

| Name | Mechanism |
|------|-----------|
| `condvar` | `std::condition_variable` + `notify_all` |
| `pthread_condvar` | `pthread_cond_broadcast` + `CLOCK_MONOTONIC` condattr |
| `eventfd` | per-waiter `EFD_SEMAPHORE` fds |
| `posix_sem` | per-waiter `sem_post` |
| `futex` | generation-based `FUTEX_WAKE_PRIVATE(INT_MAX)` broadcast |

## Build

Requires CMake ≥ 3.16 and a C++17 compiler.

```bash
cmake -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j$(nproc)
```

Binaries: `build/synchro_bench`, `build/load_gen/load_gen`.

## Run a single primitive

`--threads N` means 1 signaler + N−1 waiters (minimum 2). All primitives implement true fan-out: the signaler wakes all waiters each iteration and waits for all acks before proceeding.

```bash
./build/synchro_bench --list

./build/synchro_bench \
    --primitive condvar \
    --threads 2 \
    --iterations 10000 \
    --warmup 100 \
    --output plots/samples_condvar_2t.csv \
    --summary plots/summary.csv

# SCHED_FIFO (requires root or CAP_SYS_NICE):
sudo ./build/synchro_bench --primitive futex --threads 2 --iterations 10000 --rt-priority 80
```

## Full benchmark session (recommended)

`bench.sh` runs all primitives across three load conditions (idle, same-cpu load, diff-cpu load) and writes a `runcontext.json` sidecar capturing platform and kernel metadata.

```bash
# Interactive mode — prompts for settings, then runs all three conditions:
./bench.sh

# Non-interactive (scripting):
./bench.sh \
    --session-stem plots/x86_64-mymachine/$(date +%Y%m%d-%H%M%S)_non-rt_idle \
    --iterations 1000000 \
    --thread-counts 2,4,8,16 \
    --load-gen-bin ./build/load_gen/load_gen \
    --load-affinity 0,1 \
    --diff-affinity 2,3

# With SCHED_FIFO:
sudo ./bench.sh --session-stem plots/... --rt-priority 80 --load-gen-bin ./build/load_gen/load_gen
```

Output per condition directory: `runcontext.json`, `samples_<prim>_<N>t.csv`, `samples_all.csv`, `summary.csv`.

## Load generator

Simulates a loaded system during benchmarking. Run as a background process:

```bash
./build/load_gen/load_gen \
    --cpu-threads 2 --cpu-affinity 0,1 \
    --cpu-duty-cycle 80 --irq-hz 1000 \
    --pid-file /tmp/load_gen.pid &

# ... run benchmark ...

kill $(cat /tmp/load_gen.pid)
```

`--irq-hz N` delivers `SIGUSR1` at N Hz per load thread via `CLOCK_MONOTONIC` POSIX timers, exercising the same kernel paths as interrupt delivery.

## Generate plots

Requires Python with `matplotlib` and `numpy`:

```bash
pip install -r tools/requirements.txt
```

`compare.sh` discovers runs and generates per-primitive timeseries/histograms and cross-variant bar charts.

```bash
# Auto-discover all runs under a machine directory:
./compare.sh --parent plots/x86_64-mymachine --outdir plots/out

# Explicit runs:
./compare.sh \
    --run plots/x86_64-mymachine/20260502-180000_non-rt_idle \
    --run plots/x86_64-mymachine/20260502-180000_rt_fifo80_idle \
    --outdir plots/out
```

Runs sharing the same `(arch, machine_id)` are grouped into one output directory; variants are overlaid as separate series. The first run is the heatmap baseline.

## Cross-machine workflow

```bash
# 1. On the target (e.g. arm64 embedded board):
./bench.sh --session-stem plots/arm64-board/...

# 2. Transfer the run directory to a dev machine with Python.
# 3. On the dev machine:
./compare.sh --parent plots/arm64-board --outdir plots/out
```

## CSV formats

**Samples** (`samples_<prim>_<N>t.csv`):
```
primitive,n_threads,iteration,latency_ns
```
Rows are in iteration order (not sorted) — timeseries plots depend on this.

**Summary** (`summary.csv`):
```
primitive,n_threads,n_samples,min_us,mean_us,p50_us,p95_us,p99_us,p999_us,max_us,stddev_us
```
Append-friendly; all latency values in µs.

## Measurement design

Latency = time from `clock_gettime(CLOCK_MONOTONIC)` just before the signal to `clock_gettime(CLOCK_MONOTONIC)` just after wakeup in each waiter. Post-warmup samples from all waiters are merged interleaved-by-iteration into the output CSV.

## Adding a primitive

1. Create `benchmarks/<name>/bench_<name>.{hpp,cpp}` and `benchmarks/<name>/CMakeLists.txt`
2. Add `add_subdirectory(<name>)` in `benchmarks/CMakeLists.txt`
3. Add `bench_<name>` to `target_link_libraries(synchro_bench …)` in the root `CMakeLists.txt`
4. `#include "bench_<name>.hpp"` and register in `make_all_benchmarks()` in `src/main.cpp`
