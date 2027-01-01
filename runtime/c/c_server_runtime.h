/* The sockets of core:server (docs/design/large-servers-design.md, slices S1 to S3).
   It comes after c_listener_runtime.h and uses its checks of the grant and of
   a peer. Like that file it names no call that opens a socket, binds, listens
   or connects. The grant is one variable, read and removed before main runs:

       CRANK_SERVE=2,<socket>,<places>,<places for one address>,<port>,<local address>,<range>[,<range>...]

   The table belongs to the program: core/server.crk allocates it once from the
   allocator that it is given and passes it with every call. Only this file
   reads or writes a socket in it. Every call compares the complete name
   (place and turn) with the live entry before it touches the socket. */
#if defined(__linux__) || defined(__APPLE__) || defined(_WIN32)
#ifndef _WIN32
#include <netinet/tcp.h>
#endif

/* Shared by the POSIX and Windows server tables after validating the
   complete live name. Only these two flags cross the host boundary.
   A negative request reads the current flag directly from the socket. */
static int uni_serve_option(uni_listen_socket socket, int no_delay, int request) {
    int level, option;
    if (no_delay) {
#ifdef TCP_NODELAY
        level = IPPROTO_TCP;
        option = TCP_NODELAY;
#else
        return -6;
#endif
    } else {
#ifdef SO_KEEPALIVE
        level = SOL_SOCKET;
        option = SO_KEEPALIVE;
#else
        return -6;
#endif
    }
    if (request < 0) {
        int enabled = 0;
        uni_listen_size size = sizeof enabled;
        if (!getsockopt(socket, level, option, (void *)&enabled, &size)) {
            /* Winsock can return a short flag. Inspect only the bytes the
               provider returned, regardless of byte order or padding. */
            if (size != 1 && size != 2 && size != sizeof enabled) return -1;
            const unsigned char *bytes = (const unsigned char *)&enabled;
            for (uni_listen_size i = 0; i < size; ++i) if (bytes[i]) return 1;
            return 0;
        }
    } else if (!setsockopt(socket, level, option, (const void *)&request, sizeof request)) {
        return 0;
    }
#ifdef _WIN32
    int cause = WSAGetLastError();
    return cause == WSAENOPROTOOPT || cause == WSAEOPNOTSUPP ? -6 : -1;
#else
    return errno == ENOPROTOOPT || errno == EOPNOTSUPP || errno == ENOTSUP ? -6 : -1;
#endif
}
#endif

#if defined(__linux__) || defined(__APPLE__)
#include <signal.h>
#include <time.h>
#ifdef __APPLE__
#include <sys/event.h>
#else
#include <sys/epoll.h>
#include <sys/eventfd.h>
#endif

enum {
    uni_serve_small = 10000,
    /* Keep these grant limits in sync with tools/connected_stream/_listen.py. */
#ifdef __APPLE__
    uni_serve_most = uni_serve_small,
#else
    uni_serve_most = 1000000,
#endif
    uni_serve_pause = 100,   /* milliseconds that the door rests after a failure */
    uni_serve_list = 256,    /* ready peers in one wait; core/server.crk, READY */
    uni_serve_head = 8, uni_serve_line = 4,
    uni_serve_reads = 1, uni_serve_writes = 2, uni_serve_live = 4, uni_serve_lost = 8,
    uni_serve_door = 65534, uni_serve_ring = 65535, uni_serve_nowhere = 1048575,
    /* The states of the door in the table. */
    uni_serve_watched = 1, uni_serve_paused = 2, uni_serve_shut = 4
};
/* The head of the table. */
enum { uni_serve_mark, uni_serve_queue, uni_serve_free, uni_serve_state, uni_serve_broken, uni_serve_again, uni_serve_bell_read };
/* A place: its name, the socket with its flags above it (or the next free place),
   and the address of the peer. */
enum { uni_serve_name, uni_serve_socket, uni_serve_peer };

