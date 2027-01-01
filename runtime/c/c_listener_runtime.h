/* The listener of core:listener (docs/design/listener-design.md, slices L1 and L2).
   The launcher binds and listens; this file only accepts. It names no call
   that binds, listens or connects, and none that opens a socket: WSASocketW
   takes over the one whose record the launcher wrote. The grant is one variable:

       CRANK_LISTEN=1,<socket>,<places>,<port>,<local address>,<range>[,<range>...]

   <socket> is an inherited descriptor (POSIX) or the handle of a pipe that
   carries one WSADuplicateSocketW record (Windows). The variable is read and
   removed before main runs, so os.env and child processes never see it. A
   variable that is missing, repeated, malformed, or that names anything but a
   listening TCP socket on <local address>:<port> grants nothing.

   A place holds one accepted connection. Its number is the handle of a
   net.GrantedConnection, so uni_net_grant_* below serve the transfer calls of
   core:net. A closed place is free for the next client. A place is 1 between
   accept and the claim that makes its token, 2 while a token owns it and 3
   while the table of core:listener keeps it. */
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
#pragma comment(lib, "ws2_32.lib")
typedef SOCKET uni_listen_socket;
#define UNI_LISTEN_NONE INVALID_SOCKET
#define UNI_LISTEN_IN POLLRDNORM
#define UNI_LISTEN_OUT POLLWRNORM
typedef int uni_listen_size;
#else
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>
extern char **environ;
typedef int uni_listen_socket;
#define UNI_LISTEN_NONE (-1)
#define UNI_LISTEN_IN POLLIN
#define UNI_LISTEN_OUT POLLOUT
typedef socklen_t uni_listen_size;
#endif

enum { uni_listen_most = 8, uni_listen_ranges_most = 8 };
/* 0: no grant. 1: granted, not opened. 2: open. 3: closed. */
UNI_RUNTIME_STORAGE int uni_listen_state UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE uni_listen_socket uni_listen_door UNI_RUNTIME_INIT(= UNI_LISTEN_NONE);
UNI_RUNTIME_STORAGE unsigned uni_listen_places UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE uni_listen_socket uni_listen_lines[uni_listen_most] UNI_RUNTIME_INIT(= {
    UNI_LISTEN_NONE, UNI_LISTEN_NONE, UNI_LISTEN_NONE, UNI_LISTEN_NONE,
    UNI_LISTEN_NONE, UNI_LISTEN_NONE, UNI_LISTEN_NONE, UNI_LISTEN_NONE});
UNI_RUNTIME_STORAGE unsigned char uni_listen_held[uni_listen_most] UNI_RUNTIME_INIT(= {0});
/* keep: the next close of a token leaves its connection open and names the place here. */
UNI_RUNTIME_STORAGE int uni_listen_keeping UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE int uni_listen_last UNI_RUNTIME_INIT(= -1);
/* Every range has the family of the listener: 4 or 16 address bytes. */
UNI_RUNTIME_STORAGE unsigned uni_listen_width UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE unsigned uni_listen_ranges UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE unsigned char uni_listen_net[uni_listen_ranges_most][16] UNI_RUNTIME_INIT(= {{0}});
UNI_RUNTIME_STORAGE unsigned char uni_listen_bits[uni_listen_ranges_most] UNI_RUNTIME_INIT(= {0});
/* Peers that were closed because no range holds them. */
UNI_RUNTIME_STORAGE unsigned long uni_listen_refused UNI_RUNTIME_INIT(= 0);

static int uni_listen_shut(uni_listen_socket socket) {
#ifdef _WIN32
    return closesocket(socket);
#else
    return close(socket);
#endif
}

/* Neither a child process nor a blocking call may hold the socket. */
static int uni_listen_private(uni_listen_socket socket) {
#ifdef _WIN32
    unsigned long on = 1;
    if (!SetHandleInformation((HANDLE)socket, HANDLE_FLAG_INHERIT, 0)) return -1;
    return ioctlsocket(socket, FIONBIO, &on) ? -1 : 0;
#else
    int flags = fcntl(socket, F_GETFL);
    if (flags < 0 || fcntl(socket, F_SETFL, flags | O_NONBLOCK) < 0) return -1;
    return fcntl(socket, F_SETFD, FD_CLOEXEC) < 0 ? -1 : 0;
#endif
}

/* The first bits of address are those of net. */
static int uni_listen_within(const unsigned char *address, const unsigned char *net, unsigned bits) {
    unsigned whole = bits / 8, rest = bits % 8;
    for (unsigned i = 0; i < whole; ++i) if (address[i] != net[i]) return 0;
    if (!rest) return 1;
    unsigned char mask = (unsigned char)(0xff << (8 - rest));
    return (address[whole] & mask) == (net[whole] & mask);
}

