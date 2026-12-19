/* Private join_all experiment, included only by the native probe after
   c_runtime.h, c_cancel_file_read.h and c_task_file_identity.h. Borrow
   both held files, disjoint writable buffers, wake and optional absolute
   deadline until return. The host must exclude concurrent close/replacement
   and other readers. The caller has already checked each file's read right. */
#if UNI_CANCEL_FILE_READ_SUPPORTED
typedef struct {
    int file;
    uint8_t *into;
    uint32_t capacity;
    int positioned;
    uint64_t offset;
} probe_read;

typedef struct {
    int first, second;
} probe_results;

static inline int probe_join(probe_results results) {
    if (results.first < 0) return results.first;
    return results.second < 0 ? results.second : 0;
}

static inline int probe_one(const uni_cancel_read_wake *wake, const struct timespec *deadline,
                            probe_read input) {
    return uni_cancel_file_input_until(wake, input.file, input.into, input.capacity,
                                       input.positioned ? &input.offset : NULL, deadline);
}

#if UNI_THREADS
typedef struct {
    uni_task task;
    const uni_cancel_read_wake *wake;
    const struct timespec *deadline;
    probe_read input;
    int result;
} probe_frame;

static void probe_run(uni_task *task) {
    probe_frame *frame = (probe_frame *)task;
    frame->result = probe_one(frame->wake, frame->deadline, frame->input);
}
#endif

static probe_results probe_pair(const uni_cancel_read_wake *wake, const struct timespec *deadline,
                                probe_read first, probe_read second, uni_u8 executor) {
    /* An already stopped batch does no file metadata work. Each invocation
       checks again, including a caller reclaiming a queued second task. */
    int stop = wake->descriptor < 0 ? UNI_CANCEL_READ_FAILED : uni_cancel_read_check(wake, deadline);
    if (stop) return (probe_results){stop, stop};
#if UNI_THREADS
    probe_frame a = {.task.run=probe_run, .wake=wake, .deadline=deadline, .input=first};
    probe_frame b = {.task.run=probe_run, .wake=wake, .deadline=deadline, .input=second};
    uni_task_file_pair(&a.task, first.file, &b.task, second.file, executor);
    /* Cancellation is never permission to stop waiting for either frame.
       Preserve successful byte counts even if the other task cancelled. */
    return (probe_results){a.result, b.result};
#else
    (void)executor;
    int a = probe_one(wake, deadline, first);
    int b = probe_one(wake, deadline, second);
    return (probe_results){a, b};
#endif
}
#endif
