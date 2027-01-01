/* Linux native test double. Record only the four operations in the fixture. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static int mode(const char *name) {
    const char *selected = getenv("CRANK_TEST_SYNC_MODE");
    return selected && strcmp(selected, name) == 0;
}

static int refused(int cause) {
    errno = cause;
    return -1;
}

int sync_file_range(int fd, off64_t offset, off64_t length, unsigned int flags) {
    static int calls;
    if (fd < 0 || offset != 1 || length != 3 || flags != SYNC_FILE_RANGE_WRITE) abort();
    fputs("probe range\n", stderr);
    if (mode("retry") && !calls++) return refused(EINTR);
    if (mode("range-error")) return refused(EIO);
    if (mode("unsupported") || mode("data-only")) return refused(EOPNOTSUPP);
    if (mode("invalid")) return refused(EINVAL);
    return 0;
}

int fdatasync(int fd) {
    static int calls;
    if (fd < 0) abort();
    fputs("probe data\n", stderr);
    if (mode("retry") && !calls++) return refused(EINTR);
    if (mode("data-error")) return refused(EIO);
    if (mode("unsupported") || mode("range-only")) return refused(ENOSYS);
    if (mode("invalid")) return refused(EINVAL);
    return 0;
}

int fsync(int fd) {
    struct stat st;
    if (fstat(fd, &st) != 0) abort();
    int directory = S_ISDIR(st.st_mode);
    fputs(directory ? "probe directory\n" : "probe file\n", stderr);
    if (mode(directory ? "directory-error" : "file-error")) return refused(EIO);
    int (*sync_fd)(int) = (int (*)(int))dlsym(RTLD_NEXT, "fsync");
    return sync_fd(fd);
}
