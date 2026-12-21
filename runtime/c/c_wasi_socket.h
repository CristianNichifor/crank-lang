/* WASI Preview 1. The embedder grants one blocking stream on fd 3.
   fdstat cannot identify peers. The host must enforce the peer grant. */
__attribute__((import_module("wasi_snapshot_preview1"), import_name("fd_fdstat_get")))
extern int uni_socket_stat(int, void *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("sock_recv")))
extern int uni_socket_recv(int, const void *, int, int, uni_u32 *, unsigned short *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("sock_send")))
extern int uni_socket_send(int, const void *, int, int, uni_u32 *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("fd_close")))
extern int uni_socket_close(int);

static int uni_socket_claimed, uni_socket_active;
typedef struct { const uni_u8 *base; uni_u32 len; } uni_socket_iovec;

static int uni_net_take(void) {
    if (uni_socket_claimed) return -1;
    uni_socket_claimed = 1;
    uni_u64 stat[3] = {0};
    /* SOCKET_STREAM, no NONBLOCK, and both FD_READ and FD_WRITE. */
    if (uni_socket_stat(3, stat) || (stat[0] & 255) != 6 ||
        (stat[0] & (4u << 16)) || (stat[1] & 66) != 66) return -1;
    uni_socket_active = 1;
    return 0;
}

static int uni_net_read(uni_u8 *data, uni_u64 len) {
    if (!uni_socket_active) return -1;
    if (!len) return 0;
    uni_socket_iovec io = { data, len > 65536 ? 65536 : (uni_u32)len };
    uni_u32 done = 0xffffffffu;
    unsigned short flags = 0xffffu;
    if (uni_socket_recv(3, &io, 1, 0, &done, &flags) || flags || done > io.len) return -1;
    return (int)done;
}

static int uni_net_write(const uni_u8 *data, uni_u64 len) {
    if (!uni_socket_active) return -1;
    if (!len) return 0;
    uni_socket_iovec io = { data, len > 65536 ? 65536 : (uni_u32)len };
    uni_u32 done = 0xffffffffu;
    if (uni_socket_send(3, &io, 1, 0, &done) || done > io.len) return -1;
    return (int)done;
}

static int uni_net_close(int handle) {
    if (!uni_socket_active || handle != 1) return -1;
    uni_socket_active = 0;
    return uni_socket_close(3) ? -1 : 0;
}
