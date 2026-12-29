/* Drive both Linux deadline paths without relying on cache state or timing. */
#define _GNU_SOURCE 1
#define UNI_FILE_AT 1
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <sys/eventfd.h>
#include <stdint.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/uio.h>
#include <sys/utsname.h>
#include <time.h>
#include <unistd.h>
#include "c_runtime.h"

static uni_i64 now;
static const char *release;
static int attempts, hints, pauses, ordinary, failure, hint_error, success_on;
static uint8_t bytes[70000];
static int sequential, queries, query_error;
static off_t cursor;
static int wake_fd, signal_during_wait, interrupted_wait, signal_during_read;

/* Use a real sticky descriptor and inject the signal at a known boundary.
   The deadline clock remains deterministic even when ppoll is interrupted. */
static int fake_ppoll(struct pollfd *fds, nfds_t count, const struct timespec *timeout,
                      const sigset_t *mask) {
    assert(!mask && count == 1 && fds->fd == wake_fd && fds->events == POLLIN);
    assert(timeout && !timeout->tv_sec && timeout->tv_nsec >= 0 && timeout->tv_nsec <= 1000000);
    if (timeout->tv_nsec) {
        ++pauses;
        now += timeout->tv_nsec;
        if (signal_during_wait) assert(!eventfd_write(wake_fd, 1));
        if (interrupted_wait) { errno = EINTR; return -1; }
    }
    return poll(fds, count, 0);
}

static int fake_clock(clockid_t clock, struct timespec *out) {
    assert(clock == CLOCK_MONOTONIC);
    *out = (struct timespec){now / 1000000000, now % 1000000000};
    return 0;
}

static int fake_host(struct utsname *host) {
    strcpy(host->release, release);
    return 0;
}

static int fake_stat(int file, struct stat *info) {
    assert(file == 17);
    info->st_mode = S_IFREG;
    return 0;
}

static ssize_t fake_readv(int file, const struct iovec *iov, int count, off_t at, int flags) {
    assert(file == 17 && at == (sequential ? -1 : 23) && flags == RWF_NOWAIT);
    assert(count == 1 && iov->iov_base == bytes && iov->iov_len == sizeof(bytes));
    ++attempts;
    if (signal_during_read) assert(!eventfd_write(wake_fd, 1));
    if (attempts == success_on) {
        if (sequential) ++cursor;
        bytes[0] = 42;
        now += 10000000;
        return 1;
    }
    if (!failure) return 0;
    if (failure == EINTR) now += 500000;
    errno = failure;
    return -1;
}

static off_t fake_seek(int file, off_t distance, int whence) {
    assert(sequential && file == 17 && distance == 0 && whence == SEEK_CUR);
    ++queries;
    if (!query_error) return cursor;
    errno = query_error;
    now += 500000;
    return -1;
}

static int fake_hint(int file, off_t at, off_t amount, int hint) {
    assert(file == 17 && at == (sequential ? cursor : 23) && amount == 65536 && hint == POSIX_FADV_WILLNEED);
    ++hints;
    if (hint_error == EINTR) now += 500000;
    return hint_error;
}

static int fake_sleep(const struct timespec *request, struct timespec *rest) {
    assert(!rest && !request->tv_sec && request->tv_nsec > 0 && request->tv_nsec <= 1000000);
    ++pauses;
    now += request->tv_nsec;
    return 0;
}

static ssize_t fake_pread(int file, void *data, size_t count, off_t at) {
    assert(file == 17 && data == bytes && count == sizeof(bytes) && at == 23);
    ++ordinary;
    bytes[0] = 99;
    return 1;
}

static ssize_t fake_read(int file, void *data, size_t count) {
    assert(sequential && file == 17 && data == bytes && count == sizeof(bytes));
    ++ordinary;
    ++cursor;
    bytes[0] = 99;
    return 1;
}

#define clock_gettime fake_clock
#define uni_monotonic_ns() now
#define uname fake_host
#define fstat fake_stat
#define ppoll fake_ppoll
#define preadv2 fake_readv
#define posix_fadvise fake_hint
#define nanosleep fake_sleep
#define pread fake_pread
#define lseek fake_seek
#include "c_nowait_read.h"
#include "c_files_runtime.h"
#define read fake_read
#define UNI_TOKEN_FIFO_READ 1
#include "c_cancel_file_read.h"

static void reset(void) {
    sequential = queries = query_error = 0;
    signal_during_wait = interrupted_wait = signal_during_read = 0;
    cursor = 61;
    release = "5.11.0";
    failure = EAGAIN;
    now = attempts = hints = pauses = ordinary = success_on = hint_error = bytes[0] = 0;
}

static int timed(uni_i64 limit) {
    return uni_file_read_at_cancel(17, bytes, sizeof(bytes), 23, (limit + 2) * 2 + 1);
}

static int stream(uni_i64 limit) {
    sequential = 1;
    return uni_file_read_cancel(17, bytes, sizeof(bytes), (limit + 2) * 2 + 1);
}

