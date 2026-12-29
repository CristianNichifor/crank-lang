/* Script file transfer retries and task outcomes without a scheduler. */
#define _DEFAULT_SOURCE 1
#include <assert.h>
#include <errno.h>
#include <unistd.h>
#include <time.h>
#include <sys/stat.h>
#include "c_runtime.h"

static const uni_u8 bytes[] = "abc";
static uni_i64 now;
static int ticks, attempts, accepted, error_on_retry;

static uni_i64 scripted_now(void) {
    ++ticks;
    return now;
}

static ssize_t scripted_write(int fd, const void *data, size_t count) {
    assert(fd == 17 && data == bytes + accepted && count == (size_t)(3 - accepted));
    ++now;
    switch (++attempts) {
    case 1:
        accepted = 1;
        return 1;
    case 2:
        errno = error_on_retry ? EIO : EINTR;
        return -1;
    case 3:
        accepted = 3;
        return 2;
    default:
        assert(0);
        return -1;
    }
}

static ssize_t scripted_pread(int fd, void *data, size_t count, off_t at) {
    assert(fd == 17 && at == 23 && count == 1);
    ++now;
    if (++attempts == 1) {
        errno = error_on_retry ? EIO : EINTR;
        return -1;
    }
    *(uni_u8 *)data = 42;
    return 1;
}

static int want_eof;
static ssize_t scripted_read(int fd, void *data, size_t count) {
    assert(fd == 17 && count == 2);
    ++now;
    if (++attempts == 1) {
        errno = error_on_retry ? EIO : EINTR;
        return -1;
    }
    assert(attempts == 2);
    if (want_eof) return 0;
    *(uni_u8 *)data = 42;
    return 1;
}

#define UNI_FILE_AT 1
#define read scripted_read
#define pread scripted_pread
#define write scripted_write
#define uni_monotonic_ns scripted_now
#include "c_files_runtime.h"
#undef uni_monotonic_ns
#undef write
#undef pread
#undef read

static uni_i64 token(uni_i64 limit) {
    return (limit + 2) * 2 + 1;
}

static void reset(void) {
    now = ticks = attempts = accepted = error_on_retry = want_eof = 0;
}

static void task_positioned_reads(void);
static void sequential_reads(void);

int main(void) {
    uni_u8 out = 0;
    assert(uni_file_read_at_cancel(17, &out, 1, 1ULL << 63, token(1)) == -1);
    if (sizeof(off_t) == 4)
        assert(uni_file_read_at_cancel(17, &out, 1, 1ULL << 32, token(1)) == -1);
    assert(!attempts && !ticks && out == 0);
    assert(uni_file_read_at_cancel(17, &out, 1, 23, token(0)) == -2);
    assert(!attempts && ticks == 1 && out == 0);
    reset();
    assert(uni_file_read_at_cancel(17, &out, 1, 23, token(1)) == -2);
    assert(attempts == 1 && ticks == 2 && out == 0);
    reset();
    error_on_retry = 1;
    assert(uni_file_read_at_cancel(17, &out, 1, 23, token(1)) == -1);
    assert(attempts == 1 && ticks == 1 && out == 0);
    reset();
    assert(uni_file_read_at_cancel(17, &out, 1, 23, token(2)) == 1);
    assert(attempts == 2 && ticks == 2 && out == 42);
    reset();
    assert(uni_file_read_at_cancel(17, &out, 1, 23, 0) == 1);
    assert(attempts == 2 && ticks == 0);
    reset();
    assert(uni_file_write_cancel(17, bytes, 3, token(0)) == -2);
    assert(!attempts && ticks == 1);

    reset();
    assert(uni_file_write_cancel(17, bytes, 3, token(1)) == -2);
    assert(attempts == 1 && accepted == 1 && ticks == 2);

    reset();
    assert(uni_file_write_cancel(17, bytes, 3, token(2)) == -2);
    assert(attempts == 2 && accepted == 1 && ticks == 3);

    reset();
    assert(uni_file_write_cancel(17, bytes, 3, token(3)) == 0);
    assert(attempts == 3 && accepted == 3 && ticks == 3);

    reset();
    error_on_retry = 1;
    assert(uni_file_write_cancel(17, bytes, 3, token(2)) == 1);
    assert(attempts == 2 && accepted == 1 && ticks == 2);

    reset();
    assert(uni_file_write_cancel(17, bytes, 0, token(0)) == 0);
    assert(!attempts && !ticks);
    assert(uni_file_write_cancel(17, bytes, 3, 6) == 0);
    assert(attempts == 3 && accepted == 3 && !ticks);

    reset();
    assert(uni_file_output(17, bytes, 3) == 0);
    assert(attempts == 3 && accepted == 3 && !ticks);
    sequential_reads();
    task_positioned_reads();
}

