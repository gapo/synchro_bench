#pragma once
#include <cstdint>
#include <string>

struct BenchmarkConfig {
    int  n_threads    = 2;      // 1 signaler + (n_threads-1) waiters
    int  n_iterations = 10000;  // measured iterations
    int  n_warmup     = 100;    // excluded from statistics

    // Inter-trial work — executed by the signaler after collecting acks,
    // before recording signal_time.  Gives waiters time to re-enter their
    // blocking call so iterations measure genuine wakeup latency.
    int64_t inter_trial_ns        = 0;  // VDSO clock_gettime spin-poll duration
    int     inter_trial_memset_kb = 0;  // private buffer memset size (KB)

    // RT scheduling — applies SCHED_FIFO to the signaler and all waiter threads.
    // Enable via --rt-priority N (requires CAP_SYS_NICE or root).
    // busy_wait_atomic requires separate CPUs when rt_enabled: SCHED_FIFO
    // same-priority threads do not preempt each other, so a spinning waiter
    // on the same CPU as the signaler will deadlock.
    bool rt_enabled  = false;
    int  rt_priority = 80;      // SCHED_FIFO priority for all benchmark threads

    // CSV output (empty = disabled)
    std::string samples_file;   // per-sample CSV
    std::string summary_file;   // summary CSV (append-friendly)
};
