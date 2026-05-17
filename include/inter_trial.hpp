#pragma once
#include "benchmark_config.hpp"

#include <cstdint>
#include <cstring>
#include <time.h>
#include <vector>

// ---------------------------------------------------------------------------
// InterTrialWork — synthetic work executed by the signaler after collecting
// all acks from the previous iteration, before recording signal_time.
//
// Purpose: ensure waiters have re-entered their blocking call before the next
// signal is posted.  Without this, a fast signaler can post before the waiter
// has looped back, producing near-zero "fast-path" latency samples that
// contaminate the distribution.
//
// Two modes, independently configurable, run sequentially if both are set:
//
//   inter_trial_memset_kb > 0
//     memset a private (signaler-only) buffer of the given size.  Models
//     real producer work (clearing a ring-buffer slot, preparing a payload).
//     The buffer is first-touched at init() so steady-state hits L2/L3.
//
//   inter_trial_ns > 0
//     Spin-poll clock_gettime(CLOCK_MONOTONIC) until at least N nanoseconds
//     of wall time have elapsed.  On Linux this is a VDSO call (~15–30 ns
//     per call, no syscall).  Duration is controlled directly in nanoseconds
//     rather than in "loop counts whose meaning varies by CPU."
//
// Usage:
//   InterTrialWork itw;
//   itw.init(cfg);                    // once, before the benchmark loop
//   // ... inside signaler loop, after collecting acks:
//   itw.run(cfg);                     // runs the configured work
//   clock_gettime(..., &signal_time); // timestamp is recorded after the work
// ---------------------------------------------------------------------------

static inline int64_t itw_diff_ns(const struct timespec& a,
                                   const struct timespec& b) {
    return (b.tv_sec  - a.tv_sec)  * INT64_C(1'000'000'000)
         + (b.tv_nsec - a.tv_nsec);
}

struct InterTrialWork {
    std::vector<char> buf;

    void init(const BenchmarkConfig& cfg) {
        if (cfg.inter_trial_memset_kb > 0) {
            buf.resize(static_cast<std::size_t>(cfg.inter_trial_memset_kb) * 1024);
            std::memset(buf.data(), 0, buf.size());  // first-touch
        }
    }

    void run(const BenchmarkConfig& cfg) {
        if (!buf.empty())
            std::memset(buf.data(), 0, buf.size());

        if (cfg.inter_trial_ns > 0) {
            struct timespec t0, t1;
            clock_gettime(CLOCK_MONOTONIC, &t0);
            do { clock_gettime(CLOCK_MONOTONIC, &t1); }
            while (itw_diff_ns(t0, t1) < cfg.inter_trial_ns);
        }
    }
};
