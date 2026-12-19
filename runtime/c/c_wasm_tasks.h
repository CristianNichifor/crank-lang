/* Experimental Wasm host for compiler-emitted groups of spawn frames.
 * Included after the scalar C runtime, before the generated task thunks.
 * One owner submits consecutive groups, with at most one peer. */
#ifdef UNI_WASM_TASKS
#if !defined(__wasm32__) || !defined(__wasm_atomics__)
#error "Wasm task groups require wasm32 with atomics enabled"
#else
#undef UNI_THREADS
#define UNI_THREADS 2
typedef struct uni_task {
    void (*run)(struct uni_task *);
    int state;
} uni_task;

__attribute__((import_module("env"), import_name("start_worker")))
extern int start_worker(int selector, unsigned ticket);

/* The stack is entirely within page zero. Pack its 16-bit frame address
 * and a non-wrapping generation into one atomic claim. Low values 1, 2, 3 and 5
 * cannot be aligned addresses. They mean claimed, complete, cancelled and
 * trapped respectively. Only the peer host may publish a trap after a claim. */
#define JOIN_WORD ((unsigned *)65536)
#define FRAME_MASK 65535u
#define GENERATION_STEP 65536u
__attribute__((export_name("run_peer")))
int run_peer(unsigned ticket) {
    unsigned frame = ticket & FRAME_MASK;
    unsigned generation = ticket & ~FRAME_MASK;
    if (!generation || !frame || (frame & 3))
        return 0;
    unsigned expected = ticket;
    if (!__atomic_compare_exchange_n(JOIN_WORD, &expected, generation | 1, 0,
                                     __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST))
        return 0;
    uni_task *task = (uni_task *)frame;
    task->run(task);
    /* No further frame access after publishing the generated result. */
    __atomic_store_n(JOIN_WORD, generation | 2, __ATOMIC_SEQ_CST);
    __builtin_wasm_memory_atomic_notify((int *)JOIN_WORD, 1);
    return 1;
}

/* Cancel only a still-pending ticket. A running job keeps its claim.
 * Cancellation aborts the invocation and retires its memory without replay. */
__attribute__((export_name("cancel_peer")))
int cancel_peer(unsigned ticket) {
    unsigned generation = ticket & ~FRAME_MASK;
    if (!generation || !(ticket & FRAME_MASK) || (ticket & 3))
        return 0;
    if (!__atomic_compare_exchange_n(JOIN_WORD, &ticket, generation | 3, 0,
                                     __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST))
        return 0;
    __builtin_wasm_memory_atomic_notify((int *)JOIN_WORD, 1);
    return 1;
}

static void uni_task_group(uni_task **tasks, unsigned count, uni_u8 executor) {
    if (count < 2) __builtin_trap();
    unsigned previous = executor ? __atomic_load_n(JOIN_WORD, __ATOMIC_SEQ_CST) : 0;
    /* Only the completed final generation retires this slot. Leave that
       word intact forever so delayed claims can never match again. */
    if (!executor || previous == (~FRAME_MASK | 2u)) {
        for (unsigned i = 0; i < count; ++i) tasks[i]->run(tasks[i]);
        return;
    }
    /* The peer takes the last task. Refusal therefore preserves source
       order without a second ticket or any additional worker stacks. */
    unsigned frame = (unsigned)tasks[count - 1];
    if (!frame || frame > FRAME_MASK || (frame & 3)) __builtin_trap();
    if (previous && (previous & FRAME_MASK) != 2) __builtin_trap();
    unsigned generation = (previous & ~FRAME_MASK) + GENERATION_STEP;
    if (!generation) __builtin_trap();  /* Never recycle a stale ticket. */
    unsigned ticket = generation | frame;
    if (!__atomic_compare_exchange_n(JOIN_WORD, &previous, ticket, 0,
                                     __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST))
        __builtin_trap();
    int started = start_worker(1, ticket);
    for (unsigned i = 0; i < count - 1; ++i) {
        unsigned observed = __atomic_load_n(JOIN_WORD, __ATOMIC_SEQ_CST);
        if (observed == (generation | 3) || observed == (generation | 5)) __builtin_trap();
        tasks[i]->run(tasks[i]);
    }
    if (started < 0) run_peer(ticket);
    /* A delayed notify from the preceding group can arrive after this
       publication. The sole peer then claims the ticket and completes it.
       Always check the full generation, even on a successful wake. */
    for (int attempt = 0; attempt < 3; ++attempt) {
        unsigned observed = __atomic_load_n(JOIN_WORD, __ATOMIC_SEQ_CST);
        if (observed == (generation | 2)) return;
        if (observed == (generation | 3) || observed == (generation | 5)) __builtin_trap();
        if (__builtin_wasm_memory_atomic_wait32((int *)JOIN_WORD, observed, 5000000000LL) == 2)
            break;
    }
    if (__atomic_load_n(JOIN_WORD, __ATOMIC_SEQ_CST) != (generation | 2)) {
        /* Retire a pending ticket before the owner traps. A delayed worker
           must not start on the abandoned frame during host teardown. If
           the peer already claimed it, the host still discards the memory. */
        cancel_peer(ticket);
        __builtin_trap();
    }
}
#endif
#endif
