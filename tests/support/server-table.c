/* The table of a server asked directly (runtime/c/c_server_runtime.h): names, tables and
   failures of the system that core/server.crk never makes. This file opens the sockets
   that the launcher would. The first failed line is the exit status. */
#define _GNU_SOURCE 1
#include <stdint.h>
#include <stdio.h>
#include <sys/epoll.h>
#include <time.h>
typedef uint64_t uni_u64;
typedef int64_t uni_i64;
#define UNI_RUNTIME_STORAGE static __attribute__((unused))
#define UNI_RUNTIME_INIT(...) __VA_ARGS__
#include "c_listener_runtime.h"

/* Errors that accept4 reports next, and how many calls of epoll_ctl that add or change pass and then fail. */
static int errors[32], errors_left = 0, watches_passing = 0, watches_failing = 0;
static int scripted_accept4(int door, struct sockaddr *peer, socklen_t *size, int flags) {
    if (errors_left) { errno = errors[--errors_left]; return -1; }
    return accept4(door, peer, size, flags);
}
static int scripted_epoll_ctl(int queue, int how, int socket, struct epoll_event *event) {
    if (how != EPOLL_CTL_DEL && watches_passing) --watches_passing;
    else if (how != EPOLL_CTL_DEL && watches_failing) { --watches_failing; errno = ENOSPC; return -1; }
    return epoll_ctl(queue, how, socket, event);
}
/* Interrupt one send, then fill its window on retry, regardless of TCP buffer sizes. */
static unsigned send_errors;
static ssize_t scripted_send(int socket, const void *data, size_t count, int flags) {
    if (send_errors) {
        errno = --send_errors ? EINTR : EAGAIN;
        return -1;
    }
    return send(socket, data, count, flags);
}
/* Fail a socket option independently of the runner's TCP implementation. */
static int option_error, option_width = -1, option_flag;
static int scripted_set(int fd, int level, int option, const void *value, socklen_t size) {
    if (option_error) { errno = option_error; return -1; }
    return setsockopt(fd, level, option, value, size);
}
static int scripted_get(int fd, int level, int option, void *value, socklen_t *size) {
    if (option_error) { errno = option_error; return -1; }
    if (option_width >= 0) {
        /* A provider can return a short boolean. Leave unrelated bytes
           nonzero so a disabled flag tests the reported width too. */
        memset(value, 0xff, *size);
        if (option_width && (socklen_t)option_width <= *size) {
            memset(value, 0, (size_t)option_width);
            ((unsigned char *)value)[option_width - 1] = (unsigned char)option_flag;
        }
        *size = (socklen_t)option_width;
        return 0;
    }
    return getsockopt(fd, level, option, value, size);
}
#define setsockopt scripted_set
#define getsockopt scripted_get
#define send scripted_send
#define accept4 scripted_accept4
#define epoll_ctl scripted_epoll_ctl
#include "c_server_runtime.h"
#undef setsockopt
#undef getsockopt
#undef send
#undef accept4
#undef epoll_ctl

#define CHECK(...) do { if (!(__VA_ARGS__)) { printf("line %d: %s\n", __LINE__, #__VA_ARGS__); return 1; } } while (0)
enum { INCOMING = 1, STOPPING = 2 };
static struct sockaddr_in here;
static uni_u64 table[8 + 3 * 4 + 512], copy[8 + 3 * 4 + 512];
static const uni_u64 words = sizeof table / sizeof *table;
static uni_i64 ask(int operation, uni_u64 name, uni_i64 value) { return uni_net_serve(operation, table, words, name, value); }

/* Compare the runtime with the kernel in both directions. An implementation
   that merely caches its most recent request must fail the second read. */
