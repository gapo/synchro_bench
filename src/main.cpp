#include "benchmark_base.hpp"
#include "bench_condvar.hpp"
#include "bench_pthread_condvar.hpp"
#include "bench_eventfd.hpp"
#include "bench_posix_sem.hpp"
#include "bench_futex.hpp"
#include "bench_busy_wait_atomic.hpp"
#include "bench_userspace_rcu.hpp"

#include "rt_sched.hpp"

#include <cerrno>
#include <cstring>
#include <filesystem>
#include <iostream>
#include <memory>
#include <string>
#include <vector>

// ---------------------------------------------------------------------------
// Registry: add new primitives here.
// ---------------------------------------------------------------------------
static std::vector<std::unique_ptr<BenchmarkBase>> make_all_benchmarks() {
    std::vector<std::unique_ptr<BenchmarkBase>> v;
    v.push_back(create_condvar_benchmark());
    v.push_back(create_pthread_condvar_benchmark());
    v.push_back(create_eventfd_benchmark());
    v.push_back(create_posix_sem_benchmark());
    v.push_back(create_futex_benchmark());
    v.push_back(create_busy_wait_atomic_benchmark());
    v.push_back(create_userspace_rcu_benchmark());
    return v;
}

// ---------------------------------------------------------------------------

static void usage(const char* prog) {
    std::cerr <<
        "Usage: " << prog << " [options]\n"
        "\n"
        "Options:\n"
        "  --primitive <name>   Benchmark to run (default: condvar)\n"
        "  --threads <N>        Number of threads (default: 2)\n"
        "  --iterations <N>     Measurement iterations (default: 10000)\n"
        "  --warmup <N>         Warmup iterations excluded from stats (default: 100)\n"
        "  --output <file>          Write per-sample CSV to file\n"
        "  --summary <file>         Write summary CSV to file (appends)\n"
        "  --inter-trial-ns <N>     Signaler spins for N ns between trials (VDSO clock-poll)\n"
        "  --inter-trial-memset-kb <N>  Signaler memsets N KB between trials\n"
        "  --rt-priority <N>    Run benchmark threads as SCHED_FIFO priority N\n"
        "                       (requires CAP_SYS_NICE or root; use N > 50 on\n"
        "                        RT kernels to preempt threaded IRQ handlers)\n"
        "  --list               List available benchmarks\n"
        "  --help               Show this help\n";
}

int main(int argc, char** argv) {
    auto all = make_all_benchmarks();

    BenchmarkConfig cfg;
    std::string primitive = "condvar";
    bool do_list = false;

    for (int i = 1; i < argc; ++i) {
        std::string a = argv[i];
        auto next = [&]() -> std::string {
            if (i + 1 >= argc) { std::cerr << a << " requires an argument\n"; std::exit(1); }
            return argv[++i];
        };
        if      (a == "--primitive")           primitive                  = next();
        else if (a == "--threads")             cfg.n_threads              = std::stoi(next());
        else if (a == "--iterations")          cfg.n_iterations           = std::stoi(next());
        else if (a == "--warmup")              cfg.n_warmup               = std::stoi(next());
        else if (a == "--output")              cfg.samples_file           = next();
        else if (a == "--summary")             cfg.summary_file           = next();
        else if (a == "--inter-trial-ns")      cfg.inter_trial_ns         = std::stoll(next());
        else if (a == "--inter-trial-memset-kb") cfg.inter_trial_memset_kb = std::stoi(next());
        else if (a == "--rt-priority")        { cfg.rt_priority = std::stoi(next()); cfg.rt_enabled = true; }
        else if (a == "--list")                do_list                    = true;
        else if (a == "--help")       { usage(argv[0]); return 0; }
        else { std::cerr << "Unknown option: " << a << '\n'; usage(argv[0]); return 1; }
    }

    if (do_list) {
        std::cout << "Available benchmarks:\n";
        for (const auto& b : all)
            std::cout << "  " << b->name() << "  - " << b->description() << '\n';
        return 0;
    }

    // Find requested benchmark
    BenchmarkBase* bench = nullptr;
    for (auto& b : all)
        if (b->name() == primitive) { bench = b.get(); break; }

    if (!bench) {
        std::cerr << "Unknown primitive: " << primitive << '\n';
        std::cerr << "Run with --list to see available benchmarks.\n";
        return 1;
    }

    if (cfg.n_threads < 2) {
        std::cerr << "Error: --threads must be >= 2 (1 signaler + at least 1 waiter).\n";
        return 1;
    }

    std::cout << "Running: " << bench->name()
              << "  threads=" << cfg.n_threads
              << "  (1 signaler + " << (cfg.n_threads - 1) << " waiter(s))"
              << "  iterations=" << cfg.n_iterations
              << "  warmup=" << cfg.n_warmup << '\n';

    if (cfg.rt_enabled) {
        if (!set_self_rt(cfg.rt_priority)) {
            std::cerr << "Error: SCHED_FIFO priority " << cfg.rt_priority
                      << " failed: " << strerror(errno)
                      << " (requires CAP_SYS_NICE or root)\n";
            return 1;
        }
        std::cout << "Scheduling: SCHED_FIFO priority " << cfg.rt_priority << '\n';
    }

    LatencyStats stats = bench->run(cfg);
    if (cfg.rt_enabled) clear_self_rt();
    stats.print_summary(bench->name(), cfg.n_threads);

    if (!cfg.samples_file.empty()) {
        stats.write_csv_samples(cfg.samples_file, bench->name(), cfg.n_threads);
        std::cout << "Samples written to: " << cfg.samples_file << '\n';
    }

    if (!cfg.summary_file.empty()) {
        namespace fs = std::filesystem;
        const bool append = fs::exists(cfg.summary_file);
        stats.write_csv_summary(cfg.summary_file, bench->name(), cfg.n_threads, append);
        std::cout << "Summary written to: " << cfg.summary_file << '\n';
    }

    return 0;
}