/* The address bytes of a peer of the listener's own family, or 0. An IPv4
   address inside an IPv6 one (::ffff:a.b.c.d) is never a peer: the listener is
   IPv6 only, and no IPv6 range may stand for IPv4 addresses. */
static const unsigned char *uni_listen_address(const struct sockaddr_storage *peer) {
    if (uni_listen_width == 4 && peer->ss_family == AF_INET)
        return (const unsigned char *)&((const struct sockaddr_in *)peer)->sin_addr;
    if (uni_listen_width == 16 && peer->ss_family == AF_INET6) {
        static const unsigned char mapped[12] = {0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0xff, 0xff};
        const unsigned char *bytes = (const unsigned char *)&((const struct sockaddr_in6 *)peer)->sin6_addr;
        return uni_listen_within(bytes, mapped, 96) ? 0 : bytes;
    }
    return 0;
}

static int uni_listen_allowed(const struct sockaddr_storage *peer) {
    const unsigned char *address = uni_listen_address(peer);
    if (!address) return 0;
    for (unsigned i = 0; i < uni_listen_ranges; ++i)
        if (uni_listen_within(address, uni_listen_net[i], uni_listen_bits[i])) return 1;
    return 0;
}

/* Decimal digits only, at most limit. The text moves past the number. */
static int uni_listen_number(const char **text, unsigned long limit, unsigned long *value) {
    const char *at = *text;
    unsigned long total = 0;
    if (*at < '0' || *at > '9' || (*at == '0' && at[1] >= '0' && at[1] <= '9')) return 0;
    for (; *at >= '0' && *at <= '9'; ++at) {
        unsigned long digit = (unsigned long)(*at - '0');
        if (total > limit / 10 || (total == limit / 10 && digit > limit % 10)) return 0;
        total = total * 10 + digit;
    }
    *text = at;
    *value = total;
    return 1;
}

/* One numeric address up to the stop character. Gives its width, or 0. */
static unsigned uni_listen_parse(const char **text, char stop, unsigned char *into) {
    char word[64];
    unsigned length = 0;
    const char *at = *text;
    while (*at && *at != stop && *at != ',' && length < sizeof word - 1) word[length++] = *at++;
    if (*at != stop || !length) return 0;
    word[length] = 0;
    *text = at;
    unsigned width = 4;
    for (unsigned i = 0; i < length; ++i) if (word[i] == ':') width = 16;
    memset(into, 0, 16);
    return inet_pton(width == 4 ? AF_INET : AF_INET6, word, into) == 1 ? width : 0;
}

/* A listening TCP socket on exactly this address and port, IPv6 only if IPv6. */
static int uni_listen_checked(uni_listen_socket socket, unsigned width, const unsigned char *local, unsigned port) {
    int kind = 0, on = 0;
    uni_listen_size size = sizeof kind;
    if (getsockopt(socket, SOL_SOCKET, SO_TYPE, (void *)&kind, &size) || kind != SOCK_STREAM) return 0;
#if defined(SO_PROTOCOL) && !defined(_WIN32)
    size = sizeof kind;
    if (getsockopt(socket, SOL_SOCKET, SO_PROTOCOL, (void *)&kind, &size) || kind != IPPROTO_TCP) return 0;
#endif
    struct sockaddr_storage name;
    memset(&name, 0, sizeof name);
    size = sizeof name;
    if (getsockname(socket, (struct sockaddr *)&name, &size)) return 0;
    if (width == 4) {
        const struct sockaddr_in *v4 = (const struct sockaddr_in *)&name;
        if (name.ss_family != AF_INET || ntohs(v4->sin_port) != port || memcmp(&v4->sin_addr, local, 4)) return 0;
    } else {
        const struct sockaddr_in6 *v6 = (const struct sockaddr_in6 *)&name;
        if (name.ss_family != AF_INET6 || ntohs(v6->sin6_port) != port || memcmp(&v6->sin6_addr, local, 16)) return 0;
        size = sizeof on;
        if (getsockopt(socket, IPPROTO_IPV6, IPV6_V6ONLY, (void *)&on, &size) || !on) return 0;
    }
    on = 0;
    size = sizeof on;
    if (getsockopt(socket, SOL_SOCKET, SO_ACCEPTCONN, (void *)&on, &size)) {
#ifdef _WIN32
        return 0;
#else
        /* Darwin may refuse the question. A socket without a peer that is
           not listening fails at the first accept and hands out nothing. */
        struct sockaddr_storage other;
        size = sizeof other;
        if (errno != ENOPROTOOPT || !getpeername(socket, (struct sockaddr *)&other, &size) || errno != ENOTCONN) return 0;
        return 1;
#endif
    }
    return on != 0;
}

