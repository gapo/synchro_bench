add_library(bench_busy_wait_atomic STATIC bench_busy_wait_atomic.cpp)
target_link_libraries(bench_busy_wait_atomic PUBLIC bench_core)
target_include_directories(bench_busy_wait_atomic PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
# Pure C++17 atomics — no extra link flags required.
