"""Nonblocking, exclusive whole-file locks on held descriptors."""
import errno
import os
import stat
import sys

try:
    import fcntl
except ImportError:
    fcntl = None

ACQUIRED, BUSY, FAILED, UNAVAILABLE, DENIED = 0, 1, -1, -2, -5
LOCK_BUSY, LOCK_UNSUPPORTED = -14, -15  # host_dir_lock returns a descriptor on success.


def _failure(error):
    if error.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return DENIED
    if error.errno in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
        return UNAVAILABLE
    return FAILED


def _valid_descriptor(handle):
    # Match the signed 32-bit descriptor accepted by the C and Node probes.
    return type(handle) is int and 0 <= handle < 1 << 31


def try_lock(handle, *, not_regular=FAILED):
    """Lock a regular file until the final close of its open description."""
    if not _valid_descriptor(handle):
        return FAILED
    if fcntl is None or sys.platform not in ('linux', 'darwin'):
        return UNAVAILABLE
    while True:
        try:
            if not stat.S_ISREG(os.fstat(handle).st_mode):
                return not_regular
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


def _discard_candidate(handle):
    # Preserve the primary refusal. Never retry close on a possibly reused slot.
    if handle is not None:
        try:
            os.close(handle)
        except OSError:
            pass


def _open_locked_existing(directory, rights, path, *, append):
    """Borrow a held directory and transfer an existing file only after locking."""
    from . import os_dirs

    if type(rights) is not int or rights != 3:  # Both directory read and write authority.
        return DENIED, None
    if not _valid_descriptor(directory):  # Never interpret a missing token as the working directory.
        return FAILED, None
    if fcntl is None or sys.platform not in ('linux', 'darwin'):
        return UNAVAILABLE, None
    if type(path) is not bytes:
        return os_dirs.INVALID_PATH, None

    def open_existing(folder, name):
        access = os.O_WRONLY | os.O_APPEND if append else os.O_RDWR
        return os_dirs.open_name(folder, name, access | os.O_NONBLOCK | os.O_NOCTTY)

    return _lock_candidate(os_dirs.beneath(directory, path, open_existing))


def _lock_candidate(handle, **options):
    if handle < 0:
        return handle, None
    try:
        # Never leave a writable file in a vacant standard stream slot.
        if handle <= 2:
            if not hasattr(fcntl, 'F_DUPFD_CLOEXEC'):
                return UNAVAILABLE, None
            try:
                moved = fcntl.fcntl(handle, fcntl.F_DUPFD_CLOEXEC, 3)
            except OSError as error:
                return _failure(error), None
            original, handle = handle, moved
            try:
                os.close(original)
            except OSError as error:
                return _failure(error), None
        status = try_lock(handle, **options)
        if status != ACQUIRED:
            return status, None
        owned, handle = handle, None
        return ACQUIRED, owned
    finally:
        _discard_candidate(handle)


def open_writer_lock(directory, path):
    """Borrow a directory and return a non-inheritable, locked file descriptor.

    Only -1 denotes the working directory. Opening the persistent lock file
    neither truncates nor unlinks it, including on contention or failure.
    """
    from . import os_dirs

    if type(directory) is not int or not -1 <= directory < 1 << 31 or type(path) is not bytes:
        return os_dirs.INVALID_PATH
    if (sys.platform not in ('linux', 'darwin') or not os_dirs.SUPPORTED
            or not hasattr(fcntl, 'flock') or not hasattr(os, 'O_CLOEXEC')):
        return LOCK_UNSUPPORTED

    def open_candidate(folder, name):
        return os_dirs.open_name(folder, name, os.O_CREAT | os.O_WRONLY | os.O_NONBLOCK | os.O_NOCTTY)

    status, handle = _lock_candidate(os_dirs.beneath(directory, path, open_candidate),
                                     not_regular=os_dirs.NOT_REGULAR)
    if status == ACQUIRED: return handle
    if status == BUSY: return LOCK_BUSY
    if status == UNAVAILABLE: return LOCK_UNSUPPORTED
    return status


def _open_locked_update(directory, rights, path):
    return _open_locked_existing(directory, rights, path, append=False)


def _open_locked_append(directory, rights, path):
    """Lock an existing file for write-only append without creating it."""
    return _open_locked_existing(directory, rights, path, append=True)


def _open_locked_empty(directory, rights, path):
    """Empty an existing file only after acquiring its exclusive lock."""
    status, handle = _open_locked_update(directory, rights, path)
    if status != ACQUIRED:
        return status, None
    try:
        # Keep the locked description even if the name is replaced.
        while True:
            try:
                os.ftruncate(handle, 0)
                break
            except InterruptedError:
                continue
        owned, handle = handle, None
        return ACQUIRED, owned
    except OSError as error:
        return _failure(error), None
    finally:
        _discard_candidate(handle)
