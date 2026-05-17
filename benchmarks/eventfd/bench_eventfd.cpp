#include "bench_eventfd.hpp"
#include "inter_trial.hpp"
#include "rt_sched.hpp"

#include <stdexcept>
#include <thread>
#include <time.h>
#include <vector>

#include <sys/eventfd.h>   // eventfd(), EFD_CLOEXEC, EFD_SEMAPHORE
#include <unistd.h>        // read(), write(), close()

// ---------------------------------------------------------------------------
// RAII wrapper — move-only so it can live in a std::vector.
// ---------------------------------------------------------------------------
struct Efd {
    int fd = -1;

    explicit Efd(unsigned int initval, int flags) {
        fd = eventfd(initval, flags);
        if (fd < 0)
            throw std::runtime_error("eventfd() failed");
    }
    Efd(Efd&& o) noexcept : fd(o.fd) { o.fd = -1; }
    Efd& operator=(Efd&& o) noexcept {
        if (this != &o) { if (fd >= 0) close(fd); fd = o.fd; o.fd = -1; }
        return *this;
    }
    Efd(const Efd&)            = delete;
    Efd& operator=(const Efd&) = delete;
    ~Efd() { if (fd >= 0) close(fd); }
};

// ---------------------------------------------------------------------------
// Shared state: 1 signaler + N waiters.
//
// fd_sigs[w] — signaler → waiter w   (one fd per waiter)
// fd_ack     — waiter w → signaler   (EFD_SEMAPHORE: each write adds 1;
//                                     signaler reads n_waiters times per iter)
//
// Ordering guarantee: signal_time is written before any write(fd_sigs[w]).
// write() is the happens-before edge; read() on the waiter side cannot return
// until after the write completes, making signal_time visible without further
// synchronization.
// ---------------------------------------------------------------------------
struct EventfdState {
    std::vector<Efd> fd_sigs;  // one per waiter, built in run()
    Efd              fd_ack{0, EFD_CLOEXEC | EFD_SEMAPHORE};
    struct timespec  signal_time{};
};

static inline int64_t diff_ns(const struct timespec& a, const struct timespec& b) {
    return (b.tv_sec  - a.tv_sec)  * INT64_C(1'000'000'000)
         + (b.tv_nsec - a.tv_nsec);
}

static void efd_write(int fd) {
    const uint64_t val = 1;
    if (write(fd, &val, sizeof(val)) != sizeof(val))
        throw std::runtime_error("eventfd write() failed");
}

static void efd_read(int fd) {
    uint64_t val;
    if (read(fd, &val, sizeof(val)) != sizeof(val))
        throw std::runtime_error("eventfd read() failed");
}

// ---------------------------------------------------------------------------

class EventfdBenchmark : public BenchmarkBase {
public:
    std::string name()        const override { return "eventfd"; }
    std::string description() const override {
        return "eventfd(2) write/read ping-pong (1 signaler, N-1 waiters)";
    }

    LatencyStats run(const BenchmarkConfig& cfg) override {
        const int total     = cfg.n_warmup + cfg.n_iterations;
        const int n_waiters = cfg.n_threads - 1;   // >= 1 enforced by main()

        EventfdState state;
        state.fd_sigs.reserve(static_cast<size_t>(n_waiters));
        for (int w = 0; w < n_waiters; ++w)
            state.fd_sigs.emplace_back(0, EFD_CLOEXEC);

        std::vector<std::vector<int64_t>> per_waiter(
            static_cast<size_t>(n_waiters),
            std::vector<int64_t>(static_cast<size_t>(total)));

        // ---- Waiter threads -----------------------------------------------
        std::vector<std::thread> waiter_threads;
        waiter_threads.reserve(static_cast<size_t>(n_waiters));

        for (int w = 0; w < n_waiters; ++w) {
            waiter_threads.emplace_back([&, w]() {
                for (int i = 0; i < total; ++i) {
                    // Block until signaler fires on our fd.
                    efd_read(state.fd_sigs[static_cast<size_t>(w)].fd);
                    struct timespec t_wake{};
                    clock_gettime(CLOCK_MONOTONIC, &t_wake);

                    per_waiter[static_cast<size_t>(w)][static_cast<size_t>(i)] =
                        diff_ns(state.signal_time, t_wake);

                    // Ack (semaphore: adds 1; signaler reads n_waiters times).
                    efd_write(state.fd_ack.fd);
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
            // Each EFD_SEMAPHORE read consumes exactly 1.
            if (i > 0)
                for (int w = 0; w < n_waiters; ++w)
                    efd_read(state.fd_ack.fd);

            itw.run(cfg);

            // Timestamp then fan-out signal to every waiter.
            clock_gettime(CLOCK_MONOTONIC, &state.signal_time);
            for (int w = 0; w < n_waiters; ++w)
                efd_write(state.fd_sigs[static_cast<size_t>(w)].fd);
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

std::unique_ptr<BenchmarkBase> create_eventfd_benchmark() {
    return std::make_unique<EventfdBenchmark>();
}
