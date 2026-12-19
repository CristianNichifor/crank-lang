/* Load the host's C headers before selecting the Windows adapter. */
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#ifndef _WIN32
#define _WIN32 1
#endif
#ifndef _MSC_VER
#define _MSC_VER 1930
#endif
#include "c_file_time_runtime.h"

static void previous_handler(const wchar_t *expression, const wchar_t *function,
                             const wchar_t *file, unsigned line, uintptr_t reserved) {
    (void)expression; (void)function; (void)file; (void)line; (void)reserved;
    abort();
}

static void check(int fd, int expected, int64_t value) {
    int64_t nanos = 42;
    current = previous_handler;
    SetLastError(ERROR_ACCESS_DENIED);
    assert(uni_file_modified_ns(fd, &nanos) == expected);
    assert(nanos == value);
    assert(current == previous_handler);
}

int main(void) {
    check(-1, -1, 42);
    check(3, -2, 42);   /* character device */
    check(4, -5, 42);   /* access denied */
    check(5, -2, 42);   /* directory */
    check(6, -1, 42);   /* closed descriptor calls the temporary handler */
    check(7, -1, 42);   /* detached CRT stream */
    check(8, -2, 42);   /* unknown type without error */
    check(9, -5, 42);   /* unknown type with error */
    check(10, -2, 42);  /* device attribute */
    check(11, -2, 42);  /* unsupported query */
    check(12, -1, 42);  /* other query failure */
    check(13, -2, 42);  /* out of range */
    check(14, 0, -100);
    check(15, 0, 100);
    check(16, -2, 42);  /* provider could not represent metadata */
    return 0;
}
