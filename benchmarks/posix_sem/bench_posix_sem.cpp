#include "bench_posix_sem.hpp"
#include "inter_trial.hpp"
#include "rt_sched.hpp"

#include <cerrno>
#include <cstdint>
#include <memory>
#include <semaphore.h>
#include <stdexcept>
#include <thread>
#include <time.h>
#include <vector>

// ---------------------------------------------------------------------------
// RAII wrapper for a POSIX unnamed semaphore (pshared = 0, intra-process).
// ---------------------------------------------------------------------------
struct Sem {
    sem_t s;

    explicit Sem(unsigned int initial_value = 0) {
        if (sem_init(&s, /*pshared=*/0, initial_value) != 0)
            throw std::runtime_error("sem_init() failed");
    }
    ~Sem() { sem_destroy(&s); }

    Sem(const Sem&)            = delete;
    Sem& operator=(const Sem&) = delete;

    void post() {
        if (sem_post(&s) != 0)
            throw std::runtime_error("sem_post() failed");
    }

    void wait() {
        int r;
        do { r = sem_wait(&s); } while (r != 0 && errno == EINTR);
        if (r != 0)
            throw std::runtime_error("sem_wait() failed");
    }
};

// ---------------------------------------------------------------------------
// Shared state: 1 signaler + N waiters.
//
// sem_sigs[w] — signaler → waiter w   (one semaphore per waiter)
// sem_ack     — waiter w → signaler   (shared; signaler waits n_waiters times)
//
// Ordering guarantee: signal_time written before sem_post(sem_sigs[w]).
// sem_post() is the happens-before edge; sem_wait() cannot return until after
// the post completes, making signal_time visible without further sync.
// ---------------------------------------------------------------------------
struct PosixSemState {
    std::vector<std::unique_ptr<Sem>> sem_sigs;  // one per waiter
    Sem                               sem_ack{0}; // shared
    struct timespec                   signal_time{};
};

static inline int64_t diff_ns(const struct timespec& a, const struct timespec& b) {
    return (b.tv_sec  - a.tv_sec)  * INT64_C(1'000'000'000)
         + (b.tv_nsec - a.tv_nsec);
}

// ---------------------------------------------------------------------------

class PosixSemBenchmark : public BenchmarkBase {
public:
    std::string name()        const override { return "posix_sem"; }
    std::string description() const override {
        return "POSIX sem_post/sem_wait ping-pong (1 signaler, N-1 waiters)";
    }

    LatencyStats run(const BenchmarkConfig& cfg) override {
        const int total     = cfg.n_warmup + cfg.n_iterations;
        const int n_waiters = cfg.n_threads - 1;   // >= 1 enforced by main()

        PosixSemState state;
        state.sem_sigs.reserve(static_cast<size_t>(n_waiters));
        for (int w = 0; w < n_waiters; ++w)
            state.sem_sigs.push_back(std::make_unique<Sem>(0));

        std::vector<std::vector<int64_t>> per_waiter(
            static_cast<size_t>(n_waiters),
            std::vector<int64_t>(static_cast<size_t>(total)));

        // ---- Waiter threads -----------------------------------------------
        std::vector<std::thread> waiter_threads;
        waiter_threads.reserve(static_cast<size_t>(n_waiters));

        for (int w = 0; w < n_waiters; ++w) {
            waiter_threads.emplace_back([&, w]() {
                for (int i = 0; i < total; ++i) {
                    state.sem_sigs[static_cast<size_t>(w)]->wait();
                    struct timespec t_wake{};
                    clock_gettime(CLOCK_MONOTONIC, &t_wake);

                    per_waiter[static_cast<size_t>(w)][static_cast<size_t>(i)] =
                        diff_ns(state.signal_time, t_wake);

                    state.sem_ack.post();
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
            // Wait for all n_waiters acks from previous iteration.
            if (i > 0)
                for (int w = 0; w < n_waiters; ++w)
                    state.sem_ack.wait();

            itw.run(cfg);

            // Timestamp then fan-out signal to every waiter.
            clock_gettime(CLOCK_MONOTONIC, &state.signal_time);
            for (int w = 0; w < n_waiters; ++w)
                state.sem_sigs[static_cast<size_t>(w)]->post();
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

std::unique_ptr<BenchmarkBase> create_posix_sem_benchmark() {
    return std::make_unique<PosixSemBenchmark>();
}