#ifdef _WIN32
/* Accepted tokens can outlive a closed listener. Keep Winsock available
   until exit. A server owns all its clients and can release it at close. */
static void uni_listen_cleanup(void) {
    WSACleanup();
}
#endif

/* The socket that the variable names, or none. */
static uni_listen_socket uni_listen_inherited(unsigned long number) {
#ifdef _WIN32
    HANDLE pipe = (HANDLE)(uintptr_t)number;
    WSADATA startup;
    WSAPROTOCOL_INFOW info;
    unsigned char *data = (unsigned char *)&info;
    DWORD total = 0;
    uni_listen_socket socket = UNI_LISTEN_NONE;
    while (total < sizeof info) {
        DWORD n;
        if (!ReadFile(pipe, data + total, (DWORD)sizeof info - total, &n, NULL) || !n) break;
        total += n;
    }
    CloseHandle(pipe);
    if (total != sizeof info || info.iSocketType != SOCK_STREAM || info.iProtocol != IPPROTO_TCP) return UNI_LISTEN_NONE;
    if (WSAStartup(MAKEWORD(2, 2), &startup)) return UNI_LISTEN_NONE;
    socket = WSASocketW(FROM_PROTOCOL_INFO, FROM_PROTOCOL_INFO, FROM_PROTOCOL_INFO, &info, 0,
                        WSA_FLAG_OVERLAPPED | WSA_FLAG_NO_HANDLE_INHERIT);
    if (socket == INVALID_SOCKET) uni_listen_cleanup();
    return socket;
#else
    return number >= 3 && number <= 2147483647UL ? (int)number : UNI_LISTEN_NONE;
#endif
}

/* Both launchers use the same endpoint and peer rules. */
static int uni_listen_endpoint(uni_listen_socket socket, const char *text) {
    unsigned long port;
    unsigned char local[16];
    unsigned ranges = 0, width = 0;
    int usable = uni_listen_number(&text, 65535, &port) && *text++ == ',';
    if (usable) usable = (width = uni_listen_parse(&text, ',', local)) != 0;
    while (usable && *text == ',') {
        unsigned long bits;
        ++text;
        usable = ranges < uni_listen_ranges_most && uni_listen_parse(&text, '/', uni_listen_net[ranges]) == width;
        if (usable) usable = *text++ == '/' && uni_listen_number(&text, width * 8, &bits);
        if (usable) uni_listen_bits[ranges++] = (unsigned char)bits;
    }
    if (!usable || *text || !ranges || !uni_listen_checked(socket, width, local, (unsigned)port)) {
        uni_listen_ranges = 0;
        return 0;
    }
    uni_listen_width = width;
    uni_listen_ranges = ranges;
    return 1;
}

static void uni_listen_grant(const char *text) {
    unsigned long version, number, places;
    if (!uni_listen_number(&text, 1, &version) || version != 1 || *text++ != ',') return;
    if (!uni_listen_number(&text, 4294967295UL, &number) || *text++ != ',') return;
    uni_listen_socket socket = uni_listen_inherited(number);
    if (socket == UNI_LISTEN_NONE) return;
    /* Whatever follows, no child process gets this socket. */
    int usable = uni_listen_private(socket) == 0;
    if (usable) usable = uni_listen_number(&text, uni_listen_most, &places) && places >= 1 && *text++ == ',';
    if (usable) usable = uni_listen_endpoint(socket, text);
#ifdef _WIN32
    if (!usable || atexit(uni_listen_cleanup)) {
        uni_listen_shut(socket);
        uni_listen_cleanup();
        return;
    }
#else
    if (!usable) return;
#endif
    uni_listen_door = socket;
    uni_listen_places = (unsigned)places;
    uni_listen_state = 1;
}

#if defined(_WIN32) && defined(_MSC_VER)
/* The environment that wmain received is a copy that the calls below do not change. */
static __attribute__((unused)) void uni_listen_hide(unsigned short **entries, const char *name) {
    /* Windows compares names without case. */
    unsigned short **keep = entries;
    for (unsigned short **entry = entries; entry && *entry; ++entry) {
        unsigned i = 0;
        while (name[i] && ((*entry)[i] >= 'A' && (*entry)[i] <= 'Z' ? (*entry)[i] + 32 : (*entry)[i]) == name[i]) ++i;
        if (name[i]) *keep++ = *entry;
    }
    if (keep) *keep = 0;
}
#endif

