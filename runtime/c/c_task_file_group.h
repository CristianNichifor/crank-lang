/* Capture and validate a complete group before giving any task to the pool.
   This header is needed only for a site larger than a pair. The compiler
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