/* 0: no grant. 1: granted, not opened. 2: open. 3: closed. */
UNI_RUNTIME_STORAGE int uni_serve_stage UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE unsigned uni_serve_places UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE unsigned uni_serve_each UNI_RUNTIME_INIT(= 0);
/* Set by SIGTERM and SIGINT, which also ring the bell that ends a wait. */
UNI_RUNTIME_STORAGE volatile sig_atomic_t uni_serve_asked UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE volatile sig_atomic_t uni_serve_bell UNI_RUNTIME_INIT(= -1);
UNI_RUNTIME_STORAGE struct sigaction uni_serve_before[2];

static void uni_serve_grant(const char *text) {
    unsigned long version, number, places, each;
    if (!uni_listen_number(&text, 2, &version) || version != 2 || *text++ != ',') return;
    if (!uni_listen_number(&text, 4294967295UL, &number) || *text++ != ',') return;
    uni_listen_socket socket = uni_listen_inherited(number);
    if (socket == UNI_LISTEN_NONE) return;
    /* Whatever follows, no child process gets this socket. */
    int usable = uni_listen_private(socket) == 0;
    if (usable) usable = uni_listen_number(&text, uni_serve_most, &places) && places >= 1 && *text++ == ',';
    if (usable) usable = uni_listen_number(&text, places, &each) && each >= 1 && *text++ == ',';
    if (!usable || !uni_listen_endpoint(socket, text)) return;
    uni_listen_door = socket;
    uni_serve_places = (unsigned)places;
    uni_serve_each = (unsigned)each;
    uni_serve_stage = 1;
}

/* Called once, first in main: take the grant and remove every trace of the variable. */
static __attribute__((unused)) void uni_serve_start(void) {
    char text[512];
    unsigned found = 0;
    for (char **entry = environ; entry && *entry; ++entry) {
        if (strncmp(*entry, "CRANK_SERVE=", 12)) continue;
        if (++found == 1 && strlen(*entry + 12) < sizeof text) strcpy(text, *entry + 12);
        else found = 2;
    }
    unsetenv("CRANK_SERVE");
    if (found == 1) uni_serve_grant(text);
}
#define UNI_SERVE_START 1

#ifdef UNI_SERVE_INDEXED_QUOTA
/* Experiment only. Leave at least one third of the buckets empty even
   with a different address in every place. The normal allocator owns
   the whole table, including the index before the ready list. */
static unsigned uni_serve_buckets(void) {
    return uni_serve_each < uni_serve_places ? uni_serve_places + (uni_serve_places + 1) / 2 : 0;
}
#endif

static uni_u64 uni_serve_words(void) {
    uni_u64 words = uni_serve_head + (uni_u64)uni_serve_places * uni_serve_line + 2 * uni_serve_list;
#ifdef UNI_SERVE_INDEXED_QUOTA
    words += 2 * uni_serve_buckets();
#endif
    return words;
}

/* The mark holds the address of the table: neither a copy nor another block of memory is one. */
static uni_u64 uni_serve_marked(const uni_u64 *table) {
    return (uni_u64)(uintptr_t)table ^ 0x6372616e6b2d7376ULL;
}

static int uni_serve_table(const uni_u64 *table, uni_u64 len) {
    return uni_serve_stage == 2 && len == uni_serve_words() && table[uni_serve_mark] == uni_serve_marked(table);
}

/* Tables through 10,000 places keep their original 16-bit place and 47-bit
   turn. Larger tables use this layout, from most to least significant bit:

       0 | turn (41) | place high (6) | 01 | place low (14)

   The tag distinguishes the two layouts without the table, as required by
   core/server.crk's place(peer). The door and bell both have tag 11.
   The sign bit stays clear because accept returns negative error codes. */
static uni_u64 uni_serve_first(uni_u64 place) {
    if (uni_serve_places <= uni_serve_small) return place;
    return ((place >> 14) << 16) | 16384 | (place & 16383);
}

static uni_u64 uni_serve_step(void) {
    return uni_serve_places <= uni_serve_small ? 1ULL << 16 : 1ULL << 22;
}

static uni_u64 uni_serve_place(uni_u64 name) {
    uni_u64 low = name & 65535;
    if (low < 16384) return low;
    if (low >= 32768) return uni_serve_nowhere;
    return (((name >> 16) & 63) << 14) | (low & 16383);
}

