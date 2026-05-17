add_executable(load_gen load_gen.cpp)
target_compile_options(load_gen PRIVATE -O2 -g -Wall -Wextra)
target_link_libraries(load_gen PRIVATE pthread rt)
