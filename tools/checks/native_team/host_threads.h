/* Test hosts keep each thread record alive until its join. */
#ifndef CRANK_TEST_HOST_THREADS_H
#define CRANK_TEST_HOST_THREADS_H
#include <stdlib.h>
#ifdef _WIN32
#include <windows.h>
#include <process.h>
typedef struct {
    HANDLE handle;
    void *(*work)(void *);
    void *arg;
} host_thread;

static unsigned __stdcall host_entry(void *arg) {
    host_thread *thread = arg;
    thread->work(thread->arg);
    return 0;
}

static void host_start(host_thread *thread, void *(*work)(void *), void *arg) {
    thread->work = work;
    thread->arg = arg;
    thread->handle = (HANDLE)_beginthreadex(NULL, 8u << 20, host_entry, thread,
                                            STACK_SIZE_PARAM_IS_A_RESERVATION, NULL);
    if (!thread->handle) abort();
}

static void host_join(host_thread thread) {
    if (WaitForSingleObject(thread.handle, INFINITE) != WAIT_OBJECT_0 || !CloseHandle(thread.handle)) abort();
}
#else
#include <pthread.h>
typedef pthread_t host_thread;

static void host_start(host_thread *thread, void *(*work)(void *), void *arg) {
    if (pthread_create(thread, NULL, work, arg)) abort();
}

static void host_join(host_thread thread) {
    if (pthread_join(thread, NULL)) abort();
}
#endif
#endif
