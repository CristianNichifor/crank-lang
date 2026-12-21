/* The launcher gives the guest exclusive ownership of one end of each
   synchronous byte pipe. Only the relay owns the TCP socket. Keep Win32
   headers out of the generated translation unit, as in c_runtime.h. */
struct _OVERLAPPED;
__declspec(dllimport) int __stdcall PeekNamedPipe(void *, void *, unsigned long,
    unsigned long *, unsigned long *, unsigned long *);
__declspec(dllimport) int __stdcall SetNamedPipeHandleState(void *, unsigned long *,
    unsigned long *, unsigned long *);
__declspec(dllimport) int __stdcall WriteFile(void *, const void *, unsigned long,
    unsigned long *, struct _OVERLAPPED *);
__declspec(dllimport) unsigned long __stdcall GetLastError(void);

static int uni_net_win_wait(uni_i64 deadline) {
#if defined(UNI_NET_SUSPEND) && UNI_THREADS
    if (uni_grant_active) return 0; /* The coordinator owns this wait. */
#endif
    uni_i64 left = deadline - uni_monotonic_ns();
    if (left <= 0) return 0;
    uni_sleep_ns(left < 8000000 ? left : 8000000);
    return 1;
}

static __attribute__((unused)) int uni_net_read_cancel(uni_u8 *data, uni_u64 len, uni_i64 cancel) {
    if (!len || cancel < 5 || !(cancel & 1)) return uni_net_read(data, len);
    if (uni_net_input < 0) return -1;
    uni_i64 deadline = cancel / 2 - 2;
    void *pipe = (void *)_get_osfhandle(uni_net_input);
    while (uni_monotonic_ns() < deadline) {
        unsigned long ready = 0;
        int ok = PeekNamedPipe(pipe, NULL, 0, NULL, &ready, NULL);
        unsigned long error = ok ? 0 : GetLastError();
        if (uni_monotonic_ns() >= deadline) break;
        if (!ok) return error == 109 /* ERROR_BROKEN_PIPE */ ? 0 : -1;
        /* No second reader can consume the bytes between peek and read. */
        if (ready) return uni_net_read(data, len < ready ? len : ready);
        if (!uni_net_win_wait(deadline)) break;
    }
    return -2;
}

static __attribute__((unused)) int uni_net_write_cancel(const uni_u8 *data, uni_u64 len, uni_i64 cancel) {
    if (!len || cancel < 5 || !(cancel & 1)) return uni_net_write(data, len);
    if (uni_net_output < 0) return -1;
    uni_i64 deadline = cancel / 2 - 2;
    if (uni_monotonic_ns() >= deadline) return -2;
    void *pipe = (void *)_get_osfhandle(uni_net_output);
    unsigned long mode = 1; /* PIPE_NOWAIT, byte mode */
    for (;;) {
        if (uni_monotonic_ns() >= deadline) return -2;
        if (SetNamedPipeHandleState(pipe, &mode, NULL, NULL)) break;
        /* Pending output can prevent switching from wait to nowait mode. */
        if (GetLastError() != 231 /* ERROR_PIPE_BUSY */) return -1;
        if (!uni_net_win_wait(deadline)) return -2;
    }
    unsigned long size = len > 65536 ? 65536 : (unsigned long)len;
    int result = -2;
    while (uni_monotonic_ns() < deadline) {
        /* WriteFile reports a successful zero-byte transfer on a full
           nonblocking byte pipe. The CRT can translate that into ENOSPC. */
        unsigned long sent = 0;
        if (!WriteFile(pipe, data, size, &sent, NULL)) { result = -1; break; }
        if (sent) { result = (int)sent; break; }
        /* Try smaller chunks before waiting: the request can exceed the
           pipe's writable quota even when there is room for a prefix. */
        if (size > 1) size /= 2;
        else if (!uni_net_win_wait(deadline)) break;
    }
    mode = 0; /* PIPE_WAIT for ordinary writes */
    /* Accepted bytes always count, including a race with shutdown. */
    if (!SetNamedPipeHandleState(pipe, &mode, NULL, NULL) && result <= 0) return -1;
    return result;
}