static int peer_options(uni_u64 peer) {
    int fd = uni_serve_fd(uni_serve_find(table, peer));
    unsigned char untouched = 37;
    for (int i = 0; i < 2; ++i) {
        int level = i ? SOL_SOCKET : IPPROTO_TCP;
        int option = i ? SO_KEEPALIVE : TCP_NODELAY;
        int set = 10 + i, get = 2 + i;
        int value = 0;
        socklen_t size = sizeof value;
        CHECK(ask(set, peer, 1) == 0);
        CHECK(!getsockopt(fd, level, option, &value, &size) && value);
        CHECK(uni_net_serve_read(get, table, words, peer, &untouched, 1) == 1);
        value = 0;
        CHECK(!setsockopt(fd, level, option, &value, sizeof value));
        CHECK(uni_net_serve_read(get, table, words, peer, &untouched, 1) == 0);
        CHECK(ask(set, peer, -1) == -1 && ask(set, peer, 2) == -1);
        option_error = ENOPROTOOPT;
        CHECK(ask(set, peer, 1) == -6);
        CHECK(uni_net_serve_read(get, table, words, peer, &untouched, 1) == -6);
        option_error = EIO;
        CHECK(ask(set, peer, 1) == -1);
        CHECK(uni_net_serve_read(get, table, words, peer, &untouched, 1) == -1);
        option_error = 0;
        for (option_width = 0; option_width <= 5; ++option_width) {
            int valid = option_width == 1 || option_width == 2 || option_width == 4;
            option_flag = 0;
            CHECK(uni_net_serve_read(get, table, words, peer, &untouched, 1) == (valid ? 0 : -1));
            option_flag = 128;
            CHECK(uni_net_serve_read(get, table, words, peer, &untouched, 1) == (valid ? 1 : -1));
        }
        option_width = -1;
        CHECK(untouched == 37);
    }
    return 0;
}

static int client(void) {
    int made = socket(AF_INET, SOCK_STREAM, 0);
    return connect(made, (struct sockaddr *)&here, sizeof here) ? -1 : made;
}
/* What a wait of up to ten seconds gives: the number of peers, and the bits above it. */
static int waited(int *more) {
    uni_i64 found = ask(4, 8, 10000);
    *more = (int)(found >> 32);
    return found < 0 ? -1 : (int)(found & 0xffffffff);
}
static uni_i64 accepted(void) {
    int more;
    return waited(&more) < 0 || !(more & INCOMING) ? -9 : ask(5, 0, 0);
}
/* The next client, though the door may rest first. */
static uni_i64 taken(void) {
    for (int turn = 0; turn < 9; ++turn)
        if (ask(4, 8, 60000) >> 32 & INCOMING) return ask(5, 0, 0);
    return -9;
}
static uni_u64 listed(int at, int field) { return table[words - 512 + 2 * at + field]; }
static int granted(int socket, const char *rest) {
    char text[256];
    uni_serve_stage = 0;
    snprintf(text, sizeof text, "2,%d,%s", socket, rest);
    uni_serve_grant(text);
    return uni_serve_stage;
}

/* One address may have two places of three. The places are filled by hand: this machine
   has no second IPv6 network to come from. */
