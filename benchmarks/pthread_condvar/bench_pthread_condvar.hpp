#pragma once
#include "benchmark_base.hpp"
#include <memory>

std::unique_ptr<BenchmarkBase> create_pthread_condvar_benchmark();
