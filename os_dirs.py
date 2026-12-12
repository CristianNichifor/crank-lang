"""File and directory handles for the interpreter; the same contract as
c_files_runtime.h and c_dir_runtime.h, statuses included (HOST-ABI.md)."""
import errno
import os
import stat

FAILED, UNAVAILABLE, LINK, NOT_FOUND, DENIED, EXISTS, DIRECTORY, NOT_DIRECTORY, NOT_REGULAR, INVALID_PATH = range(-1, -11, -1)
CAUSES = {errno.ENOENT: NOT_FOUND, errno.EACCES: DENIED, errno.EPERM: DENIED, errno.EROFS: DENIED, errno.EEXIST: EXISTS,
          errno.EISDIR: DIRECTORY, errno.ENOTDIR: NOT_DIRECTORY, errno.ENXIO: NOT_REGULAR, errno.ENAMETOOLONG: INVALID_PATH,
          errno.ELOOP: LINK}
SUPPORTED = os.open in os.supports_dir_fd and os.scandir in os.supports_fd and hasattr(os, "O_NOFOLLOW")


def status(error):
    """The status for a failed open."""
    return CAUSES.get(error.errno, FAILED)


def open_file(path, mode):
    """Open a file: mode 0 reads, 1 creates or truncates, 2 only creates."""
    if 0 in path:
        return INVALID_PATH
    flags = (os.O_RDONLY, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, os.O_WRONLY | os.O_CREAT | os.O_EXCL)[mode]
    try:
        handle = os.open(path, flags | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0), 0o666)
    except OSError as error:
        return status(error)
    refused = FAILED if handle > 0x7fffffff else 0
    # open(2) takes a directory for reading.
    if mode == 0 and stat.S_ISDIR(os.fstat(handle).st_mode):
        refused = DIRECTORY
    if refused:
        os.close(handle)
    return refused or handle


def open_beneath(root, path, directory):
    """Open path beneath the root descriptor, one name at a time, following no
    symbolic link. Root -1 with an empty path is the working directory."""
    if not SUPPORTED:
        return UNAVAILABLE
    base = os.O_RDONLY | os.O_CLOEXEC
    if root < 0:
        try:
            return INVALID_PATH if path else os.open(".", base | os.O_DIRECTORY)
        except OSError as error:
            return status(error)
    names = path.split(b"/")
    current = root
    for index, name in enumerate(names):
        wants_directory = directory or index + 1 < len(names)
        following = INVALID_PATH
        if name not in (b"", b".", b"..") and 0 not in name:
            try:
                following = os.open(name, base | os.O_NOFOLLOW | (os.O_DIRECTORY if wants_directory else os.O_NONBLOCK), dir_fd=current)
            except OSError as error:
                following = LINK if is_link(name, current) else status(error)
        if current != root:
            os.close(current)
        if following < 0:
            return following
        current = following
    # O_NONBLOCK above kept a FIFO from blocking before this check.
    mode = os.fstat(current).st_mode
    if not directory and not stat.S_ISREG(mode):
        os.close(current)
        return DIRECTORY if stat.S_ISDIR(mode) else NOT_REGULAR
    return current


def is_link(name, directory):
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode)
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
