/* A single host-lent connection. Wasm receives only the stream operations
   it calls. No import opens a socket or selects a descriptor. */
#ifdef __wasm__
__attribute__((import_module("env"), import_name("net_take")))
extern int uni_net_take(void);
__attribute__((import_module("env"), import_name("net_read")))
extern int uni_host_net_read(uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("net_write")))
extern int uni_host_net_write(const uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("net_read_cancel")))
extern int uni_host_net_read_cancel(uni_u8 *, uni_u32, uni_i64);
__attribute__((import_module("env"), import_name("net_write_cancel")))
extern int uni_host_net_write_cancel(const uni_u8 *, uni_u32, uni_i64);
__attribute__((import_module("env"), import_name("net_close")))
extern int uni_net_close(int);

static int uni_net_read(uni_u8 *data, uni_u64 len) {
    return len ? uni_host_net_read(data, len > 65536 ? 65536 : (uni_u32)len) : 0;
}

static int uni_net_write(const uni_u8 *data, uni_u64 len) {
    return len ? uni_host_net_write(data, len > 65536 ? 65536 : (uni_u32)len) : 0;
}

static int uni_net_read_cancel(uni_u8 *data, uni_u64 len, uni_i64 cancel) {
    return len ? uni_host_net_read_cancel(data, len > 65536 ? 65536 : (uni_u32)len, cancel) : 0;
}

static int uni_net_write_cancel(const uni_u8 *data, uni_u64 len, uni_i64 cancel) {
    return len ? uni_host_net_write_cancel(data, len > 65536 ? 65536 : (uni_u32)len, cancel) : 0;
}
#else
/* Only crank-stream's private native guest build names pipe ends. Ordinary
   builds have no network grant, regardless of arguments, environment and
   inherited descriptors. */
UNI_RUNTIME_STORAGE int uni_net_input UNI_RUNTIME_INIT(= -1);
UNI_RUNTIME_STORAGE int uni_net_output UNI_RUNTIME_INIT(= -1);
#ifdef UNI_NET_INPUT
UNI_RUNTIME_STORAGE int uni_net_available UNI_RUNTIME_INIT(= 1);
#endif

static __attribute__((unused)) int uni_net_take(void) {
#ifndef UNI_NET_INPUT
    return -1;
#else
    if (!uni_net_available) return -1;
    uni_net_available = 0;
#ifdef _WIN32
    int in = _open_osfhandle((intptr_t)UNI_NET_INPUT, _O_BINARY | _O_RDONLY | _O_NOINHERIT);
    if (in < 0) return -1;
    int out = _open_osfhandle((intptr_t)UNI_NET_OUTPUT, _O_BINARY | _O_WRONLY | _O_NOINHERIT);
    if (out < 0) { _close(in); return -1; }
    uni_net_input = in;
    uni_net_output = out;
#else
    uni_net_input = UNI_NET_INPUT;
    uni_net_output = UNI_NET_OUTPUT;
#endif
#ifdef UNI_NET_REQUEST
    return UNI_NET_REQUEST;
#else
    return 0;
#endif
#endif
}

static __attribute__((unused)) int uni_net_read(uni_u8 *data, uni_u64 len) {
    if (uni_net_input < 0) return -1;
    if (!len) return 0;
    unsigned count = len > 65536 ? 65536 : (unsigned)len;
    int n;
#ifdef _WIN32
    n = _read(uni_net_input, data, count);
#else
    do n = (int)read(uni_net_input, data, count); while (n < 0 && errno == EINTR);
#endif
    return n;
}

static __attribute__((unused)) int uni_net_write(const uni_u8 *data, uni_u64 len) {
    if (uni_net_output < 0) return -1;
    if (!len) return 0;
    unsigned count = len > 65536 ? 65536 : (unsigned)len;
    int n;
#ifdef _WIN32
    n = _write(uni_net_output, data, count);
#else
    do n = (int)write(uni_net_output, data, count); while (n < 0 && errno == EINTR);
#endif
    return n;
}

#ifdef _WIN32
#include "c_network_windows.h"
#else
#include <fcntl.h>
#include <poll.h>

/* The guest owns this end of a private pipe exclusively. A readiness
   notification alone cannot bound a large blocking write. Use nonblocking
   I/O until this transfer returns, then restore ordinary stream behavior. */
static int uni_net_transfer_until(int fd, uni_u8 *into, const uni_u8 *from,
                                  uni_u64 len, uni_i64 deadline) {
    if (fd < 0) return -1;
    if (!len) return 0;
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0) return -1;
    struct pollfd wait = { fd, into ? POLLIN : POLLOUT, 0 };
    unsigned size = len > 65536 ? 65536 : (unsigned)len;
    int result = -1;
    for (;;) {
        uni_i64 remaining = deadline - uni_monotonic_ns();
        if (remaining <= 0) { result = -2; break; }
        int n = into ? (int)read(fd, into, size) : (int)write(fd, from, size);
        if (n >= 0) { result = n; break; }
        if (errno == EINTR) continue;
        if (errno != EAGAIN && errno != EWOULDBLOCK) break;
        remaining = deadline - uni_monotonic_ns();
        if (remaining <= 0) { result = -2; break; }
        uni_i64 ms = (remaining + 999999) / 1000000;
        int ready = poll(&wait, 1, ms > 2147483647 ? 2147483647 : (int)ms);
        if (ready < 0 && errno != EINTR) break;
        /* Retry on HUP too, so buffered bytes precede EOF. */
    }
    while (fcntl(fd, F_SETFL, flags) < 0 && errno == EINTR) {}
    return result;
}

static __attribute__((unused)) int uni_net_read_cancel(uni_u8 *data, uni_u64 len, uni_i64 cancel) {
    if (cancel < 5 || !(cancel & 1)) return uni_net_read(data, len);
    return uni_net_transfer_until(uni_net_input, data, 0, len, cancel / 2 - 2);
}

static __attribute__((unused)) int uni_net_write_cancel(const uni_u8 *data, uni_u64 len, uni_i64 cancel) {
    if (cancel < 5 || !(cancel & 1)) return uni_net_write(data, len);
    return uni_net_transfer_until(uni_net_output, 0, data, len, cancel / 2 - 2);
}
#endif

static __attribute__((unused)) int uni_net_close(int handle) {
    if (handle != 1 || uni_net_input < 0) return -1;
#ifdef _WIN32
    int a = _close(uni_net_input);
    int b = _close(uni_net_output);
#else
    int a = close(uni_net_input);
    int b = close(uni_net_output);
#endif
    uni_net_input = uni_net_output = -1;
    return a || b ? -1 : 0;
}
#endif