/* The place that this name is the name of, or 0. */
static uni_u64 *uni_serve_find(const uni_u64 *table, uni_u64 name) {
    uni_u64 place = uni_serve_place(name);
    if (place >= uni_serve_places) return 0;
    uni_u64 *line = (uni_u64 *)table + uni_serve_head + place * uni_serve_line;
    return line[uni_serve_name] == name && (line[uni_serve_socket] >> 32 & uni_serve_live) ? line : 0;
}

static int uni_serve_fd(const uni_u64 *line) { return (int)(line[uni_serve_socket] & 0xffffffffU); }
static unsigned uni_serve_flags(const uni_u64 *line) { return (unsigned)(line[uni_serve_socket] >> 32); }

#ifdef __APPLE__
/* One change per call, without an event list: a failed change reports errno.
   Ordinary level-triggered filters keep reporting readiness until it is used. */
static int uni_serve_filter(const uni_u64 *table, int fd, short filter, int add, uni_u64 name) {
    struct kevent64_s change = {0};
    change.ident = (unsigned)fd;
    change.filter = filter;
    change.flags = add ? EV_ADD : EV_DELETE;
    change.udata = name;
    struct timespec poll = {0};
    int result;
    do {
        result = kevent64((int)table[uni_serve_queue], &change, 1, NULL, 0, 0, &poll);
    } while (result < 0 && errno == EINTR);
    if (result < 0 && !add && errno == ENOENT) return 0;
    return result;
}

static int uni_serve_change(const uni_u64 *table, int fd, unsigned have, unsigned want, uni_u64 name) {
    unsigned changed = have ^ want;
    if ((changed & uni_serve_reads) && uni_serve_filter(table, fd, EVFILT_READ, want & uni_serve_reads, name)) return -1;
    if ((changed & uni_serve_writes) && uni_serve_filter(table, fd, EVFILT_WRITE, want & uni_serve_writes, name)) return -1;
    return 0;
}

static void uni_serve_forget(const uni_u64 *table, int fd, unsigned directions) {
    /* A failed second change may have left either filter installed. Try both
       deletions independently, even if the first filter is already gone. */
    if (directions & uni_serve_reads) uni_serve_filter(table, fd, EVFILT_READ, 0, 0);
    if (directions & uni_serve_writes) uni_serve_filter(table, fd, EVFILT_WRITE, 0, 0);
}
#else
static int uni_serve_watch(const uni_u64 *table, int how, int socket, unsigned events, uni_u64 name) {
    struct epoll_event event;
    memset(&event, 0, sizeof event);
    event.events = events;
    event.data.u64 = name;
    return epoll_ctl((int)table[uni_serve_queue], how, socket, &event);
}

static int uni_serve_change(const uni_u64 *table, int fd, unsigned have, unsigned want, uni_u64 name) {
    unsigned events = ((want & uni_serve_reads) ? EPOLLIN : 0) | ((want & uni_serve_writes) ? EPOLLOUT : 0);
    return uni_serve_watch(table, !have ? EPOLL_CTL_ADD : !want ? EPOLL_CTL_DEL : EPOLL_CTL_MOD, fd, events, name);
}

static void uni_serve_forget(const uni_u64 *table, int fd, unsigned directions) {
    (void)directions;
    uni_serve_watch(table, EPOLL_CTL_DEL, fd, 0, 0);
}
#endif

static uni_u64 uni_serve_now(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uni_u64)now.tv_sec * 1000 + (uni_u64)now.tv_nsec / 1000000;
}

/* Watch the door exactly while a client could be taken: with a full table, or without a
   descriptor, a client in the queue of the system would only make the loop spin. The table alone
   says why the door is not watched. A pause always has its end in uni_serve_again, where
   uni_serve_wait looks at the door again whatever the program does. */
