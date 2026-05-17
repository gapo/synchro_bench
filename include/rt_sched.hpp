#pragma once
#include <pthread.h>
#include <sched.h>
#include <thread>

inline bool set_thread_rt(std::thread::native_handle_type h, int prio) {
    struct sched_param p{};
    p.sched_priority = prio;
    return pthread_setschedparam(h, SCHED_FIFO, &p) == 0;
}

inline bool set_self_rt(int prio) {
    struct sched_param p{};
    p.sched_priority = prio;
    return pthread_setschedparam(pthread_self(), SCHED_FIFO, &p) == 0;
}

inline void clear_self_rt() {
    struct sched_param p{};
    pthread_setschedparam(pthread_self(), SCHED_OTHER, &p);
}
