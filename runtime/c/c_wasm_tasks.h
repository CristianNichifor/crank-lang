/* Experimental Wasm host for compiler-emitted groups of spawn frames.
 * Included after the scalar C runtime, before the generated task thunks.
 * One owner submits consecutive groups, with up to eight peers. */
#ifdef UNI_WASM_TASKS
#if !defined(__wasm32__) || !defined(__wasm_atomics__)
#error "Wasm task groups require wasm32 with atomics enabled"
#else
#ifndef UNI_WASM_WORKERS
#define UNI_WASM_WORKERS 1
#endif
#if UNI_WASM_WORKERS < 1 || UNI_WASM_WORKERS > 8
#error "Wasm task groups support one to eight peers"
#endif
#undef UNI_THREADS
#define UNI_THREADS (1 + UNI_WASM_WORKERS)
typedef struct uni_task {
    void (*run)(struct uni_task *);
    int state;
} uni_task;

__attribute__((import_module("env"), import_name("start_worker")))
extern int start_worker(int selector, unsigned ticket);

/* The stack is entirely within page zero. Pack its 16-bit frame address
 * and a non-wrapping generation into one atomic claim. Low values 1, 2, 3 and 5
 * cannot be aligned addresses. They mean claimed, complete, cancelled and
 * trapped respectively. Only the peer host may publish a trap after a claim.
 * Each peer owns a separate join word at the start of page one. */
#define JOIN_WORD ((unsigned *)65536)
#define FRAME_MASK 65535u
#define GENERATION_STEP 65536u
__attribute__((export_name("worker_count")))
unsigned worker_count(void) { return UNI_WASM_WORKERS; }

__attribute__((export_name("run_peer_at")))
int uni_claim_peer(unsigned index, unsigned ticket) {
    if (index >= UNI_WASM_WORKERS) return 0;
    unsigned frame = ticket & FRAME_MASK;
    unsigned generation = ticket & ~FRAME_MASK;
    if (!generation || !frame || (frame & 3))
        return 0;
    unsigned expected = ticket;
    if (!__atomic_compare_exchange_n(JOIN_WORD + index, &expected, generation | 1, 0,
                                     __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST))
        return 0;
    uni_task *task = (uni_task *)frame;
    task->run(task);
    /* No further frame access after publishing the generated result. */
    __atomic_store_n(JOIN_WORD + index, generation | 2, __ATOMIC_SEQ_CST);
    __builtin_wasm_memory_atomic_notify((int *)JOIN_WORD + index, 1);
    return 1;
}

/* Cancel only a still-pending ticket. A running job keeps its claim.
 * Cancellation aborts the invocation and retires its memory without replay. */
__attribute__((export_name("cancel_peer_at")))
int uni_cancel_peer(unsigned index, unsigned ticket) {
    if (index >= UNI_WASM_WORKERS) return 0;
    unsigned generation = ticket & ~FRAME_MASK;
    if (!generation || !(ticket & FRAME_MASK) || (ticket & 3))
        return 0;
    if (!__atomic_compare_exchange_n(JOIN_WORD + index, &ticket, generation | 3, 0,
                                     __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST))
        return 0;
    for (unsigned i = 0; i < UNI_WASM_WORKERS; ++i)
        __builtin_wasm_memory_atomic_notify((int *)JOIN_WORD + i, 1);
    return 1;
}

__attribute__((export_name("run_peer")))
int run_peer(unsigned ticket) { return uni_claim_peer(0, ticket); }
__attribute__((export_name("cancel_peer")))
int cancel_peer(unsigned ticket) { return uni_cancel_peer(0, ticket); }
#if UNI_WASM_WORKERS >= 2
__attribute__((export_name("run_peer_second")))
int run_peer_second(unsigned ticket) { return uni_claim_peer(1, ticket); }
__attribute__((export_name("cancel_peer_second")))
int cancel_peer_second(unsigned ticket) { return uni_cancel_peer(1, ticket); }
#endif

