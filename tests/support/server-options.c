/* Linux linker wrapper for the policy rollback probe. Let TCP_NODELAY
   succeed, then fail SO_KEEPALIVE twice before allowing a full accept. */
#include <errno.h>
#include <sys/socket.h>

extern int __real_setsockopt(int, int, int, const void *, socklen_t);

int __wrap_setsockopt(int fd, int level, int option, const void *value, socklen_t size) {
    static unsigned failures;
    if (level == SOL_SOCKET && option == SO_KEEPALIVE && failures < 2) {
        errno = failures++ ? EIO : ENOPROTOOPT;
        return -1;
    }
    return __real_setsockopt(fd, level, option, value, size);
}
