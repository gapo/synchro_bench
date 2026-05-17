add_library(bench_futex STATIC bench_futex.cpp)
target_link_libraries(bench_futex PUBLIC bench_core)
target_include_directories(bench_futex PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
# futex(2) is a raw Linux syscall — no extra link flags required.
