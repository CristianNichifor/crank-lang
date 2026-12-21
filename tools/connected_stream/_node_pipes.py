"""Private byte pipes with synchronous, nonblocking stdio on the Node ends."""
import _winapi
from asyncio.windows_utils import PipeHandle
from contextlib import ExitStack
import msvcrt
import os
import subprocess
from uuid import uuid4


PIPE_ACCESS_OUTBOUND = 2
PIPE_NOWAIT = 1
PIPE_REJECT_REMOTE_CLIENTS = 8
FILE_WRITE_ATTRIBUTES = 0x100


def _file(resources, handle, mode):
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        _winapi.CloseHandle(handle)
        raise
    try:
        return resources.enter_context(os.fdopen(fd, mode, buffering=0))
    except BaseException:
        os.close(fd)
        raise


def _pipe(resources, *, guest_reads, overlapped):
    # Use the client end for the guest so its access rights and wait mode
    # can be set independently of the relay's server end.
    direction = PIPE_ACCESS_OUTBOUND if guest_reads else _winapi.PIPE_ACCESS_INBOUND
    access = (_winapi.GENERIC_READ | FILE_WRITE_ATTRIBUTES if guest_reads
              else _winapi.GENERIC_WRITE)
    flags = _winapi.FILE_FLAG_FIRST_PIPE_INSTANCE
    if overlapped:
        flags |= _winapi.FILE_FLAG_OVERLAPPED
    name = rf'\\.\pipe\crank-stream-{uuid4()}'
    with ExitStack() as raw:
        host = _winapi.CreateNamedPipe(name, direction | flags, PIPE_REJECT_REMOTE_CLIENTS,
                                       1, 8192, 8192, 0, _winapi.NULL)
        raw.callback(_winapi.CloseHandle, host)
        guest = _winapi.CreateFile(name, access, 0, _winapi.NULL, _winapi.OPEN_EXISTING, 0, _winapi.NULL)
        raw.callback(_winapi.CloseHandle, guest)
        # As in asyncio.windows_utils.pipe, connect after opening the client.
        _winapi.ConnectNamedPipe(host, overlapped=True).GetOverlappedResult(True)
        _winapi.SetNamedPipeHandleState(guest, PIPE_NOWAIT, None, None)

        # Duplicate into each owning wrapper so setup failure always closes
        # the original and any already converted handle.
        process = _winapi.GetCurrentProcess()

        def duplicate(handle):
            return _winapi.DuplicateHandle(process, handle, process, 0, False,
                                           _winapi.DUPLICATE_SAME_ACCESS)

        guest_file = _file(resources, duplicate(guest), 'rb' if guest_reads else 'wb')
        host_copy = duplicate(host)
        if overlapped:
            host_file = resources.enter_context(PipeHandle(host_copy))
        else:
            host_file = _file(resources, host_copy, 'wb' if guest_reads else 'rb')
        return host_file, guest_file


class NodeNetworkPipes:
    def __init__(self, resources, *, overlapped, readiness=None):
        self.readiness = readiness
        self.resources = resources
        self.into_guest, self.reader = _pipe(resources, guest_reads=True, overlapped=overlapped)
        self.from_guest, self.writer = _pipe(resources, guest_reads=False, overlapped=overlapped)

    def launch(self, argv, folder):
        if self.readiness is not None:
            self.readiness.mkdir()
            argv = [*argv, '--windows-network-ready', self.readiness]
        child = subprocess.Popen([*argv, '--windows-nowait'], cwd=folder,
                                 stdin=self.reader, stdout=self.writer, close_fds=True)
        if self.readiness is None:
            self.reader.close()
        else:
            # Node workers can block on synchronous stdio reads even on a
            # PIPE_NOWAIT handle. Only peek here. The guest owns every byte.
            from threading import Thread
            import time

            def monitor():
                try:
                    handle = msvcrt.get_osfhandle(self.reader.fileno())
                    while child.poll() is None:
                        # Publish one stable count ahead of a read. No other
                        # consumer drains this pipe, and the guest removes
                        # the entry only after consuming the advertised data.
                        if not any(self.readiness.iterdir()):
                            try:
                                available, _ = _winapi.PeekNamedPipe(handle, 0)
                            except OSError as error:
                                available = 0 if error.winerror in (109, 232, 233) else -1
                            else:
                                if not available:
                                    time.sleep(0.001)
                                    continue
                            (self.readiness / str(available)).mkdir()
                        time.sleep(0.001)
                finally:
                    # Unblock the relay if it is still writing at guest exit.
                    self.reader.close()

            watcher = Thread(target=monitor)
            try:
                watcher.start()
            except BaseException:
                child.kill()
                child.wait()
                raise
            self.resources.callback(watcher.join)
        self.writer.close()
        child.stdin, child.stdout = self.into_guest, self.from_guest
        return child
