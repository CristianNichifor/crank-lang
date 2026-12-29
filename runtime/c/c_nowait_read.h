/* A live deadline on a regular file read. Leave control of the
   buffer, descriptor and cursor with this call. No asynchronous reader
   may outlive it. Metadata and unsupported read paths can still block. */
#if defined(__linux__) && defined(__GLIBC__) && !defined(UNI_FREESTANDING) && !defined(__wasm__)
#include <sys/uio.h>
#if defined(RWF_NOWAIT) && __GLIBC_PREREQ(2, 26)
#define UNI_FILE_NOWAIT 1
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/stat.h>
#include <sys/utsname.h>
#include <time.h>
#include <unistd.h>

enum { UNI_NOWAIT_CANCELLED = -5, UNI_NOWAIT_FALLBACK = -4, UNI_NOWAIT_EXPIRED = -2, UNI_NOWAIT_FAILED = -1 };

/* Return at most one millisecond of the remaining budget, in nanoseconds.
   A non-positive value is a terminal result, never a sleep duration. */
static inline int uni_nowait_budget(const struct timespec *end) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now)) return UNI_NOWAIT_FAILED;
    if (end->tv_sec < now.tv_sec ||
        (end->tv_sec == now.tv_sec && end->tv_nsec <= now.tv_nsec))
        return UNI_NOWAIT_EXPIRED;
    if (end->tv_sec - now.tv_sec > 1) return 1000000;
    long left = (end->tv_sec - now.tv_sec) * 1000000000L + end->tv_nsec - now.tv_nsec;
    return left < 1000000 ? (int)left : 1000000;
}

/* Observe a borrowed sticky wake without consuming it. Poll interruptions
   return to the absolute deadline check before another attempt. */
static inline int uni_nowait_wait(int wake, const struct timespec *pause) {
    struct pollfd signal = {wake, POLLIN, 0};
    int ready = ppoll(&signal, 1, pause, NULL);
    if (ready > 0 && (signal.revents & POLLIN)) return UNI_NOWAIT_CANCELLED;
    if (ready < 0 && errno == EINTR) return 1;
    return ready == 0 ? 0 : UNI_NOWAIT_FAILED;
}

static inline int uni_nowait_check(const struct timespec *end, int wake) {
    if (wake < 0) return uni_nowait_budget(end);
    const struct timespec zero = {0, 0};
    for (;;) {
        int stopped = uni_nowait_wait(wake, &zero);
        if (stopped < 0) return stopped;
        int budget = uni_nowait_budget(end);
        if (!stopped || budget <= 0) return budget;
    }
}

/* An offset of -1 delegates the sequential read and cursor advance to
   the kernel in one operation. An explicit offset leaves the cursor alone. */
static inline int uni_nowait_read_until(int file, uint8_t *into, uint32_t capacity,
                                  off_t offset, const struct timespec *end, int known_regular, int wake) {
    int budget = uni_nowait_check(end, wake);
    if (budget <= 0) return budget;
    /* Linux 5.9 and 5.10 can report a false EOF with RWF_NOWAIT. */
    struct utsname host;
    unsigned major, minor;
    if (uname(&host) || sscanf(host.release, "%u.%u", &major, &minor) != 2 ||
        major < 5 || (major == 5 && minor < 11)) return UNI_NOWAIT_FALLBACK;
    if (!known_regular) {
        struct stat status;
        for (;;) {
            budget = uni_nowait_check(end, wake);
            if (budget <= 0) return budget;
            if (fstat(file, &status) == 0) break;
            if (errno != EINTR) return UNI_NOWAIT_FALLBACK;
        }
        if (!S_ISREG(status.st_mode)) return UNI_NOWAIT_FALLBACK;
    }
    const struct iovec request = {into, capacity};
    int hinted = 0;
    for (;;) {
        budget = uni_nowait_check(end, wake);
        if (budget <= 0) return budget;
        ssize_t got = preadv2(file, &request, 1, offset, RWF_NOWAIT);
        /* Partial transfers and EOF win a race with expiry. Never replay. */
        if (got >= 0) return (size_t)got <= capacity ? (int)got : UNI_NOWAIT_FAILED;
        if (errno == EINTR) continue;
        if (errno == EINVAL || errno == ENOSYS || errno == EOPNOTSUPP || errno == EPERM)
            return UNI_NOWAIT_FALLBACK;
        if (errno != EAGAIN) return UNI_NOWAIT_FAILED;
        /* NOWAIT alone need not initiate I/O on a cold page. Request a
           bounded prefix once, then pace retries against the same deadline. */
        if (!hinted) {
            off_t hint = offset;
            if (offset == (off_t)-1) {
                /* Query the cursor only to locate the hint. Never emulate
                   sequential input with a separate read and seek. */
                do {
                    budget = uni_nowait_check(end, wake);
                    if (budget <= 0) return budget;
                    hint = lseek(file, 0, SEEK_CUR);
                } while (hint == (off_t)-1 && errno == EINTR);
                if (hint < 0) return UNI_NOWAIT_FALLBACK;
            }
            int error;
            do {
                budget = uni_nowait_check(end, wake);
                if (budget <= 0) return budget;
                error = posix_fadvise(file, hint, capacity > 65536 ? 65536 : capacity,
                                      POSIX_FADV_WILLNEED);
            } while (error == EINTR);
            if (error) return UNI_NOWAIT_FALLBACK;
            hinted = 1;
        }
        budget = uni_nowait_check(end, wake);
        if (budget <= 0) return budget;
        struct timespec pause = {0, budget};
        if (wake >= 0) {
            int stopped = uni_nowait_wait(wake, &pause);
            if (stopped < 0) return stopped;
        } else if (nanosleep(&pause, NULL) && errno != EINTR) return UNI_NOWAIT_FAILED;
    }
}

static inline int uni_nowait_read(int file, uint8_t *into, uint32_t capacity,
                                  off_t offset, const struct timespec *end, int known_regular) {
    return uni_nowait_read_until(file, into, capacity, offset, end, known_regular, -1);
}
#endif
#endif
