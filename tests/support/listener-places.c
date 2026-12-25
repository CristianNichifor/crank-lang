/* The places of a listener and the check of its socket, asked directly
   (runtime/c/c_listener_runtime.h): core/listener.crk never makes most of these
   calls, so no Crank program can show what they give. This file opens the
   sockets that the launcher would. The first failed line is the exit status. */
#define _DEFAULT_SOURCE 1
#include <errno.h>
#include <stdint.h>
#include <netinet/in.h>
#include <stdio.h>
#include <sys/socket.h>
typedef uint64_t uni_u64;
#define UNI_RUNTIME_STORAGE static __attribute__((unused))
#define UNI_RUNTIME_INIT(...) __VA_ARGS__

/* Errors that accept reports next, whether the system knows SO_ACCEPTCONN (Darwin may
   not), what getpeername fails with, and whether an IPv6 socket takes IPv4 as well. -DWITHOUT_SO_PROTOCOL: as on macOS and Windows. */
static int errors[32], errors_left = 0, listening_known = 1, no_peer = 0, takes_ipv4 = 0;
static int scripted_accept(int door, struct sockaddr *peer, socklen_t *size) {
    if (errors_left) { errno = errors[--errors_left]; return -1; }
    return accept(door, peer, size);
}
static int scripted_getsockopt(int socket, int level, int name, void *value, socklen_t *size) {
    if (level == SOL_SOCKET && name == SO_ACCEPTCONN && !listening_known) { errno = ENOPROTOOPT; return -1; }
    int failed = getsockopt(socket, level, name, value, size);
    if (level == IPPROTO_IPV6 && name == IPV6_V6ONLY && takes_ipv4) *(int *)value = 0;
    return failed;
}
static int scripted_getpeername(int socket, struct sockaddr *peer, socklen_t *size) {
    if (no_peer) { errno = no_peer; return -1; }
    return getpeername(socket, peer, size);
}
#ifdef WITHOUT_SO_PROTOCOL
#undef SO_PROTOCOL
#endif
#define getpeername scripted_getpeername
#define accept scripted_accept
#define getsockopt scripted_getsockopt
#include "c_listener_runtime.h"
#undef getpeername
#undef accept
#undef getsockopt

#define CHECK(...) do { if (!(__VA_ARGS__)) { printf("line %d: %s\n", __LINE__, #__VA_ARGS__); return 1; } } while (0)

static struct sockaddr_in here;

static int opened(int kind, int protocol, int listening) {
    socklen_t size = sizeof here;
    int made = socket(AF_INET, kind, protocol);
    memset(&here, 0, sizeof here);
    here.sin_family = AF_INET;
    here.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (made < 0 || bind(made, (struct sockaddr *)&here, sizeof here) || (listening && listen(made, 16))) return -1;
    return getsockname(made, (struct sockaddr *)&here, &size) ? -1 : made;
}

static int client(void) {
    int made = socket(AF_INET, SOCK_STREAM, 0);
    return connect(made, (struct sockaddr *)&here, sizeof here) ? -1 : made;
}

/* Accept a client that has connected: the last step of its handshake may still be on its way. */
static int accepted(void) {
    struct pollfd door = {uni_listen_door, POLLIN, 0};
    return poll(&door, 1, 10000) == 1 ? uni_net_listen(1) : -9;
}

/* The state after this grant: 1 when it was taken. */
static int granted(int socket, const char *places, const char *rest) {
    char text[256];
    uni_listen_state = 0;
    uni_listen_places = 0;
    snprintf(text, sizeof text, "1,%d,%s,%d,127.0.0.1,127.0.0.0/8%s", socket, places, ntohs(here.sin_port), rest);
    uni_listen_grant(text);
    return uni_listen_state;
}