static void uni_serve_guard(uni_u64 *table) {
    uni_u64 state = table[uni_serve_state];
    int want = !(state & (uni_serve_paused | uni_serve_shut)) && table[uni_serve_free] != uni_serve_nowhere;
    if (want == (int)(state & uni_serve_watched)) return;
    if (uni_serve_change(table, uni_listen_door, want ? 0 : uni_serve_reads,
                         want ? uni_serve_reads : 0, uni_serve_door)) {
        /* No memory for it now. */
        if (want) {
            table[uni_serve_state] |= uni_serve_paused;
            table[uni_serve_again] = uni_serve_now() + uni_serve_pause;
        }
        return;
    }
    table[uni_serve_state] ^= uni_serve_watched;
}

static void uni_serve_resume(uni_u64 *table) {
    table[uni_serve_state] &= ~(uni_u64)uni_serve_paused;
    uni_serve_guard(table);
}

static void uni_serve_signal(int number) {
    int cause = errno;
    uni_u64 one = 1;
    (void)number;
    uni_serve_asked = 1;
    /* A full nonblocking pipe or counter already wakes the waiter. */
    while (write(uni_serve_bell, &one, sizeof one) < 0 && errno == EINTR) {}
    errno = cause;
}

/* From here on nobody gets in; those who are here are served to their end. */
static void uni_serve_stop(uni_u64 *table) {
    if (table[uni_serve_state] & uni_serve_shut) return;
    table[uni_serve_state] |= uni_serve_shut;
    uni_serve_guard(table);
    uni_listen_shut(uni_listen_door);
    uni_listen_door = UNI_LISTEN_NONE;
    uni_serve_forget(table, (int)table[uni_serve_bell_read], uni_serve_reads);
}

static int uni_serve_open(uni_u64 *table, uni_u64 len) {
    if (uni_serve_stage != 1 || len != uni_serve_words()) return -1;
    /* Keep both ends until process exit once the handler is installed.
       Another thread may still be writing when the server closes. */
#ifdef __APPLE__
    int queue = kqueue(), ends[2];
    if (queue < 0) return -1;
    if (fcntl(queue, F_SETFD, FD_CLOEXEC) < 0 || pipe(ends) < 0) {
        close(queue);
        return -1;
    }
    int bell = ends[0], writer = ends[1];
    if (uni_listen_private(bell) || uni_listen_private(writer)) {
        close(bell);
        close(writer);
        close(queue);
        return -1;
    }
#else
    int queue = epoll_create1(EPOLL_CLOEXEC);
    int bell = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK), writer = bell;
#endif
    memset(table, 0, (size_t)len * sizeof *table);
    table[uni_serve_queue] = (uni_u64)queue;
    table[uni_serve_bell_read] = (uni_u64)bell;
    /* A server whose door cannot be watched is none: the program hears of it here. */
    if (queue < 0 || bell < 0 || uni_serve_change(table, bell, 0, uni_serve_reads, uni_serve_ring)
        || uni_serve_change(table, uni_listen_door, 0, uni_serve_reads, uni_serve_door)) {
        if (queue >= 0) close(queue);
        if (bell >= 0) close(bell);
        if (writer != bell) close(writer);
        return -1;
    }
    for (unsigned place = 0; place < uni_serve_places; ++place) {
        uni_u64 *line = table + uni_serve_head + place * uni_serve_line;
        line[uni_serve_name] = uni_serve_first(place);
        line[uni_serve_socket] = place + 1 < uni_serve_places ? place + 1 : uni_serve_nowhere;
    }
    table[uni_serve_state] = uni_serve_watched;
    table[uni_serve_mark] = uni_serve_marked(table);
    uni_serve_stage = 2;
    uni_serve_bell = writer;
    struct sigaction action;
    memset(&action, 0, sizeof action);
    action.sa_handler = uni_serve_signal;
    action.sa_flags = SA_RESTART;
    sigemptyset(&action.sa_mask);
    sigaction(SIGTERM, &action, &uni_serve_before[0]);
    sigaction(SIGINT, &action, &uni_serve_before[1]);
    return 0;
}

/* Whether this address has all its places. An IPv6 network of 64 bits is one address: its owner
   can use any number in it. The table is read only here, when a client comes. */
