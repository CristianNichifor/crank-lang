/* A blocking call in an admitted task yields its stack to the coordinator.
   No worker migration. Each call frame, its loans and pending cleanup stay at
   the same addresses through every wake. Only the coordinator waits. */
#include <errno.h>
#ifdef _WIN32
__declspec(dllimport) void *__stdcall ConvertThreadToFiberEx(void *, unsigned long);
__declspec(dllimport) int __stdcall ConvertFiberToThread(void);
__declspec(dllimport) void *__stdcall CreateFiberEx(size_t, size_t, unsigned long,
    void (__stdcall *)(void *), void *);
__declspec(dllimport) void __stdcall DeleteFiber(void *);
__declspec(dllimport) void __stdcall SwitchToFiber(void *);
typedef void *uni_io_context;
#else
#include <sys/mman.h>
#include <ucontext.h>
#if defined(__APPLE__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
#endif
#if defined(__clang__)
#if __has_feature(address_sanitizer)
#define UNI_IO_ASAN 1
#endif
#elif defined(__SANITIZE_ADDRESS__)
#define UNI_IO_ASAN 1
#endif
#ifdef UNI_IO_ASAN
#include <sanitizer/common_interface_defs.h>
#endif
typedef struct {
    ucontext_t state;
#ifdef UNI_IO_ASAN
    void *saved;
    const void *bottom;
    size_t size;
#endif
} uni_io_context;
#define UNI_IO_STACK (8UL << 20)
#define UNI_IO_MAPPING (UNI_WORKER_GUARD + UNI_IO_STACK)
#endif

typedef struct {
    uni_io_context context;
    uni_io_context *caller;
    uni_task *task;
    int mask, timeout_ms, result;
#ifndef _WIN32
    void *mapping;
#endif
} uni_io_fiber;

UNI_RUNTIME_STORAGE _Thread_local uni_io_fiber *uni_io_current UNI_RUNTIME_INIT(= 0);

static inline int uni_task_io_active(void) {
    return uni_io_current != 0;
}

/* Once a task has started, a failed context switch cannot safely fall back
   to re-running the group or allow the caller to reclaim live loans. */
static void uni_io_switch(uni_io_context *from, uni_io_context *to, int finished) {
    (void)finished;
#ifdef _WIN32
    (void)from;
    SwitchToFiber(*to);
#else
#ifdef UNI_IO_ASAN
    __sanitizer_start_switch_fiber(finished ? 0 : &from->saved, to->bottom, to->size);
#endif
    if (swapcontext(&from->state, &to->state)) __builtin_trap();
#ifdef UNI_IO_ASAN
    __sanitizer_finish_switch_fiber(from->saved, 0, 0);
#endif
#endif
}

static inline int uni_task_io_park(int mask, int timeout_ms) {
    uni_io_fiber *fiber = uni_io_current;
    if (!fiber) return 0;
    fiber->mask = mask;
    fiber->timeout_ms = timeout_ms;
    int saved = errno;
    uni_task *running = uni_running;
    uni_io_switch(&fiber->context, fiber->caller, 0);
    uni_running = running;
    errno = saved;
    return fiber->result;
}

/* A later debug trap must not spin on an earlier parked sibling. Resume it
   only after all previous tasks have had a chance to finish or trap. */
static inline void uni_task_io_trap_turn(void) {
    if (!uni_io_current) return;
    uni_task *task = uni_io_current->task;
    for (unsigned i = 0; i < task->index; ++i)
        while (!__atomic_load_n(&task->batch[i]->ended, __ATOMIC_ACQUIRE))
            uni_task_io_park(0, 10);
}

