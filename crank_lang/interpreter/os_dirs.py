"""File and directory handles for the interpreter; the same contract as
c_files_runtime.h and c_dir_runtime.h, statuses included (HOST-ABI.md)."""
import errno
import os
import stat

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

(FAILED, UNAVAILABLE, LINK, NOT_FOUND, DENIED, EXISTS, DIRECTORY, NOT_DIRECTORY, NOT_REGULAR, INVALID_PATH,
 NOT_EMPTY, NOT_GRANTED) = range(-1, -13, -1)
CAUSES = {errno.ENOENT: NOT_FOUND, errno.EACCES: DENIED, errno.EPERM: DENIED, errno.EROFS: DENIED, errno.EEXIST: EXISTS,
          errno.EISDIR: DIRECTORY, errno.ENOTDIR: NOT_DIRECTORY, errno.ENXIO: NOT_REGULAR, errno.ENAMETOOLONG: INVALID_PATH,
          errno.ELOOP: LINK, errno.ENOTEMPTY: NOT_EMPTY}
SUPPORTED = os.open in os.supports_dir_fd and os.scandir in os.supports_fd and hasattr(os, "O_NOFOLLOW")


def status(error):
    """The status for a failed call."""
    return CAUSES.get(error.errno, FAILED)


def open_path(path, directory):
    """Open what a path of the host names for reading, links followed."""
    if 0 in path:
        return INVALID_PATH
    try:
        handle = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
                         | (getattr(os, "O_DIRECTORY", 0) if directory else 0))
    except OSError as error:
        return status(error)
    # open(2) takes a directory for reading.
    if not directory and stat.S_ISDIR(os.fstat(handle).st_mode):
        os.close(handle)
        return DIRECTORY
    return handle


def open_name(folder, name, flags):
    """One name in an open folder, which is None for the working directory; a link is not followed."""
    try:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o666, dir_fd=folder)
    except OSError as error:
        return LINK if error.errno != errno.EEXIST and has_type(name, folder, stat.S_IFLNK) else status(error)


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
                os.close(current)
            current = following
        return act(current, last)
    except OSError as error:
        return status(error)
    finally:
        if current != start:
            os.close(current)


EMPTY, ONLY_NEW, APPEND = range(3)


def checked(handle, empty=False):
    """The handle, or why it is no regular file. O_NONBLOCK kept a FIFO from blocking before this check."""
    if handle < 0:
        return handle
    info = os.fstat(handle)
    refused = 0 if stat.S_ISREG(info.st_mode) else DIRECTORY if stat.S_ISDIR(info.st_mode) else NOT_REGULAR
    if not refused and empty and info.st_size:
        try:
            os.ftruncate(handle, 0)
        except OSError:
            refused = FAILED
    if refused:
        os.close(handle)
    return refused or handle


def open_beneath(root, path, directory):
    """Open path beneath root for reading. Root -1 with an empty path is the working directory."""
    if root < 0 and not path and directory and SUPPORTED:
        return open_path(b".", True)
    if directory:
        return beneath(root, path, lambda folder, name: open_name(folder, name, os.O_RDONLY | os.O_DIRECTORY))
    return beneath(root, path, lambda folder, name: checked(open_name(folder, name, os.O_RDONLY | os.O_NONBLOCK)))


def create(root, path, how):
    """A file for writing: a new one, or what is there once it is open and known to be a regular file.
    EMPTY empties that, ONLY_NEW refuses it and APPEND writes at its end."""
    flags = os.O_WRONLY | os.O_CREAT
    if how == ONLY_NEW:
        return beneath(root, path, lambda folder, name: open_name(folder, name, flags | os.O_EXCL))
    flags |= os.O_NONBLOCK | (os.O_APPEND if how == APPEND else 0)
    return beneath(root, path, lambda folder, name: checked(open_name(folder, name, flags), empty=how == EMPTY))


def change(root, path, kind):
    """0 makes a directory, 1 deletes a file, 2 an empty directory. A link in the last place is never followed."""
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
    def act(source, name, target, new_name):
        try:
            os.rename(name, new_name, src_dir_fd=source, dst_dir_fd=target)
        except OSError as error:
            return NOT_EMPTY if error.errno == errno.EEXIST else status(error)
        return 0
    return beneath(root, old, lambda source, name: beneath(root, new, lambda *target: act(source, name, *target)))


def sync(handle):
    try:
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


def has_type(name, folder, kind):
    try:
        return stat.S_IFMT(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode) == kind
    except OSError:
        return False


def listing(handle):
    """One kind byte, the name and a NUL per entry, in host order."""
    parts = []
    with os.scandir(handle) as entries:
        for entry in entries:
            kind = (b"l" if entry.is_symlink() else b"d" if entry.is_dir(follow_symlinks=False)
                    else b"f" if entry.is_file(follow_symlinks=False) else b"o")
            parts.append(kind + os.fsencode(entry.name) + b"\0")
    return b"".join(parts)
