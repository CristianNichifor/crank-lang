/* Each reported readiness event permits one bounded flush or write. */
#define _DEFAULT_SOURCE 1
#include <assert.h>
#include <limits.h>
#include <poll.h>
#include <stdio_ext.h>
#include <stdint.h>
#include <sys/stat.h>
#include <wchar.h>
#include "c_runtime.h"

static uni_u8 data[PIPE_BUF + 1];
static int polls, attempts, drains, now, accepted, interrupt, failed, ready;
static size_t pending;
static int live, disconnected;

static void reset(size_t buffered) {
    polls = attempts = drains = now = accepted = interrupt = failed = ready = 0;
    pending = buffered;
    disconnected = 0;
}

static int scripted_clock(clockid_t clock, struct timespec *value) {
    if (live) return clock_gettime(clock, value);
    assert(clock == CLOCK_MONOTONIC);
    *value = (struct timespec){0, now};
    return 0;
}

static int scripted_poll(struct pollfd *fd, nfds_t n, int timeout) {
    if (live) return poll(fd, n, timeout);
    assert(n == 1 && fd->fd == STDOUT_FILENO && fd->events == POLLOUT && timeout == 1);
    ++now;
    if (++polls == 1 && interrupt) {
        errno = EINTR;
        return -1;
    }
    fd->revents = disconnected ? POLLOUT | POLLERR : POLLOUT;
    ready = 1;
    return 1;
}

static size_t scripted_pending(FILE *stream) {
    assert(stream == stdout);
    return live ? __fpending(stream) : pending;
}

static int scripted_flush(FILE *stream) {
    assert(stream == stdout);
    if (live) return fflush(stream);
    if (!pending) return 0;
    assert(ready && pending <= PIPE_BUF);
    ready = 0;
    ++drains;
    pending = 0;
    return failed ? EOF : 0;
}

static ssize_t scripted_write(int fd, const void *part, size_t count) {
    if (live) return write(fd, part, count);
    assert(fd == STDOUT_FILENO && ready && !pending);
    assert(part == data + accepted && count && count <= PIPE_BUF);
    ready = 0;
    ++attempts;
    if (failed || (interrupt && attempts <= 2)) {
        errno = failed ? EIO : attempts == 1 ? EINTR : EAGAIN;
        return -1;
    }
    if (interrupt && attempts == 3) count = 1;
    accepted += count;
    return (ssize_t)count;
}

#define clock_gettime scripted_clock
#define poll scripted_poll
#define __fpending scripted_pending
#define fflush scripted_flush
#define write scripted_write
#include "c_cancel_stream_write.h"

static int send_until(int limit) {
    return uni_stdout_pipe_locked(data, sizeof data, limit);
}

int main(void) {
    static char buffer[4 * PIPE_BUF];
    assert(setvbuf(stdout, buffer, _IOFBF, sizeof buffer) == 0);
    reset(PIPE_BUF + 1);
    assert(send_until(1) == UNI_STDOUT_ORDINARY && !polls && !drains && !attempts);
    reset(1);
    assert(send_until(1) == -2 && pending && !drains && !attempts);
    reset(PIPE_BUF);
    assert(send_until(2) == -2 && drains == 1 && polls == 2 && !attempts);
    reset(1);
    assert(send_until(3) == -2 && drains == 1 && accepted == PIPE_BUF && attempts == 1);
    reset(1);
    assert(send_until(4) == 0 && drains == 1 && accepted == PIPE_BUF + 1 && attempts == 2);
    reset(0);
    interrupt = 1;
    assert(send_until(6) == 0 && polls == 5 && attempts == 4 && accepted == PIPE_BUF + 1);
    reset(1);
    disconnected = 1;
    assert(send_until(3) == -1 && !drains && !attempts);
    reset(1);
    failed = 1;
    assert(send_until(3) == -1 && drains == 1 && !attempts);
    reset(0);
    failed = 1;
    assert(send_until(3) == -1 && attempts == 1 && !accepted);

    /* A real stdout pipe verifies ordering across glibc and raw writes.
       Oversized buffered data must still work via the existing stdio path. */
    live = 1;
    assert(fwrite("before", 1, 6, stdout) == 6);
    assert(__fpending(stdout) == 6);
    assert(uni_stream_write_cancel(1, (const uni_u8 *)"x", 1, INT64_MAX) == 0);
    assert(fwrite(data, 1, sizeof data, stdout) == sizeof data);
    assert(__fpending(stdout) > PIPE_BUF);
    assert(uni_stream_write_cancel(1, (const uni_u8 *)"y", 1, INT64_MAX) == 0);
    assert(uni_stream_write_cancel(1, (const uni_u8 *)"z", 1, 0) == 0);
}