static void cursor_reads(void) {
    reset();
    assert(stream(0) == -2 && !attempts && !queries && cursor == 61);
    reset();
    assert(stream(2100000) == -2 && now == 2100000 && !bytes[0]);
    assert(cursor == 61 && attempts == 3 && queries == 1 && hints == 1 && !ordinary);
    reset();
    success_on = 1;
    assert(stream(500000) == 1 && bytes[0] == 42 && cursor == 62 && !queries && !ordinary);
    reset();
    success_on = 2;
    assert(stream(2000000) == 1 && cursor == 62 && queries == 1 && hints == 1 && !ordinary);
    reset();
    query_error = EINTR;
    assert(stream(1000000) == -2 && cursor == 61 && queries == 2 && !hints && !ordinary);
    reset();
    query_error = ESPIPE;
    assert(stream(500000) == -2 && cursor == 61 && queries == 1 && !hints && !ordinary);
    reset();
    query_error = ESPIPE;
    assert(stream(1000000) == 1 && cursor == 62 && queries == 1 && !hints && ordinary == 1);
    reset();
    failure = EOPNOTSUPP;
    assert(stream(1000000) == 1 && cursor == 62 && !queries && ordinary == 1);
    reset();
    failure = 0;
    assert(stream(1000000) == 0 && cursor == 61 && !queries && !ordinary);
    reset();
    failure = EIO;
    assert(stream(1000000) == -1 && cursor == 61 && !queries && !ordinary);
    reset();
    sequential = 1;
    struct timespec deadline = {0, 900000};
    assert(uni_cancel_file_read_until(NULL, 17, bytes, sizeof(bytes), &deadline)
           == UNI_CANCEL_READ_DEADLINE);
    assert(cursor == 61 && attempts == 1 && queries == 1 && hints == 1 && !ordinary);
}

static void private_wake_reads(void) {
    const uint64_t position = 23;
    const struct timespec end = {0, 900000};
    for (int stream_mode = 0; stream_mode < 2; ++stream_mode) {
        const uint64_t *at = stream_mode ? NULL : &position;
        for (int mode = 0; mode < 5; ++mode) {
            reset();
            sequential = stream_mode;
            uni_cancel_read_wake wake;
            assert(!uni_cancel_read_open(&wake));
            /* The synthetic file is 17. Keep it distinct from the real wake. */
            if (wake.descriptor == 17) {
                wake.descriptor = dup(17);
                assert(wake.descriptor >= 0);
                assert(!close(17));
            }
            wake_fd = wake.descriptor;
            signal_during_wait = mode == 0;
            interrupted_wait = mode == 1;
            signal_during_read = mode == 2 || mode == 3;
            success_on = mode == 3 ? 1 : 0;
            int got = uni_cancel_file_input_until(&wake, 17, bytes, sizeof(bytes), at, &end);
            assert(attempts == 1 && !ordinary);
            if (mode == 3) {
                /* Completed bytes win, the next reader still sees cancellation. */
                assert(got == 1 && bytes[0] == 42 && cursor == 61 + stream_mode);
            } else {
                int expected = mode == 1 || mode == 4 ? UNI_CANCEL_READ_DEADLINE : UNI_CANCEL_READ_CANCELLED;
                assert(got == expected && !bytes[0] && cursor == 61);
            }
            if (signal_during_read) assert(!pauses && !queries && !hints);
            else assert(pauses == 1 && queries == stream_mode && hints == 1 && now == 900000);
            if (signal_during_read || signal_during_wait) {
                assert(uni_cancel_file_input_until(&wake, 17, bytes, sizeof(bytes), at, &end)
                       == UNI_CANCEL_READ_CANCELLED);
                assert(attempts == 1);
            }
            uni_cancel_read_close(&wake);
        }
    }
}

int main(void) {
    private_wake_reads();
    cursor_reads();
    reset();
    assert(timed(0) == -2 && !attempts && !ordinary);
    assert(timed(2100000) == -2 && !bytes[0] && now == 2100000);
    assert(attempts == 3 && hints == 1 && pauses == 3 && !ordinary);
    reset();
    now = 999900000;
    success_on = 2;
    assert(timed(1001100000) == 1 && bytes[0] == 42 && !ordinary);
    assert(attempts == 2 && hints == 1 && pauses == 1);
    reset();
    failure = 0;
    assert(timed(1000000) == 0 && !ordinary && !hints);
    reset();
    failure = EIO;
    assert(timed(1000000) == -1 && !ordinary && !hints);
    reset();
    failure = EINTR;
    assert(timed(1000000) == -2 && attempts == 2 && !ordinary);
    reset();
    hint_error = EINTR;
    assert(timed(1000000) == -2 && attempts == 1 && hints == 2 && !ordinary);
    reset();
    release = "5.10.0";
    assert(timed(1000000) == 1 && !attempts && ordinary == 1);
    reset();
    failure = EOPNOTSUPP;
    assert(timed(1000000) == 1 && attempts == 1 && ordinary == 1 && bytes[0] == 99);
    reset();
    hint_error = EINVAL;
    assert(timed(1000000) == 1 && hints == 1 && ordinary == 1 && !pauses);
    reset();
    assert(uni_file_read_at_cancel(17, bytes, sizeof(bytes), 23, 0) == 1 && !attempts && ordinary == 1);
    reset();
    uint64_t position = 23;
    struct timespec deadline = {0, 900000};
    assert(uni_cancel_file_input_until(NULL, 17, bytes, sizeof(bytes), &position, &deadline)
           == UNI_CANCEL_READ_DEADLINE);
    assert(attempts == 1 && hints == 1 && pauses == 1 && now == 900000 && !ordinary);
}
