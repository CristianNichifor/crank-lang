/* POSIX cancellation-aware read. A wake descriptor
   belongs to a cancellation lifetime, not to the borrowed file descriptor.
   Readers and the signalling thread must finish before the wake is closed.
   The file descriptor must stay open with exclusive read access until the
   call returns. Readiness is dependable for a pipe with a single reader;
   a regular-file read may still block after poll and cannot be interrupted
   by this adapter. A deadline alone needs no wake descriptor. */
#ifndef UNI_CANCEL_FILE_READ_SUPPORTED
#if (defined(__linux__) || defined(__APPLE__)) && !defined(__wasm__) && !defined(_WIN32)
#define UNI_CANCEL_FILE_READ_SUPPORTED 1
#include <errno.h>
#include <limits.h>
#include <poll.h>
#include <stdint.h>
#if defined(__APPLE__) || defined(UNI_CANCEL_TEST_PIPE)
#define UNI_CANCEL_PIPE_WAKE 1
#include <fcntl.h>
#else
#include <sys/eventfd.h>
#endif
#if defined(__linux__)
#include <sys/ioctl.h>
#endif
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

/* Private outcomes; these are not part of HOST-ABI.md. */
enum { UNI_CANCEL_READ_FAILED = -1, UNI_CANCEL_READ_CANCELLED = -2, UNI_CANCEL_READ_DEADLINE = -3 };
typedef struct {
    int descriptor;
#ifdef UNI_CANCEL_PIPE_WAKE
    int writer;
#endif
} uni_cancel_read_wake;

static inline int uni_cancel_read_open(uni_cancel_read_wake *wake) {
#ifdef UNI_CANCEL_PIPE_WAKE
    /* Darwin has no eventfd. Keep the read end alive until every signaller
       has joined. The host must exclude concurrent fork/exec during setup. */
    wake->descriptor = wake->writer = -1;
    int ends[2];
    if (pipe(ends) < 0) return -1;
    for (int i = 0; i < 2; ++i) {
        int flags = fcntl(ends[i], F_GETFL);
        if (flags < 0 || fcntl(ends[i], F_SETFD, FD_CLOEXEC) < 0 ||
                fcntl(ends[i], F_SETFL, flags | O_NONBLOCK) < 0) {
            close(ends[0]);
            close(ends[1]);
            return -1;
        }
    }
    wake->descriptor = ends[0];
    wake->writer = ends[1];
    return 0;
#else
    wake->descriptor = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
    return wake->descriptor < 0 ? -1 : 0;
#endif
}

/* The wake stays readable once cancellation is requested. In particular,
   one reader cannot consume the signal intended for another reader. */
static inline int uni_cancel_read_signal(const uni_cancel_read_wake *wake) {
#ifdef UNI_CANCEL_PIPE_WAKE
    ssize_t result;
    do result = write(wake->writer, "x", 1); while (result < 0 && errno == EINTR);
    return result == 1 || (result < 0 && errno == EAGAIN) ? 0 : -1;
#else
    int result;
    do result = eventfd_write(wake->descriptor, 1); while (result < 0 && errno == EINTR);
    return result < 0 && errno != EAGAIN ? -1 : 0;
#endif
}

static inline void uni_cancel_read_close(uni_cancel_read_wake *wake) {
    if (wake->descriptor >= 0) {
#ifdef UNI_CANCEL_PIPE_WAKE
        close(wake->writer);
        wake->writer = -1;
#endif
        close(wake->descriptor);
        wake->descriptor = -1;
    }
}

/* A private absolute CLOCK_MONOTONIC deadline, NULL for an unlimited wait.
   Round up fractional milliseconds so poll cannot choose an early expiry.
   Long waits fit poll's int timeout by rechecking after each bounded wait. */
static inline int uni_cancel_read_remaining(const struct timespec *deadline, int *timeout) {
    if (!deadline) { *timeout = -1; return 0; }
    if (deadline->tv_sec < 0 || deadline->tv_nsec < 0 || deadline->tv_nsec >= 1000000000L)
        return -1;
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0) return -1;
    if (deadline->tv_sec < now.tv_sec ||
            (deadline->tv_sec == now.tv_sec && deadline->tv_nsec <= now.tv_nsec)) {
        *timeout = 0;
        return 0;
    }
    time_t seconds = deadline->tv_sec - now.tv_sec;
    long nanos = deadline->tv_nsec - now.tv_nsec;
    if (nanos < 0) { --seconds; nanos += 1000000000L; }
    if (seconds > INT_MAX / 1000) { *timeout = INT_MAX; return 0; }
    int64_t millis = (int64_t)seconds * 1000 + (nanos + 999999) / 1000000;
    *timeout = millis > INT_MAX ? INT_MAX : (int)millis;
    return 0;
}

/* Check the wake and deadline before a separate host call checks the file.
   A signal that interrupts this zero-timeout poll cannot extend the deadline. */