static int one_address(void) {
    static const unsigned char here6[16] = {0x20, 1, 0xd, 0xb8, 0, 1, 0, 2, 9}, near6[16] = {0x20, 1, 0xd, 0xb8, 0, 1, 0, 2, 0, 0, 0, 0, 0, 0, 0, 1},
        far6[16] = {0x20, 1, 0xd, 0xb8, 0, 1, 0, 3, 9}, here4[4] = {10, 0, 0, 1}, near4[4] = {10, 0, 0, 2};
    uni_u64 filled[8 + 3 * 4] = {0}, live = (uni_u64)uni_serve_live << 32;
    unsigned width = uni_listen_width, places = uni_serve_places;
    uni_serve_places = 3;
    uni_serve_each = 2;
    uni_listen_width = 16;
    memcpy(filled + 8 + 2, here6, 16);
    memcpy(filled + 12 + 2, near6, 16);
    memcpy(filled + 16 + 2, far6, 16);
    filled[8 + 1] = filled[12 + 1] = filled[16 + 1] = live;
    CHECK(uni_serve_crowded(filled, here6) && uni_serve_crowded(filled, near6) && !uni_serve_crowded(filled, far6));
    /* A place without a client counts for nobody, though the address is still in it. */
    filled[12 + 1] = 0;
    CHECK(!uni_serve_crowded(filled, here6));
    uni_listen_width = 4;
    memset(filled, 0, sizeof filled);
    memcpy(filled + 8 + 2, here4, 4);
    memcpy(filled + 12 + 2, here4, 4);
    filled[8 + 1] = filled[12 + 1] = filled[16 + 1] = live;
    CHECK(uni_serve_crowded(filled, here4) && !uni_serve_crowded(filled, near4));
    uni_serve_each = 3;
    CHECK(!uni_serve_crowded(filled, here4));
    uni_listen_width = width;
    uni_serve_places = places;
    return 0;
}

static int listening(void) {
    socklen_t size = sizeof here;
    int on = 1, door = socket(AF_INET, SOCK_STREAM, 0);
    here.sin_family = AF_INET;
    here.sin_port = 0;
    here.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (door < 0 || setsockopt(door, SOL_SOCKET, SO_REUSEADDR, &on, sizeof on)
        || bind(door, (struct sockaddr *)&here, sizeof here) || listen(door, 16)
        || getsockname(door, (struct sockaddr *)&here, &size)) return -1;
    return door;
}

/* The public Peer decoder uses the low 14 bits and a group of 16384 above
   the tag. A turn must change neither part, even for the last legal name. */
