/* Private host for the two compiler-emitted spawn frames in spawn_pair.crk.
 * Included after the scalar C runtime, before the generated task thunks.
 * One group per fresh memory. Only the owner calls uni_run. */
#ifdef PROBE_TASKS
#undef UNI_THREADS
#define UNI_THREADS 2
typedef struct uni_task {
    void (*run)(struct uni_task *);
    int state;
} uni_task;

__attribute__((import_module("env"), import_name("start_worker")))
extern int start_worker(int selector, unsigned frame);

/* The join word outlives the caller's stack. Its states are idle (0),
 * published (frame address), claimed (1) and complete (2). */
#define JOIN_WORD ((unsigned *)65536)
__attribute__((export_name("run_peer")))
int run_peer(unsigned frame) {
    if (frame < 4 || frame >= 65536 || (frame & 3))
        return 0;
    unsigned expected = frame;
    if (!__atomic_compare_exchange_n(JOIN_WORD, &expected, 1, 0,
                                     __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST))
        return 0;
    uni_task *task = (uni_task *)frame;
    task->run(task);
    /* No further frame access after publishing the generated result. */
    __atomic_store_n(JOIN_WORD, 2, __ATOMIC_SEQ_CST);
    __builtin_wasm_memory_atomic_notify((int *)JOIN_WORD, 1);
    return 1;
}

static void uni_task_group(uni_task **tasks, unsigned count, uni_u8 executor) {
    if (count != 2) __builtin_trap();
    if (!executor) {
        tasks[0]->run(tasks[0]);
        tasks[1]->run(tasks[1]);
        return;
    }
    unsigned frame = (unsigned)tasks[1];
    unsigned idle = 0;
    if (!__atomic_compare_exchange_n(JOIN_WORD, &idle, frame, 0,
                                     __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST))
        __builtin_trap();
    int started = start_worker(1, frame);
    tasks[0]->run(tasks[0]);
    if (started < 0) run_peer(frame);
    /* A pending -> claimed race can change the expected value just before
       waiting. The peer always signals completion on this same word. */
    for (int attempt = 0; attempt < 2; ++attempt) {
        unsigned observed = __atomic_load_n(JOIN_WORD, __ATOMIC_SEQ_CST);
        if (observed == 2) return;
        if (__builtin_wasm_memory_atomic_wait32((int *)JOIN_WORD, observed, 5000000000LL) == 2)
            break;
    }
    if (__atomic_load_n(JOIN_WORD, __ATOMIC_SEQ_CST) != 2)
        __builtin_trap();  /* The owner must discard this memory without replay. */
}
#endif
