/* Standalone host/guest handshake probe for the W1 env ABI proposal.
 * No compiler, allocator or task runtime changes are required to run it. */
#define EXPORT(name) __attribute__((export_name(#name)))

#ifdef THREADED
__attribute__((import_module("env"), import_name("start_worker")))
extern int start_worker(int start, unsigned argument);
#define ADD(ptr, value) __atomic_fetch_add(ptr, value, __ATOMIC_SEQ_CST)
#define LOAD(ptr) __atomic_load_n(ptr, __ATOMIC_SEQ_CST)
#define STORE(ptr, value) __atomic_store_n(ptr, value, __ATOMIC_SEQ_CST)
#else
#define ADD(ptr, value) (*(ptr) += (value))
#define LOAD(ptr) (*(ptr))
#define STORE(ptr, value) (*(ptr) = (value))
#endif

enum { IDLE, INITIALIZING, PENDING, RUNNING, COMPLETED, CANCELLED, LOCAL };

typedef struct {
    unsigned total;
    unsigned iterations;
    unsigned worker_count;
    unsigned caller_count;
    unsigned done;
    unsigned phase;
    unsigned gate;
    unsigned partial_ready;
} State;

static void job(State *state) {
    for (unsigned i = 0; i < state->iterations; ++i)
        ADD(&state->total, i + 1);
}

/* Record an actual live C stack slot as an integer, without dereferencing
 * it after the call. The host checks it belongs to the instance's region. */
EXPORT(stack_slot) void stack_slot(unsigned *out) {
    volatile unsigned local = 123;
    *out = (unsigned)&local;
}

#ifdef THREADED
static int transition(State *state, unsigned from, unsigned to) {
    return __atomic_compare_exchange_n(&state->phase, &from, to, 0,
                                       __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);
}

/* A late worker must claim the pending job before performing any effects.
 * pause_after is a test-only barrier after the selected number of effects. */
EXPORT(worker_entry) int worker_entry(State *state, unsigned pause_after) {
    if (!transition(state, PENDING, RUNNING))
        return 0;
    unsigned count = 0;
    while (count < state->iterations && LOAD(&state->phase) == RUNNING) {
        ADD(&state->total, ++count);
        STORE(&state->worker_count, count);
        if (pause_after && count == pause_after) {
            STORE(&state->partial_ready, 1);
            __builtin_wasm_memory_atomic_notify((int *)&state->partial_ready, 1);
            if (!LOAD(&state->gate))
                __builtin_wasm_memory_atomic_wait32((int *)&state->gate, 0, 5000000000LL);
            if (!LOAD(&state->gate))
                return -1;  /* The test did not release its barrier. */
        }
    }
    if (count != state->iterations || !transition(state, RUNNING, COMPLETED))
        return 0;
    STORE(&state->done, 1);
    __builtin_wasm_memory_atomic_notify((int *)&state->done, 1);
    return 1;
}

/* Only cancel the peer job for the current submission. The host must
 * join all cancellation sources before making the slot idle again. */
static int claim_cancel(State *state) {
    return transition(state, PENDING, CANCELLED) || transition(state, RUNNING, CANCELLED);
}

EXPORT(cancel_peer) int cancel_peer(State *state) {
    if (!claim_cancel(state))
        return 0;
    /* Publish a sticky wake before notifying. The caller or a peer waiting
       at a test barrier may not have entered atomic.wait yet. */
    STORE(&state->done, 2);
    __builtin_wasm_memory_atomic_notify((int *)&state->done, 1);
    STORE(&state->gate, 1);
    __builtin_wasm_memory_atomic_notify((int *)&state->gate, 1);
    return 1;
}

static int completed_or_cancel(State *state) {
    /* Only the winner of the completion/cancellation transition owns the
     * result. There are at most two nonterminal phases to race with. */
    if (claim_cancel(state))
        return 0;
    return LOAD(&state->phase) == COMPLETED;
}
#endif

EXPORT(run_jobs) int run_jobs(State *state, unsigned iterations, long long timeout_ns) {
#ifdef THREADED
    /* Only the host can restore IDLE after every participant has exited.
       A nested caller must fail before changing even one job field. */
    if (!transition(state, IDLE, INITIALIZING))
        return -2;
#endif
    STORE(&state->total, 0);
    state->iterations = iterations;
    STORE(&state->worker_count, 0);
    STORE(&state->caller_count, 0);
    STORE(&state->done, 0);
    STORE(&state->gate, 0);
    STORE(&state->partial_ready, 0);

#ifdef THREADED
    STORE(&state->phase, PENDING);
    int started = start_worker(1, (unsigned)state);
    /* Close the pending slot before fallback. If a worker already claimed
       it despite a reported refusal, join it instead of duplicating effects. */
    int local = started < 0 && transition(state, PENDING, LOCAL);
#else
    int local = 1;
    STORE(&state->phase, LOCAL);
    (void)timeout_ns;
#endif
    job(state);
    STORE(&state->caller_count, iterations);
    if (local) {
        job(state);
        STORE(&state->caller_count, 2 * iterations);
    }
#ifdef THREADED
    else {
        /* Even a stalled accepted worker has a bounded wait. Do not replay
         * its work on the caller: it may have already performed effects. */
        if (!LOAD(&state->done))
            __builtin_wasm_memory_atomic_wait32((int *)&state->done, 0, timeout_ns);
        if (!completed_or_cancel(state))
            return -1;
    }
#endif
    return (int)LOAD(&state->total);
}
