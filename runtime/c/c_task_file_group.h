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

#if UNI_TASK_FILE_IDENTITY_SUPPORTED && defined(UNI_TASK_GROUP_ORDERED) && !defined(_WIN32)
static inline void uni_task_mixed_group(uni_task **tasks, const int *files, unsigned file_count,
                                        unsigned count, unsigned network, uni_u8 executor) {
    if (!executor || (file_count && !uni_task_files_distinct(files, file_count))) {
        uni_task_group(tasks, count, 0);
        return;
    }
    /* The caller can block in the one network operation while workers
       drain the file queue. Keep source order for traps and fallback. */
    uni_task *dispatch[UNI_TASK_FILE_LIMIT];
    dispatch[0] = tasks[network];
    unsigned next = 1;
    for (unsigned i = 0; i < count; ++i)
        if (i != network) dispatch[next++] = tasks[i];
    uni_task_group_ordered(dispatch, tasks, count, executor);
}
#endif
