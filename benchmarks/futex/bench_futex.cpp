#include "bench_futex.hpp"
#include "inter_trial.hpp"
#include "rt_sched.hpp"

#include <atomic>
#include <climits>
#include <cstdint>
#include <sys/syscall.h>
#include <time.h>
#include <thread>
#include <unistd.h>
#include <vector>

// ---------------------------------------------------------------------------
// Raw futex syscall.
//
//   FUTEX_WAIT_PRIVATE = 128  (FUTEX_WAIT | FUTEX_PRIVATE_FLAG)
//   FUTEX_WAKE_PRIVATE = 129  (FUTEX_WAKE | FUTEX_PRIVATE_FLAG)
//
// FUTEX_PRIVATE_FLAG: word is not shared across processes → faster intra-
// process hash-table bucket with no cross-process locking overhead.
// ---------------------------------------------------------------------------
static constexpr int FUTEX_WAIT_PRIVATE = 128;
static constexpr int FUTEX_WAKE_PRIVATE = 129;

// val meaning depends on op:
//   FUTEX_WAIT: expected value of *uaddr (block if *uaddr == val)
//   FUTEX_WAKE: max number of waiters to wake
static inline long futex_op(std::atomic<uint32_t>* uaddr, int op, uint32_t val) {
    return ::syscall(SYS_futex,
                     reinterpret_cast<uint32_t*>(uaddr),
                     op, val,
                     /*timeout=*/nullptr,
                     /*uaddr2=*/nullptr,
                     /*val3=*/0);
}

// ---------------------------------------------------------------------------
// Generation-based broadcast futex.
//
// Signaler increments gen (release), then wakes all waiters.
// Waiter loads gen; if already advanced, fast-path returns without entering
// the kernel (same observable bimodality as the original CAS design).
// Multiple waiters can all read the same gen advancement simultaneously —
// no CAS ownership race.
//
// Memory ordering:
//   post_all() — release store of gen pairs with acquire load in wait().
//   signal_time is written before post_all(), so it is visible to any waiter
//   that successfully acquires via wait().
// ---------------------------------------------------------------------------
struct FutexGen {
    std::atomic<uint32_t> gen{0};

    uint32_t post_all() {
        uint32_t next = gen.fetch_add(1, std::memory_order_release) + 1;
        // Wake all blocked waiters (val = max waiters to wake for FUTEX_WAKE).
        futex_op(&gen, FUTEX_WAKE_PRIVATE, static_cast<uint32_t>(INT_MAX));
        return next;
    }

    // Blocks until gen != expected.  Returns the new gen value.
    // Fast path: if gen already advanced before entering kernel, returns
    // immediately (~load latency, no syscall).
    uint32_t wait(uint32_t expected) {
        while (true) {
            uint32_t cur = gen.load(std::memory_order_acquire);
            if (cur != expected) return cur;
            // Block only if gen is still == expected.  EAGAIN / EINTR → retry.
            futex_op(&gen, FUTEX_WAIT_PRIVATE, expected);
        }
    }
};

// ---------------------------------------------------------------------------
// Countdown futex: signaler waits until n_waiters threads have each called
// dec() once.  Used as the ack mechanism.
// ---------------------------------------------------------------------------
struct FutexCountdown {
    std::atomic<uint32_t> n{0};

    void set(uint32_t count) { n.store(count, std::memory_order_release); }

    void dec() {
        if (n.fetch_sub(1, std::memory_order_acq_rel) == 1) {
            // We were the last — wake the signaler (val=1: wake at most 1).
            futex_op(&n, FUTEX_WAKE_PRIVATE, /*val=*/1);
        }
    }

    void wait_zero() {
        while (true) {
            uint32_t v = n.load(std::memory_order_acquire);
            if (v == 0) return;
            // Block if n is still v (nonzero).  EAGAIN / EINTR → retry.
            futex_op(&n, FUTEX_WAIT_PRIVATE, v);
        }
    }
};

// ---------------------------------------------------------------------------
// Shared state.
// ---------------------------------------------------------------------------
struct FutexState {
    FutexGen        sig;
    FutexCountdown  ack;
    struct timespec signal_time{};
};

static inline int64_t diff_ns(const struct timespec& a, const struct timespec& b) {
    return (b.tv_sec  - a.tv_sec)  * INT64_C(1'000'000'000)
         + (b.tv_nsec - a.tv_nsec);
}

// ---------------------------------------------------------------------------

class FutexBenchmark : public BenchmarkBase {
public:
    std::string name()        const override { return "futex"; }
    std::string description() const override {
        return "raw futex(2) generation-based broadcast (1 signaler, N-1 waiters)";
    }

    LatencyStats run(const BenchmarkConfig& cfg) override {
        const int total     = cfg.n_warmup + cfg.n_iterations;
        const int n_waiters = cfg.n_threads - 1;   // >= 1 enforced by main()

        FutexState state;

        std::vector<std::vector<int64_t>> per_waiter(
            static_cast<size_t>(n_waiters),
            std::vector<int64_t>(static_cast<size_t>(total)));

        // ---- Waiter threads -----------------------------------------------
        std::vector<std::thread> waiter_threads;
        waiter_threads.reserve(static_cast<size_t>(n_waiters));

        for (int w = 0; w < n_waiters; ++w) {
            waiter_threads.emplace_back([&, w]() {
                uint32_t last_gen = 0;
                for (int i = 0; i < total; ++i) {
                    // Fast path: if signaler already posted, load returns
                    // immediately without a syscall (~load + branch latency).
                    last_gen = state.sig.wait(last_gen);

                    struct timespec t_wake{};
                    clock_gettime(CLOCK_MONOTONIC, &t_wake);

                    per_waiter[static_cast<size_t>(w)][static_cast<size_t>(i)] =
                        diff_ns(state.signal_time, t_wake);

                    state.ack.dec();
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
            if (i > 0)
                state.ack.wait_zero();

            itw.run(cfg);

            // Prepare ack counter BEFORE posting (release in post_all carries
            // both signal_time and the ack initialisation forward).
            state.ack.set(static_cast<uint32_t>(n_waiters));
            clock_gettime(CLOCK_MONOTONIC, &state.signal_time);
            state.sig.post_all();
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

std::unique_ptr<BenchmarkBase> create_futex_benchmark() {
    return std::make_unique<FutexBenchmark>();
}
