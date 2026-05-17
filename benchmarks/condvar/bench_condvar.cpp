#include "bench_condvar.hpp"
#include "inter_trial.hpp"
#include "rt_sched.hpp"

#include <condition_variable>
#include <mutex>
#include <thread>
#include <time.h>
#include <vector>

// ---------------------------------------------------------------------------
// Shared state: 1 signaler + N waiters.
//
// Protocol per iteration i:
//   1. Signaler waits until acks_remaining == 0  (all waiters finished i-1).
//   2. Signaler records signal_time, sets acks_remaining = n_waiters, gen = i+1,
//      then notify_all().
//   3. Each waiter wakes, records t_wake, computes latency INSIDE the lock
//      (so signal_time cannot be overwritten before all waiters read it),
//      decrements acks_remaining, then notify_all() to potentially unblock
//      the signaler.
// ---------------------------------------------------------------------------
struct CondvarState {
    std::mutex              mtx;
    std::condition_variable cv;
    int                     gen            = 0;
    int                     acks_remaining = 0;
    struct timespec         signal_time{};
};

static inline int64_t diff_ns(const struct timespec& a, const struct timespec& b) {
    return (b.tv_sec  - a.tv_sec)  * INT64_C(1'000'000'000)
         + (b.tv_nsec - a.tv_nsec);
}

// ---------------------------------------------------------------------------

class CondvarBenchmark : public BenchmarkBase {
public:
    std::string name()        const override { return "condvar"; }
    std::string description() const override {
        return "std::condition_variable notify_all/wait (1 signaler, N-1 waiters)";
    }

    LatencyStats run(const BenchmarkConfig& cfg) override {
        const int total     = cfg.n_warmup + cfg.n_iterations;
        const int n_waiters = cfg.n_threads - 1;   // >= 1 enforced by main()

        CondvarState state;

        // per-waiter sample storage; indexed [waiter][iteration]
        std::vector<std::vector<int64_t>> per_waiter(
            static_cast<size_t>(n_waiters),
            std::vector<int64_t>(static_cast<size_t>(total)));

        // ---- Waiter threads -----------------------------------------------
        std::vector<std::thread> waiter_threads;
        waiter_threads.reserve(static_cast<size_t>(n_waiters));

        for (int w = 0; w < n_waiters; ++w) {
            waiter_threads.emplace_back([&, w]() {
                int last_gen = 0;
                for (int i = 0; i < total; ++i) {
                    struct timespec t_wake{};
                    {
                        std::unique_lock<std::mutex> lk(state.mtx);
                        state.cv.wait(lk, [&]{ return state.gen > last_gen; });
                        clock_gettime(CLOCK_MONOTONIC, &t_wake);
                        // Compute latency inside the lock so signal_time cannot
                        // be overwritten by the signaler's next iteration.
                        per_waiter[static_cast<size_t>(w)][static_cast<size_t>(i)] =
                            diff_ns(state.signal_time, t_wake);
                        last_gen = state.gen;
                        --state.acks_remaining;
                    }
                    state.cv.notify_all();
                }
            });
        }

        if (cfg.rt_enabled)
            for (auto& t : waiter_threads)
                set_thread_rt(t.native_handle(), cfg.rt_priority);

        // ---- Signaler (caller's thread) ------------------------------------
        InterTrialWork itw;
        itw.init(cfg);

        for (int i = 0; i < total; ++i) {
            // Wait until all waiters have ack'd the previous iteration.
            {
                std::unique_lock<std::mutex> lk(state.mtx);
                state.cv.wait(lk, [&]{ return state.acks_remaining == 0; });
            }
            itw.run(cfg);
            {
                std::lock_guard<std::mutex> lk(state.mtx);
                clock_gettime(CLOCK_MONOTONIC, &state.signal_time);
                state.acks_remaining = n_waiters;
                state.gen = i + 1;
            }
            state.cv.notify_all();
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

std::unique_ptr<BenchmarkBase> create_condvar_benchmark() {
    return std::make_unique<CondvarBenchmark>();
}