static int wide_names(void) {
    const uni_u64 step = 1ULL << 22, last_turn = (1ULL << 63) - step;
    uni_serve_places = 10000;
    CHECK(uni_serve_first(9999) == 9999 && uni_serve_step() == 65536);
    uni_serve_places = 10001;
    CHECK(uni_serve_first(0) == 16384 && uni_serve_step() == step);
    uni_serve_places = uni_serve_most;
    for (uni_u64 place = 0; place < uni_serve_places; ++place) {
        uni_u64 name = uni_serve_first(place);
        CHECK(name == (place / 16384) * 65536 + 16384 + place % 16384);
        CHECK(uni_serve_place(name) == place && uni_serve_place(name + step) == place);
        CHECK(name + last_turn <= INT64_MAX && uni_serve_place(name + last_turn) == place);
    }

    /* Leave only the last three places on the free list. This crosses both
       old queue markers and the 16-bit boundary with just three sockets. */
    int door = listening();
    char grant[128];
    CHECK(door >= 0);
    snprintf(grant, sizeof grant, "1000000,1000000,%d,127.0.0.1,127.0.0.0/8", ntohs(here.sin_port));
    CHECK(granted(door, grant) == 1 && uni_serve_places == 1000000);
    snprintf(grant, sizeof grant, "65537,65537,%d,127.0.0.1,127.0.0.0/8", ntohs(here.sin_port));
    CHECK(granted(door, grant) == 1 && uni_serve_places == 65537);
    uni_u64 len = uni_serve_words(), *wide = calloc(len, sizeof *wide);
    CHECK(wide && uni_net_serve(2, wide, len, 0, 0) == 0);
    wide[uni_serve_free] = 65534;
    /* Start the last peer far enough into its turns to catch 32-bit queue truncation. */
    const uni_u64 first = uni_serve_first(65536), old = first + (1ULL << 48), next = old + step;
    wide[uni_serve_head + 65536 * uni_serve_line + uni_serve_name] = old;
    int clients[3];
    for (unsigned i = 0; i < 3; ++i) {
        clients[i] = client();
        CHECK(clients[i] >= 0 && uni_net_serve(4, wide, len, 8, 10000) == (1LL << 32));
        CHECK(uni_net_serve(5, wide, len, 0, 0) == (uni_i64)(i == 2 ? old : uni_serve_first(65534 + i)));
    }
    CHECK(uni_net_serve(5, wide, len, 0, 0) == -3);
    CHECK(uni_net_serve(8, wide, len, old, 0) == 0);
    close(clients[2]);
    clients[2] = client();
    CHECK(clients[2] >= 0 && uni_net_serve(5, wide, len, 0, 0) == (uni_i64)next);

    /* A delayed event from the previous turn must not report the new peer.
       A real event must still deliver its complete name and its own byte. */
    int stray[2];
    unsigned char data[16] = {0};
    CHECK(!pipe(stray) && write(stray[1], "s", 1) == 1);
    CHECK(!uni_serve_watch(wide, EPOLL_CTL_ADD, stray[0], EPOLLIN, old));
    CHECK(uni_net_serve(9, wide, len, next, 1) == 0 && uni_net_serve(4, wide, len, 8, 0) == 0);
    close(stray[0]);
    close(stray[1]);
    CHECK(write(clients[2], "n", 1) == 1 && uni_net_serve(4, wide, len, 8, 10000) == 1);
    CHECK(wide[len - 2 * uni_serve_list] == next && wide[len - 2 * uni_serve_list + 1] == uni_serve_reads);
    const uni_u64 invalid[] = {65534, 65535, 65536, first, first + step, old, old + 65536, next + step, next | (1ULL << 63)};
    for (unsigned i = 0; i < sizeof invalid / sizeof *invalid; ++i) {
        for (int op = 7; op <= 9; ++op) CHECK(uni_net_serve(op, wide, len, invalid[i], 3) == -3);
        CHECK(uni_net_serve_read(0, wide, len, invalid[i], data, 1) == -3);
        CHECK(uni_net_serve_read(1, wide, len, invalid[i], data, 16) == -3);
        CHECK(uni_net_serve_write(wide, len, invalid[i], data, 1) == -3);
    }
    CHECK(uni_net_serve_read(0, wide, len, next, data, 1) == 1 && data[0] == 'n');
    /* A blocked retry must return to the loop without losing the peer.
       Switch from read to write only, then disable the writable filter. */
    send_errors = 2;
    CHECK(uni_net_serve_write(wide, len, next, data, 1) == -2 && !send_errors);
    CHECK(uni_net_serve(9, wide, len, next, uni_serve_writes) == 0);
    CHECK(uni_net_serve(4, wide, len, 1, 10000) == 1);
    CHECK(wide[len - 2 * uni_serve_list] == next && wide[len - 2 * uni_serve_list + 1] == uni_serve_writes);
    CHECK(uni_net_serve_write(wide, len, next, data, 1) == 1 && read(clients[2], data, 1) == 1 && data[0] == 'n');
    CHECK(uni_net_serve(9, wide, len, next, uni_serve_reads) == 0);
    CHECK(uni_net_serve(4, wide, len, 1, 0) == 0);

    /* The highest turn retires this place instead of wrapping to its first peer. */
    uni_u64 *line = uni_serve_find(wide, next);
    CHECK(line);
    line[uni_serve_name] = first + last_turn;
    CHECK(uni_net_serve(8, wide, len, first + last_turn, 0) == 0);
    CHECK(uni_net_serve(8, wide, len, first + last_turn, 0) == -3 && uni_net_serve(5, wide, len, 0, 0) == -3);
    CHECK(uni_net_serve(6, wide, len, 0, 0) == 0);
    for (int i = 0; i < 3; ++i) close(clients[i]);
    free(wide);
    return 0;
}

