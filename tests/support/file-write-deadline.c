/* Script a short write and an interruption with no scheduler dependency. */
#define _DEFAULT_SOURCE 1
#include <assert.h>
#include <errno.h>
#include <unistd.h>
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

#define write scripted_write
#define uni_monotonic_ns scripted_now
#include "c_files_runtime.h"
#undef uni_monotonic_ns
#undef write

static uni_i64 token(uni_i64 limit) {
    return (limit + 2) * 2 + 1;
}

static void reset(void) {
    now = ticks = attempts = accepted = error_on_retry = 0;
}

int main(void) {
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
}
