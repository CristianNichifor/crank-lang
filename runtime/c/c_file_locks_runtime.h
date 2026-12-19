/* Private prototype; no compiler builtin or public ABI yet. Lock the held
   regular file itself, without moving its cursor or opening another handle. */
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
#endif

static int uni_file_try_lock(int file) {
    if (file<0) return UNI_LOCK_FAILED;
#if !defined(__wasm__) && !defined(_WIN32) && (defined(__linux__) || defined(__APPLE__))
    struct stat info;
    int failed;
    do failed=fstat(file,&info); while (failed && errno==EINTR);
    if (failed) return uni_lock_failure(errno);
    if (!S_ISREG(info.st_mode)) return UNI_LOCK_FAILED;
    do failed=flock(file,LOCK_EX|LOCK_NB); while (failed && errno==EINTR);
    if (!failed) return UNI_LOCK_ACQUIRED;
    if (errno==EAGAIN || errno==EWOULDBLOCK) return UNI_LOCK_BUSY;
    return uni_lock_failure(errno);
#else
    return UNI_LOCK_UNAVAILABLE;
#endif
}
#endif