static int checks(void) {
    int more, door = listening();
    unsigned char bytes[16] = {0};
    char grant[128], much[128];
    CHECK(door >= 0);
    snprintf(much, sizeof much, "%d,1,%d,127.0.0.1,127.0.0.0/8", uni_serve_most + 1, ntohs(here.sin_port));
    CHECK(!granted(door, much));
    snprintf(much, sizeof much, "0,1,%d,127.0.0.1,127.0.0.0/8", ntohs(here.sin_port));
    CHECK(!granted(door, much) && uni_net_serve(0, table, 1, 0, 0) == -1 && ask(2, 0, 0) == -1);
    snprintf(grant, sizeof grant, "3,3,%d,127.0.0.1,127.0.0.0/8", ntohs(here.sin_port));
    /* What the signals did before comes back at the end. */
    signal(SIGTERM, SIG_DFL);
    signal(SIGINT, SIG_IGN);
    CHECK(granted(door, grant) == 1 && ask(0, 0, 0) == 3 && ask(1, 0, 0) == (uni_i64)words);

    /* Nothing works before the table is open, a table of another size is none, and it opens once. */
    CHECK(ask(5, 0, 0) == -1 && ask(4, 1, 0) == -1 && ask(6, 0, 0) == -1);
    /* Nor does it open when the bell, or the door, cannot be watched. */
    for (watches_passing = 0; watches_passing < 2;) {
        int passing = watches_passing;
        watches_failing = 1;
        CHECK(ask(2, 0, 0) == -1 && !watches_failing && ask(5, 0, 0) == -1);
        watches_passing = passing + 1;
    }
    watches_passing = 0;
    CHECK(uni_net_serve(2, table, words - 1, 0, 0) == -1 && ask(2, 0, 0) == 0 && ask(2, 0, 0) == -1 && ask(0, 0, 0) == -1 && ask(3, 0, 0) == -1);
    CHECK(ask(5, 0, 0) == -2 && ask(4, 8, 0) == 0);

    int first = client(), second = client(), third = client(), fourth = client();
    uni_i64 a = accepted(), b = accepted();
    CHECK(fourth >= 0 && a >= 0 && b >= 0 && a != b);

    /* A copy of the table and a part of it reach no socket. */
    memcpy(copy, table, sizeof table);
    CHECK(uni_net_serve(8, copy, words, (uni_u64)a, 0) == -1 && uni_net_serve_write(copy, words, (uni_u64)a, bytes, 1) == -1);
    CHECK(uni_net_serve(8, table, words - 1, (uni_u64)a, 0) == -1 && uni_net_serve_read(0, table + 1, words - 1, (uni_u64)a, bytes, 1) == -1);
    /* Nor does a name of a free place, of no place, or with another turn. */
    const uni_u64 forged[] = {2, 3, 65534, 65535, (uni_u64)a + 65536, (uni_u64)b + (1ULL << 40), ~0ULL};
    for (unsigned i = 0; i < sizeof forged / sizeof *forged; ++i) {
        for (int operation = 7; operation < 12; ++operation) CHECK(ask(operation, forged[i], 1) == -3);
        for (int op = 2; op <= 3; ++op) CHECK(uni_net_serve_read(op, table, words, forged[i], bytes, 1) == -3);
        CHECK(uni_net_serve_read(0, table, words, forged[i], bytes, 16) == -3 && uni_net_serve_read(1, table, words, forged[i], bytes, 16) == -3);
        CHECK(uni_net_serve_write(table, words, forged[i], bytes, 1) == -3);
    }
    CHECK(!peer_options((uni_u64)a));
    CHECK(ask(12, (uni_u64)a, 0) == -1 && ask(-1, (uni_u64)a, 0) == -1);
    CHECK(uni_net_serve_read(1, table, words, (uni_u64)a, bytes, 16) == 4 && !memcmp(bytes, "\177\0\0\1", 4));
    CHECK(uni_net_serve_read(1, table, words, (uni_u64)a, bytes, 15) == -1);

    /* A closed place comes back with another name, and the old one stays without effect. */
    CHECK(ask(8, (uni_u64)a, 0) == 0 && ask(8, (uni_u64)a, 0) == -3);
    uni_i64 c = accepted();
    CHECK((c & 65535) == (a & 65535) && c != a && ask(8, (uni_u64)a, 0) == -3 && uni_net_serve_write(table, words, (uni_u64)c, bytes, 1) == 1);

    /* An event of the queue whose place has another client by now is left out. */
    int stray[2];
    CHECK(!pipe(stray) && write(stray[1], "x", 1) == 1);
    CHECK(!uni_serve_watch(table, EPOLL_CTL_ADD, stray[0], EPOLLIN, (uni_u64)a) && ask(7, (uni_u64)c, 0) == 0);
    for (int i = 0; i < 3; ++i) CHECK((ask(4, 8, 0) & 0xffffffff) == 0);
    CHECK(!uni_serve_watch(table, EPOLL_CTL_DEL, stray[0], 0, 0));

    /* A full table does not watch the door; a drop opens it again. */
    uni_i64 d = accepted();
    CHECK(d >= 0 && ask(5, 0, 0) == -3 && !(table[uni_serve_state] & uni_serve_watched));
    int fifth = client();
    CHECK(fifth >= 0 && ask(4, 8, 0) == 0);
    /* That may fail; the client gets in all the same. */
    watches_failing = 1;
    CHECK(ask(8, (uni_u64)d, 0) == 0 && !watches_failing && ask(4, 8, 0) == 0 && (d = taken()) >= 0);

    /* The turns of a place are used up: it is retired, and no name comes back. */
    uni_u64 *line = table + 8 + 4 * (d & 65535);
    d = (uni_i64)((d & 65535) | ((1ULL << 47) - 1) << 16);
    line[0] = (uni_u64)d;
    CHECK(d > 0 && uni_net_serve_write(table, words, (uni_u64)d, bytes, 1) == 1 && ask(8, (uni_u64)d, 0) == 0);
    CHECK(ask(8, (uni_u64)d, 0) == -3 && ask(5, 0, 0) == -3);

    /* No watch left for a peer: it is reported at once, and its transfers fail. */
    watches_failing = 1;
    CHECK(ask(9, (uni_u64)c, 1) == 0 && !watches_failing && waited(&more) == 1);
    CHECK(listed(0, 0) == (uni_u64)c && listed(0, 1) == 3 && ask(9, (uni_u64)c, 2) == 0 && waited(&more) == 1);
    CHECK(uni_net_serve_read(0, table, words, (uni_u64)c, bytes, 1) == -1 && ask(8, (uni_u64)c, 0) == 0 && ask(4, 8, 0) == 0);

    /* Errors of one client are not the door's. Without a descriptor the door rests for a while. */
    const int lost[] = {EINTR, ECONNABORTED, ENETDOWN, EPROTO, EHOSTUNREACH, EPERM};
    for (unsigned i = 0; i < sizeof lost / sizeof *lost; ++i) errors[errors_left++] = lost[i];
    int sixth = client();
    uni_i64 e = accepted();
    CHECK(sixth >= 0 && e >= 0 && !errors_left && ask(8, (uni_u64)e, 0) == 0);
    const int none[] = {EMFILE, ENFILE, ENOBUFS, ENOMEM};
    int seventh = client();
    CHECK(seventh >= 0);
    for (unsigned i = 0; i < sizeof none / sizeof *none; ++i) {
        errors[errors_left++] = none[i];
        CHECK(taken() == -3);
        /* Asking does not put the end of the pause off, and a wait finds the client without a drop. */
        uni_u64 end = table[uni_serve_again];
        for (int turn = 0; turn < 9; ++turn) CHECK(ask(5, 0, 0) == -3 && table[uni_serve_again] == end);
        errors[errors_left++] = none[i];
        CHECK(taken() == -3 && !errors_left);
    }
    errors[errors_left++] = EINVAL;
    CHECK(taken() == -1);
    /* The door cannot be watched when the pause is over: another pause. */
    watches_failing = 1;
    CHECK((e = taken()) >= 0 && !watches_failing);

    /* A signal ends a wait and closes the door for good; those who are here stay. One that
       came before the wait keeps it from sleeping: a minute here, if it did. */
    struct timespec before, later;
    CHECK(!raise(SIGTERM) && ask(5, 0, 0) == -4 && !clock_gettime(CLOCK_MONOTONIC, &before));
    CHECK(ask(4, 8, 60000) >> 32 == STOPPING && uni_listen_door == -1 && !clock_gettime(CLOCK_MONOTONIC, &later) && later.tv_sec - before.tv_sec < 30);
    CHECK(!raise(SIGINT) && ask(4, 8, 0) >> 32 == STOPPING && ask(5, 0, 0) == -4);
    int eighth = client();
    CHECK(eighth < 0 && uni_net_serve_write(table, words, (uni_u64)e, bytes, 1) == 1);

    CHECK(ask(6, 0, 0) == 0 && ask(6, 0, 0) == -1 && ask(8, (uni_u64)e, 0) == -1 && uni_net_serve_write(table, words, (uni_u64)e, bytes, 1) == -1);
    if (one_address()) return 1;
    struct sigaction after;
    CHECK(!sigaction(SIGTERM, 0, &after) && after.sa_handler == SIG_DFL && !sigaction(SIGINT, 0, &after) && after.sa_handler == SIG_IGN);
    /* Every socket of the server is closed: the clients see the end. */
    int peers[] = {first, second, third, fourth, fifth, sixth, seventh};
    for (unsigned i = 0; i < sizeof peers / sizeof *peers; ++i) {
        char data[64];
        ssize_t got;
        while ((got = recv(peers[i], data, sizeof data, 0)) > 0) {}
        CHECK(got == 0 || errno == ECONNRESET);
        close(peers[i]);
    }
    close(stray[0]);
    close(stray[1]);
    return 0;
}

