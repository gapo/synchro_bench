// load_gen.cpp — synthetic CPU and IRQ load generator
//
// Runs beside synchro_bench to simulate realistic embedded system conditions:
//
//   CPU load  — N threads spin on arithmetic + memory traffic, each pinned to a
//               configurable CPU set.  An optional duty-cycle flag controls the
//               fraction of time each thread is actually busy (default: 100 %).
//
//   IRQ load  — Per-thread POSIX timer delivers SIGUSR1 at --irq-hz Hz to each
//               load thread via SIGEV_THREAD_ID.  The minimal signal handler
//               mirrors the overhead of an interrupt: save context, run handler,
//               restore context.  This is the highest-fidelity IRQ simulation
//               achievable from userspace without a kernel module.
//
// Usage:
//   ./load_gen [options]
//
//   --cpu-threads N          Spinning CPU load threads (default: 0)
//   --cpu-affinity <list>    Comma-separated CPU IDs to pin load threads to
//                            (round-robins across threads; default: unset)
//   --cpu-duty-cycle <0-100> Percent busy per 1 ms period (default: 100)
//   --irq-hz N               SIGUSR1 deliveries per second per load thread
//                            (default: 0 = disabled)
//   --duration <s>           Exit after <s> seconds (default: run until SIGTERM)
//   --pid-file <path>        Write own PID to file on startup (for shell scripts)
//   --help                   Show this help
//
// Future: kernel module (irq_load_kmod) for true hardware IRQ injection.
//
// Build: included in CMakeLists.txt as target 'load_gen' (links pthread, rt).

#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

// ---------------------------------------------------------------------------
// Global stop flag — set by SIGTERM / SIGINT or when duration expires.
// ---------------------------------------------------------------------------
static std::atomic<bool> g_stop{false};

// ---------------------------------------------------------------------------
// IRQ simulation: count of signals delivered (informational).
// ---------------------------------------------------------------------------
static std::atomic<uint64_t> g_irq_count{0};

static void sigusr1_handler(int /*sig*/) {
    g_irq_count.fetch_add(1, std::memory_order_relaxed);
}

static void sigterm_handler(int /*sig*/) {
    g_stop.store(true, std::memory_order_relaxed);
}

// ---------------------------------------------------------------------------
// Parse a comma-separated list of CPU IDs.
// ---------------------------------------------------------------------------
static std::vector<int> parse_cpu_list(const std::string& s) {
    std::vector<int> result;
    std::istringstream ss(s);
    std::string token;
    while (std::getline(ss, token, ',')) {
        if (token.empty()) continue;
        try {
            result.push_back(std::stoi(token));
        } catch (...) {
            std::cerr << "load_gen: invalid CPU id '" << token << "'\n";
            std::exit(1);
        }
    }
    return result;
}

// ---------------------------------------------------------------------------
// Pin the calling thread to a specific CPU.
// ---------------------------------------------------------------------------
static void pin_to_cpu(int cpu_id) {
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(cpu_id, &set);
    if (pthread_setaffinity_np(pthread_self(), sizeof(set), &set) != 0) {
        std::perror("load_gen: pthread_setaffinity_np");
        // Non-fatal: continue without pinning.
    }
}

// ---------------------------------------------------------------------------
// Install a per-thread POSIX timer that fires SIGUSR1 at irq_hz Hz.
// SIGEV_THREAD_ID delivers the signal to exactly this thread (Linux-specific).
// ---------------------------------------------------------------------------
static timer_t install_irq_timer(int irq_hz) {
    struct sigevent sev{};
    sev.sigev_notify            = SIGEV_THREAD_ID;
    sev.sigev_signo             = SIGUSR1;
    // sigev_notify_thread_id is a glibc macro for _sigev_un._tid.
    // Use the underlying field directly so clang headers also accept it.
    sev._sigev_un._tid = static_cast<pid_t>(::syscall(SYS_gettid));

    timer_t timerid{};
    if (timer_create(CLOCK_MONOTONIC, &sev, &timerid) != 0) {
        std::perror("load_gen: timer_create");
        std::exit(1);
    }

    long period_ns = 1'000'000'000L / irq_hz;

    struct itimerspec its{};
    its.it_value.tv_sec    = 0;
    its.it_value.tv_nsec   = period_ns;
    its.it_interval.tv_sec = 0;
    its.it_interval.tv_nsec = period_ns;

    if (timer_settime(timerid, 0, &its, nullptr) != 0) {
        std::perror("load_gen: timer_settime");
        std::exit(1);
    }

    return timerid;
}

// ---------------------------------------------------------------------------
// Work kernel: mix of integer arithmetic, memory reads, and a memory barrier.
// Sized so the compiler cannot eliminate it even at -O2.
// ---------------------------------------------------------------------------
static constexpr int WORK_BUF_WORDS = 1024;

