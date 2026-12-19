/* Standalone host/guest handshake probe for the W1 env ABI proposal.
 * No compiler, allocator or task runtime changes are required to run it. */
#define EXPORT(name) __attribute__((export_name(#name)))

#ifdef THREADED
#ifdef WASI_THREADS
__attribute__((import_module("wasi"), import_name("thread-spawn")))
extern int thread_spawn(unsigned argument);
static int spawned_id;
static int start_worker(int start, unsigned argument) {
    if (start != 1)
        __builtin_trap();
    spawned_id = thread_spawn(argument);
    return spawned_id;
}
#else
__attribute__((import_module("env"), import_name("start_worker")))
extern int start_worker(int start, unsigned argument);
#endif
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

/* Each freestanding Crank export is compiled in its own translation unit. */
#ifdef BUFFER_JOBS
extern unsigned uni_export_add_index(unsigned *out, unsigned length, unsigned index);
extern unsigned uni_export_add_odd(unsigned *out, unsigned length, unsigned index);
#elif defined(CRANK_JOB)
extern unsigned uni_export_contribution(unsigned index);
#endif

static unsigned element(State *state, int peer, unsigned index) {
#ifdef BUFFER_JOBS
    /* Fixed loans in page 1. Leave a gap between the outputs for canaries. */
    if (peer)
        return uni_export_add_odd((unsigned *)77824, state->iterations, index);
    return uni_export_add_index((unsigned *)73728, state->iterations, index);
#elif defined(CRANK_JOB)
    return uni_export_contribution(index + 1);
#else
    return index + 1;
#endif
}

static void job(State *state, int peer) {
    for (unsigned i = 0; i < state->iterations; ++i)
        ADD(&state->total, element(state, peer, i));
}

/* Record an actual live C stack slot as an integer, without dereferencing
 * it after the call. The host checks it belongs to the instance's region. */
EXPORT(stack_slot) void stack_slot(unsigned *out) {
    volatile unsigned local = 123;
    *out = (unsigned)&local;
}

#ifdef THREADED
/* Compare the generation and phase in one atomic operation. Never wrap:
 * an old queued message must not become valid again in this memory. */
enum { PHASE_BITS = 3, PHASE_MASK = 7, MAX_GENERATION = ~0u >> PHASE_BITS };

EXPORT(generation) unsigned generation(State *state) {
    return LOAD(&state->phase) >> PHASE_BITS;
}

static int transition(State *state, unsigned token, unsigned from, unsigned to) {
    if (!token || token > MAX_GENERATION)
        return 0;
    from |= token << PHASE_BITS;
    to |= token << PHASE_BITS;
    return __atomic_compare_exchange_n(&state->phase, &from, to, 0,
                                       __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);
}

/* The owner calls this after run_jobs and the peer's matching report
 * (or teardown), once all accepted accesses to this generation have ended. */
EXPORT(release_slot) int release_slot(State *state, unsigned token) {
    return transition(state, token, COMPLETED, IDLE)
        || transition(state, token, CANCELLED, IDLE)
        || transition(state, token, LOCAL, IDLE);
}

/* A late worker must claim the pending job before performing any effects.
 * pause_after is a test-only barrier after the selected number of effects. */
