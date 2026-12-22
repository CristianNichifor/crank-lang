"""The folders that crank run, test, profile and build fill when nobody names one.

A folder belongs to one source file, by its path, and to one process at a time, by a
lock on the folder itself that ends with the process. So neither two programs with the
same file name nor two runs of one program can mix their files. The folder stays after
a run: the next run of that file reuses its objects.
"""
import json
import os
import re
import shutil
from contextlib import contextmanager
from hashlib import sha256
from itertools import count
from pathlib import Path

OUTPUTS = Path(__file__).resolve().parents[2] / "outputs"
MARKER = ".source"  # in each folder: the path of its source file; its time is the last use
KEPT_FOLDERS = 32
KEPT_OBJECT_BYTES = 64 << 20
NAME = re.compile(r".*-[0-9a-f]{16}(?P<extra>\.\d+)?")


def folder_name(source, kind=""):
    source = Path(source).resolve()
    return f"{source.stem[:40]}-{sha256(f'{source} {kind}'.encode()).hexdigest()[:16]}"


def lock(folder, wait=False):
    """The open handle that holds folder, or None when another process holds it."""
    if os.name == "nt": return _lock_by_file(folder, wait)
    import fcntl
    while True:
        try: handle = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError: return None
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            # Its last holder may have removed it, and another process made it again.
            if os.path.samestat(os.fstat(handle), os.stat(folder)): return handle
        except FileNotFoundError: pass
        except BlockingIOError:
            os.close(handle)
            return None
        except BaseException:
            os.close(handle)
            raise
        os.close(handle)


def _lock_by_file(folder, wait):
    """lock for Windows, which can neither open nor flock a folder: a lock file in it."""
    import msvcrt
    import time
    while True:
        try: handle = os.open(Path(folder) / ".lock", os.O_RDWR | os.O_CREAT)
        except FileNotFoundError: return None
        try:
            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(handle)
            if not wait: return None
            time.sleep(0.05)
            continue
        if Path(folder).is_dir(): return handle
        os.close(handle)


def claim(folder, source, wait=False):
    while True:
        folder.mkdir(parents=True, exist_ok=True)
        if (handle := lock(folder, wait)) is not None:
            (folder / MARKER).write_text(str(Path(source).resolve()))
            return handle
        if not wait and folder.exists(): return None


def _remove_locked(folder, handle):
    """Remove contents under the lock, then retire the Windows lock file."""
    try:
        shutil.rmtree(folder, ignore_errors=True)
    finally:
        os.close(handle)
    if os.name == "nt":
        # The CRT denies deletion while .lock is open. If a new claimant
        # has already opened it, leave both the file and its folder alone.
        # Never recursively remove anything after releasing the lock.
        try:
            (folder / ".lock").unlink()
            folder.rmdir()
        except OSError:
            pass


def remove_unused(parent, kept=None):
    """Remove the folders of sources that are gone, those left by a run that was killed
    and, beyond the kept ones used last, the oldest. A folder in use stays."""
    found = []
    for folder in parent.iterdir():
        if not (name := NAME.fullmatch(folder.name)) or folder.is_symlink(): continue
        try: source, used = (folder / MARKER).read_text(), (folder / MARKER).stat().st_mtime_ns
        except OSError: continue  # being made or removed
        found.append((bool(name["extra"]) or not Path(source).is_file(), -used, folder))
    for place, (unused, _, folder) in enumerate(sorted(found)):
        if (unused or kept is not None and place >= kept) and (handle := lock(folder)) is not None:
            _remove_locked(folder, handle)


def trim_objects(folder):
    """Keep only the objects of the last build once the cache of folder is large: each
    edit of the source adds some."""
    cache = folder / ".native-cache"
    files = [path for path in cache.rglob("*") if path.is_file()]
    if sum(path.stat().st_size for path in files) <= KEPT_OBJECT_BYTES: return
    try: last = {unit["key"] for unit in json.loads((cache / "build.json").read_text())["units"]}
    except (OSError, ValueError, KeyError): last = set()
    for path in files:
        if path.name != "build.json" and path.stem not in last: path.unlink()


@contextmanager
def run_folder(source, kind="", parent=None):
    """A folder that no other process uses until the block ends."""
    parent = parent or OUTPUTS / "local"
    name = folder_name(source, kind)
    for extra in count():
        folder = parent / (f"{name}.{extra}" if extra else name)
        if (handle := claim(folder, source)) is not None: break
    try:
        remove_unused(parent, KEPT_FOLDERS)
        trim_objects(folder)
        yield folder
    finally:
        if extra: _remove_locked(folder, handle)
        else: os.close(handle)


def build_path(source, parent=None):
    """Where crank build without -o puts the program of source."""
    return (parent or OUTPUTS / "build") / folder_name(source)


@contextmanager
def build_folder(source, parent=None):
    """build_path(source), after any other build of that source has ended."""
    folder = build_path(source, parent)
    handle = claim(folder, source, wait=True)
    try:
        remove_unused(folder.parent)
        trim_objects(folder)
        yield folder
    finally: os.close(handle)
