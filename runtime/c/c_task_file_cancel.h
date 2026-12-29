/* Private host adapter for the guarded read experiment. The caller
   lends one control block to a group, including its wake and optional
   monotonic deadline. Keep them live until the group returns. Only the
   signaller may signal the borrowed wake during execution. */
#define UNI_TASK_FILE_CANCEL_ENABLED 1
#ifndef UNI_TASK_FILE_LIMIT
#define UNI_TASK_FILE_LIMIT 2
#endif
#ifdef UNI_TASK_WIN_PIPE
#define UNI_CANCEL_READ_FAILED UNI_WIN_PIPE_FAILED
#define UNI_CANCEL_READ_CANCELLED UNI_WIN_PIPE_CANCELLED
#define UNI_CANCEL_READ_DEADLINE UNI_WIN_PIPE_DEADLINE
#endif
typedef struct {
#ifdef UNI_TASK_WIN_PIPE
    HANDLE wake; /* borrowed manual-reset event */
    const uint64_t *deadline; /* absolute uni_monotonic_ns */
#else
    const uni_cancel_read_wake *wake;
    const struct timespec *deadline;
#endif
#if UNI_TASK_FILE_PAIR_ENABLED
    uni_i64 group_deadline; /* snapshot for caller-side identity checks */
#endif
    int results[UNI_TASK_FILE_LIMIT];
    int stopped;  /* written by the caller before dispatch, then read-only */
} uni_task_file_control;

typedef struct {
    uni_task_file_control *control;
    unsigned index;
    uni_i64 scope_deadline; /* absolute monotonic nanoseconds, 0 when absent */
} uni_task_file_slot;

/* The caller selects the control. Each dispatched thunk installs its own
   slot around the normal fs function, including on caller fallback. The
   host read is reached only after the bundled capability check succeeds. */
UNI_RUNTIME_STORAGE _Thread_local uni_task_file_control *uni_task_file_requested UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE _Thread_local uni_task_file_slot uni_task_file_active UNI_RUNTIME_INIT(= {0});

#ifndef UNI_TASK_WIN_PIPE
static inline int uni_task_file_limit(const struct timespec **deadline, struct timespec *scope, uni_i64 limit) {
    if (limit > 0) {
        /* Use the earlier valid limit without changing borrowed host storage.
           Leave invalid host deadlines for the normal error path. */
        uni_i64 seconds = limit / 1000000000;
        scope->tv_sec = (time_t)seconds;
        scope->tv_nsec = (long)(limit % 1000000000);
        if ((uni_i64)scope->tv_sec != seconds) return UNI_CANCEL_READ_FAILED;
        const struct timespec *host = *deadline;
        if (!host || (host->tv_nsec >= 0 && host->tv_nsec < 1000000000L &&
            (host->tv_sec > scope->tv_sec ||
             (host->tv_sec == scope->tv_sec && host->tv_nsec > scope->tv_nsec))))
            *deadline = scope;
    }
    return 0;
}

#else
static inline const uint64_t *uni_task_windows_limit(const uint64_t *host, uint64_t *scope,
                                                     uni_i64 limit) {
    *scope = (uint64_t)limit;
    return limit > 0 && (!host || *scope < *host) ? scope : host;
}
#endif

#if UNI_TASK_FILE_PAIR_ENABLED
/* The public flag supplies only a scope deadline. The caller restores
   its previous control after all results are published, before any join
   propagates an error. A frozen test clock uses the ordinary read path. */
static inline uni_task_file_control *uni_task_file_group_enter(uni_task_file_control *control, uni_u8 clock) {
    uni_task_file_control *previous = uni_task_file_requested;
    uni_task_file_requested = clock == 1 ? control : NULL;
    return previous;
}

/* Check between descriptor queries and before dispatch. Latch the first
   observed stop for all slots, even if a wake follows an expired deadline. */
