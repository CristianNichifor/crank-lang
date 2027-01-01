"""File and directory handles for the interpreter; the same contract as
c_files_runtime.h and c_dir_runtime.h, statuses included (HOST-ABI.md)."""
import errno
from functools import cache
import os
import stat
import sys
import time

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

(FAILED, UNAVAILABLE, LINK, NOT_FOUND, DENIED, EXISTS, DIRECTORY, NOT_DIRECTORY, NOT_REGULAR, INVALID_PATH,
 NOT_EMPTY, NOT_GRANTED) = range(-1, -13, -1)
NO_SYNC = -13
CAUSES = {errno.ENOENT: NOT_FOUND, errno.EACCES: DENIED, errno.EPERM: DENIED, errno.EROFS: DENIED, errno.EEXIST: EXISTS,
          errno.EISDIR: DIRECTORY, errno.ENOTDIR: NOT_DIRECTORY, errno.ENXIO: NOT_REGULAR, errno.ENAMETOOLONG: INVALID_PATH,
          errno.ELOOP: LINK, errno.ENOTEMPTY: NOT_EMPTY}
SUPPORTED = os.open in os.supports_dir_fd and os.scandir in os.supports_fd and hasattr(os, "O_NOFOLLOW")


def status(error):
    """The status for a failed call."""
    return CAUSES.get(error.errno, FAILED)


def file_stat(handle):
    """Retry interrupted queries on the held descriptor alone."""
    while True:
        try:
            return os.fstat(handle)
        except InterruptedError:
            continue


def kind(handle):
    """Classify the object held by a descriptor. Unknown modes are unavailable."""
    if handle < 0:
        return FAILED
    try:
        mode = file_stat(handle).st_mode
    except OSError as error:
        if error.errno in {errno.ENOSYS, getattr(errno, "ENOTSUP", errno.ENOSYS),
                           getattr(errno, "EOPNOTSUPP", errno.ENOSYS)}:
            return UNAVAILABLE
        return DENIED if status(error) == DENIED else FAILED
    except OverflowError:
        return FAILED
    if stat.S_ISREG(mode):
        return 0
    if (stat.S_ISDIR(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode)
            or stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or stat.S_ISLNK(mode)):
        return 1
    return UNAVAILABLE


def modified_ns(handle):
    """Modification time: status and signed Unix nanoseconds."""
    if type(handle) is not int or not 0 <= handle < 1 << 31:
        return FAILED, None
    try:
        info = file_stat(handle)
    except OSError as error:
        if error.errno in {errno.ENOSYS, errno.EOVERFLOW, getattr(errno, "ENOTSUP", errno.ENOSYS),
                           getattr(errno, "EOPNOTSUPP", errno.ENOSYS)}:
            return UNAVAILABLE, None
        return (DENIED if status(error) == DENIED else FAILED), None
    except OverflowError:
        # The descriptor already fits. The provider overflowed reading metadata.
        return UNAVAILABLE, None
    nanos = getattr(info, "st_mtime_ns", None)
    if not stat.S_ISREG(info.st_mode) or type(nanos) is not int or not -(1 << 63) <= nanos < 1 << 63:
        return UNAVAILABLE, None
    return 0, nanos


def attach_stdin_pipe(vm, stream):
    """Use only the CLI's fresh pipe. Embedded readers can have buffered input."""
    import io
    from functools import partial
    try:
        if not isinstance(stream, io.BufferedReader) or stream.fileno() != 0:
            return
        if not stat.S_ISFIFO(file_stat(0).st_mode):
            return
    except (OSError, ValueError):
        return
    # Keep all three reads on the same unbuffered descriptor. Poll cannot
    # see bytes already consumed by a Python buffer.
    vm.input_reader = read_pipe_input
    vm.stream_reader = partial(os.read, 0)
    vm.timed_input = partial(read_cancel, 0)


def read_pipe_input(limit):
    """Read through EOF without hiding a suffix from the next timed read."""
    data = bytearray()
    while len(data) < limit:
        chunk = os.read(0, min(limit - len(data), 65536))
        if not chunk:
            break
        data.extend(chunk)
    return data


def stdout_pipe(stream):
    """Recognize the live CLI's Linux pipe without changing its flags."""
    import io
    try:
        return (isinstance(stream, (io.BufferedWriter, io.FileIO)) and stream.fileno() == 1
                and stat.S_ISFIFO(file_stat(1).st_mode))
    except (OSError, ValueError):
        return False


