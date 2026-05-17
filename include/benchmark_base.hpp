#pragma once
#include "benchmark_config.hpp"
#include "latency_stats.hpp"
#include <memory>
#include <string>

class BenchmarkBase {
public:
    virtual ~BenchmarkBase() = default;

    virtual std::string name()        const = 0;
    virtual std::string description() const = 0;

    // Run the benchmark and return collected statistics (post-finalize).
    virtual LatencyStats run(const BenchmarkConfig& cfg) = 0;
};
