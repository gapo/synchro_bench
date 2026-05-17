add_library(bench_eventfd STATIC bench_eventfd.cpp)
target_link_libraries(bench_eventfd PUBLIC bench_core)
target_include_directories(bench_eventfd PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
