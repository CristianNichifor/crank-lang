"""Interruptible transfers on the interpreter's private, unbuffered network pipes."""
import os
import select
import time


def transfer(stream, payload, writing, deadline, clock):
    """Return one chunk or byte count, or None when the deadline wins.

    The guest owns one synchronous end of each pipe exclusively. A completed
    transfer always counts, even when the deadline passes during the syscall.
    """
    if clock() >= deadline:
        return None
    fd = stream.fileno()
    if os.name == 'nt':
        return _windows(fd, payload, writing, deadline, clock)

    poller = select.poll()
    poller.register(fd, select.POLLOUT if writing else select.POLLIN)
    progress = None
    blocking = os.get_blocking(fd)
    if blocking:
        os.set_blocking(fd, False)
    try:
        while (left := deadline - clock()) > 0:
            # Round up to milliseconds and bound poll's signed timeout.
            if not poller.poll(min(1000, (left + 999999) // 1000000)):
                continue
            if clock() >= deadline:
                break
            try:
                progress = os.write(fd, payload) if writing else os.read(fd, payload)
                return progress
            except BlockingIOError:
                continue
        return None
    finally:
        if blocking:
            try:
                os.set_blocking(fd, True)
            except OSError:
                # A concurrent shutdown cannot undo bytes already transferred.
                if not progress:
                    raise


def _windows(fd, payload, writing, deadline, clock):
    import _winapi
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)
    count = 0
    if writing:
        payload = memoryview(payload)
        # The launcher gives us a synchronous byte pipe in PIPE_WAIT mode.
        # PIPE_NOWAIT permits partial writes or zero when the pipe is full.
        while clock() < deadline:
            try:
                _winapi.SetNamedPipeHandleState(handle, 1, None, None)
                break
            except OSError as error:
                # Pending output can prevent entering PIPE_NOWAIT.
                if error.winerror != _winapi.ERROR_PIPE_BUSY:
                    raise
                _windows_pause(deadline, clock)
        else:
            return None
    try:
        while clock() < deadline:
            if writing:
                count, _ = _winapi.WriteFile(handle, payload)
                if count:
                    return count
                if len(payload) > 1:
                    payload = payload[:len(payload) // 2]
                    continue
            else:
                try:
                    available = _winapi.PeekNamedPipe(handle)[0]
                except BrokenPipeError:
                    return None if clock() >= deadline else b''
                if available:
                    if clock() >= deadline:
                        break
                    return os.read(fd, min(available, payload))
            _windows_pause(deadline, clock)
        return None
    finally:
        if writing:
            try:
                _winapi.SetNamedPipeHandleState(handle, 0, None, None)
            except OSError:
                if not count:
                    raise


def _windows_pause(deadline, clock):
    left = deadline - clock()
    if left > 0:
        time.sleep(min(0.008, left / 1e9))
