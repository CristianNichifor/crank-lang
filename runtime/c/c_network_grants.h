/* Each configured descriptor is a different preconnected TCP socket.
   Slot state goes unclaimed -> live -> retired and never reuses a handle. */
#if defined(UNI_NET_SUSPEND) && UNI_THREADS && !defined(__wasm__)
/* The task frame owns this record. The pointer is live only while a direct
   grant step is executing on this thread. */
typedef struct { int mask, timeout_ms; } uni_grant_pause;
UNI_RUNTIME_STORAGE _Thread_local uni_grant_pause *uni_grant_active UNI_RUNTIME_INIT(= 0);
#endif
#ifdef UNI_NET_GRANTS
#include <errno.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

enum { uni_grant_count = sizeof((int[]){UNI_NET_GRANTS}) / sizeof(int) };
UNI_RUNTIME_STORAGE int uni_grant_fds[uni_grant_count] UNI_RUNTIME_INIT(= {UNI_NET_GRANTS});
UNI_RUNTIME_STORAGE unsigned char uni_grant_claimed[uni_grant_count] UNI_RUNTIME_INIT(= {0});

static int uni_grant_slot(int slot) {
    return slot >= 0 && (unsigned)slot < uni_grant_count;
}
#endif

static __attribute__((unused)) int uni_net_grant_claim(int slot) {
#if defined(UNI_NET_WIN_CONFIG)
    return uni_win_grant_claim(slot);
#elif defined(UNI_NET_GRANTS)
    if (uni_grant_slot(slot) && !uni_grant_claimed[slot]) {
        uni_grant_claimed[slot] = 1;
        return slot;
    }
#else
    (void)slot;
#endif
    return -1;
}

static __attribute__((unused)) int uni_net_grant_close(int slot) {
#if defined(UNI_NET_WIN_CONFIG)
    return uni_win_grant_close(slot);
#elif defined(UNI_NET_GRANTS)
    if (uni_grant_slot(slot) && uni_grant_claimed[slot] && uni_grant_fds[slot] >= 0) {
        int fd = uni_grant_fds[slot];
        uni_grant_fds[slot] = -1;
        return close(fd);
    }
#else
    (void)slot;
#endif
    return -1;
}

static int uni_net_grant_transfer(int slot, unsigned char *into, const unsigned char *from, uni_u64 len) {
#if defined(UNI_NET_WIN_CONFIG)
    return uni_win_grant_transfer(slot, into, from, len);
#elif defined(UNI_NET_GRANTS)
    if (!uni_grant_slot(slot) || !uni_grant_claimed[slot] || uni_grant_fds[slot] < 0) return -1;
    unsigned count = len > 65536 ? 65536 : (unsigned)len;
    int fd = uni_grant_fds[slot];
    ssize_t result;
    do {
        result = into ? recv(fd, into, count, MSG_DONTWAIT)
                      : send(fd, from, count, MSG_DONTWAIT | MSG_NOSIGNAL);
    } while (result < 0 && errno == EINTR);
    if (result < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) return -2;
    return (int)result;
#else
    (void)slot;
    (void)into;
    (void)from;
    (void)len;
    return -1;
#endif
}

static __attribute__((unused)) int uni_net_grant_read(int slot, unsigned char *into, uni_u64 len) {
    return uni_net_grant_transfer(slot, into, 0, len);
}

static __attribute__((unused)) int uni_net_grant_write(int slot, const unsigned char *from, uni_u64 len) {
    return uni_net_grant_transfer(slot, 0, from, len);
}

#ifdef UNI_TASK_IO_FIBERS
static int uni_net_grant_probe(int interests, int timeout_ms) {
#else
static __attribute__((unused)) int uni_net_grant_wait(int interests, int timeout_ms) {
#endif
#if defined(UNI_NET_WIN_CONFIG)
#if defined(UNI_NET_SUSPEND) && UNI_THREADS
    if (uni_grant_active && interests) {
        if (uni_grant_active->mask == -2) return -1;
        for (int slot=0;slot<8;++slot)
            if ((interests & (257 << slot)) && !uni_win_live(slot)) return -1;
        *uni_grant_active = (uni_grant_pause){interests, timeout_ms};
        return -2;
    }
#endif
    return uni_win_grant_wait(interests, timeout_ms);
#elif defined(UNI_NET_GRANTS)
    struct pollfd waits[8];
    unsigned count = 0;
    for (unsigned slot = 0; slot < 8; ++slot) {
        const int read = 1 << slot;
        const int write = read << 8;
        if (!(interests & (read | write))) continue;
        if (!uni_grant_slot(slot) || !uni_grant_claimed[slot] || uni_grant_fds[slot] < 0) return -1;
        short events = ((interests & read) ? POLLIN : 0) | ((interests & write) ? POLLOUT : 0);
        waits[count++] = (struct pollfd){uni_grant_fds[slot], events, 0};
    }
    if (!count) return 0;
#if defined(UNI_NET_SUSPEND) && UNI_THREADS
    if (uni_grant_active) {
        if (uni_grant_active->mask == -2) return -1;
        *uni_grant_active = (uni_grant_pause){interests, timeout_ms};
        return -2;
    }
#endif
    int result = poll(waits, count, timeout_ms);
    if (result < 0) return errno == EINTR ? 0 : -1;
    if (!result) return 0;
    int ready = 0;
    unsigned offset = 0;
    for (unsigned slot = 0; slot < 8; ++slot) {
        const int read = 1 << slot;
        const int write = read << 8;
        if (!(interests & (read | write))) continue;
        short events = waits[offset++].revents;
        if (events & (POLLERR | POLLHUP | POLLNVAL)) ready |= interests & (read | write);
        if (events & POLLIN) ready |= interests & read;
        if (events & POLLOUT) ready |= interests & write;
    }
    return ready;
#else
    (void)interests;
    (void)timeout_ms;
    return -1;
#endif
}

#ifdef UNI_TASK_IO_FIBERS
/* The coordinator waits on the union of interests. A wake for a sibling
   cannot end this wait early or restart its timeout. Probe the caller's own
   set before parking and after every wake, including the final one. */
static __attribute__((unused)) int uni_net_grant_wait(int interests, int timeout_ms) {
    if (!interests || timeout_ms <= 0 || !uni_task_io_active())
        return uni_net_grant_probe(interests, timeout_ms);
    uni_i64 start = uni_monotonic_ns();
    for (;;) {
        int ready = uni_net_grant_probe(interests, 0);
        if (ready) return ready;
        uni_i64 left = (uni_i64)timeout_ms * 1000000 - (uni_monotonic_ns() - start);
        if (left <= 0) return 0;
        int ms = (int)((left + 999999) / 1000000);
        if (uni_task_io_park(interests, ms) < 0) return -1;
    }
}
#endif