static int checks(void) {
    const unsigned char local[4] = {127, 0, 0, 1};
    int door = opened(SOCK_STREAM, 0, 1);
    CHECK(door >= 0);
    /* The table has eight places: a larger number would write behind it. */
    CHECK(!granted(door, "0", "") && !granted(door, "9", "") && !granted(door, "99", "") && !uni_listen_places);
    CHECK(!granted(door, "2", "x") && !granted(door, "2", ";") && !granted(door, "2", " ") && !uni_listen_ranges);
    for (listening_known = 0; listening_known < 2; ++listening_known) {
        CHECK(uni_listen_checked(door, 4, local, ntohs(here.sin_port)));
        int datagrams = opened(SOCK_DGRAM, 0, 0);
        CHECK(datagrams >= 0 && !uni_listen_checked(datagrams, 4, local, ntohs(here.sin_port)));
        close(datagrams);
        int gone = close(door);
        door = opened(SOCK_STREAM, 0, 1);
        CHECK(!gone && door >= 0);
        int peer = client(), served = accept(door, 0, 0);
        CHECK(peer >= 0 && served >= 0 && !uni_listen_checked(served, 4, local, ntohs(here.sin_port)));
        close(peer);
        close(served);
#if defined(__linux__) && defined(IPPROTO_MPTCP) && defined(SO_PROTOCOL)
        /* A stream, listening on the address, but not TCP. The system may not have it. */
        int other = opened(SOCK_STREAM, IPPROTO_MPTCP, 1), kind = 0;
        socklen_t size = sizeof kind;
        if (other >= 0 && !getsockopt(other, SOL_SOCKET, SO_PROTOCOL, &kind, &size) && kind == IPPROTO_MPTCP) {
            printf("MPTCP asked\n");
            CHECK(!uni_listen_checked(other, 4, local, ntohs(here.sin_port)));
        }
        if (other >= 0) close(other);
#endif
        close(door);
        door = opened(SOCK_STREAM, 0, 1);
    }
    struct sockaddr_in6 six;
    socklen_t size = sizeof six;
    int on = 1, wide = socket(AF_INET6, SOCK_STREAM, 0);
    memset(&six, 0, sizeof six);
    six.sin6_family = AF_INET6;
    six.sin6_addr = in6addr_loopback;
    if (wide >= 0 && !setsockopt(wide, IPPROTO_IPV6, IPV6_V6ONLY, &on, sizeof on) && !bind(wide, (struct sockaddr *)&six, sizeof six)) {
        CHECK(!listen(wide, 1) && !getsockname(wide, (struct sockaddr *)&six, &size));
        CHECK(uni_listen_checked(wide, 16, (unsigned char *)&six.sin6_addr, ntohs(six.sin6_port)));
        takes_ipv4 = 1;
        CHECK(!uni_listen_checked(wide, 16, (unsigned char *)&six.sin6_addr, ntohs(six.sin6_port)));
        takes_ipv4 = 0;
    }
    if (wide >= 0) close(wide);
    /* Neither listening nor without a peer for certain: refused. */
    listening_known = 0;
    no_peer = EINVAL;
    CHECK(!uni_listen_checked(door, 4, local, ntohs(here.sin_port)));
    no_peer = 0;
    listening_known = 1;
    close(door);
    return 0;
}