/* Called once, first in main: take the grant and remove every trace of the variable. */
static __attribute__((unused)) void uni_listen_start(void) {
    char text[512];
    unsigned found = 0;
#ifdef _WIN32
    DWORD length = GetEnvironmentVariableA("CRANK_LISTEN", text, sizeof text);
    if (length > 0) found = length < sizeof text ? 1 : 2;
    SetEnvironmentVariableA("CRANK_LISTEN", NULL);
    _putenv_s("CRANK_LISTEN", "");
    /* A second one of the same name shows itself when the first is gone. */
    while (GetEnvironmentVariableA("CRANK_LISTEN", NULL, 0) > 0) {
        found = 2;
        if (!SetEnvironmentVariableA("CRANK_LISTEN", NULL)) break;
    }
#else
    for (char **entry = environ; entry && *entry; ++entry) {
        if (strncmp(*entry, "CRANK_LISTEN=", 13)) continue;
        if (++found == 1 && strlen(*entry + 13) < sizeof text) strcpy(text, *entry + 13);
        else found = 2;
    }
    unsetenv("CRANK_LISTEN");
#endif
    if (found == 1) uni_listen_grant(text);
}

/* An error of one client that is gone, not of the listener: accept(2) on Linux
   also reports what the network already knows about the new connection. A
   stranger must not be able to end the service with it. */
static int uni_listen_lost(int cause) {
#ifdef _WIN32
    return cause == WSAECONNRESET;
#else
    switch (cause) {
    case EINTR: case ECONNABORTED: case ENETDOWN: case EPROTO: case ENOPROTOOPT:
    case EHOSTDOWN: case EHOSTUNREACH: case EOPNOTSUPP: case ENETUNREACH: case ETIMEDOUT:
#ifdef ENONET
    case ENONET:
#endif
        return 1;
    }
    return 0;
#endif
}

static int uni_listen_line(int place) {
    return place >= 0 && (unsigned)place < uni_listen_places && uni_listen_lines[place] != UNI_LISTEN_NONE;
}

/* A free place for the next client that a range holds: -2 nobody waits, -3 every
   place is taken, -1 the listener is not open or failed. */
static int uni_listen_accept(void) {
    if (uni_listen_state != 2) return -1;
    unsigned place = 0;
    while (place < uni_listen_places && uni_listen_lines[place] != UNI_LISTEN_NONE) ++place;
    if (place == uni_listen_places) return -3;
    for (int tries = 0; tries < 16; ++tries) {
        struct sockaddr_storage peer;
        uni_listen_size size = sizeof peer;
        memset(&peer, 0, sizeof peer);
        uni_listen_socket socket = accept(uni_listen_door, (struct sockaddr *)&peer, &size);
        if (socket == UNI_LISTEN_NONE) {
#ifdef _WIN32
            int cause = WSAGetLastError();
            int empty = cause == WSAEWOULDBLOCK;
#else
            int cause = errno;
            int empty = cause == EAGAIN || cause == EWOULDBLOCK;
#endif
            if (uni_listen_lost(cause)) continue;
            return empty ? -2 : -1;
        }
        /* Before any byte is read: the peer the kernel reports, not one it claims. */
        if (!uni_listen_allowed(&peer) || uni_listen_private(socket)) {
            uni_listen_shut(socket);
            ++uni_listen_refused;
            continue;
        }
        uni_listen_lines[place] = socket;
        uni_listen_held[place] = 1;
        return (int)place;
    }
    return -2;
}

/* 0: take the grant, giving the number of places. 1: accept. 2: stop listening.
   3: the next close of a token keeps its place. 4: which place that was.
   16 + place: a kept place can be claimed as a token again. */
static __attribute__((unused)) int uni_net_listen(int operation) {
    if (operation == 0) {
        if (uni_listen_state != 1) return -1;
        uni_listen_state = 2;
        return (int)uni_listen_places;
    }
    if (operation == 1) return uni_listen_accept();
    if (operation == 2 && uni_listen_state == 2) {
        uni_listen_socket door = uni_listen_door;
        uni_listen_door = UNI_LISTEN_NONE;
        uni_listen_state = 3;
        return uni_listen_shut(door) ? -1 : 0;
    }
    if (operation == 3) {
        uni_listen_keeping = 1;
        uni_listen_last = -1;
        return 0;
    }
    if (operation == 4) {
        int place = uni_listen_last;
        uni_listen_keeping = 0;
        uni_listen_last = -1;
        return place;
    }
    if (operation >= 16 && uni_listen_line(operation - 16) && uni_listen_held[operation - 16] == 3) {
        uni_listen_held[operation - 16] = 1;
        return 0;
    }
    return -1;
}