static inline int uni_task_file_guard_stopped(void) {
    uni_task_file_control *control = uni_task_file_requested;
    if (!control) return 0;
    if (!control->stopped) {
#ifdef UNI_TASK_WIN_PIPE
        DWORD delay;
        uint64_t scope;
        const uint64_t *deadline = uni_task_windows_limit(control->deadline, &scope, control->group_deadline);
        control->stopped = uni_win_pipe_check(control->wake, deadline, &delay);
#else
        const struct timespec *deadline = control->deadline;
        struct timespec scope;
        control->stopped = uni_task_file_limit(&deadline, &scope, control->group_deadline);
        if (!control->stopped) control->stopped = uni_cancel_read_check(control->wake, deadline);
#endif
    }
    return control->stopped;
}

static inline uni_u8 uni_task_file_prepare(uni_task_file_slot **slots, unsigned count, uni_u8 executor,
                                           uni_u8 clock, uni_i64 limit, uni_u8 scope_only) {
    uni_task_file_control *control = uni_task_file_requested;
    if (!control) return executor;
    if (count > UNI_TASK_FILE_LIMIT) uni_trap();
    /* No host read if fs rejects the capability. Skip identity queries and
       pool startup on an observed stop, but still execute every fs check. */
    control->group_deadline = clock == 1 ? limit : 0;
    for (unsigned i = 0; i < UNI_TASK_FILE_LIMIT; ++i) control->results[i] = INT_MIN;
    for (unsigned i = 0; i < count; ++i) *slots[i] = (uni_task_file_slot){control, i, control->group_deadline};
    /* Public groups borrow only the Crank deadline. Private host groups
       still require their own valid wake, even with a scope deadline. */
    control->stopped = !scope_only && (!control->wake
#ifdef UNI_TASK_WIN_PIPE
        || control->wake == INVALID_HANDLE_VALUE
#else
        || control->wake->descriptor < 0
#endif
        )
        ? UNI_CANCEL_READ_FAILED : 0;
    return uni_task_file_guard_stopped() ? 0 : executor;
}
#endif

#ifdef UNI_TASK_WIN_PIPE
/* Only for an exclusively read, synchronous byte pipe or local disk file. Borrow the exact
   handle behind the binary CRT descriptor and leave ownership with fs. */
static inline int uni_task_windows_input(uni_task_file_slot slot, uni_i32 file,
                                         uni_u8 *data, uni_u64 capacity, const uni_u64 *at) {
    if (slot.control->stopped) return slot.control->stopped;
    if (file < 0) return UNI_CANCEL_READ_FAILED;
#ifdef _MSC_VER
    _invalid_parameter_handler previous = _set_thread_local_invalid_parameter_handler(uni_kind_invalid_parameter);
#endif
    intptr_t raw = _get_osfhandle(file);
#ifdef _MSC_VER
    _set_thread_local_invalid_parameter_handler(previous);
#endif
    if (raw == -1 || raw == -2) return UNI_CANCEL_READ_FAILED;
    uint64_t scope;
    const uint64_t *deadline = uni_task_windows_limit(slot.control->deadline, &scope, slot.scope_deadline);
    HANDLE handle = (HANDLE)raw;
    DWORD amount = capacity > 0x40000000ULL ? 0x40000000u : (DWORD)capacity;
#ifdef UNI_TASK_WIN_FILE_DEADLINES
    DWORD delay;
    int stopped = uni_win_pipe_check(slot.control->wake, deadline, &delay);
    if (stopped) return stopped;
    if (GetFileType(handle) == FILE_TYPE_DISK) {
        FILE_STANDARD_INFO info;
        if (!GetFileInformationByHandleEx(handle, FileStandardInfo, &info, sizeof info) ||
            info.Directory || info.DeletePending) return UNI_CANCEL_READ_FAILED;
        stopped = uni_win_pipe_check(slot.control->wake, deadline, &delay);
        if (stopped) return stopped;
        /* Once a synchronous regular-file read starts, report its result. */
#ifdef UNI_FILE_AT
        if (at) return uni_file_read_at(file, data, amount, *at);
#endif
        return uni_file_read_some(file, data, amount);
    }
#endif
    return at ? UNI_CANCEL_READ_FAILED :
        uni_win_pipe_read_until(slot.control->wake, handle, data, amount, deadline);
}
#endif

