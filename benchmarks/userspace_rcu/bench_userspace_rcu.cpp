#include "bench_userspace_rcu.hpp"
#include "inter_trial.hpp"
#include "rt_sched.hpp"

// urcu-memb flavor: rcu_read_lock/unlock emit full memory barriers.
// All threads must call rcu_register_thread() before any RCU call.
#define RCU_MEMB
#include <urcu.h>

#include <atomic>
#include <cerrno>
#include <cstdint>
#include <memory>
#include <semaphore.h>
#include <stdexcept>
#include <thread>
#include <time.h>
#include <vector>

static inline int64_t diff_ns(const struct timespec& a, const struct timespec& b) {
    return (b.tv_sec  - a.tv_sec)  * INT64_C(1'000'000'000)
         + (b.tv_nsec - a.tv_nsec);
}

// ---------------------------------------------------------------------------
// Shared state: 1 signaler + N waiters.
//
// gen       — generation counter; signaler release-stores i+1 to publish.
//             Waiters spin inside rcu_read_lock/unlock until gen advances.
// ack       — EFD-style ack: each waiter posts once after recording latency
//             and calling rcu_read_unlock(). Signaler waits n_waiters times.
// signal_time — written by signaler just before gen update; read by waiters
//               after detecting the new gen (visibility guaranteed by the
//               release/acquire pairing on gen).
//
// Latency = t_wake − signal_time.
// Measures: time for waiter to observe the published generation while holding
// an RCU read-side lock — i.e. busy_wait_atomic overhead + rcu_read_lock/
// rcu_read_unlock memory-barrier cost.
// ---------------------------------------------------------------------------
struct UrcuState {
    alignas(64) std::atomic<uint32_t> gen{0};
    sem_t            ack;
    struct timespec  signal_time{};
};

class UrcuBenchmark : public BenchmarkBase {
public:
    std::string name()        const override { return "userspace_rcu"; }
    std::string description() const override {
        return "Userspace RCU (urcu-memb): spin under rcu_read_lock/unlock on a generation counter";
    }

    LatencyStats run(const BenchmarkConfig& cfg) override {
        const int total     = cfg.n_warmup + cfg.n_iterations;
        const int n_waiters = cfg.n_threads - 1;

        UrcuState state;
        if (sem_init(&state.ack, /*pshared=*/0, 0) != 0)
            throw std::runtime_error("sem_init failed");

        std::vector<std::vector<int64_t>> per_waiter(
            static_cast<size_t>(n_waiters),
            std::vector<int64_t>(static_cast<size_t>(total)));

        // ---- Waiter threads -----------------------------------------------
        std::vector<std::thread> waiter_threads;
        waiter_threads.reserve(static_cast<size_t>(n_waiters));

        for (int w = 0; w < n_waiters; ++w) {
            waiter_threads.emplace_back([&, w]() {
                rcu_register_thread();

                uint32_t expected = 0;
                for (int i = 0; i < total; ++i) {
                    expected = static_cast<uint32_t>(i + 1);

                    rcu_read_lock();
                    while (state.gen.load(std::memory_order_acquire) != expected)
                        ;
                    struct timespec t_wake{};
                    clock_gettime(CLOCK_MONOTONIC, &t_wake);
                    per_waiter[static_cast<size_t>(w)][static_cast<size_t>(i)] =
                        diff_ns(state.signal_time, t_wake);
                    rcu_read_unlock();

                    int r;
                    do { r = sem_post(&state.ack); } while (r != 0 && errno == EINTR);
                }

                rcu_unregister_thread();
            });
        }

        if (cfg.rt_enabled)
            for (auto& t : waiter_threads)
                set_thread_rt(t.native_handle(), cfg.rt_priority);

        // ---- Signaler (caller's thread) ------------------------------------
        rcu_register_thread();

        InterTrialWork itw;
        itw.init(cfg);

        for (int i = 0; i < total; ++i) {
            // Wait for all n_waiters acks from the previous iteration.
            // Acks are posted after rcu_read_unlock(), so signal_time is safe
            // to overwrite — all readers have already exited their CS.
            if (i > 0)
                for (int w = 0; w < n_waiters; ++w) {
                    int r;
                    do { r = sem_wait(&state.ack); } while (r != 0 && errno == EINTR);
                }

            itw.run(cfg);

            clock_gettime(CLOCK_MONOTONIC, &state.signal_time);
            state.gen.store(static_cast<uint32_t>(i + 1), std::memory_order_release);
        }

        // Drain final-iteration acks before joining.
        for (int w = 0; w < n_waiters; ++w) {
            int r;
            do { r = sem_wait(&state.ack); } while (r != 0 && errno == EINTR);
        }

        rcu_unregister_thread();

        for (auto& t : waiter_threads) t.join();
        sem_destroy(&state.ack);

        // ---- Collect post-warmup samples, interleaved by iteration ---------
        LatencyStats stats;
        for (int i = cfg.n_warmup; i < total; ++i)
            for (int w = 0; w < n_waiters; ++w)
                stats.record(per_waiter[static_cast<size_t>(w)][static_cast<size_t>(i)]);
        stats.finalize();
        return stats;
    }
};

std::unique_ptr<BenchmarkBase> create_userspace_rcu_benchmark() {
    return std::make_unique<UrcuBenchmark>();
}
