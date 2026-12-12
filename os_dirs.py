"""Directory handles for the interpreter; the same contract as c_dir_runtime.h."""
import os
import stat

UNAVAILABLE, LINK = -2, -3
OPEN_ERRORS = {UNAVAILABLE: "directories are not available", LINK: "path crosses a symbolic link"}
SUPPORTED = os.open in os.supports_dir_fd and os.scandir in os.supports_fd and hasattr(os, "O_NOFOLLOW")


def open_beneath(root, path, directory):
    """Open path beneath the root descriptor, one name at a time, following no
    symbolic link. Root -1 with an empty path is the working directory."""
    if not SUPPORTED:
        return UNAVAILABLE
    base = os.O_RDONLY | os.O_CLOEXEC
    if root < 0:
        try:
            return -1 if path else os.open(".", base | os.O_DIRECTORY)
        except OSError:
            return -1
    names = path.split(b"/")
    current = root
    for index, name in enumerate(names):
        wants_directory = directory or index + 1 < len(names)
        following = -1
        if name not in (b"", b".", b"..") and 0 not in name:
            try:
                following = os.open(name, base | os.O_NOFOLLOW | (os.O_DIRECTORY if wants_directory else os.O_NONBLOCK), dir_fd=current)
            except OSError:
                following = LINK if is_link(name, current) else -1
        if current != root:
            os.close(current)
        if following < 0:
            return following
        current = following
    # O_NONBLOCK above kept a FIFO from blocking before this check.
    if not directory and not stat.S_ISREG(os.fstat(current).st_mode):
        os.close(current)
        return -1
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
