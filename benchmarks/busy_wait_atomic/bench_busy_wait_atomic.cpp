#include "bench_busy_wait_atomic.hpp"
#include "rt_sched.hpp"

#include <atomic>
#include <cstdint>
#include <thread>
#include <time.h>
#include <vector>

// ---------------------------------------------------------------------------
// CPU spin hint.
//
// x86: PAUSE — reduces power, avoids memory-order-violation pipeline flushes
//      on the spin loop's load-compare-branch.
// arm64: YIELD — hints the core that this thread is a spin-wait, allowing
//        SMT siblings to run. Semantically a NOP, but keeps the pipeline
//        from being fully occupied by the spin loop.
// ---------------------------------------------------------------------------
static inline void cpu_relax() {
#if defined(__x86_64__) || defined(__i386__)
    __asm__ volatile("pause" ::: "memory");
#elif defined(__aarch64__) || defined(__arm__)
    __asm__ volatile("yield" ::: "memory");
#else
    std::atomic_thread_fence(std::memory_order_seq_cst);
#endif
}

// ---------------------------------------------------------------------------
// Per-waiter signal slot — one cache line each.
//
// Each of the N−1 waiters spins on its own slot, so they never contend on
// a shared cache line.  Without this padding all waiters would hammer the
// same line, inflating measured latency and adding artificial serialisation.
// ---------------------------------------------------------------------------
struct alignas(64) SignalSlot {
    std::atomic<uint32_t> gen{0};
};

static inline int64_t diff_ns(const struct timespec& a, const struct timespec& b) {
    return (b.tv_sec  - a.tv_sec)  * INT64_C(1'000'000'000)
         + (b.tv_nsec - a.tv_nsec);
}

// ---------------------------------------------------------------------------
// Protocol (per iteration):
//
//  Signaler:
//    1. Spin until ack_count == 0 (all waiters have acked the previous round).
//    2. Re-arm ack_count = n_waiters (relaxed; ordered by next release store).
//    3. Record signal_time.
//    4. Release-store ++gen into every waiter's SignalSlot.  The release
//       carries signal_time to each waiter via the C++ happens-before rule.
//
//  Waiter w:
//    1. Spin (acquire-load) on sig[w].gen until it equals the expected value.
//    2. Record t_wake; compute and store latency.
//    3. Release fetch_sub on ack_count; last waiter to touch 0 lets the
//       signaler proceed.
//
// No syscalls, no kernel involvement — this measures the scheduling+cache
// floor: the minimum observable wakeup latency on the platform.
// ---------------------------------------------------------------------------

class BusyWaitAtomicBenchmark : public BenchmarkBase {
public:
    std::string name()        const override { return "busy_wait_atomic"; }
    std::string description() const override {
        return "per-waiter atomic spin (no syscall) — latency floor (1 signaler, N-1 waiters)";
    }

    LatencyStats run(const BenchmarkConfig& cfg) override {
        const int total     = cfg.n_warmup + cfg.n_iterations;
        const int n_waiters = cfg.n_threads - 1;   // >= 1 enforced by main()

        // Cache-line-padded per-waiter signal slots.
        std::vector<SignalSlot> sig(static_cast<size_t>(n_waiters));

        // Plain struct — not atomic.  Safe: signal_time is written before the
        // release stores on sig[w].gen; the release/acquire pair on sig[w].gen
        // makes signal_time visible to the waiter after it exits the spin loop.
        struct timespec signal_time{};

        // Ack countdown on its own cache line so the signaler's spin does not
        // interfere with the waiters' signal slots.
        alignas(64) std::atomic<int> ack_count{0};

        std::vector<std::vector<int64_t>> per_waiter(
            static_cast<size_t>(n_waiters),
            std::vector<int64_t>(static_cast<size_t>(total)));

        // ---- Waiter threads -----------------------------------------------
        std::vector<std::thread> waiter_threads;
        waiter_threads.reserve(static_cast<size_t>(n_waiters));

        for (int w = 0; w < n_waiters; ++w) {
            waiter_threads.emplace_back([&, w]() {
                uint32_t expected = 0;
                for (int i = 0; i < total; ++i) {
                    ++expected;

                    // Spin until the signaler posts this generation.
                    // The acquire load synchronizes with the signaler's release
                    // store, making signal_time visible once we exit.
                    while (sig[static_cast<size_t>(w)].gen.load(
                               std::memory_order_acquire) != expected) {
                        cpu_relax();
                    }

                    struct timespec t_wake{};
                    clock_gettime(CLOCK_MONOTONIC, &t_wake);

                    per_waiter[static_cast<size_t>(w)][static_cast<size_t>(i)] =
                        diff_ns(signal_time, t_wake);

                    // Ack.  Release so the signaler's acquire load of 0
                    // synchronizes with our read of signal_time above.
                    ack_count.fetch_sub(1, std::memory_order_release);
                }
            });
        }

        if (cfg.rt_enabled)
            for (auto& t : waiter_threads)
                set_thread_rt(t.native_handle(), cfg.rt_priority);

        // ---- Signaler (caller's thread) ------------------------------------
        uint32_t gen = 0;
        for (int i = 0; i < total; ++i) {
            // Wait for all acks from the previous iteration (skip first).
            if (i > 0) {
                while (ack_count.load(std::memory_order_acquire) != 0)
                    cpu_relax();
            }

            // Re-arm ack counter (relaxed — ordering is provided by the
            // upcoming release stores on sig[w].gen).
            ack_count.store(n_waiters, std::memory_order_relaxed);

            ++gen;
            clock_gettime(CLOCK_MONOTONIC, &signal_time);

            // Post to every waiter.  Each release store is the happens-before
            // edge that carries signal_time to that waiter.
            for (int w = 0; w < n_waiters; ++w)
                sig[static_cast<size_t>(w)].gen.store(gen, std::memory_order_release);
        }

        for (auto& t : waiter_threads) t.join();

        // ---- Collect post-warmup samples, interleaved by iteration ---------
        LatencyStats stats;
        for (int i = cfg.n_warmup; i < total; ++i)
            for (int w = 0; w < n_waiters; ++w)
                stats.record(per_waiter[static_cast<size_t>(w)][static_cast<size_t>(i)]);
        stats.finalize();
        return stats;
    }
};

// ---------------------------------------------------------------------------

std::unique_ptr<BenchmarkBase> create_busy_wait_atomic_benchmark() {
    return std::make_unique<BusyWaitAtomicBenchmark>();
}