static inline int uni_cancel_read_check(const uni_cancel_read_wake *wake,
                                       const struct timespec *deadline) {
    if (!wake) {
        int timeout;
        if (!deadline || uni_cancel_read_remaining(deadline, &timeout) < 0) return UNI_CANCEL_READ_FAILED;
        return timeout ? 0 : UNI_CANCEL_READ_DEADLINE;
    }
    struct pollfd cancellation = {wake->descriptor, POLLIN, 0};
    for (;;) {
        int ready = poll(&cancellation, 1, 0);
        if (ready > 0 && (cancellation.revents & POLLIN)) return UNI_CANCEL_READ_CANCELLED;
        if (ready < 0 ? errno != EINTR : cancellation.revents != 0) return UNI_CANCEL_READ_FAILED;
        int timeout;
        if (uni_cancel_read_remaining(deadline, &timeout) < 0) return UNI_CANCEL_READ_FAILED;
        if (!timeout) return UNI_CANCEL_READ_DEADLINE;
        if (ready >= 0) return 0;
    }
}

/* The result is a byte count (0 at EOF) or a private negative outcome.
   Prefer an observed cancellation, then an expired deadline, even when the
   file is also ready. A signal or expiry after the readiness decision may
   race a successful read; bytes already read must still be reported.
   A non-null offset selects pread and never moves the shared cursor. */
static inline int uni_cancel_file_input_until(const uni_cancel_read_wake *wake, int file,
                                             uint8_t *into, uint32_t capacity, const uint64_t *at,
                                             const struct timespec *deadline) {
    if (file < 0 || (wake && (wake->descriptor < 0 || file == wake->descriptor)))
        return UNI_CANCEL_READ_FAILED;
#ifdef UNI_CANCEL_PIPE_WAKE
    if (wake && file == wake->writer) return UNI_CANCEL_READ_FAILED;
#endif
    struct stat status;
    for (;;) {
        int stopped = uni_cancel_read_check(wake, deadline);
        if (stopped) return stopped;
        if (fstat(file, &status) == 0) break;
        if (errno != EINTR) return UNI_CANCEL_READ_FAILED;
    }
    /* A positioned read on a pipe must fail without waiting for input. */
    off_t offset = 0;
    if (at) {
        if (!S_ISREG(status.st_mode) || *at > INT64_MAX) return UNI_CANCEL_READ_FAILED;
        offset = (off_t)*at;
        if ((uint64_t)offset != *at) return UNI_CANCEL_READ_FAILED;
    } else if (!S_ISREG(status.st_mode) && !S_ISFIFO(status.st_mode)) return UNI_CANCEL_READ_FAILED;
    if (capacity > 0x40000000u) capacity = 0x40000000u;
#ifdef UNI_FILE_NOWAIT
    /* A finite deadline bounds retries even if read-ahead makes no progress.
       Keep the ordinary path for an unlimited wake-only request. */
    if (capacity && deadline && S_ISREG(status.st_mode)) {
        int got = uni_nowait_read_until(file, into, capacity, at ? offset : (off_t)-1,
                                        deadline, 1, wake ? wake->descriptor : -1);
        if (got == UNI_NOWAIT_CANCELLED) return UNI_CANCEL_READ_CANCELLED;
        if (got == UNI_NOWAIT_EXPIRED) return UNI_CANCEL_READ_DEADLINE;
        if (got != UNI_NOWAIT_FALLBACK) return got;
    }
#endif
    /* POSIX poll ignores negative descriptors. A scope-only deadline
       never opens an eventfd or a pipe and cannot signal another reader. */
    struct pollfd waits[2] = {{wake ? wake->descriptor : -1, POLLIN, 0}, {file, POLLIN, 0}};
    for (;;) {
        int timeout;
        if (uni_cancel_read_remaining(deadline, &timeout) < 0) return UNI_CANCEL_READ_FAILED;
        int ready = poll(waits, 2, capacity ? timeout : 0);
        if (ready < 0) {
            if (errno == EINTR) {
                int stopped = uni_cancel_read_check(wake, deadline);
                if (stopped) return stopped;
                continue;
            }
            return UNI_CANCEL_READ_FAILED;
        }
        if (waits[0].revents & POLLIN) return UNI_CANCEL_READ_CANCELLED;
        if (waits[0].revents || (waits[1].revents & POLLNVAL)) return UNI_CANCEL_READ_FAILED;
        if (uni_cancel_read_remaining(deadline, &timeout) < 0) return UNI_CANCEL_READ_FAILED;
        if (!timeout) return UNI_CANCEL_READ_DEADLINE;
        if (capacity && !(waits[1].revents & (POLLIN | POLLHUP | POLLERR))) continue;
#if defined(__linux__)
        /* A FIFO writer can reconnect between POLLHUP and read. With an
           idle new writer a blocking read would then outlive every wake
           and deadline. EOF at the observed hangup is valid only if no
           bytes remain. The exclusive reader keeps queued data available.
           Avoid changing O_NONBLOCK on the shared open file description. */
        if (capacity && S_ISFIFO(status.st_mode) && (waits[1].revents & POLLHUP)) {
            int queued;
            while (ioctl(file, FIONREAD, &queued) < 0) {
                if (errno != EINTR) return UNI_CANCEL_READ_FAILED;
                int stopped = uni_cancel_read_check(wake, deadline);
                if (stopped) return stopped;
            }
            int stopped = uni_cancel_read_check(wake, deadline);
            if (stopped) return stopped;
            if (queued == 0) return 0;
        }
#endif
        ssize_t count = at ? pread(file, into, capacity, offset) : read(file, into, capacity);
        if (count < 0 && errno == EINTR) continue;
        return count < 0 ? UNI_CANCEL_READ_FAILED : (int)count;
    }
}