#ifdef UNI_SERVE_INDEXED_QUOTA
static int indexed_counts(void) {
    uni_serve_places = 1000000;
    uni_serve_each = 1;
    CHECK(uni_serve_words() * sizeof(uni_u64) == 56004160);
    uni_serve_each = uni_serve_places;
    CHECK(!uni_serve_buckets() && uni_serve_words() * sizeof(uni_u64) == 32004160);

    /* A cluster crossing the last bucket, removal at the front and in
       the middle, and a complete IPv6 /64 key including zero. */
    uni_serve_places = 7;
    uni_serve_each = 1;
    uni_listen_width = 16;
    uni_u64 *data = calloc(uni_serve_words(), sizeof *data);
    CHECK(data && uni_serve_buckets() == 11);
    uni_u64 keys[7][2] = {{0}};
    unsigned found = 0;
    for (uni_u64 k = 1; k < 10000 && found < 7; ++k)
        if (uni_serve_home(k, 11) == 10) keys[found++][0] = k;
    CHECK(found == 7);
    for (unsigned i = 0; i < 7; ++i) CHECK(uni_serve_claim(data, keys[i]));
    for (unsigned i = 0; i < 7; ++i) {
        unsigned remove = i * 3 % 7;
        uni_serve_release(data, keys[remove][0]);
        for (unsigned j = 0; j < 7; ++j) {
            keys[j][1] += 1;
            if (j != remove) CHECK(!uni_serve_claim(data, keys[j]));
        }
        CHECK(uni_serve_claim(data, keys[remove]));
    }
    for (unsigned i = 0; i < 7; ++i) uni_serve_release(data, keys[i][0]);
    uni_u64 zero[2] = {0, 7};
    CHECK(uni_serve_claim(data, zero));
    zero[1] = 8;
    CHECK(!uni_serve_claim(data, zero));
    uni_serve_release(data, 0);

    /* Reuse the same places for mixed home buckets. Compare every claim
       with the ordinary scan, including refusals and deleted entries. */
    uni_serve_each = 2;
    for (unsigned turn = 0; turn < 512; ++turn) {
        uni_u64 *line = data + uni_serve_head + (turn % 7) * uni_serve_line;
        if (uni_serve_flags(line) & uni_serve_live) {
            uni_serve_release(data, line[uni_serve_peer]);
            line[uni_serve_socket] = 0;
        }
        uni_u64 address[] = {(turn / 3 + turn / 13) % 11, turn};
        int allowed = !uni_serve_crowded(data, address);
        CHECK(uni_serve_claim(data, address) == allowed);
        if (allowed) {
            line[uni_serve_socket] = (uni_u64)uni_serve_live << 32;
            memcpy(line + uni_serve_peer, address, sizeof address);
        }
    }
    free(data);
    return 0;
}

