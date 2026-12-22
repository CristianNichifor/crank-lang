/* Exercise the native transport with real synchronous pipes on Windows.
   Other hosts inject Win32 outcomes and advance time at call boundaries. */
#undef NDEBUG
#include <assert.h>
#include <stdint.h>
#include <stddef.h>

typedef int64_t uni_i64;
typedef uint64_t uni_u64;
typedef uint8_t uni_u8;
static int uni_net_input, uni_net_output;

#ifdef _WIN32
#include <windows.h>
#include <io.h>
#include <fcntl.h>
static uni_i64 uni_monotonic_ns(void) { return (uni_i64)GetTickCount64() * 1000000; }
static void uni_sleep_ns(uni_i64 n) { Sleep((DWORD)((n + 999999) / 1000000)); }
static int uni_net_read(uni_u8 *p, uni_u64 n) { return _read(uni_net_input, p, (unsigned)n); }
static int uni_net_write(const uni_u8 *p, uni_u64 n) { return _write(uni_net_output, p, (unsigned)n); }
#else
#define __declspec(x)
#define __stdcall
#define _get_osfhandle(fd) ((intptr_t)(fd))
static uni_i64 now;
static int blocked, late, broken, mode, switch_busy;
static unsigned long last_error = 109;
static unsigned long available;
static uni_i64 uni_monotonic_ns(void) { return now; }
static void uni_sleep_ns(uni_i64 n) { assert(n > 0 && n <= 8000000); now += n; }
static int uni_net_read(uni_u8 *p, uni_u64 n) {
    assert(n == 1 && available == 1);
    *p = 42;
    available = 0;
    return 1;
}
static int uni_net_write(const uni_u8 *p, uni_u64 n) {
    assert(!mode && *p == 42 && n == 1);
    available = 1;
    return 1;
}
unsigned long GetLastError(void) { return last_error; }
int PeekNamedPipe(void *h, void *b, unsigned long n, unsigned long *r,
                  unsigned long *ready, unsigned long *left) {
    assert((intptr_t)h == uni_net_input && !b && !n && !r && !left);
    if (late) now += 1000000000;
    *ready = available;
    return !broken;
}
int SetNamedPipeHandleState(void *h, unsigned long *value, unsigned long *a, unsigned long *b) {
    assert((intptr_t)h == uni_net_output && !a && !b && *value == (unsigned long)!mode);
    if (switch_busy && *value) {
        switch_busy = 0;
        last_error = 231;
        return 0;
    }
    last_error = 109;
    mode = !mode;
    return 1;
}
struct _OVERLAPPED;
int WriteFile(void *h, const void *data, unsigned long n, unsigned long *sent, struct _OVERLAPPED *op) {
    assert(mode && (intptr_t)h == uni_net_output && !op && data && n && n <= 65536);
    if (n > 4096) {
        *sent = 0;
        return 1;
    }
    if (!blocked) assert(n == 4096);
    if (late) now += 1000000000;
    *sent = blocked ? 0 : 7;
    blocked = 1;
    return !broken;
}
#endif
#define UNI_TASK_IO_FIBERS 1
static int fiber_mask;
static int uni_task_io_active(void) { return fiber_mask != 0; }
static int uni_task_io_park(int mask, int ms) {
    if (!fiber_mask) return 0;
    assert(mask == fiber_mask && ms > 0 && ms <= 8);
    return -1;
}
#include "c_network_windows.h"

static uni_i64 token(void) { return (uni_monotonic_ns() + 50000000 + 2) * 2 + 1; }

int main(void) {
#ifdef _WIN32
    int fds[2];
    assert(_pipe(fds, 4096, _O_BINARY) == 0);
    uni_net_input = fds[0];
    uni_net_output = fds[1];
#else
    uni_net_input = 3;
    uni_net_output = 4;
#endif
    static uni_u8 bytes[65537] = {42};
    uni_u8 input[2] = {0, 9};
    fiber_mask = 1;
    assert(uni_net_read_cancel(input, 2, 0) == -1);
    fiber_mask = 0;
    uni_i64 cancel = token();
    assert(uni_net_read_cancel(input, 2, cancel) == -2);
    assert(uni_monotonic_ns() >= cancel / 2 - 2 && !input[0]);
    assert(uni_net_write_cancel(bytes, 1, 0) == 1);
#ifndef _WIN32
    late = 1;
    assert(uni_net_read_cancel(input, 2, token()) == -2 && !input[0]);
    late = 0;
#endif
    assert(uni_net_read_cancel(input, 2, token()) == 1 && input[0] == 42 && input[1] == 9);
#ifndef _WIN32
    late = 1;
    switch_busy = 1;
#endif
    int progress = uni_net_write_cancel(bytes, sizeof(bytes), token());
    assert(progress > 0 && progress <= 65536);
    cancel = token();
    int result;
    unsigned int sent = (unsigned int)progress;
    while ((result = uni_net_write_cancel(bytes, sizeof(bytes), cancel)) > 0)
        sent += (unsigned int)result;
    assert(result == -2 && uni_monotonic_ns() >= cancel / 2 - 2);
#ifdef _WIN32
    assert(!_close(uni_net_output));
    unsigned int received = 0;
    while ((result = uni_net_read_cancel(bytes, sizeof(bytes), token())) > 0)
        received += (unsigned int)result;
    assert(!result && received == sent && !_close(uni_net_input));
#else
    assert(sent == 7 && !mode && !switch_busy);
    fiber_mask = 2;
    assert(uni_net_write_cancel(bytes, sizeof(bytes), 0) == -1 && !mode);
    fiber_mask = 0;
    late = 0;
    broken = 1;
    assert(uni_net_read_cancel(input, 2, token()) == 0);
    assert(uni_net_write_cancel(bytes, sizeof(bytes), token()) == -1 && !mode);
#endif
}
