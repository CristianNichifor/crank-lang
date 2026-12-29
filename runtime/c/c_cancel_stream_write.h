/* A live stdout token on Linux with glibc. The caller excludes competing
   writers through all aliases, keeps the reader open and capacity stable,
   and uses ordinary byte-oriented stdout. Never change O_NONBLOCK. */
#if defined(__linux__) && defined(__GLIBC__) && !defined(UNI_FREESTANDING) && !defined(__wasm__)
#include <errno.h>
#include <limits.h>
#include <poll.h>
#include <stdio_ext.h>
#include <sys/stat.h>
#include <unistd.h>
#include <wchar.h>

/* No progress has been made when we hand a stream back to stdio. */
enum { UNI_STDOUT_ORDINARY = -4 };

/* Zero means ready, -2 expiry, -1 host failure. Bound each poll timeout
   and check the same absolute deadline again immediately before output. */
static inline int uni_stdout_remaining(uni_i64 limit, int *timeout) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0) return -1;
    uni_i64 left = limit - ((uni_i64)now.tv_sec * 1000000000 + now.tv_nsec);
    if (left <= 0) return -2;
    uni_i64 millis = (left + 999999) / 1000000;
    *timeout = millis > INT_MAX ? INT_MAX : (int)millis;
    return 0;
}

static inline int uni_stdout_ready(uni_i64 limit) {
    for (;;) {
        int timeout;
        int stopped = uni_stdout_remaining(limit, &timeout);
        if (stopped) return stopped;
        struct pollfd output = {STDOUT_FILENO, POLLOUT, 0};
        int ready = poll(&output, 1, timeout);
        if (ready < 0 && errno == EINTR) continue;
        if (ready < 0 || (output.revents & (POLLERR | POLLHUP | POLLNVAL))) return -1;
        if (ready && (output.revents & POLLOUT)) return uni_stdout_remaining(limit, &timeout);
    }
}

static inline int uni_stdout_pipe_locked(const uni_u8 *data, uni_u32 count, uni_i64 limit) {
    if (fileno(stdout) != STDOUT_FILENO || fwide(stdout, 0) > 0 || ferror(stdout))
        return UNI_STDOUT_ORDINARY;
    size_t pending = __fpending(stdout);
    if (pending > PIPE_BUF) return UNI_STDOUT_ORDINARY;
    if (pending) {
        int stopped = uni_stdout_ready(limit);
        if (stopped) return stopped;
    }
    /* Synchronize stdio before the descriptor write. Never replay a failed
       flush, whose accepted prefix is unknown. A flush uses its own turn. */
    if (fflush(stdout) != 0) return -1;
    while (count) {
        int stopped = uni_stdout_ready(limit);
        if (stopped) return stopped;
        size_t amount = count > PIPE_BUF ? PIPE_BUF : count;
        ssize_t sent = write(STDOUT_FILENO, data, amount);
        if (sent < 0 && (errno == EINTR || errno == EAGAIN)) continue;
        if (sent <= 0 || (size_t)sent > amount) return -1;
        data += sent;
        count -= (uni_u32)sent;
    }
    return 0;
}

static inline int uni_timed_stream_write(uni_i32 fd, const uni_u8 *data, uni_u32 count, uni_i64 cancel) {
    if (fd != STDOUT_FILENO || cancel < 5 || !(cancel & 1))
        return uni_stream_write_cancel(fd, data, count, cancel);
    uni_i64 limit = cancel / 2 - 2;
    struct stat status;
    while (fstat(fd, &status) < 0) {
        if (errno != EINTR) return -1;
        int timeout;
        int stopped = uni_stdout_remaining(limit, &timeout);
        if (stopped) return stopped;
    }
    if (S_ISFIFO(status.st_mode) && ftrylockfile(stdout) == 0) {
        int result = uni_stdout_pipe_locked(data, count, limit);
        funlockfile(stdout);
        if (result != UNI_STDOUT_ORDINARY) return result;
    }
    return uni_stream_write_cancel(fd, data, count, cancel);
}
#define uni_stream_write_cancel uni_timed_stream_write
#endif
