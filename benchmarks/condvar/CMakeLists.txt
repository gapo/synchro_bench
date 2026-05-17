add_library(bench_condvar STATIC bench_condvar.cpp)
target_link_libraries(bench_condvar PUBLIC bench_core)
target_include_directories(bench_condvar PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
