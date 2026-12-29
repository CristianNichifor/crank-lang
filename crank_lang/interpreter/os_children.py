"""process.Children for the interpreter: several running programs, each known by the slot
that the program holds for it (core/process.crk). runtime/c/c_process_children.h does the
same natively; the first 56 bytes of a slot are the host's, here only a number."""
import os
import subprocess
import sys
import tempfile
import time

from crank_lang.interpreter.os_process import FAILED, NOT_FOUND, PERMISSION_DENIED, _store, _windows_executable

SLOT = 72
_WINDOWS = os.name == "nt"
_EVERYTHING = (1 << 64) - 1


class _Child:
    """A running program, its two captures and, where they are bounded, the pipes that lead there."""

    def __init__(self, argv, executable, folder, limit):
        self.captures, self.pipes = [], []
        try:
            try:
                for _ in range(2): self.captures.append(tempfile.TemporaryFile(dir=folder))
            except OSError as error:
                # A missing or unwritable capture directory is a host failure.
                raise OSError("cannot prepare child captures") from error
            piped = sys.platform == "linux" and limit != _EVERYTHING
            out, err = (subprocess.PIPE,) * 2 if piped else self.captures
            self.process = subprocess.Popen(argv, executable=executable, stdin=subprocess.DEVNULL, stdout=out, stderr=err, bufsize=0)
            if piped:
                # No slot owns this child yet. Both pipes belong to us even
                # when the first attempt to set nonblocking mode fails.
                try:
                    self.pipes = [[pipe, capture, limit + 1] for pipe, capture in
                                  zip((self.process.stdout, self.process.stderr), self.captures)]
                    for pipe, _, _ in self.pipes: os.set_blocking(pipe.fileno(), False)
                except BaseException as error:
                    self.stop()
                    if isinstance(error, OSError): raise OSError("cannot prepare child pipes") from error
                    raise
        except BaseException:
            self.close()
            raise

    def drain(self, stream, size=16384):
        """How many bytes the pipe of this stream gave, or None when there is nothing now."""
        pipe, capture, left = stream
        data = pipe.read(size)
        if data is None: return None
        if not data:
            pipe.close()
            self.pipes.remove(stream)
            return 0
        if left: _store(capture.fileno(), data[:left])
        stream[2] = max(0, left - len(data))
        return len(data)

    def ask(self):
        """(the status or None while it runs, whether output moved)."""
        moved = False
        try:
            if self.process.poll() is None:
                for stream in self.pipes[:]: moved |= self.drain(stream) is not None
                return None, moved
            # Descendants may keep a pipe open and write on: take what is there now.
            if self.pipes:
                import array
                import fcntl
                import termios
                pending = []
                for stream in self.pipes:
                    count = array.array("i", [0])
                    fcntl.ioctl(stream[0].fileno(), termios.FIONREAD, count)
                    pending.append((stream, min(count[0], stream[2])))
                for stream, size in pending:
                    while size:
                        got = self.drain(stream, min(size, 16384))
                        if not got: raise OSError("short capture read")
                        size -= got
        except OSError:
            self.stop()
            return FAILED, True
        status = self.process.returncode
        if _WINDOWS and not 0 <= status <= 0x7fffffff: return FAILED, True
        return 128 - status if status < 0 else status, True

    def handles(self):
        """Descriptors of the captures at their start, for the program to read and close."""
        found = []
        try:
            for capture in self.captures:
                capture.seek(0)
                found.append(_above(capture.fileno()))
        except OSError:
            _discard(found)
            raise
        return found

    def stop(self):
        try: self.process.kill()
        except OSError: pass
        self.process.wait()

    def close(self):
        ok = True
        for file in [*self.captures, *(pipe for pipe, _, _ in self.pipes)]:
            try: file.close()
            except OSError: ok = False
        return ok


def _discard(handles):
    for handle in handles:
        try: os.close(handle)
        except OSError: pass


def _above(handle):
    """A descriptor for the same file that is none of the three standard ones."""
    if os.name == "posix":
        import fcntl
        return fcntl.fcntl(handle, fcntl.F_DUPFD_CLOEXEC, 3)
    copies = []
    try:
        # Keep low numbers busy until a non-standard descriptor is ready.
        while not copies or copies[-1] <= 2:
            copies.append(os.dup(handle))
        os.set_inheritable(copies[-1], False)
        return copies.pop()
    finally:
        _discard(copies)


class Children:
    """The children of one interpreter. A slot names its child by a number that is never used again."""

    def __init__(self): self.running, self.started = {}, 0

    def start(self, words, slot):
        if len(slot) != SLOT or not words or words[-1] or len(words) > (3 * 32767 if _WINDOWS else 1 << 30): return FAILED
        limit = int.from_bytes(bytes(slot[i] for i in range(64, 72)), "little")
        argv = words[:-1].split(b"\0")
        if not argv[0]: return NOT_FOUND
        try:
            executable = None
            if _WINDOWS:
                argv = [word.decode("utf-8") for word in argv]
                if len(subprocess.list2cmdline(argv).encode("utf-16-le")) >= 2 * 32767: return FAILED
                executable = _windows_executable(argv[0], os.environ.get("PATH", ""))
            child = _Child(argv, executable, os.environ.get("TMPDIR") or (None if _WINDOWS else "/tmp"), limit)
        except (FileNotFoundError, NotADirectoryError): return NOT_FOUND
        except PermissionError: return PERMISSION_DENIED
        except (OSError, ValueError): return FAILED
        self.started += 1
        self.running[self.started] = child
        _write(slot, 0, self.started, 8)
        return 0

    def _children(self, slots):
        return [self.running[int.from_bytes(bytes(slots[at + i] for i in range(8)), "little")]
                for at in range(0, len(slots), SLOT)]

    def wait_any(self, slots):
        """The number of the first slot whose child ended, with its captures and its status in that slot."""
        if not len(slots) or len(slots) % SLOT: return FAILED
        children, delay = self._children(slots), 0.001
        while True:
            any_moved = False
            for number, child in enumerate(children):
                status, moved = child.ask()
                any_moved |= moved
                if status is None: continue
                handles = [-1, -1]
                if status >= 0:
                    try: handles = child.handles()
                    except OSError: status = FAILED
                if not child.close() and status >= 0:
                    _discard(handles)
                    handles, status = [-1, -1], FAILED
                at = number * SLOT
                del self.running[int.from_bytes(bytes(slots[at + i] for i in range(8)), "little")]
                for place, value in ((0, handles[0]), (4, handles[1]), (40, status)): _write(slots, at + place, value, 4)
                return number
            if any_moved:
                delay = 0.001
                continue
            self._sleep(children, delay)
            delay = min(delay * 2, 0.016)

    def _sleep(self, children, delay):
        pipes = [pipe for child in children for pipe, _, _ in child.pipes]
        if not pipes: return time.sleep(delay)
        import select
        poll = select.poll()
        for pipe in pipes: poll.register(pipe, select.POLLIN)
        poll.poll(max(1, int(delay * 1000)))

    def stop(self, slots):
        children = self._children(slots)
        for child in children:
            try: child.process.kill()
            except OSError: pass
        for child in children:
            child.close()
            child.process.wait()
        for at in range(0, len(slots), SLOT): del self.running[int.from_bytes(bytes(slots[at + i] for i in range(8)), "little")]
        return 0


def _write(slots, at, value, size):
    for index, byte in enumerate(value.to_bytes(size, "little", signed=value < 0)): slots[at + index] = byte