static int scripted_stat(int fd, struct stat *info) {
    assert(fd == 17 || fd == STDIN_FILENO);
    ++now;
    info->st_mode = S_IFREG;
    return 0;
}

static int scripted_clock(clockid_t clock, struct timespec *value) {
    assert(clock == CLOCK_MONOTONIC);
    *value = (struct timespec){0, scripted_now()};
    return 0;
}

static int scripted_stdin(uni_u8 *data, uni_u32 count) {
    assert(count == 2);
    data[0] = 33;
    return 1;
}

#define UNI_TOKEN_FIFO_READ 1
#define UNI_TOKEN_STDIN_READ 1
#define fstat scripted_stat
#define clock_gettime scripted_clock
#define uni_input scripted_stdin
#define read scripted_read
#include "c_cancel_file_read.h"
#undef read
#undef uni_input
#undef clock_gettime
#undef fstat

static void sequential_reads(void) {
    uni_u8 out[2] = {0, 7};
    reset();
    /* Metadata takes the first tick. The first read consumes the second. */
    assert(uni_file_read_cancel(17, out, 2, token(1)) == -2);
    assert(!attempts && ticks == 1 && out[0] == 0);
    reset();
    assert(uni_file_read_cancel(17, out, 2, token(2)) == -2);
    assert(attempts == 1 && ticks == 2 && out[0] == 0);
    reset();
    error_on_retry = 1;
    assert(uni_file_read_cancel(17, out, 2, token(2)) == -1);
    assert(attempts == 1 && ticks == 1 && out[0] == 0);
    reset();
    want_eof = 1;
    assert(uni_file_read_cancel(17, out, 2, token(3)) == 0);
    assert(attempts == 2 && ticks == 2 && out[0] == 0);
    reset();
    assert(uni_file_read_cancel(17, out, 2, token(3)) == 1);
    assert(attempts == 2 && ticks == 2 && out[0] == 42 && out[1] == 7);
    reset();
    assert(uni_file_read_cancel(17, out, 2, 6) == 1);
    assert(attempts == 2 && !ticks && now == 2);
    reset();
    assert(uni_stdin_read_cancel(out, 2, token(1)) == 1);
    assert(!attempts && !ticks && out[0] == 33);
}

/* Install the task adapter after testing the ordinary calls above. */
#include "c_task_file_cancel.h"

static void task_positioned_reads(void) {
    uni_u8 out = 0;
    uni_task_file_control control = {0};
    uni_task_file_slot previous = uni_task_file_deadline_enter(&control, 1, 1);
    reset();
    control.stopped = UNI_CANCEL_READ_CANCELLED;
    assert(uni_file_read_at_cancel(17, &out, 1, 23, token(0)) == -3);
    assert(control.results[0] == UNI_CANCEL_READ_CANCELLED);
    assert(uni_task_file_outcome(uni_task_file_active, 0, 7, 8) == 7);
    control.stopped = UNI_CANCEL_READ_DEADLINE;
    assert(uni_file_read_at_cancel(17, &out, 1, 23, token(0)) == -2);
    assert(control.results[0] == UNI_CANCEL_READ_DEADLINE);
    assert(uni_task_file_outcome(uni_task_file_active, 0, 7, 8) == 8);
    control.stopped = UNI_CANCEL_READ_FAILED;
    assert(uni_file_read_at_cancel(17, &out, 1, 23, token(0)) == -1);
    assert(control.results[0] == UNI_CANCEL_READ_FAILED);
    assert(!attempts && !ticks && out == 0);
    assert(uni_task_file_single_leave(previous, 7, 8) == 0);

    /* With no active slot, only the token controls retries. */
    assert(uni_file_read_at_cancel(17, &out, 1, 23, token(1)) == -2);
    assert(attempts == 1 && ticks == 2 && out == 0);
    reset();
    assert(uni_file_read_at_cancel(17, &out, 1, 23, 0) == 1);
    assert(attempts == 2 && !ticks && out == 42);
}