static void __attribute__((noinline)) do_work_burst(volatile uint64_t* buf) {
    uint64_t acc = 0;
    for (int i = 0; i < WORK_BUF_WORDS; ++i) {
        // Read + modify every cacheline-worth of the buffer.
        acc ^= buf[i];
        acc  = (acc << 13) | (acc >> 51);  // rotate
        buf[i] = acc + static_cast<uint64_t>(i);
    }
    // Prevent the store from being hoisted out of the loop.
    asm volatile("" : : "r"(acc) : "memory");
}

// ---------------------------------------------------------------------------
// CPU load thread body.
// ---------------------------------------------------------------------------
struct LoadThreadArgs {
    int cpu_id;      // -1 = no pinning
    int duty_pct;    // 0-100; 100 = spin forever
    int irq_hz;      // 0 = no timer
};

static void cpu_load_thread(LoadThreadArgs args) {
    if (args.cpu_id >= 0)
        pin_to_cpu(args.cpu_id);

    // Unblock SIGUSR1 for this thread so the timer can deliver it.
    sigset_t unblock;
    sigemptyset(&unblock);
    sigaddset(&unblock, SIGUSR1);
    pthread_sigmask(SIG_UNBLOCK, &unblock, nullptr);

    timer_t tid{};
    bool has_timer = (args.irq_hz > 0);
    if (has_timer)
        tid = install_irq_timer(args.irq_hz);

    // Work buffer — per-thread to avoid false sharing between load threads.
    std::vector<uint64_t> buf(static_cast<size_t>(WORK_BUF_WORDS), 0);
    volatile uint64_t* vbuf = buf.data();

    // Busy period and idle period for the duty-cycle control.
    // We work in 1 ms slices.
    const long busy_ns = (args.duty_pct == 100)
                             ? 0  // sentinel: spin without sleeping
                             : 1'000'000L * args.duty_pct / 100;
    const long idle_ns = 1'000'000L - busy_ns;

    auto slice_start = std::chrono::steady_clock::now();

    while (!g_stop.load(std::memory_order_relaxed)) {
        if (args.duty_pct == 100) {
            // Full-throttle spin.
            do_work_burst(vbuf);
        } else {
            // Duty-cycle: busy for busy_ns, sleep for idle_ns.
            auto now = std::chrono::steady_clock::now();
            auto elapsed_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
                                  now - slice_start)
                                  .count();

            if (elapsed_ns < busy_ns) {
                do_work_burst(vbuf);
            } else {
                struct timespec ts{};
                ts.tv_sec  = 0;
                ts.tv_nsec = idle_ns;
                nanosleep(&ts, nullptr);
                slice_start = std::chrono::steady_clock::now();
            }
        }
    }

    if (has_timer)
        timer_delete(tid);
}

// ---------------------------------------------------------------------------
// Usage.
// ---------------------------------------------------------------------------
static void usage(const char* prog) {
    std::cerr <<
        "Usage: " << prog << " [options]\n"
        "\n"
        "Options:\n"
        "  --cpu-threads N          Spinning CPU load threads (default: 0)\n"
        "  --cpu-affinity <list>    Comma-separated CPU IDs (round-robin, default: unset)\n"
        "  --cpu-duty-cycle <0-100> Percent busy per 1 ms period (default: 100)\n"
        "  --irq-hz N               SIGUSR1 deliveries/sec per load thread (default: 0)\n"
        "  --duration <s>           Exit after <s> seconds (default: until SIGTERM)\n"
        "  --pid-file <path>        Write PID to file on startup\n"
        "  --help                   Show this help\n"
        "\n"
        "Notes:\n"
        "  --irq-hz requires --cpu-threads >= 1 (timers are per load thread).\n"
        "  --cpu-affinity list is round-robined across --cpu-threads threads.\n"
        "  SIGUSR1 is used internally; do not send it from outside.\n"
        "\n"
        "Future: kernel module (irq_load_kmod) for true hardware IRQ injection.\n";
}