static __attribute__((unused)) int uni_serve_crowded(const uni_u64 *table, const void *address) {
    /* A free place already proves this address has room at the table-wide
       limit. Never scan the other places on this admission path. */
    if (uni_serve_each >= uni_serve_places) return 0;
    uni_u64 wanted = 0;
    unsigned found = 0;
    memcpy(&wanted, address, uni_listen_width == 4 ? 4 : 8);
    const uni_u64 *line = table + uni_serve_head, *end = line + (uni_u64)uni_serve_places * uni_serve_line;
    for (; line < end; line += uni_serve_line)
        if (line[uni_serve_peer] == wanted && (uni_serve_flags(line) & uni_serve_live) && ++found == uni_serve_each) return 1;
    return 0;
}

#ifdef UNI_SERVE_INDEXED_QUOTA
/* Each bucket stores the complete IPv4 or IPv6 /64 key and a count.
   A zero count is empty, so even the all-zero key is usable. */
static unsigned uni_serve_home(uni_u64 key, unsigned size) {
    key = (key ^ (key >> 32)) * 11400714819323198485ULL;
    return (unsigned)((key ^ (key >> 32)) % size);
}

static unsigned uni_serve_bucket(const uni_u64 *bins, uni_u64 key, unsigned size) {
    unsigned at = uni_serve_home(key, size);
    while (bins[2 * at + 1] && bins[2 * at] != key)
        if (++at == size) at = 0;
    return at;
}

/* Called only after all fallible accept checks. A refusal changes nothing. */
static int uni_serve_claim(uni_u64 *table, const void *address) {
    unsigned size = uni_serve_buckets();
    if (!size) return 1;
    uni_u64 key = 0;
    memcpy(&key, address, uni_listen_width == 4 ? 4 : 8);
    uni_u64 *bins = table + uni_serve_head + uni_serve_places * uni_serve_line;
    unsigned at = uni_serve_bucket(bins, key, size);
    if (bins[2 * at + 1] >= uni_serve_each) return 0;
    bins[2 * at] = key;
    ++bins[2 * at + 1];
    return 1;
}

static void uni_serve_release(uni_u64 *table, uni_u64 key) {
    unsigned size = uni_serve_buckets();
    if (!size) return;
    uni_u64 *bins = table + uni_serve_head + uni_serve_places * uni_serve_line;
    unsigned gap = uni_serve_bucket(bins, key, size);
    if (--bins[2 * gap + 1]) return;
    /* Close the gap without leaving tombstones. Move an entry back only
       when its circular probe path crosses the gap. */
    unsigned at = gap;
    for (;;) {
        if (++at == size) at = 0;
        if (!bins[2 * at + 1]) break;
        unsigned home = uni_serve_home(bins[2 * at], size);
        if ((gap + size - home) % size < (at + size - home) % size) {
            bins[2 * gap] = bins[2 * at];
            bins[2 * gap + 1] = bins[2 * at + 1];
            bins[2 * at + 1] = 0;
            gap = at;
        }
    }
}
#else
static int uni_serve_claim(uni_u64 *table, const void *address) {
    return !uni_serve_crowded(table, address);
}
#endif

/* The name of a new client, -2 nobody waits, -3 no place or no descriptor, -4 the
   service stops, -1 the door failed. */
