/* Benchmark only. One caller owns the slot until it reclaims the request or
   consumes the worker's completion. The generated pair still checks identity
   and holds both files and buffers across this call. */
#if defined(__linux__) && UNI_THREADS == 2 && !defined(UNI_MEMORY_LIMIT)
#include <errno.h>
#include <semaphore.h>

static struct {
    sem_t request, complete;
    uni_task *task;
    int ready;
} handoff;

static void handoff_wait(sem_t *signal) {
    while (sem_wait(signal)) {
        if (errno != EINTR) __builtin_trap(); /* Never abandon an accepted read. */
    }
}

static void *handoff_worker(void *unused) {
    (void)unused;
#ifdef UNI_WATCH_STACK
    _Alignas(16) unsigned char handler_stack[65536];
    UNI_WATCH_WORKER(handler_stack, sizeof handler_stack);
#endif
    for (;;) {
        handoff_wait(&handoff.request);
        uni_task *task = handoff.task;
        task->state = 1;
        uni_run_task(task);
        task->state = 2;
        /* Last frame access above. Post only to process-lifetime storage. */
        if (sem_post(&handoff.complete)) __builtin_trap();
    }
}

static int handoff_start(void) {
    if (sem_init(&handoff.request, 0, 0)) return 0;
    if (sem_init(&handoff.complete, 0, 0)) {
        sem_destroy(&handoff.request);
        return 0;
    }
    pthread_attr_t attr;
    pthread_t thread;
    int initialized = !pthread_attr_init(&attr);
    int started = initialized && !pthread_attr_setguardsize(&attr, UNI_WORKER_GUARD)
                  && !pthread_create(&thread, &attr, handoff_worker, 0);
    if (initialized) pthread_attr_destroy(&attr);
    if (started || !pthread_create(&thread, 0, handoff_worker, 0)) {
        pthread_detach(thread);
        return 1;
    }
    sem_destroy(&handoff.complete);
    sem_destroy(&handoff.request);
    return 0;
}

static void handoff_pair(uni_task **tasks) {
    if (!uni_pool.started) {
        uni_pool.started = 1;
        handoff.ready = handoff_start();
    }
    uni_task *second = tasks[1];
    handoff.task = second;
    int submitted = handoff.ready && !sem_post(&handoff.request);
    uni_run_task(tasks[0]);
    /* Only the winner of the request token may touch the second frame.
       A failed trywait means we must join, even if the worker has finished. */
    if (!submitted || !sem_trywait(&handoff.request)) {
        second->state = 1;
        uni_run_task(second);
        second->state = 2;
    } else {
        handoff_wait(&handoff.complete);
    }
    handoff.task = 0;
}
#endif

static void uni_task_group(uni_task **tasks, unsigned n, uni_u8 executor) {
#if defined(__linux__) && UNI_THREADS == 2 && !defined(UNI_MEMORY_LIMIT)
    /* A nested or concurrent caller must never wait for the slot. The pool
       lock stays available to uni_trap_turn for source-ordered failures. */
    static pthread_mutex_t slot = PTHREAD_MUTEX_INITIALIZER;
    if (executor && n == 2 && !uni_running && !pthread_mutex_trylock(&slot)) {
        for (unsigned i = 0; i < 2; i++) {
            tasks[i]->batch = tasks;
            tasks[i]->index = i;
            tasks[i]->outer = uni_running;
        }
        handoff_pair(tasks);
        pthread_mutex_unlock(&slot);
        return;
    }
#else
    (void)executor;
#endif
    for (unsigned i = 0; i < n; i++) tasks[i]->run(tasks[i]);
}
