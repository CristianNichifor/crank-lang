/* Exercise the native server table on macOS, with single syscall failures
   injected into otherwise real kqueue registrations and local sockets. */
#define _DARWIN_C_SOURCE 1
#include <stdint.h>
#include <stdio.h>
#include <sys/event.h>
#include <time.h>
typedef uint64_t uni_u64;
typedef int64_t uni_i64;
#define UNI_RUNTIME_STORAGE static __attribute__((unused))
#define UNI_RUNTIME_INIT(...) __VA_ARGS__
#include "c_listener_runtime.h"

static int shortage, interrupt_wait, waits, fail_filter, fail_action;
static uni_u64 stale;
static struct timespec requested;

static int accept_once(int door, struct sockaddr *address, socklen_t *size) {
    if (shortage) { shortage = 0; errno = EMFILE; return -1; }
    return accept(door, address, size);
}

static int scripted_queue(int queue, const struct kevent64_s *changes, int count,
                          struct kevent64_s *events, int room, unsigned flags,
                          const struct timespec *timeout) {
    if (count && changes->filter == fail_filter && (changes->flags & fail_action)) {
        fail_filter = 0;
        errno = ENOSPC;
        return -1;
    }
    if (!count && room) {
        ++waits;
        if (interrupt_wait) {
            interrupt_wait = 0;
            requested = *timeout;
            errno = EINTR;
            return -1;
        }
        if (stale) {
            events[0] = (struct kevent64_s){.filter = EVFILT_READ, .udata = stale};
            stale = 0;
            return 1;
        }
    }
    return kevent64(queue, changes, count, events, room, flags, timeout);
}
#define accept accept_once
#define kevent64 scripted_queue
#include "c_server_runtime.h"
#undef kevent64
#undef accept

#define CHECK(test) do { if (!(test)) { fprintf(stderr, "line %d: %s\n", __LINE__, #test); return 1; } } while (0)
static uni_u64 table[uni_serve_head + uni_serve_line + 2 * uni_serve_list];
static const uni_u64 words = sizeof table / sizeof *table;
static uni_i64 ask(int operation, uni_u64 name, uni_i64 value) {
    return uni_net_serve(operation, table, words, name, value);
}

static struct sockaddr_in here;
static int client(void) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    return connect(fd, (struct sockaddr *)&here, sizeof here) ? -1 : fd;
}

/* A completed connect does not guarantee that the nonblocking listener
   has queued this peer. Wait for the same incoming event as the service. */
static int failed_change(int have, int want, int filter, int action) {
    int fd = client();
    CHECK(fd >= 0);
    CHECK(ask(4, 1, 1000) == (1LL << 32));
    uni_i64 peer = ask(5, 0, 0);
    CHECK(peer >= 0);
    CHECK(ask(9, peer, have) == 0);
    CHECK(write(fd, "x", 1) == 1);  /* Both directions are ready. */
    fail_filter = filter;
    fail_action = action;
    CHECK(ask(9, peer, want) == 0 && !fail_filter);
    CHECK(table[uni_serve_broken] == 1);
    /* Neither the old nor the newly installed filter may keep firing.
       Look directly at the kernel queue, independent of delivery masking. */
    struct kevent64_s event;
    struct timespec poll = {0};
    CHECK(kevent64((int)table[uni_serve_queue], NULL, 0, &event, 1, 0, &poll) == 0);
    CHECK(ask(4, 4, 1000) == 1);
    CHECK(table[words - 2 * uni_serve_list] == peer && table[words - 2 * uni_serve_list + 1] == 3);
    unsigned char byte = 0;
    CHECK(uni_net_serve_read(0, table, words, peer, &byte, 1) == -1);
    CHECK(uni_net_serve_write(table, words, peer, &byte, 1) == -1);
    CHECK(ask(8, peer, 0) == 0 && !table[uni_serve_broken]);
    close(fd);
    return 0;
}

int main(void) {
    int door = socket(AF_INET, SOCK_STREAM, 0);
    socklen_t size = sizeof here;
    here.sin_family = AF_INET;
    here.sin_len = sizeof here;
    here.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    CHECK(door >= 0 && !bind(door, (struct sockaddr *)&here, size));
    CHECK(!listen(door, 8) && !getsockname(door, (struct sockaddr *)&here, &size));
    char grant[128];
    snprintf(grant, sizeof grant, "2,%d,1,1,%d,127.0.0.1,127.0.0.0/8", door, ntohs(here.sin_port));
    uni_serve_grant(grant);
    CHECK(!ask(2, 0, 0));

    CHECK(!failed_change(0, 3, EVFILT_WRITE, EV_ADD));
    CHECK(!failed_change(2, 3, EVFILT_READ, EV_ADD));
    CHECK(!failed_change(2, 1, EVFILT_WRITE, EV_DELETE));
    CHECK(!failed_change(3, 0, EVFILT_READ, EV_DELETE));

    int fd = client();
    CHECK(fd >= 0);
    CHECK(ask(4, 1, 1000) == (1LL << 32));
    shortage = 1;
    CHECK(ask(5, 0, 0) == -3 && !shortage);
    /* Pin the retry far enough ahead to test the relative wait without
       relying on scheduling. EINTR must not restart the supplied minute. */
    table[uni_serve_again] = uni_serve_now() + 5000;
    waits = 0;
    interrupt_wait = 1;
    CHECK(ask(4, 1, 60000) == 0 && waits == 1 && !interrupt_wait);
    CHECK(requested.tv_sec >= 0 && requested.tv_sec <= 5 && (requested.tv_sec || requested.tv_nsec));
    table[uni_serve_again] = 0;
    CHECK(ask(4, 1, 1000) == (1LL << 32));
    uni_i64 peer = ask(5, 0, 0);
    CHECK(peer >= 0);
    /* Change just the high turn bits. A stale record for the same place
       must disappear, while the real queue returns all 63 name bits. */
    stale = (uni_u64)peer;
    peer |= 1LL << 62;
    table[uni_serve_head + uni_serve_name] = (uni_u64)peer;
    CHECK(!ask(9, peer, 3));
    CHECK(ask(4, 1, 0) == 0 && !stale);
    CHECK(ask(4, 1, 1000) == 1 && table[words - 2 * uni_serve_list] == peer);

    /* A full pipe already wakes the waiter. Both signals still return. */
    int mode = fcntl(uni_serve_bell, F_GETFL);
    CHECK(mode >= 0 && (mode & O_NONBLOCK));
    unsigned char buffer[4096] = {0};
    while (write(uni_serve_bell, buffer, sizeof buffer) > 0) {}
    CHECK(errno == EAGAIN);
    CHECK(!raise(SIGINT) && !raise(SIGTERM));
    CHECK((ask(4, 1, 60000) >> 32) == 2 && ask(5, 0, 0) == -4);
    CHECK(!ask(6, 0, 0));
    close(fd);
    return 0;
}
