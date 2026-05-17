add_library(bench_posix_sem STATIC bench_posix_sem.cpp)
target_link_libraries(bench_posix_sem PUBLIC bench_core)
target_include_directories(bench_posix_sem PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
# Note: sem_* is in libc on glibc >= 2.17 (all modern Linux).
# If building on an older toolchain, add:  target_link_libraries(bench_posix_sem PUBLIC rt)