static inline int uni_task_file_input(uni_i32 file, uni_u8 *data, uni_u64 capacity, const uni_u64 *at) {
    uni_task_file_slot slot = uni_task_file_active;
    if (!slot.control) {
#ifdef UNI_FILE_AT
        if (at) return uni_file_read_at(file, data, capacity, *at);
#endif
        return uni_file_read_some(file, data, capacity);
    }
#ifdef UNI_TASK_WIN_PIPE
    int count = uni_task_windows_input(slot, file, data, capacity, at);
#else
    uint64_t offset = at ? *at : 0;
    const struct timespec *deadline = slot.control->deadline;
    struct timespec scope;
    if (uni_task_file_limit(&deadline, &scope, slot.scope_deadline)) {
        slot.control->results[slot.index] = UNI_CANCEL_READ_FAILED;
        return UNI_CANCEL_READ_FAILED;
    }
    int count = slot.control->stopped ? slot.control->stopped : uni_cancel_file_input_until(slot.control->wake, file, data,
        capacity > 0x40000000ULL ? 0x40000000u : (uint32_t)capacity,
        at ? &offset : NULL, deadline);
#endif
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
#ifdef UNI_TOKEN_POSITIONED_READ
/* An active task slot has its own wake and deadline protocol. */
#define uni_file_read_at_cancel(fd,p,n,at,cancel) \
    (uni_task_file_active.control ? uni_token_read_result(uni_task_file_input_at(fd,p,n,at)) \
                                  : (uni_file_read_at_cancel)(fd,p,n,at,cancel))
#endif
#endif

/* A separate host opt-in for one caller-thread read. The host owns the
   control, wake and optional deadline until the read returns, and must
   exclude competing readers of the descriptor (including other aliases).
   No worker is started. Restore the slot before the implicit join, so
   ordinary reads in defers or after a caught error have normal semantics. */
UNI_RUNTIME_STORAGE _Thread_local uni_task_file_control *uni_task_file_single_requested UNI_RUNTIME_INIT(= 0);

/* The build opt-in lends stack storage to exactly one call. The test
   clock never advances during a wait and keeps the ordinary read path. */
static inline uni_task_file_slot uni_task_file_deadline_enter(uni_task_file_control *control,
                                                              uni_u8 clock, uni_i64 limit) {
    uni_task_file_slot previous = uni_task_file_active;
    control->results[0] = INT_MIN;
    uni_task_file_active = (uni_task_file_slot){clock == 1 ? control : NULL, 0, limit};
    return previous;
}

static inline uni_task_file_slot uni_task_file_single_enter(void) {
    uni_task_file_slot previous = uni_task_file_active;
    uni_task_file_control *control = uni_task_file_single_requested;
    if (control) {
        control->results[0] = INT_MIN; /* fs may deny the read without a syscall */
        control->stopped = !control->wake ? UNI_CANCEL_READ_FAILED : 0;
    }
    uni_task_file_active = (uni_task_file_slot){control, 0, 0};
    return previous;
}

/* time.monotonic and the host wait share a clock. A test clock
   never advances during the wait. The ordinary generated gate already handles an
   expired clock before it calls the task, including nonpositive limits. */
static inline void uni_task_file_scope_deadline(uni_u8 clock, uni_i64 limit) {
    if (clock == 1) uni_task_file_active.scope_deadline = limit;
}

/* A denied read or an expired spawn gate never reached host input.
   Its untouched result slot (INT_MIN) leaves the original error intact. */
static inline uni_u32 uni_task_file_outcome(uni_task_file_slot slot, uni_u32 original,
                                             uni_u32 cancelled, uni_u32 deadline) {
    if (!slot.control) return original;
    int result = slot.control->results[slot.index];
    if (result == UNI_CANCEL_READ_CANCELLED) return cancelled;
    if (result == UNI_CANCEL_READ_DEADLINE) return deadline;
    return original;
}

static inline uni_u32 uni_task_file_single_leave(uni_task_file_slot previous,
                                                  uni_u32 cancelled, uni_u32 deadline) {
    uni_task_file_slot slot = uni_task_file_active;
    uni_task_file_active = previous;
    return uni_task_file_outcome(slot, 0, cancelled, deadline);
}
