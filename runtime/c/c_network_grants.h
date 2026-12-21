/* Each configured descriptor is a different preconnected TCP socket.
   Slot state goes unclaimed -> live -> retired and never reuses a handle. */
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
#ifdef UNI_NET_GRANTS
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
#ifdef UNI_NET_GRANTS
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
#ifdef UNI_NET_GRANTS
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

static __attribute__((unused)) int uni_net_grant_wait(int interests, int timeout_ms) {
#ifdef UNI_NET_GRANTS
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
