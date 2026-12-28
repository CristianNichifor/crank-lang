/* Reconnect a writer after Linux poll reports the last writer gone,
   before the cancellation-aware reader can act on its observation. */
#define _POSIX_C_SOURCE 200809L
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdint.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static int replacement, reads;
static enum { IDLE, BUFFERED, NEW_DATA, EXPIRE, INTERRUPT, BAD_QUERY, SIGNAL } mode;
static struct timespec now;
static const char fifo[] = "held";
static void signal_wake(void);

static int observe_poll(struct pollfd *waits, nfds_t length, int timeout) {
    int ready = poll(waits, length, timeout);
    if (length == 2 && replacement < 0) {
        assert(ready == 1 && (waits[1].revents & POLLHUP));
        replacement = open(fifo, O_WRONLY | O_NONBLOCK);
        assert(replacement >= 0);
        if (mode == NEW_DATA) assert(write(replacement, "n", 1) == 1);
    }
    return ready;
}

/* Fail immediately if a regression would issue a blocking read. */
static ssize_t observe_read(int fd, void *data, size_t count) {
    struct pollfd input = {fd, POLLIN, 0};
    assert(poll(&input, 1, 0) == 1 && (input.revents & POLLIN));
    ++reads;
    return read(fd, data, count);
}

static int observe_clock(clockid_t clock, struct timespec *value) {
    assert(clock == CLOCK_MONOTONIC);
    *value = now;
    return 0;
}

static int queries;
static int observe_queue(int fd, unsigned long op, int *queued) {
    assert(op == FIONREAD);
    ++queries;
    if (mode == INTERRUPT && queries == 1) {
        errno = EINTR;
        return -1;
    }
    if (mode == BAD_QUERY) {
        errno = ENOTTY;
        return -1;
    }
    if (mode == EXPIRE || mode == SIGNAL) ++now.tv_sec;
    if (mode == SIGNAL) signal_wake();
    return ioctl(fd, op, queued);
}

#define read observe_read
#define poll observe_poll
#define clock_gettime observe_clock
#define ioctl observe_queue
#include "c_cancel_file_read.h"
#undef ioctl
#undef clock_gettime
#undef poll
#undef read

static uni_cancel_read_wake wake;
static void signal_wake(void) { assert(uni_cancel_read_signal(&wake) == 0); }

static void exercise(int with_wake) {
    int reader = open(fifo, O_RDONLY | O_NONBLOCK);
    assert(reader >= 0);
    int writer = open(fifo, O_WRONLY | O_NONBLOCK);
    assert(writer >= 0);
    int flags = fcntl(reader, F_GETFL);
    assert(flags >= 0 && fcntl(reader, F_SETFL, flags & ~O_NONBLOCK) == 0);
    int pending = mode == EXPIRE || mode == SIGNAL;
    if (mode == BUFFERED || pending) assert(write(writer, "b", 1) == 1);
    assert(close(writer) == 0);
    replacement = -1;
    reads = queries = 0;
    now = (struct timespec){12, 0};
    struct timespec deadline = {13, 0};
    if (with_wake) assert(uni_cancel_read_open(&wake) == 0);
    uint8_t bytes[2] = {42, 43};
    int result = uni_cancel_file_read_until(with_wake ? &wake : NULL, reader, bytes, 1, &deadline);
    assert(replacement >= 0);
    assert(queries == (mode == INTERRUPT ? 2 : 1));
    if (mode == BUFFERED || mode == NEW_DATA) {
        assert(result == 1 && reads == 1 && bytes[0] == (mode == BUFFERED ? 'b' : 'n'));
    } else {
        int expected = 0;
        if (mode == SIGNAL) expected = UNI_CANCEL_READ_CANCELLED;
        if (mode == EXPIRE) expected = UNI_CANCEL_READ_DEADLINE;
        if (mode == BAD_QUERY) expected = UNI_CANCEL_READ_FAILED;
        assert(result == expected && reads == 0 && bytes[0] == 42);
    }
    assert(bytes[1] == 43);
    if (with_wake) uni_cancel_read_close(&wake);
    assert(fcntl(reader, F_GETFL) == (flags & ~O_NONBLOCK));
    if (pending) assert(read(reader, bytes, 1) == 1 && bytes[0] == 'b');
    assert(write(replacement, "z", 1) == 1);
    assert(read(reader, bytes, 1) == 1 && bytes[0] == 'z');
    assert(close(replacement) == 0 && close(reader) == 0);
}

int main(void) {
    assert(mkfifo(fifo, 0600) == 0);
    for (mode = IDLE; mode <= SIGNAL; ++mode) {
        if (mode != SIGNAL) exercise(0);
        exercise(1);
    }
    assert(unlink(fifo) == 0);
    return 0;
}
