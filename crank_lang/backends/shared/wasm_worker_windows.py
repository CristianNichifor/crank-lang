"""Nonblocking support for inherited Windows worker byte pipes."""
import os
import shutil
import stat
import subprocess
from tempfile import TemporaryFile
import time


def _byte_pipe(fd, kernel):
    import msvcrt
    from ctypes import byref, wintypes

    try:
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            return None
        handle = msvcrt.get_osfhandle(fd)
    except OSError:
        return None
    get_info = kernel.GetNamedPipeInfo
    get_info.argtypes = [wintypes.HANDLE] + [wintypes.LPDWORD] * 4
    flags = wintypes.DWORD()
    if get_info(handle, byref(flags), None, None, None) and not flags.value & 4:
        return handle
    return None


def _nonblocking_output(resources, fd, kernel):
    from ctypes import WinError, byref, get_last_error, wintypes

    handle = _byte_pipe(fd, kernel)
    if handle is None:
        return False
    get_state = kernel.GetNamedPipeHandleStateW
    get_state.argtypes = [wintypes.HANDLE, wintypes.LPDWORD, wintypes.LPDWORD,
                          wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPWSTR, wintypes.DWORD]
    set_state = kernel.SetNamedPipeHandleState
    set_state.argtypes = [wintypes.HANDLE, wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPDWORD]
    mode = wintypes.DWORD()
    # Do not change a mode we cannot restore, or treat a message pipe as a byte pipe.
    if not get_state(handle, byref(mode), None, None, None, None, 0) or mode.value & 2:
        return False
    if mode.value & 1:
        return True
    if not set_state(handle, byref(wintypes.DWORD(1)), None, None):
        return False

    def restore():
        if not set_state(handle, byref(mode), None, None) and get_last_error() not in (109, 232, 233):
            raise WinError(get_last_error())

    resources.callback(restore)
    return True


def _retire_request(request):
    # Windows can expose .done before Node releases its directory handle.
    # Retry the same cleanup even if rmtree already removed some entries.
    # Returning to the publisher could treat an empty request as a new read.
    for attempt in range(6):
        try:
            shutil.rmtree(request)
            return
        except OSError as error:
            if getattr(error, 'winerror', None) != 32 or attempt == 5:
                raise
            time.sleep(0.001 * (2 ** attempt))


def _publish_readiness(handle, directory):
    import _winapi

    for request in directory.iterdir():
        try:
            entries = {entry.name for entry in request.iterdir()}
            if '.done' in entries:
                _retire_request(request)
                continue
            if entries:
                continue
            try:
                available, _ = _winapi.PeekNamedPipe(handle, 0)
                if not available:
                    continue
            except OSError as error:
                available = 0 if error.winerror in (109, 232, 233) else -1
            (request / str(available)).mkdir()
        except FileNotFoundError:
            # The guest can withdraw a pending readiness request at any time.
            continue


def run_windows(resources, command, report, timeout, stdin, stdout, stderr):
    from ctypes import WinDLL

    kernel = WinDLL('kernel32', use_last_error=True)
    for fd, granted in ((1, stdout), (2, stderr)):
        if granted and _nonblocking_output(resources, fd, kernel):
            command.extend(('--nonblocking-stream', str(fd)))
    reader = _byte_pipe(0, kernel) if stdin else None
    mailbox = report.with_name('stdin-readiness')
    # A worker requests readiness only for an active read. The launcher
    # never consumes bytes and has no read operation to cancel or drain.
    if reader is not None:
        mailbox.mkdir()
        command.extend(('--windows-stdin-ready', str(mailbox)))
    argv = [*command, '--report-file', report]
    with TemporaryFile() as diagnostic, subprocess.Popen(
            argv, stdin=None if stdin else subprocess.DEVNULL,
            stdout=None if stdout else subprocess.DEVNULL,
            stderr=None if stderr else diagnostic) as child:
        try:
            deadline = time.monotonic() + timeout
            while child.poll() is None:
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(argv, timeout)
                if reader is not None:
                    _publish_readiness(reader, mailbox)
                time.sleep(0.001)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
        diagnostic.seek(0)
        return subprocess.CompletedProcess(argv, child.returncode,
                                           stderr=diagnostic.read().decode('utf-8', 'replace'))
