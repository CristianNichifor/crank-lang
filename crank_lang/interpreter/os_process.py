"""core:process for the interpreter, including Windows executable selection."""
import os
import subprocess
import sys
import tempfile

NOT_FOUND, PERMISSION_DENIED, TIMED_OUT, FAILED = -4, -5, -6, -1
_WINDOWS = os.name == "nt"


def _windows_file(path):
    import stat
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _windows_executable(program, path):
    """Select a concrete executable before CreateProcess searches any directories."""
    import ntpath
    # A batch file can invoke the command processor even with shell=False.
    # Avoid PATHEXT and alternate streams. Leave arguments to the CRT encoder.
    if '"' in program or ":" in ntpath.splitdrive(program)[1]:
        raise ValueError("invalid executable path")
    base = ntpath.basename(program)
    if not base:
        raise FileNotFoundError(program)
    if "." not in base:
        program += ".exe"
    elif not base.lower().endswith(".exe"):
        raise ValueError("expected an executable")
    if ntpath.dirname(program):
        candidates = (program,)
    else:
        import csv
        # A quoted directory may itself contain a semicolon. Never turn
        # part of it into an extra search directory.
        try:
            folders = next(csv.reader([path], delimiter=";", strict=True))
        except csv.Error as error:
            raise ValueError("invalid Windows PATH") from error
        candidates = (ntpath.join(folder, program) for folder in folders if folder)
    for candidate in candidates:
        absolute = ntpath.abspath(candidate)
        if _windows_file(absolute):
            return absolute
    raise FileNotFoundError(program)


def _store(fd, data):
    """Keep an RLIMIT_FSIZE failure local to this capture, even in an embedder."""
    import errno
    import signal
    blocked = {signal.SIGXFSZ}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
    try:
        pending = signal.sigpending()
        offset = 0
        while offset < len(data):
            try:
                n = os.write(fd, data[offset:])
            except OSError as error:
                if error.errno == errno.EFBIG and signal.SIGXFSZ not in pending:
                    signal.sigtimedwait(blocked, 0)
                raise
            if not n:
                raise OSError("short capture write")
            offset += n
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def _bounded(child, out, err, limit, timeout):
    """Drain fairly until direct-child exit, then only its pending snapshot."""
    import array
    import fcntl
    import select
    import termios
    import time

    deadline = None if timeout is None else time.monotonic() + timeout
    poll = select.poll()
    streams = {child.stdout.fileno(): out, child.stderr.fileno(): err}
    remaining = dict.fromkeys(streams, limit + 1)
    for fd in streams:
        os.set_blocking(fd, False)
        poll.register(fd, select.POLLIN)

    def drain(fd, size):
        try:
            data = os.read(fd, size)
        except BlockingIOError:
            return 0
        if not data:
            poll.unregister(fd)
            del streams[fd]
            return 0
        keep = min(remaining[fd], len(data))
        if keep:
            _store(streams[fd].fileno(), data[:keep])
        remaining[fd] -= keep
        return len(data)

    while child.poll() is None:
        delay = 16
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(child.args, timeout)
            delay = min(delay, max(1, int(left * 1000)))
        if not streams:
            child.wait(timeout=None if deadline is None else left)
            break
        for fd, _ in poll.poll(delay):
            drain(fd, 16384)

    # Descendants may keep either pipe open and continue writing indefinitely.
    pending = {}
    for fd in streams:
        count = array.array("i", [0])
        fcntl.ioctl(fd, termios.FIONREAD, count)
        pending[fd] = min(count[0], remaining[fd])
    for fd, size in pending.items():
        while size:
            n = drain(fd, min(size, 16384))
            if not n:
                raise OSError("short capture read")
            size -= n