static inline int uni_cancel_file_read_until(const uni_cancel_read_wake *wake, int file,
                                            uint8_t *into, uint32_t capacity,
                                            const struct timespec *deadline) {
    return uni_cancel_file_input_until(wake, file, into, capacity, NULL, deadline);
}

static inline int uni_cancel_file_read(const uni_cancel_read_wake *wake, int file,
                                       uint8_t *into, uint32_t capacity) {
    return uni_cancel_file_read_until(wake, file, into, capacity, NULL);
}

#if defined(UNI_TOKEN_FIFO_READ) || defined(UNI_TOKEN_STDIN_READ) || defined(UNI_TOKEN_POSITIONED_READ)
/* Only translate the result crossing the host intrinsic boundary.
   The task join still expects the original private status in its slot. */
static inline int uni_token_read_result(int got) {
    if (got == UNI_CANCEL_READ_DEADLINE) return -2;
    if (got == UNI_CANCEL_READ_CANCELLED) return -3;
    return got;
}
#endif

#if defined(UNI_TOKEN_FIFO_READ) || defined(UNI_TOKEN_STDIN_READ)
/* Live token deadlines need no --file-read-deadlines option. Standard
   input retains its ordinary reader for everything except FIFOs. */
enum { UNI_TOKEN_ORDINARY_READ = -4 };
static inline int uni_token_stream_read(uni_i32 file, uni_u8 *data, uni_u64 capacity,
                                        uni_i64 cancel, int regular_file) {
    if (!capacity || cancel < 5 || !(cancel & 1)) return UNI_TOKEN_ORDINARY_READ;
    uni_i64 limit = cancel / 2 - 2;
    struct timespec deadline = {(time_t)(limit / 1000000000), (long)(limit % 1000000000)};
    if ((uni_i64)deadline.tv_sec != limit / 1000000000) return -1;
    struct stat status;
    while (fstat(file, &status) < 0) {
        if (errno != EINTR) return -1;
        int stopped = uni_cancel_read_check(NULL, &deadline);
        if (stopped) return stopped == UNI_CANCEL_READ_DEADLINE ? -2 : -1;
    }
    uint32_t amount = capacity > 0x40000000u ? 0x40000000u : (uint32_t)capacity;
    if (regular_file && S_ISREG(status.st_mode)) {
#ifdef UNI_FILE_NOWAIT
        int got = uni_nowait_read(file, data, amount, (off_t)-1, &deadline, 1);
        if (got != UNI_NOWAIT_FALLBACK) return got;
#endif
        /* fstat and each interrupted attempt can consume the remaining time.
           Keep a completed result even if the syscall crossed the deadline. */
        for (;;) {
            int stopped = uni_cancel_read_check(NULL, &deadline);
            if (stopped) return uni_token_read_result(stopped);
            ssize_t count = read(file, data, amount);
            if (count < 0 && errno == EINTR) continue;
            if (count > 0 && (uint64_t)count > amount) uni_trap();
            return count < 0 ? -1 : (int)count;
        }
    }
    if (!S_ISFIFO(status.st_mode)) return UNI_TOKEN_ORDINARY_READ;
    int got = uni_cancel_file_read_until(NULL, file, data, amount, &deadline);
    return uni_token_read_result(got);
}
#endif
#ifdef UNI_TOKEN_FIFO_READ
#undef uni_file_read_cancel
static inline int uni_file_read_cancel(uni_i32 file, uni_u8 *data, uni_u64 capacity, uni_i64 cancel) {
    int got = uni_token_stream_read(file, data, capacity, cancel, 1);
    return got == UNI_TOKEN_ORDINARY_READ ? uni_file_read_some(file, data, capacity) : got;
}
#endif
#ifdef UNI_TOKEN_STDIN_READ
#undef uni_stdin_read_cancel
static inline int uni_stdin_read_cancel(uni_u8 *data, uni_u32 capacity, uni_i64 cancel) {
    int got = uni_token_stream_read(STDIN_FILENO, data, capacity, cancel, 0);
    return got == UNI_TOKEN_ORDINARY_READ ? uni_input(data, capacity) : got;
}
#endif

#else
#define UNI_CANCEL_FILE_READ_SUPPORTED 0
#endif
#endif /* UNI_CANCEL_FILE_READ_SUPPORTED */
