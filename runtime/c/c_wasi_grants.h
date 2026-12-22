/* Each independent stream is preopened nonblocking at fd 6 + slot. */
static uni_u32 uni_grant_live, uni_grant_spent;

static __attribute__((unused)) int uni_net_grant_claim(int slot) {
    if ((unsigned)slot >= 8 || (uni_grant_spent & (1u << slot))) return -1;
    uni_grant_spent |= 1u << slot;
    uni_u64 stat[3] = {0};
    if (uni_socket_stat(6 + slot, stat) || (stat[0] & 255) != 6 ||
        !(stat[0] & (4u << 16)) || (stat[1] & 66) != 66) return -1;
    uni_grant_live |= 1u << slot;
    return slot;
}

static __attribute__((unused)) int uni_net_grant_close(int slot) {
    if ((unsigned)slot >= 8 || !(uni_grant_live & (1u << slot))) return -1;
    uni_grant_live &= ~(1u << slot);
    return uni_socket_close(6 + slot) ? -1 : 0;
}

static __attribute__((unused)) int uni_net_grant_read(int slot, uni_u8 *data, uni_u64 len) {
    if ((unsigned)slot >= 8 || !(uni_grant_live & (1u << slot))) return -1;
    uni_socket_iovec io = { data, len > 65536 ? 65536 : (uni_u32)len };
    uni_u32 done = 0xffffffffu;
    unsigned short flags = 0xffffu;
    int err = uni_socket_recv(6 + slot, &io, 1, 0, &done, &flags);
    if (err == 6) return -2;
    return err || flags || done > io.len ? -1 : (int)done;
}

static __attribute__((unused)) int uni_net_grant_write(int slot, const uni_u8 *data, uni_u64 len) {
    if ((unsigned)slot >= 8 || !(uni_grant_live & (1u << slot))) return -1;
    uni_socket_iovec io = { data, len > 65536 ? 65536 : (uni_u32)len };
    uni_u32 done = 0xffffffffu;
    int err = uni_socket_send(6 + slot, &io, 1, 0, &done);
    if (err == 6) return -2;
    return err || done > io.len ? -1 : (int)done;
}

static __attribute__((unused)) int uni_net_grant_wait(int mask, int millis) {
    if (millis < 0 || (mask & ~(uni_grant_live * 257u))) return -1;
    if (!mask) return 0;
    uni_u64 subscriptions[17][6] = {{0, 0, 1, (uni_u64)millis * 1000000, 1}};
    uni_u64 events[17][4];
    uni_u32 n = 1, count = 0;
    for (int i = 0; i < 16; ++i) {
        if (!(mask & (1 << i))) continue;
        subscriptions[n][0] = 1 << i;
        subscriptions[n][1] = i < 8 ? 1 : 2;
        subscriptions[n++][2] = 6 + (i & 7);
    }
    if (uni_socket_poll(subscriptions, events, n, &count) || !count || count > n) return -1;
    int ready = 0;
    for (uni_u32 i = 0; i < count; ++i) {
        uni_u64 value = events[i][0];
        if ((events[i][1] & 65535) || (value & ~(uni_u64)mask)) return -1;
        ready |= (int)value;
    }
    return ready;
}
