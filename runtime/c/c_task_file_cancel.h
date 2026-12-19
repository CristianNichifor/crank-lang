/* Private host adapter for the guarded read-pair experiment. The caller
   lends one control block to a pair, including its wake and optional
   monotonic deadline. Keep them live until the group returns. Only the
   signaller may signal the borrowed wake during execution. */
typedef struct {
    const uni_cancel_read_wake *wake;
    const struct timespec *deadline;
    int results[2];
} uni_task_file_control;

typedef struct {
    uni_task_file_control *control;
    unsigned index;
    int stopped;
} uni_task_file_slot;

/* The caller selects the control. Each dispatched thunk installs its own
   slot around the normal fs function, including on caller fallback. The
   host read is reached only after the bundled capability check succeeds. */
UNI_RUNTIME_STORAGE _Thread_local uni_task_file_control *uni_task_file_requested UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE _Thread_local uni_task_file_slot uni_task_file_active UNI_RUNTIME_INIT(= {0});

static inline uni_u8 uni_task_file_prepare(uni_task_file_slot *left, uni_task_file_slot *right,
                                          uni_u8 executor) {
    uni_task_file_control *control = uni_task_file_requested;
    if (!control) return executor;
    /* No host read if fs rejects the capability. Skip identity queries and
       pool startup on an observed stop, but still execute both fs checks. */
    control->results[0] = control->results[1] = INT_MIN;
    int stopped = !control->wake || control->wake->descriptor < 0 ? UNI_CANCEL_READ_FAILED
        : uni_cancel_read_check(control->wake, control->deadline);
    *left = (uni_task_file_slot){control, 0, stopped};
    *right = (uni_task_file_slot){control, 1, stopped};
    return stopped ? 0 : executor;
}

static inline int uni_task_file_input(uni_i32 file, uni_u8 *data, uni_u64 capacity, const uni_u64 *at) {
    uni_task_file_slot slot = uni_task_file_active;
    if (!slot.control) {
#ifdef UNI_FILE_AT
        if (at) return uni_file_read_at(file, data, capacity, *at);
#endif
        return uni_file_read_some(file, data, capacity);
    }
    uint64_t offset = at ? *at : 0;
    int count = slot.stopped ? slot.stopped : uni_cancel_file_input_until(slot.control->wake, file, data,
        capacity > 0x40000000ULL ? 0x40000000u : (uint32_t)capacity,
        at ? &offset : NULL, slot.control->deadline);
    if (count > 0 && (uni_u64)count > capacity) uni_trap();
    /* fs.Error has only ReadFailed here. Keep the specific private outcome
       in the caller's slot, published by the existing group join. */
    slot.control->results[slot.index] = count;
    return count;
}

#define uni_file_read_some(file,data,capacity) uni_task_file_input(file,data,capacity,NULL)
#ifdef UNI_FILE_AT
static inline int uni_task_file_input_at(uni_i32 file, uni_u8 *data, uni_u64 capacity, uni_u64 at) {
    return uni_task_file_input(file, data, capacity, &at);
}
#define uni_file_read_at uni_task_file_input_at
#endif
