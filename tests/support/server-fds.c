/* Darwin-only capacity instrumentation. Use the runner SDK's record layout. */
#include <errno.h>
#include <stddef.h>
#include <libproc.h>
#include <sys/proc_info.h>

/* The fixture holds at most 10,000 clients plus a handful of control FDs.
 * Leave ample spare records and never report a possibly truncated count. */
static struct proc_fdinfo records[32768];

int server_fd_count(int pid) {
    errno = 0;
    int bytes = proc_pidinfo(pid, PROC_PIDLISTFDS, 0, records, sizeof(records));
    if (bytes <= 0) {
        if (!errno) errno = EIO;
        return -1;
    }
    if ((size_t)bytes >= sizeof(records) || (size_t)bytes % sizeof(records[0])) {
        errno = EOVERFLOW;
        return -1;
    }
    return bytes / sizeof(records[0]);
}