static uni_i64 uni_serve_accept(uni_u64 *table) {
    uni_u64 place = table[uni_serve_free];
    if (uni_serve_asked || (table[uni_serve_state] & uni_serve_shut)) return -4;
    if (place == uni_serve_nowhere || (table[uni_serve_state] & uni_serve_paused)) return -3;
    for (int tries = 0; tries < 16; ++tries) {
        struct sockaddr_storage peer;
        socklen_t size = sizeof peer;
        memset(&peer, 0, sizeof peer);
#ifdef __APPLE__
        int socket = accept(uni_listen_door, (struct sockaddr *)&peer, &size);
        int on = 1;
        if (socket >= 0 && (uni_listen_private(socket) || setsockopt(socket, SOL_SOCKET, SO_NOSIGPIPE, &on, sizeof on))) {
            int cause = errno;
            uni_listen_shut(socket);
            errno = cause;
            socket = -1;
        }
#else
        int socket = accept4(uni_listen_door, (struct sockaddr *)&peer, &size, SOCK_NONBLOCK | SOCK_CLOEXEC);
#endif
        if (socket < 0) {
            int cause = errno;
            if (cause == EAGAIN || cause == EWOULDBLOCK) return -2;
            /* A firewall may refuse one client. */
            if (uni_listen_lost(cause) || cause == EPERM) continue;
            table[uni_serve_state] |= uni_serve_paused;
            table[uni_serve_again] = uni_serve_now() + uni_serve_pause;
            uni_serve_guard(table);
            return cause == EMFILE || cause == ENFILE || cause == ENOBUFS || cause == ENOMEM ? -3 : -1;
        }
        if (uni_serve_asked) {
            uni_listen_shut(socket);
            return -4;
        }
        /* Before any byte is read: the peer the kernel reports, not one it claims. */
        if (!uni_listen_allowed(&peer) || !uni_serve_claim(table, uni_listen_address(&peer))) {
            uni_listen_shut(socket);
            ++uni_listen_refused;
            continue;
        }
        uni_u64 *line = table + uni_serve_head + place * uni_serve_line;
        table[uni_serve_free] = line[uni_serve_socket];
        line[uni_serve_socket] = (uni_u64)uni_serve_live << 32 | (unsigned)socket;
        memset(line + uni_serve_peer, 0, 16);
        memcpy(line + uni_serve_peer, uni_listen_address(&peer), uni_listen_width);
        uni_serve_guard(table);
        return (uni_i64)line[uni_serve_name];
    }
    return -2;
}

static void uni_serve_drop(uni_u64 *table, uni_u64 *line) {
    int socket = uni_serve_fd(line);
    unsigned flags = uni_serve_flags(line);
    /* A child process that has not reached exec yet would keep the socket in the queue. */
    if ((flags & (uni_serve_reads | uni_serve_writes)) && !(flags & uni_serve_lost))
        uni_serve_forget(table, socket, flags);
    if (flags & uni_serve_lost) --table[uni_serve_broken];
#ifdef UNI_SERVE_INDEXED_QUOTA
    uni_serve_release(table, line[uni_serve_peer]);
#endif
    uni_listen_shut(socket);
    uni_u64 place = uni_serve_place(line[uni_serve_name]);
    line[uni_serve_socket] = uni_serve_nowhere;
    /* A place whose turns are used up is not used again, so no name ever comes back. */
    uni_u64 step = uni_serve_step();
    if (line[uni_serve_name] < (1ULL << 63) - step) {
        line[uni_serve_name] += step;
        line[uni_serve_socket] = table[uni_serve_free];
        table[uni_serve_free] = place;
    }
    uni_serve_resume(table);
}

/* A peer that nobody watches is not in the queue: there it would report its end for ever. */
static void uni_serve_interest(uni_u64 *table, uni_u64 *line, unsigned want) {
    unsigned flags = uni_serve_flags(line), have = flags & (uni_serve_reads | uni_serve_writes);
    want &= uni_serve_reads | uni_serve_writes;
    if (want == have || (flags & uni_serve_lost)) return;
    flags = uni_serve_live | want;
    if (uni_serve_change(table, uni_serve_fd(line), have, want, line[uni_serve_name])) {
        /* The system has no memory or no watch left. The next wait reports the peer, whose
           transfers fail, instead of leaving it without an answer. */
#ifdef __APPLE__
        uni_serve_forget(table, uni_serve_fd(line), have | want);
#else
        if (have) uni_serve_forget(table, uni_serve_fd(line), have);
#endif
        flags |= uni_serve_lost;
        ++table[uni_serve_broken];
    }
    line[uni_serve_socket] = (uni_u64)flags << 32 | (unsigned)uni_serve_fd(line);
}

/* Fill the list at the end of the table with at most room names and what they are ready for.
   Gives their number, with bit 32 for a client at the door and bit 33 while the service stops. */