def run(words, handles):
    """Run the program of words (each argument ended by a zero byte) to its end.

    Its stdout and stderr go to unlinked temporary files, whose handles, at their
    start, are written to handles as two little-endian i32. The result is the exit
    status, 128 and the signal for one that a signal ended, or a negative status."""
    if len(handles) < 8 or not words or words[-1] != 0: return FAILED
    # Timed calls put the budget after the descriptors. The extended forms
    # also carry an eight-byte prefix limit at the end.
    group = len(handles) == 24
    if group:
        import signal
        if _WINDOWS or sys.platform != "linux" or signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
            return FAILED
        if bytes(handles[i] for i in range(12, 16)) != b"\x01\0\0\0":
            return FAILED
    timeout = None
    if len(handles) in (12, 20, 24):
        budget = int.from_bytes(bytes(handles[i] for i in range(8, 12)), "little", signed=True)
        if budget < 0: return FAILED
        timeout = budget / 1000
    if _WINDOWS and len(words) > 3 * 32767: return FAILED
    argv = words[:-1].split(b"\0")
    if not argv[0]: return NOT_FOUND
    captured, reserved = [], []
    try:
        # Match the native capture directory even when tempfile has cached
        # an earlier choice or would silently fall back to another directory.
        folder = os.environ.get("TMPDIR") or (None if _WINDOWS else "/tmp")
        executable = stdin = None
        if _WINDOWS:
            argv = [word.decode("utf-8") for word in argv]
            # CreateProcessW counts the quoted line and its final zero in
            # UTF-16 code units. Match the native check before PATH lookup.
            if len(subprocess.list2cmdline(argv).encode("utf-16-le")) >= 2 * 32767:
                return FAILED
            try: executable = _windows_executable(argv[0], os.environ.get("PATH", ""))
            except (FileNotFoundError, NotADirectoryError): return NOT_FOUND
            except PermissionError: return PERMISSION_DENIED
            # A capture may take fd 0 when the parent closed stdin. The
            # child must see EOF instead of reading its own output.
            try: os.fstat(0)
            except OSError: stdin = subprocess.DEVNULL
        with tempfile.TemporaryFile(dir=folder) as out, tempfile.TemporaryFile(dir=folder) as err:
            limit = (1 << 64) - 1
            if sys.platform == "linux" and not _WINDOWS and len(handles) in (16, 20, 24):
                limit = int.from_bytes(bytes(handles[i] for i in range(len(handles) - 8, len(handles))), "little")
            bounded = limit < (1 << 64) - 1
            if (bounded or group) and 0 in (out.fileno(), err.fileno()):
                stdin = subprocess.DEVNULL
            try:
                if bounded or group:
                    done = subprocess.Popen(argv, stdin=stdin, start_new_session=group,
                                            stdout=subprocess.PIPE if bounded else out,
                                            stderr=subprocess.PIPE if bounded else err, bufsize=0)
                else:
                    done = subprocess.run(argv, executable=executable, stdin=stdin, stdout=out, stderr=err,
                                          close_fds=True, shell=False, check=False, timeout=timeout)
            except subprocess.TimeoutExpired: return TIMED_OUT
            except (FileNotFoundError, NotADirectoryError): return NOT_FOUND
            except PermissionError: return PERMISSION_DENIED
            if bounded or group:
                with done:
                    try:
                        if bounded:
                            _bounded(done, out, err, limit, timeout)
                        else:
                            done.wait(timeout=timeout)
                    except BaseException as error:
                        try:
                            # The leader pins this ID only until poll/wait reaps it.
                            if group and done.returncode is None and done.pid > 1:
                                # An interrupted poll may have collected the PID before
                                # setting returncode. Confirm ownership without reaping.
                                os.waitid(os.P_PID, done.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                                os.killpg(done.pid, signal.SIGKILL)
                        except (ChildProcessError, ProcessLookupError):
                            pass
                        finally:
                            done.kill()
                            # Popen.__exit__ can skip reaping after an interrupted wait.
                            done.wait()
                        if isinstance(error, subprocess.TimeoutExpired):
                            return TIMED_OUT
                        raise
            # A Windows DWORD exit code is not a POSIX signal. Never confuse
            # its high bit with a negative host error or transfer stale handles.
            if _WINDOWS and not 0 <= done.returncode <= 0x7fffffff: return FAILED
            for stream in (out, err):
                stream.seek(0)
                # If all three standard streams were closed, the temporary
                # files can occupy 0 and 1, leaving 2 as the next free slot.
                if os.name == "posix" and stream.fileno() <= 2:
                    import fcntl
                    captured.append(fcntl.fcntl(stream.fileno(), fcntl.F_DUPFD_CLOEXEC, 3))
                else:
                    handle = os.dup(stream.fileno())
                    # The Windows CRT lacks F_DUPFD_CLOEXEC. Keep low
                    # duplicates occupied until both captures are safe.
                    while handle <= 2:
                        reserved.append(handle)
                        handle = os.dup(stream.fileno())
                    captured.append(handle)
                    if os.name == "nt" and stream.fileno() <= 2:
                        # On Windows os.dup of a standard descriptor can
                        # inherit even when the new number is above 2.
                        os.set_inheritable(handle, False)
        for at, handle in zip((0, 4), captured):
            for index, byte in enumerate(handle.to_bytes(4, "little", signed=True)):
                handles[at + index] = byte
        # Ownership transfers only once both descriptors are ready.
        captured.clear()
        status = done.returncode
        return 128 - status if status < 0 else status
    except (OSError, ValueError):
        return FAILED
    finally:
        for handle in reserved + captured:
            try: os.close(handle)
            except OSError: pass
