"""Private prototype of nonblocking, exclusive whole-file locks on held descriptors."""
import errno
import os
import stat
import sys

try:
    import fcntl
except ImportError:
    fcntl = None

ACQUIRED, BUSY, FAILED, UNAVAILABLE, DENIED = 0, 1, -1, -2, -5


def _failure(error):
    if error.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return DENIED
    if error.errno in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
        return UNAVAILABLE
    return FAILED


def try_lock(handle):
    """Lock a regular file until the final close of its open description."""
    if handle < 0:
        return FAILED
    if fcntl is None or sys.platform not in ('linux', 'darwin'):
        return UNAVAILABLE
    while True:
        try:
            if not stat.S_ISREG(os.fstat(handle).st_mode):
                return FAILED
            break
        except InterruptedError:
            continue
        except OSError as error:
            return _failure(error)
        except OverflowError:
            return FAILED
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return ACQUIRED
        except InterruptedError:
            continue
        except OSError as error:
            if error.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return BUSY
            return _failure(error)
