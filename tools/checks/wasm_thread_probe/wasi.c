/* One-shot WASI preview 1 counterpart to the Node worker probe. */
#define WASI_THREADS
#define THREADED
#include "probe.c"

/* Keep the submission outside the module's static data and both stacks. */
#define SLOT ((State *)65536)
#define PEER_ID ((unsigned *)65600)
#define PEER_STACK ((unsigned *)65604)
#define OWNER_STACK ((unsigned *)65608)

/* A separate frame prevents Clang from sampling the stack before the switch. */
__attribute__((noinline)) static void record_peer_stack(void) { stack_slot(PEER_STACK); }

EXPORT(wasi_thread_start) void wasi_thread_start(int tid, State *state) {
    __asm__ volatile("i32.const 131072\n\tglobal.set __stack_pointer" ::: "memory");
    if (state != SLOT || tid <= 0)
        __builtin_trap();
    record_peer_stack();
    STORE(PEER_ID, tid);
    if (worker_entry(state, 1, 0) != 1)
        __builtin_trap();
}

EXPORT(_start) void run_once(void) {
    stack_slot(OWNER_STACK);
    if (run_jobs(SLOT, 1000, 5000000000LL) != 1001000 ||
        spawned_id <= 0 || LOAD(PEER_ID) != (unsigned)spawned_id ||
        LOAD(&SLOT->worker_count) != 1000 || LOAD(&SLOT->caller_count) != 1000 ||
        *OWNER_STACK < 1024 || *OWNER_STACK >= 65536 ||
        *PEER_STACK < 131072 - 16384 || *PEER_STACK >= 131072)
        __builtin_trap();
}
