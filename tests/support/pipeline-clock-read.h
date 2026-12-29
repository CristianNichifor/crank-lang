/* Timed copy and comparison script the byte clock in read(). Feed
   sequential NOWAIT probes through that same short-read script. This
   keeps timing deterministic even on filesystems without RWF_NOWAIT. */
#include <sys/uio.h>

#ifdef RWF_NOWAIT
ssize_t preadv2(int fd, const struct iovec *iov, int count, off_t offset, int flags) {
    if (!pipeline_input(fd)) {
        ssize_t (*next)(int, const struct iovec *, int, off_t, int) = dlsym(RTLD_NEXT, "preadv2");
        if (next) return next(fd, iov, count, offset, flags);
        errno = ENOSYS;
        return -1;
    }
    if (offset != -1 || count != 1 || flags != RWF_NOWAIT) abort();
    if (getenv("PIPELINE_NO_NOWAIT")) {
        errno = EOPNOTSUPP;
        return -1;
    }
    return read(fd, iov[0].iov_base, iov[0].iov_len);
}
#endif