static uni_i64 uni_serve_wait(uni_u64 *table, uni_u64 room, uni_i64 timeout) {
#ifdef __APPLE__
    struct kevent64_s found[uni_serve_list];
#else
    struct epoll_event found[uni_serve_list];
#endif
    uni_u64 *list = table + uni_serve_words() - 2 * uni_serve_list;
    unsigned count = 0, incoming = 0;
    if (room > uni_serve_list) room = uni_serve_list;
    if (uni_serve_asked && !(table[uni_serve_state] & uni_serve_shut)) {
        /* The signal came between two waits. The program has not heard of it, so this one does not sleep. */
        uni_serve_stop(table);
        timeout = 0;
    }
    if ((table[uni_serve_state] & (uni_serve_paused | uni_serve_shut)) == uni_serve_paused) {
        uni_u64 now = uni_serve_now();
        if (now >= table[uni_serve_again]) uni_serve_resume(table);
        /* It may rest again at once. */
        if (table[uni_serve_state] & uni_serve_paused) {
            uni_i64 left = (uni_i64)(table[uni_serve_again] - now);
            if (left < timeout) timeout = left;
        }
    }
    for (uni_u64 place = 0; table[uni_serve_broken] && place < uni_serve_places && count < room; ++place) {
        uni_u64 *line = table + uni_serve_head + place * uni_serve_line;
        if (!(uni_serve_flags(line) & uni_serve_live) || !(uni_serve_flags(line) & uni_serve_lost)) continue;
        list[2 * count] = line[uni_serve_name];
        list[2 * count++ + 1] = uni_serve_reads | uni_serve_writes;
    }
    if (count < room) {
        if (count || timeout < 0) timeout = 0;
        int queue = (int)table[uni_serve_queue], capacity = (int)(room - count);
#ifdef __APPLE__
        struct timespec limit = { (time_t)(timeout / 1000), (long)(timeout % 1000) * 1000000L };
        int events = kevent64(queue, NULL, 0, found, capacity, 0, &limit);
#else
        int events = epoll_wait(queue, found, capacity, (int)timeout);
#endif
        /* An interruption can end a turn early. Restarting this wait could
           let the next deadline pass. */
        if (events < 0 && errno != EINTR) return -1;
        for (int at = 0; at < events; ++at) {
#ifdef __APPLE__
            uni_u64 name = found[at].udata;
#else
            uni_u64 name = found[at].data.u64;
#endif
            if (name == uni_serve_door) incoming = 1;
            const uni_u64 *line = uni_serve_find(table, name);
            if (!line || (uni_serve_flags(line) & uni_serve_lost)) continue;
            unsigned ready = 0;
#ifdef __APPLE__
            /* An orderly read EOF can still carry data. Deliver its read
               filter and let recv drain it before the application replies. */
            if (found[at].flags & EV_ERROR) ready = uni_serve_reads | uni_serve_writes;
            if (found[at].filter == EVFILT_READ) ready |= uni_serve_reads;
            if (found[at].filter == EVFILT_WRITE) ready |= uni_serve_writes;
            ready &= uni_serve_flags(line);
            if (!ready) continue;
            /* The two filters can both report the same live peer. Only
               search this bounded batch, never the table of all peers. */
            unsigned index = 0;
            while (index < count && list[2 * index] != name) ++index;
            if (index < count) {
                list[2 * index + 1] |= ready;
                continue;
            }
#else
            unsigned bits = found[at].events;
            if (bits & (EPOLLERR | EPOLLHUP)) ready = uni_serve_reads | uni_serve_writes;
            if (bits & EPOLLIN) ready |= uni_serve_reads;
            if (bits & EPOLLOUT) ready |= uni_serve_writes;
            ready &= uni_serve_flags(line);
#endif
            list[2 * count] = name;
            list[2 * count++ + 1] = ready;
        }
    }
    if (uni_serve_asked) uni_serve_stop(table);
    int stopping = (table[uni_serve_state] & uni_serve_shut) != 0;
    return (uni_i64)count | (uni_i64)(incoming && !stopping) << 32 | (uni_i64)stopping << 33;
}

static void uni_serve_close(uni_u64 *table) {
    for (uni_u64 place = 0; place < uni_serve_places; ++place) {
        uni_u64 *line = table + uni_serve_head + place * uni_serve_line;
        if (uni_serve_flags(line) & uni_serve_live) uni_listen_shut(uni_serve_fd(line));
    }
    uni_serve_stop(table);
    close((int)table[uni_serve_queue]);
    table[uni_serve_mark] = 0;
    uni_serve_stage = 3;
    sigaction(SIGTERM, &uni_serve_before[0], 0);
    sigaction(SIGINT, &uni_serve_before[1], 0);
}

