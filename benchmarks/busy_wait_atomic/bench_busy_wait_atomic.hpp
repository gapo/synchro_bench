#pragma once
#include "benchmark_base.hpp"
#include <memory>

std::unique_ptr<BenchmarkBase> create_busy_wait_atomic_benchmark();
