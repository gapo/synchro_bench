cmake_minimum_required(VERSION 3.16)
project(synchro_bench LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

# Default to Release if not specified
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release CACHE STRING "Build type" FORCE)
endif()

add_compile_options(-O2 -g -Wall -Wextra)

# Core library: stats + shared headers
add_library(bench_core STATIC
  src/latency_stats.cpp
)
target_include_directories(bench_core PUBLIC include)
target_link_libraries(bench_core PUBLIC pthread)

# Benchmark modules
add_subdirectory(benchmarks)

# Load generator (standalone binary, runs beside synchro_bench)
add_subdirectory(load_gen)

# Main executable
add_executable(synchro_bench src/main.cpp)
target_link_libraries(synchro_bench PRIVATE bench_core bench_condvar bench_pthread_condvar bench_eventfd bench_posix_sem bench_futex bench_busy_wait_atomic bench_userspace_rcu)