/* 0: the places of the grant. 1: the words of the table. 2: open. 3: give the grant back.
   With an open table, 4: wait, for value milliseconds and at most name peers. 5: accept.
   6: close everything. With a name, 7: end our side. 8: close. 9: watch for value.
   10: set TCP_NODELAY. 11: set SO_KEEPALIVE. -6 for an unsupported option.
   -3 for a name that is not live. */
static __attribute__((unused)) uni_i64 uni_net_serve(int operation, uni_u64 *table, uni_u64 len, uni_u64 name, uni_i64 value) {
    if (operation == 0) return uni_serve_stage == 1 ? (uni_i64)uni_serve_places : -1;
    if (operation == 1) return (uni_i64)uni_serve_words();
    if (operation == 2) return uni_serve_open(table, len);
    if (operation == 3) {
        if (uni_serve_stage != 1) return -1;
        uni_serve_stage = 3;
        uni_listen_shut(uni_listen_door);
        uni_listen_door = UNI_LISTEN_NONE;
        return 0;
    }
    if (!uni_serve_table(table, len)) return -1;
    if (operation == 4) return uni_serve_wait(table, name, value);
    if (operation == 5) return uni_serve_accept(table);
    if (operation == 6) { uni_serve_close(table); return 0; }
    uni_u64 *line = uni_serve_find(table, name);
    if (!line) return -3;
    if (operation == 7) return shutdown(uni_serve_fd(line), SHUT_WR) ? -1 : 0;
    if (operation == 8) { uni_serve_drop(table, line); return 0; }
    if (operation == 9) { uni_serve_interest(table, line, (unsigned)value); return 0; }
    if ((operation == 10 || operation == 11) && (value == 0 || value == 1))
        return uni_serve_option(uni_serve_fd(line), operation == 10, (int)value);
    return -1;
}

static int uni_serve_transfer(const uni_u64 *table, uni_u64 words, uni_u64 name, unsigned char *into, const unsigned char *from, uni_u64 len) {
    if (!uni_serve_table(table, words)) return -1;
    const uni_u64 *line = uni_serve_find(table, name);
    if (!line) return -3;
    if (uni_serve_flags(line) & uni_serve_lost) return -1;
    size_t count = len > 65536 ? 65536 : (size_t)len;
    ssize_t result;
    do {
        result = into ? recv(uni_serve_fd(line), into, count, MSG_DONTWAIT)
                      : send(uni_serve_fd(line), from, count, MSG_DONTWAIT | MSG_NOSIGNAL);
    } while (result < 0 && errno == EINTR);
    if (result < 0) return errno == EAGAIN || errno == EWOULDBLOCK ? -2 : -1;
    return (int)result;
}

/* 0: read. 1: the address of the peer, 4 or 16 bytes.
   2 and 3: return TCP_NODELAY and SO_KEEPALIVE respectively without writing into the slice. */
static __attribute__((unused)) int uni_net_serve_read(int operation, const uni_u64 *table, uni_u64 words, uni_u64 name,
                                                      unsigned char *into, uni_u64 len) {
    if (operation == 0) return uni_serve_transfer(table, words, name, into, 0, len);
    if (!uni_serve_table(table, words)) return -1;
    const uni_u64 *line = uni_serve_find(table, name);
    if (!line) return -3;
    if (operation == 2 || operation == 3) return uni_serve_option(uni_serve_fd(line), operation == 2, -1);
    if (operation != 1 || len < 16) return -1;
    memcpy(into, line + uni_serve_peer, 16);
    return (int)uni_listen_width;
}

static __attribute__((unused)) int uni_net_serve_write(const uni_u64 *table, uni_u64 words, uni_u64 name,
                                                       const unsigned char *from, uni_u64 len) {
    return uni_serve_transfer(table, words, name, 0, from, len);
}
#endif