def write_pipe_output(data, deadline=None, clock=None):
    """Wait for space on the CLI's exclusive stdout pipe without replaying a prefix."""
    if deadline is None:
        if write(1, data) != 0:
            raise OSError("output write failed")
        return 0
    if not data:
        return 0

    import select
    poller = select.poll()
    poller.register(1, select.POLLOUT)
    remaining = memoryview(data)
    while (left := deadline - clock()) > 0:
        try:
            events = poller.poll(min(0x7fffffff, (left + 999999) // 1000000))
        except InterruptedError:
            continue
        if not events:
            continue
        flags = events[0][1]
        if flags & (select.POLLNVAL | select.POLLERR | select.POLLHUP):
            return FAILED
        if not flags & select.POLLOUT:
            continue
        if clock() >= deadline:
            return -2
        # The sole writer can use one PIPE_BUF after write readiness. A
        # larger blocking write could wait for another round of draining.
        part = remaining[:select.PIPE_BUF]
        try:
            count = os.write(1, part)
        except (InterruptedError, BlockingIOError):
            continue
        if not 0 < count <= len(part):
            return FAILED
        remaining = remaining[count:]
        if not remaining:
            return 0
    return -2


def _read_until(deadline, clock, read, *args):
    """Retry only reported interruptions. Completed reads keep their result."""
    while clock() < deadline:
        try:
            return read(*args)
        except InterruptedError:
            continue
    return None


def read_cancel(handle, capacity, token, clock):
    """Check before reading and wait on exclusive Linux FIFOs. None means expiry."""
    if token < 5 or not (token & 1):
        return os.read(handle, capacity)
    deadline = token // 2 - 2
    if sys.platform != "linux":
        return _read_until(deadline, clock, os.read, handle, capacity)
    while True:
        if clock() >= deadline:
            return None
        try:
            mode = os.fstat(handle).st_mode
            break
        except InterruptedError:
            continue
    if stat.S_ISREG(mode) and capacity and clock is time.monotonic_ns:
        result = _read_nowait(handle, min(capacity, 1 << 30), -1, deadline, clock)
        if result is not NotImplemented:
            return result
    if not stat.S_ISFIFO(mode):
        return _read_until(deadline, clock, os.read, handle, capacity)

    import array
    import select
    import termios
    poller = select.poll()
    poller.register(handle, select.POLLIN)
    while (left := deadline - clock()) > 0:
        try:
            events = poller.poll(min(0x7fffffff, (left + 999999) // 1000000))
            if not events:
                continue
            flags = events[0][1]
            if flags & select.POLLNVAL:
                raise OSError(errno.EBADF, "invalid file descriptor")
            if clock() >= deadline:
                return None
            if flags & select.POLLHUP:
                # A writer can reopen the FIFO after hangup. Do not risk
                # blocking on the new writer when the old queue was empty.
                queued = array.array("i", [0])
                while True:
                    try:
                        fcntl.ioctl(handle, termios.FIONREAD, queued)
                        break
                    except InterruptedError:
                        if clock() >= deadline:
                            return None
                if clock() >= deadline:
                    return None
                if not queued[0]:
                    return b""
            return os.read(handle, min(capacity, 1 << 30))
        except InterruptedError:
            continue
    return None


def _nowait_available():
    # Linux 5.9 and 5.10 can report spurious EOF with RWF_NOWAIT (preadv2(2)).
    if not all(hasattr(os, name) for name in ("preadv", "RWF_NOWAIT", "posix_fadvise", "POSIX_FADV_WILLNEED")):
        return False
    try:
        major, minor, *_ = os.uname().release.split(".")
        return (int(major), int(minor)) >= (5, 11)
    except (OSError, ValueError):
        return False


def _read_nowait(handle, capacity, position, deadline, clock):
    """Try a Linux regular file without parking on a cache miss.

    Offset -1 asks Linux to read and advance the descriptor's real cursor.
    The sequential caller already checked the file kind. A hint can start
    readahead but cannot guarantee progress. Metadata and advisory calls
    can still block. NotImplemented requests the ordinary read path.
    """
    if clock() >= deadline:
        return None
    if not _nowait_available():
        return NotImplemented
    if position != -1:
        try:
            info = _read_until(deadline, clock, os.fstat, handle)
        except OSError:
            return NotImplemented
        if info is None:
            return None
        if not stat.S_ISREG(info.st_mode):
            return NotImplemented
    if clock() >= deadline:
        return None
    data = bytearray(capacity)
    hinted = False
    while clock() < deadline:
        try:
            count = os.preadv(handle, [data], position, os.RWF_NOWAIT)
            return memoryview(data)[:count]
        except InterruptedError:
            continue
        except OSError as error:
            if error.errno in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL, errno.EPERM):
                return NotImplemented
            if error.errno != errno.EAGAIN:
                raise
        if clock() >= deadline:
            return None
        if not hinted:
            hinted = True
            hint_offset = position
            if position == -1:
                # A cursor snapshot is advisory only. Every retry still
                # consumes from the current offset in one kernel operation.
                try:
                    hint_offset = _read_until(deadline, clock, os.lseek, handle, 0, os.SEEK_CUR)
                except OSError:
                    return NotImplemented
                if hint_offset is None:
                    return None
            while clock() < deadline:
                try:
                    os.posix_fadvise(handle, hint_offset, min(capacity, 65536), os.POSIX_FADV_WILLNEED)
                    break
                except InterruptedError:
                    continue
                except OSError:
                    return NotImplemented
        left = deadline - clock()
        if left <= 0:
            return None
        try:
            time.sleep(min(left, 1000000) / 1000000000)
        except InterruptedError:
            continue
    return None


def read_at(handle, capacity, position, *, token=0, clock=None):
    """Read at a fixed offset. None denotes expiry before a read attempt."""
    if handle < 0:
        raise OSError(errno.EBADF, "invalid file descriptor")
    if position < 0 or position >= 1 << 63:
        raise OSError(errno.EINVAL, "invalid file position")
    capacity = min(capacity, 1 << 30)
    deadline = token // 2 - 2 if token >= 5 and token & 1 else None
    if hasattr(os, "pread"):
        if deadline is not None:
            # A simulated clock need not advance during real sleeps.
            if sys.platform == "linux" and capacity and clock is time.monotonic_ns:
                result = _read_nowait(handle, capacity, position, deadline, clock)
                if result is not NotImplemented:
                    return result
            return _read_until(deadline, clock, os.pread, handle, capacity, position)
        return os.pread(handle, capacity, position)
    if os.name != "nt":
        raise OSError(errno.ENOSYS, "positioned reads unavailable")
    if deadline is not None and clock() >= deadline:
        return None

    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        reopen = kernel.ReOpenFile
    except (ImportError, AttributeError) as error:
        raise OSError(errno.ENOSYS, "positioned reads unavailable") from error

    # DuplicateHandle would share the cursor. Reopen the held disk object,
    # never its path, with read access and all three sharing flags.
    kernel.GetFileType.argtypes = [wintypes.HANDLE]
    kernel.GetFileType.restype = wintypes.DWORD
    reopen.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
    reopen.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    original = msvcrt.get_osfhandle(handle)
    if kernel.GetFileType(original) != 1:  # FILE_TYPE_DISK
        raise OSError(errno.ESPIPE, "not a disk file")
    reopened = reopen(original, 0x80000000, 7, 0)
    if reopened == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        temporary = msvcrt.open_osfhandle(reopened, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(reopened)
        raise
    try:
        os.lseek(temporary, position, os.SEEK_SET)
        if deadline is not None:
            # Retry only the read, never the setup or cleanup of the handle.
            return _read_until(deadline, clock, os.read, temporary, capacity)
        return os.read(temporary, capacity)
    finally:
        os.close(temporary)


def open_path(path, directory):
    """Open what a path of the host names for reading, links followed."""
    if 0 in path:
        return INVALID_PATH
    if os.name == "nt":
        try:
            path = path.decode("utf-8")
            if directory:
                from . import windows_dirs
                return windows_dirs.open_directory(path)
        except UnicodeDecodeError:
            return INVALID_PATH
    try:
        handle = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
                         | (getattr(os, "O_DIRECTORY", 0) if directory else 0))
    except OSError as error:
        # Windows can refuse a directory before we have a descriptor. Probe
        # only to refine the error, never to authorize or retry an open.
        if os.name == "nt" and not directory and error.errno in (errno.EACCES, errno.EPERM):
            if os.path.isdir(path):
                return DIRECTORY
        if os.name == "nt" and error.errno == errno.ENOENT:
            if os.path.isfile(os.path.dirname(path)):
                return NOT_DIRECTORY
        return status(error)
    # open(2) takes a directory for reading. Other kinds are valid here.
    return handle if directory else checked(handle, regular_only=False)


def open_name(folder, name, flags, mode=0o666):
    """One name in an open folder, which is None for the working directory; a link is not followed."""
    try:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=folder)
    except OSError as error:
        return LINK if error.errno != errno.EEXIST and has_type(name, folder, stat.S_IFLNK) else status(error)


def _discard(handle):
    # Keep the operation's result. The descriptor may already be released.
    try:
        os.close(handle)
    except OSError:
        pass


def beneath(root, path, act):
    """Open each directory on the way, then act(folder, name) on the last name in the
    open folder that holds it. Root -1 is the working directory."""
    if not SUPPORTED:
        return UNAVAILABLE
    current = start = None if root < 0 else root
    *folders, last = path.split(b"/")
    try:
        for name in (*folders, last):
            if name in (b"", b".", b"..") or 0 in name:
                return INVALID_PATH
        for name in folders:
            following = open_name(current, name, os.O_RDONLY | os.O_DIRECTORY)
            if following < 0:
                return following
            if current != start:
                _discard(current)
            current = following
        return act(current, last)
    except OSError as error:
        return status(error)
    finally:
        if current != start:
            _discard(current)


def checked(handle, empty=False, *, regular_only=True):
    """Transfer the opened file only after all descriptor checks succeed."""
    if handle < 0:
        return handle
    try:
        info = file_stat(handle)
        if stat.S_ISDIR(info.st_mode):
            refused = DIRECTORY
        elif regular_only and not stat.S_ISREG(info.st_mode):
            refused = NOT_REGULAR
        else:
            if empty and info.st_size:
                os.ftruncate(handle, 0)
            return handle
    except (OSError, OverflowError):
        refused = FAILED
    _discard(handle)
    return refused


def open_beneath(root, path, directory):
    """Open path beneath root for reading. An empty path is root itself, opened afresh."""
    if os.name == "nt":
        from . import windows_dirs
        return windows_dirs.open_beneath(root, path, directory)
    if not path and directory and SUPPORTED:
        return open_name(None if root < 0 else root, b".", os.O_RDONLY | os.O_DIRECTORY)
    if directory:
        return beneath(root, path, lambda folder, name: open_name(folder, name, os.O_RDONLY | os.O_DIRECTORY))
    return beneath(root, path, lambda folder, name: checked(open_name(folder, name, os.O_RDONLY | os.O_NONBLOCK)))


EMPTY, ONLY_NEW, APPEND, MODE = 0, 1, 2, 512


def create(root, path, how):
    """A file for writing. EMPTY empties what is there, once it is open and known to be a regular file; APPEND writes
    at its end, ONLY_NEW refuses it, and MODE plus permission bits does too and gives the new file exactly those."""
    if os.name == "nt":
        from . import windows_dirs
        return windows_dirs.create(root, path, how)
    if not SUPPORTED:
        return UNAVAILABLE
    flags = os.O_WRONLY | os.O_CREAT

    def with_mode(folder, name):
        handle = open_name(folder, name, flags | os.O_EXCL, 0o600)
        if handle >= 0:
            try:
                os.fchmod(handle, how - MODE)
            except OSError as error:
                try:
                    os.unlink(name, dir_fd=folder)
                except OSError:
                    pass  # Preserve the chmod error even if cleanup failed.
                _discard(handle)
                return status(error)
        return handle
    if how >= MODE:
        return beneath(root, path, with_mode)
    if how == ONLY_NEW:
        return beneath(root, path, lambda folder, name: open_name(folder, name, flags | os.O_EXCL))
    flags |= os.O_NONBLOCK | (os.O_APPEND if how == APPEND else 0)
    return beneath(root, path, lambda folder, name: checked(open_name(folder, name, flags), empty=how == EMPTY))


def mode(root, path):
    """The permission bits of the regular file at path, or why there is none."""
    if os.name == "nt":
        from . import windows_dirs
        return windows_dirs.mode(root, path)
    def look(folder, name):
        try:
            found = os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode
        except OSError as error:
            return status(error)
        return (LINK if stat.S_ISLNK(found) else DIRECTORY if stat.S_ISDIR(found) else stat.S_IMODE(found) & 0o777
                if stat.S_ISREG(found) else NOT_REGULAR)
    return beneath(root, path, look)


def change(root, path, kind):
    """0 makes a directory, 1 deletes a file, 2 an empty directory. A link in the last place is never followed."""
    if os.name == "nt":
        from . import windows_dirs
        return windows_dirs.change(root, path, kind)
    def act(folder, name):
        try:
            (os.mkdir, os.unlink, os.rmdir)[kind](name, dir_fd=folder)
        except OSError as error:
            # POSIX lets unlink answer EPERM for a directory and rmdir EEXIST for a full one.
            if kind == 1 and error.errno == errno.EPERM and has_type(name, folder, stat.S_IFDIR):
                return DIRECTORY
            return NOT_EMPTY if kind == 2 and error.errno == errno.EEXIST else status(error)
        return 0
    return beneath(root, path, act)


def rename(root, old, new):
    if os.name == "nt":
        from . import windows_dirs
        return windows_dirs.rename(root, old, new)
    def act(source, name, target, new_name):
        try:
            os.rename(name, new_name, src_dir_fd=source, dst_dir_fd=target)
        except OSError as error:
            return NOT_EMPTY if error.errno == errno.EEXIST else status(error)
        return 0
    return beneath(root, old, lambda source, name: beneath(root, new, lambda *target: act(source, name, *target)))


def write(handle, data, *, expired=None):
    """Continue short writes from the first byte still outstanding."""
    remaining = memoryview(data)
    while remaining:
        # A completed write or a hard failure retains its result. Only
        # an outstanding suffix may yield the transfer deadline status.
        try:
            if expired is not None and expired():
                return -2
            count = os.write(handle, remaining[:1 << 30])
        except InterruptedError:
            continue
        except OSError:
            return FAILED
        if count <= 0:
            return FAILED
        remaining = remaining[count:]
    return 0


def truncate(handle, size):
    if os.name == "nt":
        from . import windows_dirs
        windows_dirs.truncate(handle, size)
    else:
        os.ftruncate(handle, size)


def sync(handle):
    try:
        if os.name == "nt" and stat.S_ISDIR(file_stat(handle).st_mode):
            return NO_SYNC
        if hasattr(fcntl, "F_FULLFSYNC"):
            try:
                fcntl.fcntl(handle, fcntl.F_FULLFSYNC)
                return 0
            except OSError:
                pass
        os.fsync(handle)
    except OSError:
        return FAILED
    return 0


@cache
def _range_writer():
    """Python lacks sync_file_range. Use the Linux libc wrapper, never raw syscall numbers."""
    try:
        import ctypes
        submit = ctypes.CDLL(None, use_errno=True).sync_file_range
    except (ImportError, AttributeError, OSError):
        return None
    submit.argtypes = (ctypes.c_int, ctypes.c_int64, ctypes.c_int64, ctypes.c_uint)
    submit.restype = ctypes.c_int

    def write_range(handle, offset, length):
        # SYNC_FILE_RANGE_WRITE alone requests writeback without a wait.
        if submit(handle, offset, length, 2) != 0:
            raise OSError(ctypes.get_errno(), "sync_file_range")

    return write_range


def _optional_sync(operation, *args):
    if operation is None: return NO_SYNC
    while True:
        try:
            operation(*args)
            return 0
        except InterruptedError:
            continue
        except OSError as error:
            if error.errno in (errno.ENOSYS, errno.EINVAL, getattr(errno, "EOPNOTSUPP", errno.ENOSYS)):
                return NO_SYNC
            return FAILED


def writeback(handle, offset, length):
    """Submit exactly one nonempty range. This is not a durability barrier."""
    if not 0 <= handle < 1 << 31 or offset < 0 or length <= 0 or offset + length >= 1 << 63:
        return FAILED
    if sys.platform != "linux": return NO_SYNC
    return _optional_sync(_range_writer(), handle, offset, length)


def sync_data(handle):
    """Request data durability without substituting a full fsync."""
    if not 0 <= handle < 1 << 31: return FAILED
    if sys.platform != "linux": return NO_SYNC
    return _optional_sync(getattr(os, "fdatasync", None), handle)


def has_type(name, folder, kind):
    try:
        return stat.S_IFMT(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode) == kind
    except OSError:
        return False


def listing(handle):
    """One kind byte, the name and a NUL per entry, in host order."""
    if os.name == "nt":
        from . import windows_dirs
        return windows_dirs.listing(handle)
    parts = []
    with os.scandir(handle) as entries:
        for entry in entries:
            kind = (b"l" if entry.is_symlink() else b"d" if entry.is_dir(follow_symlinks=False)
                    else b"f" if entry.is_file(follow_symlinks=False) else b"o")
            parts.append(kind + os.fsencode(entry.name) + b"\0")
    return b"".join(parts)
