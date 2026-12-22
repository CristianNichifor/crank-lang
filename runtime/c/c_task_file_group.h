/* Validate all held files before giving any task to the pool. The compiler
   supplies the same fixed bound for identity scratch space and result slots. */
static inline void uni_task_file_group(uni_task **tasks, const int *files, unsigned count, uni_u8 executor) {
#if UNI_TASK_FILE_IDENTITY_SUPPORTED && UNI_THREADS >= 2 && !defined(UNI_MEMORY_LIMIT)
    if (executor) {
        executor=uni_task_files_distinct(files,count);
#ifdef UNI_TASK_FILE_CANCEL_ENABLED
        /* A stop during even the last or a failed lookup applies to every
           slot. Do not lose that stop on the source-order fallback. */
        if (uni_task_file_guard_stopped()) executor=0;
#endif
    }
#else
    (void)files;
    executor=0;
#endif
    uni_task_group(tasks,count,executor);
}

/* A compute frame has no descriptor. Validate exactly the borrowed files. */
static inline void uni_task_file_compute_group(uni_task **tasks, const int *files, unsigned file_count,
                                               unsigned count, uni_u8 executor) {
#if UNI_TASK_FILE_IDENTITY_SUPPORTED && UNI_THREADS >= 2 && !defined(UNI_MEMORY_LIMIT)
    executor = executor && file_count && file_count < count && count <= UNI_TASK_FILE_LIMIT
               && uni_task_files_distinct(files, file_count);
#else
    (void)files;
    (void)file_count;
    executor = 0;
#endif
    uni_task_group(tasks, count, executor);
}

#if UNI_TASK_FILE_IDENTITY_SUPPORTED && defined(UNI_TASK_GROUP_ORDERED)
static inline void uni_task_mixed_group(uni_task **tasks, const int *files, unsigned file_count,
                                        unsigned count, uni_u32 network_mask, uni_u8 executor) {
    /* One native connection has at most two independent directions. The
       ordered pool verifies at least one worker before dispatching either. */
    if (!executor || count < 2 || count > UNI_TASK_FILE_LIMIT || count > 32 ||
        !network_mask || (network_mask >> (count - 1)) > 1 ||
        __builtin_popcount(network_mask) > 2 ||
        (file_count && !uni_task_files_distinct(files, file_count))) {
        uni_task_group(tasks, count, 0);
        return;
    }
    /* Reserve the caller for one transfer. Workers pick up the finite work
       before taking additional transfers that could block. The separate
       source list still governs traps and source-order fallback. */
    uni_task *dispatch[UNI_TASK_FILE_LIMIT];
    unsigned network = (unsigned)__builtin_ctz(network_mask);
    dispatch[0] = tasks[network];
    unsigned next = 1;
    for (unsigned i = 0; i < count; ++i)
        if (!(network_mask & ((uni_u32)1 << i))) dispatch[next++] = tasks[i];
    for (unsigned i = network + 1; i < count; ++i)
        if (network_mask & ((uni_u32)1 << i)) dispatch[next++] = tasks[i];
    uni_task_group_ordered(dispatch, tasks, count, executor);
}
#endif