static int indexed_accepts(void) {
    int door = listening();
    char grant[128];
    CHECK(door >= 0);
    snprintf(grant, sizeof grant, "4,2,%d,127.0.0.1,127.0.0.1/32", ntohs(here.sin_port));
    CHECK(granted(door, grant) == 1);
    uni_u64 len = uni_serve_words(), *data = calloc(len, sizeof *data);
    CHECK(data && uni_serve_open(data, len) == 0);
    int first = client();
    CHECK(first >= 0);
    errors[errors_left++] = EMFILE;
    CHECK(uni_serve_accept(data) == -3);
    uni_serve_resume(data);
    errors[errors_left++] = EAGAIN;
    CHECK(uni_serve_accept(data) == -2);
    uni_i64 a = uni_serve_accept(data);
    int second = client();
    CHECK(a >= 0 && second >= 0 && uni_serve_accept(data) >= 0);
    unsigned long refused = uni_listen_refused;
    int third = client();
    CHECK(third >= 0 && uni_serve_accept(data) == -2 && uni_listen_refused == refused + 1);

    /* Four places need six key/count buckets before the ready list.
       Waiting for a real peer must leave the entire index untouched. */
    uni_u64 saved[12], *bins = data + uni_serve_head + 4 * uni_serve_line;
    uni_u64 *ready = data + len - 2 * uni_serve_list;
    CHECK(ready == bins + 12);
    memcpy(saved, bins, sizeof saved);
    ready[0] = ready[1] = ~0ULL;
    CHECK(uni_net_serve(9, data, len, (uni_u64)a, uni_serve_reads) == 0);
    CHECK(write(first, "q", 1) == 1 && uni_net_serve(4, data, len, 8, 10000) == 1);
    CHECK(ready[0] == (uni_u64)a && ready[1] == uni_serve_reads);
    CHECK(!memcmp(saved, bins, sizeof saved));
    unsigned char byte = 0;
    CHECK(uni_net_serve_read(0, data, len, (uni_u64)a, &byte, 1) == 1 && byte == 'q');
    CHECK(uni_net_serve(8, data, len, (uni_u64)a, 0) == 0);
    int fourth = client();
    uni_i64 replacement = uni_serve_accept(data);
    CHECK(fourth >= 0 && replacement >= 0 && replacement != a);
    CHECK(uni_net_serve(8, data, len, (uni_u64)a, 0) == -3);
    int fifth = client();
    CHECK(fifth >= 0 && uni_serve_accept(data) == -2 && uni_listen_refused == refused + 2);
    uni_serve_close(data);
    close(first);
    close(second);
    close(third);
    close(fourth);
    close(fifth);
    free(data);
    return 0;
}
#endif

int main(void) {
#ifdef UNI_SERVE_INDEXED_QUOTA
    if (indexed_counts() || indexed_accepts()) return 1;
#endif
    int failed = wide_names() || checks();
    printf("%s\n", failed ? "failed" : "all held");
    return failed;
}
