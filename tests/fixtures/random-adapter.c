/* Exercise the real POSIX adapter with scripted OS calls. */
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <sys/random.h>

typedef uint8_t uni_u8;
typedef uint32_t uni_u32;
typedef uint64_t uni_u64;

static unsigned calls, position;
static int interrupt, failure, zero_progress;

static int prepare(void) {
    ++calls;
    if (interrupt) {
        interrupt = 0;
        errno = EINTR;
        return -1;
    }
    if (failure) {
        errno = failure;
        return -1;
    }
    return 0;
}

static void fill(uni_u8 *data, size_t count) {
    for (size_t i = 0; i < count; ++i) data[i] = position++ % 251;
}

#ifdef __linux__
static ssize_t fake_getrandom(void *data, size_t count, unsigned flags) {
    assert(flags == 0);
    if (prepare()) return -1;
    if (zero_progress) return 0;
    size_t filled = count < 17 ? count : 17;
    fill(data, filled);
    return (ssize_t)filled;
}
#define getrandom fake_getrandom
#elif defined(__APPLE__)
static int fake_getentropy(void *data, size_t count) {
    assert(count <= 256);
    if (prepare()) return -1;
    fill(data, count);
    return 0;
}
#define getentropy fake_getentropy
#endif
#include "c_random_runtime.h"

int main(void) {
    uni_u8 bytes[600] = {0};
    bytes[0] = 37;
    bytes[599] = 83;
    assert(uni_random_fill(bytes + 1, 0) == 0);
    assert(uni_random_fill(bytes + 1, 65537) == -1);
    assert(calls == 0);
    interrupt = 1;
    assert(uni_random_fill(bytes + 1, 598) == 0);
    assert(position == 598);
    assert(calls > 3); /* Interrupted, then multiple OS requests. */
    for (unsigned i = 0; i < 598; ++i) assert(bytes[i + 1] == i % 251);
    assert(bytes[0] == 37 && bytes[599] == 83);

    const int errors[] = {EACCES, EPERM, ENOSYS, ENOTSUP, EIO};
    const int statuses[] = {-5, -5, -2, -2, -1};
    for (unsigned i = 0; i < sizeof errors / sizeof errors[0]; ++i) {
        failure = errors[i];
        assert(uni_random_fill(bytes + 1, 1) == statuses[i]);
    }
    failure = 0;
#ifdef __linux__
    zero_progress = 1;
    assert(uni_random_fill(bytes + 1, 1) == -1);
#endif
    assert(bytes[0] == 37 && bytes[599] == 83);
    return 0;
}