/* A place is filled by accept only, and has one token at most. */
static __attribute__((unused)) int uni_net_grant_claim(int place) {
    if (!uni_listen_line(place) || uni_listen_held[place] != 1) return -1;
    uni_listen_held[place] = 2;
    return place;
}

static __attribute__((unused)) int uni_net_grant_close(int place) {
    if (!uni_listen_line(place)) return -1;
    if (uni_listen_keeping && uni_listen_held[place] == 2) {
        uni_listen_keeping = 0;
        uni_listen_held[place] = 3;
        uni_listen_last = place;
        return 0;
    }
    uni_listen_socket socket = uni_listen_lines[place];
    uni_listen_lines[place] = UNI_LISTEN_NONE;
    uni_listen_held[place] = 0;
    return uni_listen_shut(socket) ? -1 : 0;
}

static int uni_net_grant_transfer(int place, unsigned char *into, const unsigned char *from, uni_u64 len) {
    if (!uni_listen_line(place)) return -1;
    uni_listen_socket socket = uni_listen_lines[place];
    int count = len > 65536 ? 65536 : (int)len;
#ifdef _WIN32
    int result = into ? recv(socket, (char *)into, count, 0) : send(socket, (const char *)from, count, 0);
    return result == SOCKET_ERROR ? (WSAGetLastError() == WSAEWOULDBLOCK ? -2 : -1) : result;
#else
    ssize_t result;
    do {
        result = into ? recv(socket, into, (size_t)count, MSG_DONTWAIT)
                      : send(socket, from, (size_t)count, MSG_DONTWAIT | MSG_NOSIGNAL);
    } while (result < 0 && errno == EINTR);
    if (result < 0) return errno == EAGAIN || errno == EWOULDBLOCK ? -2 : -1;
    return (int)result;
#endif
}

static __attribute__((unused)) int uni_net_grant_read(int place, unsigned char *into, uni_u64 len) {
    return uni_net_grant_transfer(place, into, 0, len);
}

static __attribute__((unused)) int uni_net_grant_write(int place, const unsigned char *from, uni_u64 len) {
    return uni_net_grant_transfer(place, 0, from, len);
}

/* Bits 0 to 7: a place can be read. Bits 8 to 15: it can be written. Bit 16: a
   client waits at the door. An interest in a place without a connection, or in
   a door that is not open, is refused. */
static __attribute__((unused)) int uni_net_grant_wait(int interests, int timeout_ms) {
    enum { door_bit = 65536 };
#ifdef _WIN32
    WSAPOLLFD waits[uni_listen_most + 1];
#else
    struct pollfd waits[uni_listen_most + 1];
#endif
    unsigned count = 0;
    if (interests < 0 || interests >= 2 * door_bit || timeout_ms < 0) return -1;
    if (interests & door_bit) {
        if (uni_listen_state != 2) return -1;
        waits[count].fd = uni_listen_door;
        waits[count].events = UNI_LISTEN_IN;
        waits[count++].revents = 0;
    }
    for (int place = 0; place < uni_listen_most; ++place) {
        const int read = 1 << place, write = read << 8;
        if (!(interests & (read | write))) continue;
        if (!uni_listen_line(place)) return -1;
        waits[count].fd = uni_listen_lines[place];
        waits[count].events = (short)(((interests & read) ? UNI_LISTEN_IN : 0) | ((interests & write) ? UNI_LISTEN_OUT : 0));
        waits[count++].revents = 0;
    }
    if (!count) return 0;
#ifdef _WIN32
    int result = WSAPoll(waits, count, timeout_ms);
    if (result == SOCKET_ERROR) return -1;
#else
    int result = poll(waits, count, timeout_ms);
    if (result < 0) return errno == EINTR ? 0 : -1;
#endif
    if (!result) return 0;
    int ready = 0;
    unsigned offset = 0;
    if ((interests & door_bit) && waits[offset++].revents) ready |= door_bit;
    for (int place = 0; place < uni_listen_most; ++place) {
        const int read = 1 << place, write = read << 8;
        if (!(interests & (read | write))) continue;
        short events = waits[offset++].revents;
        if (events & (POLLERR | POLLHUP | POLLNVAL)) ready |= interests & (read | write);
        if (events & UNI_LISTEN_IN) ready |= interests & read;
        if (events & UNI_LISTEN_OUT) ready |= interests & write;
    }
    return ready;
}
