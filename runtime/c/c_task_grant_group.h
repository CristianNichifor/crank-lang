/* Each resumable call owns its loan for the entire group. A short transfer
   updates the caller's prefix before its frame records any pending wait. */
static inline void uni_task_grant_group(uni_task **tasks, uni_grant_pause **pauses,
                                         unsigned count, uni_u8 executor, int (*wait_ready)(int, int)) {
    if (!executor) {
        uni_task_group(tasks, count, 0);
        return;
    }
    for (unsigned i = 0; i < count; ++i)
        if (pauses[i]) pauses[i]->mask = 0;
    uni_task_group(tasks, count, executor);

    uni_task *runnable[UNI_TASK_FILE_LIMIT];
    for (;;) {
        int interests = 0;
        int timeout = 10;
        unsigned next = 0;
        for (unsigned i = 0; i < count; ++i) {
            uni_grant_pause *pause = pauses[i];
            if (!pause || pause->mask <= 0) continue;
            interests |= pause->mask;
            if (pause->timeout_ms < timeout) timeout = pause->timeout_ms;
            runnable[next++] = tasks[i];
        }
        if (!next) return;

        /* No task frame occupies a worker while the coordinator waits. All
           parked steps recheck cancellation and deadlines on each wake,
           including a timeout, interruption, or another socket's event. */
        int ready = wait_ready(interests, timeout);
        for (unsigned i = 0; i < count; ++i) {
            uni_grant_pause *pause = pauses[i];
            if (!pause || pause->mask <= 0) continue;
            pause->mask = ready < 0 ? -2 : 0;
            tasks[i]->state = 0;
            tasks[i]->ended = 0;
        }
        uni_task_group(runnable, next, executor);
    }
}
