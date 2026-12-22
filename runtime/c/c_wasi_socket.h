/* WASI Preview 1. One blocking stream on fd 3 or a request channel on fd 4 or 5.
   fdstat cannot identify peers. The host must enforce the peer grant. */
__attribute__((import_module("wasi_snapshot_preview1"), import_name("fd_fdstat_get")))
extern int uni_socket_stat(int, void *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("sock_recv")))
extern int uni_socket_recv(int, const void *, int, int, uni_u32 *, unsigned short *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("sock_send")))
extern int uni_socket_send(int, const void *, int, int, uni_u32 *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("fd_close")))
extern int uni_socket_close(int);

__attribute__((import_module("wasi_snapshot_preview1"), import_name("fd_fdstat_set_flags")))
extern int uni_socket_set_flags(int, int);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("poll_oneoff")))
extern int uni_socket_poll(const void *, void *, uni_u32, uni_u32 *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("clock_time_get")))
extern int uni_socket_clock(int, uni_i64, uni_u64 *);

enum { UNI_SOCKET_FD = 3 + UNI_SOCKET_MODE };
static int uni_socket_claimed, uni_socket_active, uni_socket_flags;
typedef struct { const uni_u8 *base; uni_u32 len; } uni_socket_iovec;

static int uni_net_take(void) {
    if (UNI_SOCKET_MODE == 3 || uni_socket_claimed) return -1;
    uni_socket_claimed = 1;
    uni_u64 stat[3] = {0};
    /* SOCKET_STREAM, no NONBLOCK, and both FD_READ and FD_WRITE. */
    if (uni_socket_stat(UNI_SOCKET_FD, stat) || (stat[0] & 255) != 6 ||
        (stat[0] & (4u << 16)) || (stat[1] & 66) != 66) return -1;
    uni_socket_flags = (stat[0] >> 16) & 65535;
    uni_socket_active = 1;
    return UNI_SOCKET_MODE;
}

static int uni_socket_read(uni_u8 *data, uni_u64 len) {
    if (!uni_socket_active) return -1;
    if (!len) return 0;
    uni_socket_iovec io = { data, len > 65536 ? 65536 : (uni_u32)len };
    uni_u32 done = 0xffffffffu;
    unsigned short flags = 0xffffu;
    int error = uni_socket_recv(UNI_SOCKET_FD, &io, 1, 0, &done, &flags);
    if (error == 6) return -3; /* AGAIN */
    if (error || flags || done > io.len) return -1;
    return (int)done;
}

static int uni_socket_write(const uni_u8 *data, uni_u64 len) {
    if (!uni_socket_active) return -1;
    if (!len) return 0;
    uni_socket_iovec io = { data, len > 65536 ? 65536 : (uni_u32)len };
    uni_u32 done = 0xffffffffu;
    int error = uni_socket_send(UNI_SOCKET_FD, &io, 1, 0, &done);
    if (error == 6) return -3;
    if (error || done > io.len) return -1;
    return (int)done;
}

static int uni_net_close(int handle) {
    if (!uni_socket_active || handle != 1) return -1;
    uni_socket_active = 0;
    return uni_socket_close(UNI_SOCKET_FD) ? -1 : 0;
}

static int uni_net_read(uni_u8 *data, uni_u64 len) {
    int result = uni_socket_read(data, len);
    return result == -3 ? -1 : result;
}

static int uni_net_write(const uni_u8 *data, uni_u64 len) {
    int result = uni_socket_write(data, len);
    return result == -3 ? -1 : result;
}

static int uni_socket_ready(uni_u64 deadline, int direction) {
    /* Two 48-byte subscriptions and 32-byte events, aligned as Preview 1 requires. */
    uni_u64 subscriptions[12] = {0, 0, 1, deadline, 1, 1, 1, direction, UNI_SOCKET_FD};
    uni_u64 events[8] = {~(uni_u64)0, 0, 0, 0, ~(uni_u64)0};
    uni_u32 count = 0;
    if (uni_socket_poll(subscriptions, events, 2, &count) || !count || count > 2) return -1;
    int ready = 0;
    for (uni_u32 i = 0; i < count; ++i) {
        uni_u64 user = events[4 * i];
        uni_u64 status = events[4 * i + 1] & 0xffffff;
        if (user == 0 && status == 0) return -2;
        if (user != 1 || status != (uni_u64)direction << 16 || ready) return -1;
        ready = 1;
    }
    uni_u64 now;
    if (uni_socket_clock(1, 1, &now)) return -1;
    return now >= deadline ? -2 : 0;
}

static int uni_socket_until(const uni_u8 *data, uni_u64 len, uni_i64 cancel, int direction) {
    if (!uni_socket_active) return -1;
    if (!len) return 0;
    if (cancel == 2) return -2;
    if (uni_socket_set_flags(UNI_SOCKET_FD, uni_socket_flags | 4)) return -1;
    int result;
    do {
        result = uni_socket_ready((cancel >> 1) - 2, direction);
        if (!result) {
            result = direction == 1 ? uni_socket_read((uni_u8 *)data, len) : uni_socket_write(data, len);
        }
    } while (result == -3);
    /* Preserve progress if a host fails to restore the descriptor flags. */
    (void)uni_socket_set_flags(UNI_SOCKET_FD, uni_socket_flags);
    return result;
}

static int uni_net_read_cancel(uni_u8 *data, uni_u64 len, uni_i64 cancel) {
    if (cancel == 2 || (cancel >= 5 && (cancel & 1))) return uni_socket_until(data, len, cancel, 1);
    return uni_net_read(data, len);
}

static int uni_net_write_cancel(const uni_u8 *data, uni_u64 len, uni_i64 cancel) {
    if (cancel == 2 || (cancel >= 5 && (cancel & 1))) return uni_socket_until(data, len, cancel, 2);
    return uni_net_write(data, len);
}
