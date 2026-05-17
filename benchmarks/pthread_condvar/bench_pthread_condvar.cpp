#include "bench_pthread_condvar.hpp"
#include "inter_trial.hpp"
#include "rt_sched.hpp"

#include <pthread.h>
#include <stdexcept>
#include <thread>
#include <time.h>
#include <vector>

// ---------------------------------------------------------------------------
// RAII wrappers for raw POSIX primitives.
// ---------------------------------------------------------------------------

struct PthreadMutex {
    pthread_mutex_t m;

    explicit PthreadMutex() {
        if (pthread_mutex_init(&m, nullptr) != 0)
            throw std::runtime_error("pthread_mutex_init() failed");
    }
    ~PthreadMutex() { pthread_mutex_destroy(&m); }

    PthreadMutex(const PthreadMutex&)            = delete;
    PthreadMutex& operator=(const PthreadMutex&) = delete;

    void lock()   { pthread_mutex_lock(&m); }
    void unlock() { pthread_mutex_unlock(&m); }
};

// RAII lock guard for PthreadMutex.
struct PthreadLock {
    PthreadMutex& mx;
    explicit PthreadLock(PthreadMutex& mx) : mx(mx) { mx.lock(); }
    ~PthreadLock() { mx.unlock(); }
};

struct PthreadCond {
    pthread_cond_t c;

    // Use CLOCK_MONOTONIC so timed waits (future use) are not affected by
    // wall-clock adjustments.  plain wait/signal are unaffected by the clock
    // choice, but it's good hygiene to set it explicitly.
    explicit PthreadCond() {
        pthread_condattr_t attr;
        pthread_condattr_init(&attr);
        pthread_condattr_setclock(&attr, CLOCK_MONOTONIC);
        int r = pthread_cond_init(&c, &attr);
        pthread_condattr_destroy(&attr);
        if (r != 0)
            throw std::runtime_error("pthread_cond_init() failed");
    }
    ~PthreadCond() { pthread_cond_destroy(&c); }

    PthreadCond(const PthreadCond&)            = delete;
    PthreadCond& operator=(const PthreadCond&) = delete;

    void wait(PthreadMutex& mx)  { pthread_cond_wait(&c, &mx.m); }
    void notify_one()            { pthread_cond_signal(&c); }
    void notify_all()            { pthread_cond_broadcast(&c); }
};

// ---------------------------------------------------------------------------
// Shared state: 1 signaler + N waiters.
//
// Same gen/ack protocol as the std::condition_variable benchmark:
//   1. Signaler waits until acks_remaining == 0.
//   2. Signaler records signal_time, sets acks_remaining = n_waiters,
//      increments gen, then pthread_cond_broadcast().
//   3. Each waiter wakes (pthread_cond_wait loop on gen > last_gen),
//      records t_wake, computes latency INSIDE the lock, decrements
//      acks_remaining, then pthread_cond_broadcast() for the signaler.
//
// Computing latency inside the lock ensures signal_time is stable:
// the signaler cannot overwrite it until all acks_remaining reach zero.
// ---------------------------------------------------------------------------
struct PthreadCVState {
    PthreadMutex    mtx;
    PthreadCond     cv;
    int             gen            = 0;
    int             acks_remaining = 0;
    struct timespec signal_time{};
};

static inline int64_t diff_ns(const struct timespec& a, const struct timespec& b) {
    return (b.tv_sec  - a.tv_sec)  * INT64_C(1'000'000'000)
         + (b.tv_nsec - a.tv_nsec);
}

// ---------------------------------------------------------------------------

class PthreadCondvarBenchmark : public BenchmarkBase {
public:
    std::string name()        const override { return "pthread_condvar"; }
    std::string description() const override {
        return "pthread_cond_broadcast/wait + CLOCK_MONOTONIC (1 signaler, N-1 waiters)";
    }

    LatencyStats run(const BenchmarkConfig& cfg) override {
        const int total     = cfg.n_warmup + cfg.n_iterations;
        const int n_waiters = cfg.n_threads - 1;   // >= 1 enforced by main()

        PthreadCVState state;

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
                        PthreadLock lk(state.mtx);
                        while (state.gen <= last_gen)
                            state.cv.wait(state.mtx);
                        clock_gettime(CLOCK_MONOTONIC, &t_wake);
                        // Compute inside the lock — prevents signaler from
                        // overwriting signal_time before all waiters read it.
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
            {
                PthreadLock lk(state.mtx);
                while (state.acks_remaining != 0)
                    state.cv.wait(state.mtx);
            }
            itw.run(cfg);
            {
                PthreadLock lk(state.mtx);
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

std::unique_ptr<BenchmarkBase> create_pthread_condvar_benchmark() {
    return std::make_unique<PthreadCondvarBenchmark>();
}