#ifdef _WIN32
static void __stdcall uni_io_start(void *unused) {
    (void)unused;
#else
static void uni_io_start(void) {
#endif
    uni_io_fiber *fiber = uni_io_current;
#ifdef UNI_IO_ASAN
    __sanitizer_finish_switch_fiber(0, &fiber->caller->bottom, &fiber->caller->size);
#endif
    uni_run_task(fiber->task);
    fiber->task->state = 2;
    uni_io_switch(&fiber->context, fiber->caller, 1);
    __builtin_unreachable();
}

static int uni_io_prepare(uni_io_fiber *fiber) {
#ifdef _WIN32
    fiber->context = CreateFiberEx(0, UNI_WORKER_STACK, 1 /* FIBER_FLAG_FLOAT_SWITCH */, uni_io_start, 0);
    return fiber->context != 0;
#else
    if (getcontext(&fiber->context.state)) return 0;
    void *region = mmap(0, UNI_IO_MAPPING, PROT_NONE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (region == MAP_FAILED) return 0;
    void *stack = (unsigned char *)region + UNI_WORKER_GUARD;
    if (mprotect(stack, UNI_IO_STACK, PROT_READ | PROT_WRITE)) {
        munmap(region, UNI_IO_MAPPING);
        return 0;
    }
    fiber->mapping = region;
    fiber->context.state.uc_link = 0;
    fiber->context.state.uc_stack.ss_sp = stack;
    fiber->context.state.uc_stack.ss_size = UNI_IO_STACK;
    fiber->context.state.uc_stack.ss_flags = 0;
#ifdef UNI_IO_ASAN
    fiber->context.bottom = stack;
    fiber->context.size = UNI_IO_STACK;
#endif
    makecontext(&fiber->context.state, uni_io_start, 0);
    return 1;
#endif
}

/* Only finite work enters the pool. Publish it all under one lock, after
   every source-order link and fallback stack is ready. A nested group cannot
   assume a free worker, since its caller may already be the last one. */
static uni_u32 uni_io_submit(uni_task **tasks, unsigned count, uni_u32 network_mask) {
    uni_u32 finite = (~network_mask) & (~(uni_u32)0 >> (32 - count));
    if (!finite || uni_running || UNI_THREADS < 2) return 0;
    unsigned slots = (unsigned)__builtin_popcount(finite);
    UNI_POOL_LOCK();
    uni_pool_start_locked();
    if (uni_pool.started < 1 || slots > UNI_TASK_QUEUE - uni_pool.count) {
        UNI_POOL_UNLOCK();
        return 0;
    }
    for (unsigned i = 0; i < count; ++i) {
        if (!(finite & ((uni_u32)1 << i))) continue;
        tasks[i]->state = 0;
        uni_pool.queue[(uni_pool.head + uni_pool.count) % UNI_TASK_QUEUE] = tasks[i];
        ++uni_pool.count;
    }
    UNI_POOL_WAKE_ALL(work);
    UNI_POOL_UNLOCK();
    return finite;
}

static inline void uni_task_io_mixed(uni_task **tasks, unsigned count, uni_u8 executor,
                                     int (*wait_ready)(int, int), uni_u32 network_mask) {
    if (!executor || count < 2 || count > 32 || uni_io_current) {
        uni_task_group(tasks, count, 0);
        return;
    }
    uni_io_context caller;
#ifdef _WIN32
    caller = ConvertThreadToFiberEx(0, 1 /* FIBER_FLAG_FLOAT_SWITCH */);
    if (!caller) {
        uni_task_group(tasks, count, 0);
        return;
    }
#endif
    uni_io_fiber fibers[32];
    unsigned prepared = 0;
    for (; prepared < count; ++prepared) {
        uni_io_fiber *fiber = &fibers[prepared];
        fiber->caller = &caller;
        fiber->task = tasks[prepared];
        if (!uni_io_prepare(fiber)) break;
    }
    if (prepared == count) {
        uni_task *outer = uni_running;
        for (unsigned i = 0; i < count; ++i) {
            tasks[i]->batch = tasks;
            tasks[i]->index = i;
            tasks[i]->outer = outer;
            tasks[i]->state = 1;
            tasks[i]->ended = 0;
        }
        uni_u32 submitted = uni_io_submit(tasks, count, network_mask);
        int result = 1;
        for (;;) {
            int mask = 0, timeout_ms = 10, pending = 0;
            for (unsigned i = 0; i < count; ++i) {
                if (submitted & ((uni_u32)1 << i)) continue;
                if (tasks[i]->ended) continue;
                uni_io_fiber *fiber = &fibers[i];
                fiber->result = result;
                uni_io_current = fiber;
                uni_io_switch(&caller, &fiber->context, 0);
                uni_io_current = 0;
                uni_running = outer;
                if (tasks[i]->ended) continue;
                pending = 1;
                mask |= fiber->mask;
                if (fiber->timeout_ms >= 0 && fiber->timeout_ms < timeout_ms)
                    timeout_ms = fiber->timeout_ms;
            }
            if (!pending) break;
            /* Wake every parked stack, including those whose cancellation
               signal or deadline may have changed without a socket event. */
            result = mask && wait_ready(mask, timeout_ms) < 0 ? -1 : 1;
        }
        /* ended governs trap ordering. Wait for state 2 as well, since the
           worker still touches the frame under the lock after uni_run_task. */
        if (submitted) {
            UNI_POOL_LOCK();
            for (unsigned i = 0; i < count; ++i)
                if (submitted & ((uni_u32)1 << i))
                    while (tasks[i]->state != 2) UNI_POOL_WAIT(done);
            UNI_POOL_UNLOCK();
        }
    }
    for (unsigned i = 0; i < prepared; ++i) {
#ifdef _WIN32
        DeleteFiber(fibers[i].context);
#else
        munmap(fibers[i].mapping, UNI_IO_MAPPING);
#endif
    }
#ifdef _WIN32
    if (!ConvertFiberToThread()) __builtin_trap();
#endif
    if (prepared != count) uni_task_group(tasks, count, 0);
}

static inline void uni_task_io_fibers(uni_task **tasks, unsigned count, uni_u8 executor,
                                      int (*wait_ready)(int, int)) {
    uni_task_io_mixed(tasks, count, executor, wait_ready, ~(uni_u32)0);
}

#if defined(__APPLE__)
#pragma clang diagnostic pop
#endif