static void uni_abort_group(const unsigned *tickets, unsigned peers) {
    /* Retire all pending tickets before trapping. Already claimed tasks
       keep their frames until the host stops all workers and discards memory. */
    for (unsigned i = 0; i < peers; ++i) uni_cancel_peer(i, tickets[i]);
    __builtin_trap();
}

static void uni_check_group(const unsigned *tickets, unsigned peers, unsigned generation) {
    for (unsigned i = 0; i < peers; ++i) {
        unsigned observed = __atomic_load_n(JOIN_WORD + i, __ATOMIC_SEQ_CST);
        if (observed == (generation | 3) || observed == (generation | 5))
            uni_abort_group(tickets, peers);
    }
}

static void uni_task_group(uni_task **tasks, unsigned count, uni_u8 executor) {
    if (count < 2) __builtin_trap();
    unsigned previous[UNI_WASM_WORKERS] = {0};
    /* Every earlier peer must have joined, even when this group needs
       only one worker or the generation counter has been exhausted.
       Slot zero participates in every parallel group. Each later slot may lag its predecessor. */
    if (executor) {
        for (unsigned i = 0; i < UNI_WASM_WORKERS; ++i) {
            unsigned word = __atomic_load_n(JOIN_WORD + i, __ATOMIC_SEQ_CST);
            if (word && (!(word & ~FRAME_MASK) || (word & FRAME_MASK) != 2)) __builtin_trap();
            if (i && word > previous[i - 1]) __builtin_trap();
            previous[i] = word;
        }
    }
    if (!executor || previous[0] == (~FRAME_MASK | 2u)) {
        for (unsigned i = 0; i < count; ++i) tasks[i]->run(tasks[i]);
        return;
    }
    unsigned generation = (previous[0] & ~FRAME_MASK) + GENERATION_STEP;
    if (!generation) __builtin_trap();
    unsigned peers = count > UNI_WASM_WORKERS ? UNI_WASM_WORKERS : count - 1;
    unsigned tickets[UNI_WASM_WORKERS];
    int started[UNI_WASM_WORKERS];
    for (unsigned i = 0; i < peers; ++i) {
        unsigned frame = (unsigned)tasks[count - 1 - i];
        if (!frame || frame > FRAME_MASK || (frame & 3)) uni_abort_group(tickets, i);
        tickets[i] = generation | frame;
        if (!__atomic_compare_exchange_n(JOIN_WORD + i, &previous[i], tickets[i], 0,
                                         __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST))
            uni_abort_group(tickets, i);
        started[i] = start_worker(i + 1, tickets[i]);
        uni_check_group(tickets, i + 1, generation);
    }
    for (unsigned i = 0; i < count - peers; ++i) {
        uni_check_group(tickets, peers, generation);
        tasks[i]->run(tasks[i]);
    }
    /* The last task was offered first. Reversing refusals preserves the
       original source order on the caller, including a full fallback. */
    for (unsigned i = peers; i > 0; --i) {
        uni_check_group(tickets, peers, generation);
        if (started[i - 1] < 0) uni_claim_peer(i - 1, tickets[i - 1]);
    }
    for (unsigned i = 0; i < peers; ++i) {
        /* A delayed notify from the preceding group may arrive after
           publication. Recheck all slots on each wake. */
        for (int attempt = 0; attempt < 3; ++attempt) {
            unsigned observed = __atomic_load_n(JOIN_WORD + i, __ATOMIC_SEQ_CST);
            if (observed == (generation | 2)) break;
            uni_check_group(tickets, peers, generation);
            if (__builtin_wasm_memory_atomic_wait32((int *)JOIN_WORD + i, observed, 5000000000LL) == 2)
                break;
        }
        if (__atomic_load_n(JOIN_WORD + i, __ATOMIC_SEQ_CST) != (generation | 2))
            uni_abort_group(tickets, peers);
    }
}
#endif
#endif
