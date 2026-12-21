/* A single host-lent connection. Wasm receives only the stream operations
   it calls. No import opens a socket or selects a descriptor. */
#ifdef __wasm__
__attribute__((import_module("env"), import_name("net_take")))
extern int uni_net_take(void);
__attribute__((import_module("env"), import_name("net_read")))
extern int uni_host_net_read(uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("net_write")))
extern int uni_host_net_write(const uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("net_close")))
extern int uni_net_close(int);

static int uni_net_read(uni_u8 *data, uni_u64 len) {
    return len ? uni_host_net_read(data, len > 65536 ? 65536 : (uni_u32)len) : 0;
}

static int uni_net_write(const uni_u8 *data, uni_u64 len) {
    return len ? uni_host_net_write(data, len > 65536 ? 65536 : (uni_u32)len) : 0;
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
