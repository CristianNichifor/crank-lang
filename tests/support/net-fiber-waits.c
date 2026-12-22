/* Replace the dispatcher with deterministic wakes. Blocking instead of
   yielding will hang on the empty pipe or never advance the fake clock. */
#include <assert.h>
#include <stdint.h>
#include <unistd.h>
#include <errno.h>
typedef uint8_t uni_u8;
typedef int64_t uni_i64;
typedef uint64_t uni_u64;
#define UNI_TASK_IO_FIBERS 1
#define UNI_NET_SUSPEND 1
#define UNI_THREADS 1
#define UNI_NET_GRANTS -1,-1
#define UNI_RUNTIME_STORAGE static
#define UNI_RUNTIME_INIT(...) __VA_ARGS__
static uni_i64 now;
static int expected, wake_fd, fail_wait, calls;
static uni_i64 uni_monotonic_ns(void) { return now; }
static int uni_task_io_active(void) { return 1; }
static int uni_task_io_park(int mask, int ms) {
    assert(mask == expected && ms > 0 && ms <= 10);
    ++calls;
    now += 1000000;
    if (fail_wait) return -1;
    if (wake_fd >= 0 && calls == 2) assert(write(wake_fd, "X", 1) == 1);
    return 1;
}
#include "c_network_grants.h"
#include "c_network_runtime.h"

int main(void) {
    int pair[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, pair) == 0);
    uni_grant_fds[1] = pair[0];
    assert(uni_net_grant_claim(1) == 1);
    expected = 2;
    wake_fd = -1;
    assert(uni_net_grant_wait(1, 4) == -1 && !calls);
    assert(uni_net_grant_wait(expected, 0) == 0 && !calls);
    assert(uni_net_grant_wait(expected, 4) == 0 && calls == 4);
    fail_wait = 1;
    assert(uni_net_grant_wait(expected, 4) == -1);
    fail_wait = calls = 0;
    wake_fd = pair[1];
    assert(uni_net_grant_wait(expected, 4) == expected && calls == 2);
    assert(uni_net_grant_wait(expected, 4) == expected && calls == 2);
    assert(uni_net_grant_close(1) == 0);
    close(pair[1]);

    assert(pipe(pair) == 0);
    uni_net_input = pair[0];
    expected = 1;
    wake_fd = pair[1];
    calls = 0;
    uni_u8 byte;
    assert(uni_net_read(&byte, 1) == 1 && byte == 'X' && calls == 2);
    calls = 0;
    assert(uni_net_read_cancel(&byte, 1, 0) == 1 && calls == 2);
    wake_fd = -1;
    calls = 0;
    assert(uni_net_read_cancel(&byte, 1, (now + 3000000 + 2) * 2 + 1) == -2 && calls == 3);
    fail_wait = 1;
    assert(uni_net_read(&byte, 1) == -1);
    assert(!(fcntl(pair[0], F_GETFL) & O_NONBLOCK));
    close(pair[0]);
    close(pair[1]);
}
