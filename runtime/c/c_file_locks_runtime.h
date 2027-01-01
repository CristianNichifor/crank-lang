/* Lock the held regular file without moving its cursor or opening another handle. */
#ifndef UNI_FILE_LOCKS_RUNTIME_H
#define UNI_FILE_LOCKS_RUNTIME_H

enum {
    UNI_LOCK_ACQUIRED = 0,
    UNI_LOCK_BUSY = 1,
    UNI_LOCK_FAILED = -1,
    UNI_LOCK_UNAVAILABLE = -2,
    UNI_LOCK_DENIED = -5,
};

#if !defined(__wasm__) && !defined(_WIN32) && (defined(__linux__) || defined(__APPLE__))
#include <errno.h>
#include <sys/file.h>
#include <sys/stat.h>

static int uni_lock_failure(int cause) {
    if (cause==EACCES || cause==EPERM || cause==EROFS) return UNI_LOCK_DENIED;
    if (cause==ENOSYS || cause==ENOTSUP || cause==EOPNOTSUPP) return UNI_LOCK_UNAVAILABLE;
    return UNI_LOCK_FAILED;
}

static int uni_regular_try_lock(int file) {
    int failed;
    do failed=flock(file,LOCK_EX|LOCK_NB); while (failed && errno==EINTR);
    if (!failed) return UNI_LOCK_ACQUIRED;
    if (errno==EAGAIN || errno==EWOULDBLOCK) return UNI_LOCK_BUSY;
    return uni_lock_failure(errno);
}
#endif

static inline int uni_file_try_lock(int file) {
    if (file<0) return UNI_LOCK_FAILED;
#if !defined(__wasm__) && !defined(_WIN32) && (defined(__linux__) || defined(__APPLE__))
    struct stat info;
    int failed;
    do failed=fstat(file,&info); while (failed && errno==EINTR);
    if (failed) return uni_lock_failure(errno);
    if (!S_ISREG(info.st_mode)) return UNI_LOCK_FAILED;
    return uni_regular_try_lock(file);
#else
    return UNI_LOCK_UNAVAILABLE;
#endif
}
#endif
