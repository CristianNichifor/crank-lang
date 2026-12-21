/* WASI Preview 1. One blocking stream on fd 3 or a request channel on fd 4.
   fdstat cannot identify peers. The host must enforce the peer grant. */
__attribute__((import_module("wasi_snapshot_preview1"), import_name("fd_fdstat_get")))
extern int uni_socket_stat(int, void *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("sock_recv")))
extern int uni_socket_recv(int, const void *, int, int, uni_u32 *, unsigned short *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("sock_send")))
extern int uni_socket_send(int, const void *, int, int, uni_u32 *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("fd_close")))
extern int uni_socket_close(int);

enum { UNI_SOCKET_FD = 3 + UNI_SOCKET_MODE };
static int uni_socket_claimed, uni_socket_active;
typedef struct { const uni_u8 *base; uni_u32 len; } uni_socket_iovec;

static int uni_net_take(void) {
    if (uni_socket_claimed) return -1;
    uni_socket_claimed = 1;
    uni_u64 stat[3] = {0};
    /* SOCKET_STREAM, no NONBLOCK, and both FD_READ and FD_WRITE. */
    if (uni_socket_stat(UNI_SOCKET_FD, stat) || (stat[0] & 255) != 6 ||
        (stat[0] & (4u << 16)) || (stat[1] & 66) != 66) return -1;
    uni_socket_active = 1;
    return UNI_SOCKET_MODE;
}

static int uni_net_read(uni_u8 *data, uni_u64 len) {
    if (!uni_socket_active) return -1;
    if (!len) return 0;
    uni_socket_iovec io = { data, len > 65536 ? 65536 : (uni_u32)len };
    uni_u32 done = 0xffffffffu;
    unsigned short flags = 0xffffu;
    if (uni_socket_recv(UNI_SOCKET_FD, &io, 1, 0, &done, &flags) || flags || done > io.len) return -1;
    return (int)done;
}

static int uni_net_write(const uni_u8 *data, uni_u64 len) {
    if (!uni_socket_active) return -1;
    if (!len) return 0;
    uni_socket_iovec io = { data, len > 65536 ? 65536 : (uni_u32)len };
    uni_u32 done = 0xffffffffu;
    if (uni_socket_send(UNI_SOCKET_FD, &io, 1, 0, &done) || done > io.len) return -1;
    return (int)done;
}

static int uni_net_close(int handle) {
    if (!uni_socket_active || handle != 1) return -1;
    uni_socket_active = 0;
    return uni_socket_close(UNI_SOCKET_FD) ? -1 : 0;
}

/* The blocking Preview 1 socket grant cannot bound a live wait. */
static int uni_net_read_cancel(uni_u8 *data, uni_u64 len, uni_i64 cancel) {
    if (cancel >= 5 && (cancel & 1)) return -1;
    return uni_net_read(data, len);
}

static int uni_net_write_cancel(const uni_u8 *data, uni_u64 len, uni_i64 cancel) {
    if (cancel >= 5 && (cancel & 1)) return -1;
    return uni_net_write(data, len);
}