EXPORT(worker_entry) int worker_entry(State *state, unsigned token, unsigned pause_after) {
    if (!transition(state, token, PENDING, RUNNING))
        return 0;
    unsigned count = 0;
    while (count < state->iterations && LOAD(&state->phase) == ((token << PHASE_BITS) | RUNNING)) {
        ADD(&state->total, element(state, 1, count));
        ++count;
        STORE(&state->worker_count, count);
        if (pause_after && count == pause_after) {
#ifdef GROWABLE
            /* The owner grows shared memory while this frame is live. Publish
               the stack address before signaling the test barrier. */
            volatile unsigned marker = token;
            STORE((unsigned *)65616, (unsigned)&marker);
#endif
            STORE(&state->partial_ready, 1);
            __builtin_wasm_memory_atomic_notify((int *)&state->partial_ready, 1);
            if (!LOAD(&state->gate))
                __builtin_wasm_memory_atomic_wait32((int *)&state->gate, 0, 5000000000LL);
            if (!LOAD(&state->gate))
                return -1;  /* The test did not release its barrier. */
#ifdef GROWABLE
            /* The owner grew the shared backing store in a different
               instance. Refresh this instance's extent before reading
               the new tail, without requesting another page. */
            unsigned extent = __builtin_wasm_memory_grow(0, 0);
            unsigned pages = __builtin_wasm_memory_size(0);
            if (pages <= 4 || pages != extent || pages != LOAD((unsigned *)65620) || marker != token)
                __builtin_trap();
            /* Exchange a sentinel with the host at the new upper bound. */
            unsigned *last = (unsigned *)(pages * 65536 - sizeof(unsigned));
            if (ADD(last, 1) != marker)
                __builtin_trap();
#endif
        }
    }
    if (count != state->iterations || !transition(state, token, RUNNING, COMPLETED))
        return 0;
    STORE(&state->done, 1);
    __builtin_wasm_memory_atomic_notify((int *)&state->done, 1);
    return 1;
}

/* Only cancel the peer job for the current submission. The host must
 * join all cancellation sources before making the slot idle again. */
static int claim_cancel(State *state, unsigned token) {
    return transition(state, token, PENDING, CANCELLED) || transition(state, token, RUNNING, CANCELLED);
}

EXPORT(cancel_peer) int cancel_peer(State *state, unsigned token) {
    if (!claim_cancel(state, token))
        return 0;
    /* Publish a sticky wake before notifying. The caller or a peer waiting
       at a test barrier may not have entered atomic.wait yet. */
    STORE(&state->done, 2);
    __builtin_wasm_memory_atomic_notify((int *)&state->done, 1);
    STORE(&state->gate, 1);
    __builtin_wasm_memory_atomic_notify((int *)&state->gate, 1);
    return 1;
}

static int completed_or_cancel(State *state, unsigned token) {
    /* Only the winner of the completion/cancellation transition owns the
     * result. There are at most two nonterminal phases to race with. */
    if (claim_cancel(state, token))
        return 0;
    return LOAD(&state->phase) == ((token << PHASE_BITS) | COMPLETED);
}
#endif

EXPORT(run_jobs) int run_jobs(State *state, unsigned iterations, long long timeout_ns) {
#ifdef BUFFER_JOBS
    if ((unsigned)state != 65536 || iterations > 1000)
        return -4;
#endif
#ifdef THREADED
    unsigned previous = LOAD(&state->phase);
    if (previous & PHASE_MASK)
        return -2;
    if ((previous >> PHASE_BITS) == MAX_GENERATION)
        return -3;
    unsigned token = (previous >> PHASE_BITS) + 1;
    unsigned initializing = (token << PHASE_BITS) | INITIALIZING;
    if (!__atomic_compare_exchange_n(&state->phase, &previous, initializing, 0,
                                     __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST))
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
    STORE(&state->phase, (token << PHASE_BITS) | PENDING);
    int started = start_worker(1, (unsigned)state);
    /* Close the pending slot before fallback. If a worker already claimed
       it despite a reported refusal, join it instead of duplicating effects. */
    int local = started < 0 && transition(state, token, PENDING, LOCAL);
#else
    int local = 1;
    STORE(&state->phase, LOCAL);
    (void)timeout_ns;
#endif
    job(state, 0);
    STORE(&state->caller_count, iterations);
    if (local) {
        job(state, 1);
        STORE(&state->caller_count, 2 * iterations);
    }
#ifdef THREADED
    else {
        /* Even a stalled accepted worker has a bounded wait. Do not replay
         * its work on the caller: it may have already performed effects. */
        if (!LOAD(&state->done))
            __builtin_wasm_memory_atomic_wait32((int *)&state->done, 0, timeout_ns);
        if (!completed_or_cancel(state, token))
            return -1;
    }
#endif
    return (int)LOAD(&state->total);
}