static int places(void) {
    int door = opened(SOCK_STREAM, 0, 1), peers[3];
    unsigned char byte = 'x';
    CHECK(granted(door, "2", "") == 1);
    /* Nothing is accepted before the grant is taken, and it is taken once. */
    CHECK(uni_net_listen(1) == -1 && uni_net_listen(2) == -1 && uni_net_grant_wait(65536, 0) == -1);
    CHECK(uni_net_listen(0) == 2 && uni_net_listen(0) == -1);
    CHECK(uni_net_listen(1) == -2 && uni_net_grant_claim(0) == -1 && uni_net_grant_close(0) == -1);
    for (int i = 0; i < 3; ++i) CHECK((peers[i] = client()) >= 0);
    CHECK(accepted() == 0);
    /* One token for a place, and none for a place out of the table. */
    CHECK(uni_net_grant_claim(0) == 0 && uni_net_grant_claim(0) == -1);
    CHECK(uni_net_grant_claim(-1) == -1 && uni_net_grant_claim(2) == -1 && uni_net_grant_claim(8) == -1);
    CHECK(accepted() == 1 && uni_net_listen(1) == -3 && uni_net_grant_claim(1) == 1);
    /* Only a kept place gives its token again. */
    CHECK(uni_net_listen(16) == -1 && uni_net_listen(3) == 0 && uni_net_grant_close(0) == 0 && uni_net_listen(4) == 0);
    CHECK(uni_net_grant_claim(0) == -1 && uni_net_grant_write(0, &byte, 1) == 1);
    CHECK(uni_net_listen(16) == 0 && uni_net_listen(16) == -1 && uni_net_grant_claim(0) == 0 && uni_net_grant_claim(0) == -1);
    CHECK(uni_net_listen(15) == -1 && uni_net_listen(18) == -1 && uni_net_listen(2147483647) == -1 && uni_net_listen(-1) == -1);
    /* A keep that got no token names no place, and does not stay armed for the next close. */
    CHECK(uni_net_listen(3) == 0 && uni_net_grant_close(5) == -1 && uni_net_listen(4) == -1);
    CHECK(uni_net_grant_close(0) == 0 && uni_net_grant_close(0) == -1 && uni_net_listen(4) == -1);
    /* The system refuses the close: the place is free all the same and nothing is closed twice. */
    CHECK(close(uni_listen_lines[1]) == 0 && uni_net_grant_close(1) == -1 && uni_net_grant_close(1) == -1);
    CHECK(accepted() == 0 && uni_net_grant_claim(0) == 0 && uni_net_grant_close(0) == 0);
    /* A place without a token yet is closed, not kept. */
    int early = client();
    CHECK(early >= 0 && accepted() == 0 && uni_net_listen(3) == 0 && uni_net_grant_close(0) == 0 && uni_net_listen(4) == -1);
    CHECK(uni_net_grant_close(0) == -1);
    close(early);
    /* An error of one client is no error of the listener; one of the system is. */
    const int lost[] = {EINTR, ECONNABORTED, ENETDOWN, EPROTO, ENOPROTOOPT, EHOSTDOWN, EHOSTUNREACH, EOPNOTSUPP, ENETUNREACH};
    for (unsigned i = 0; i < sizeof lost / sizeof *lost; ++i) errors[errors_left++] = lost[i];
    int late = client();
    CHECK(late >= 0 && accepted() == 0 && !errors_left && uni_net_grant_close(0) == 0);
    while (errors_left < 32) errors[errors_left++] = ECONNABORTED;
    CHECK(uni_net_listen(1) == -2 && errors_left == 16);
    errors_left = 1;
    errors[0] = EMFILE;
    CHECK(uni_net_listen(1) == -1 && uni_net_listen(1) == -2);
    /* A wait for a place without a connection is refused, not left out. */
    CHECK(uni_net_grant_wait(1, 0) == -1 && uni_net_grant_wait(256, 0) == -1 && uni_net_grant_wait(131072, 0) == -1);
    CHECK(uni_net_grant_wait(65536, 0) == 0 && uni_net_grant_wait(0, 0) == 0 && uni_net_grant_wait(65536, -1) == -1);
    CHECK(uni_net_listen(2) == 0 && uni_net_listen(2) == -1 && uni_net_listen(1) == -1 && uni_net_listen(0) == -1);
    CHECK(uni_net_grant_wait(65536, 0) == -1);
    for (int i = 0; i < 3; ++i) close(peers[i]);
    close(late);
    return 0;
}

int main(void) {
    int failed = checks() || places();
    printf("%s\n", failed ? "failed" : "all held");
    return failed;
}