// ---------------------------------------------------------------------------
// main
// ---------------------------------------------------------------------------
int main(int argc, char** argv) {
    int         cpu_threads  = 0;
    int         duty_pct     = 100;
    int         irq_hz       = 0;
    int         duration_s   = 0;      // 0 = run until SIGTERM
    std::string affinity_str;
    std::string pid_file;

    for (int i = 1; i < argc; ++i) {
        std::string a = argv[i];
        auto next = [&]() -> std::string {
            if (i + 1 >= argc) {
                std::cerr << "load_gen: " << a << " requires an argument\n";
                std::exit(1);
            }
            return argv[++i];
        };

        if      (a == "--cpu-threads")    cpu_threads   = std::stoi(next());
        else if (a == "--cpu-affinity")   affinity_str  = next();
        else if (a == "--cpu-duty-cycle") duty_pct      = std::stoi(next());
        else if (a == "--irq-hz")         irq_hz        = std::stoi(next());
        else if (a == "--duration")       duration_s    = std::stoi(next());
        else if (a == "--pid-file")       pid_file      = next();
        else if (a == "--help")           { usage(argv[0]); return 0; }
        else {
            std::cerr << "load_gen: unknown option: " << a << '\n';
            usage(argv[0]);
            return 1;
        }
    }

    // ---- Validate -----------------------------------------------------------

    if (duty_pct < 0 || duty_pct > 100) {
        std::cerr << "load_gen: --cpu-duty-cycle must be 0-100\n";
        return 1;
    }
    if (irq_hz < 0) {
        std::cerr << "load_gen: --irq-hz must be >= 0\n";
        return 1;
    }
    if (irq_hz > 0 && cpu_threads < 1) {
        std::cerr << "load_gen: --irq-hz requires --cpu-threads >= 1\n";
        return 1;
    }

    // ---- Parse CPU affinity list --------------------------------------------

    std::vector<int> cpu_list = affinity_str.empty()
                                    ? std::vector<int>{}
                                    : parse_cpu_list(affinity_str);

    // ---- Signal handling ----------------------------------------------------

    // Block SIGUSR1 in the main thread; load threads will unblock it themselves.
    sigset_t block_usr1;
    sigemptyset(&block_usr1);
    sigaddset(&block_usr1, SIGUSR1);
    pthread_sigmask(SIG_BLOCK, &block_usr1, nullptr);

    struct sigaction sa_usr1{};
    sa_usr1.sa_handler = sigusr1_handler;
    sigemptyset(&sa_usr1.sa_mask);
    sa_usr1.sa_flags = SA_RESTART;
    sigaction(SIGUSR1, &sa_usr1, nullptr);

    struct sigaction sa_term{};
    sa_term.sa_handler = sigterm_handler;
    sigemptyset(&sa_term.sa_mask);
    sa_term.sa_flags = 0;
    sigaction(SIGTERM, &sa_term, nullptr);
    sigaction(SIGINT,  &sa_term, nullptr);

    // ---- PID file -----------------------------------------------------------

    if (!pid_file.empty()) {
        std::ofstream f(pid_file);
        if (!f) {
            std::cerr << "load_gen: cannot write pid-file: " << pid_file << '\n';
            return 1;
        }
        f << getpid() << '\n';
    }

    // ---- Print configuration ------------------------------------------------

    std::cout << "load_gen: cpu-threads=" << cpu_threads
              << "  duty-cycle=" << duty_pct << "%"
              << "  irq-hz=" << irq_hz;
    if (!cpu_list.empty()) {
        std::cout << "  affinity=";
        for (size_t k = 0; k < cpu_list.size(); ++k) {
            if (k) std::cout << ',';
            std::cout << cpu_list[k];
        }
    }
    if (duration_s > 0)
        std::cout << "  duration=" << duration_s << "s";
    std::cout << '\n';

    // ---- Spawn load threads -------------------------------------------------

    std::vector<std::thread> threads;
    threads.reserve(static_cast<size_t>(cpu_threads));

    for (int t = 0; t < cpu_threads; ++t) {
        int cpu_id = -1;
        if (!cpu_list.empty())
            cpu_id = cpu_list[static_cast<size_t>(t) % cpu_list.size()];

        LoadThreadArgs args{ cpu_id, duty_pct, irq_hz };
        threads.emplace_back(cpu_load_thread, args);
    }

    // ---- Wait for stop signal or duration expiry ----------------------------

    if (duration_s > 0) {
        // Sleep in short chunks so SIGTERM is still responsive.
        auto deadline = std::chrono::steady_clock::now()
                        + std::chrono::seconds(duration_s);
        while (!g_stop.load(std::memory_order_relaxed)) {
            auto now = std::chrono::steady_clock::now();
            if (now >= deadline) break;
            auto remaining = std::chrono::duration_cast<std::chrono::milliseconds>(
                                 deadline - now)
                                 .count();
            long sleep_ms = (remaining < 100) ? remaining : 100;
            struct timespec ts{ 0, sleep_ms * 1'000'000L };
            nanosleep(&ts, nullptr);
        }
    } else {
        // Run until SIGTERM / SIGINT.
        sigset_t wait_set;
        sigemptyset(&wait_set);
        sigaddset(&wait_set, SIGTERM);
        sigaddset(&wait_set, SIGINT);
        int sig = 0;
        sigwait(&wait_set, &sig);
    }

    g_stop.store(true, std::memory_order_relaxed);

    // ---- Join threads -------------------------------------------------------

    for (auto& t : threads) t.join();

    // ---- Summary ------------------------------------------------------------

    std::cout << "load_gen: done."
              << "  irq_count=" << g_irq_count.load(std::memory_order_relaxed)
              << '\n';

    if (!pid_file.empty())
        std::remove(pid_file.c_str());

    return 0;
}
