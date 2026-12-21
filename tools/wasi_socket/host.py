"""Wasmtime Preview 1 host for Crank's preconnected or requested TCP stream.

Wasmtime's Python WasiConfig can preopen directories but cannot preopen
sockets. Supply the socket descriptor operations and deadline waits using
Preview 1 signatures. The context has no file preopens, arguments or environment.
"""
from contextlib import ExitStack
import math
import os
from pathlib import Path
import select
import socket
import struct
import time

MODULE = 'wasi_snapshot_preview1'
AGAIN, BADF, FAULT, INVAL, IO = 6, 8, 21, 28, 29
SOCKET_STREAM = 6
FD_READ, FD_WRITE = 1 << 1, 1 << 6
LIMIT = 65536
NONBLOCK = 4
SOCKET_RIGHTS = FD_READ | FD_WRITE | (1 << 3) | (1 << 27)
CLOCKS = {0: time.time_ns, 1: time.monotonic_ns}


def _region(memory, caller, offset, length):
    # Wasmtime passes signed i32s. Python would interpret negative indices
    # relative to the end of memory and silently truncate out-of-range reads.
    start = offset & 0xffffffff
    if memory is None or start + length > memory.data_len(caller):
        return None
    return start


class _Socket:
    nonblocking = False

    def __init__(self, stream):
        self.stream = stream

    def valid(self, fd):
        return fd == 3 and self.stream.fileno() != -1

    def close(self):
        self.stream.close()

    def socket_active(self):
        return True

    def send(self, data):
        if self.nonblocking:
            return self._nonblocking_transfer(self.stream.send, data)
        return self.stream.send(data)

    def recv(self, size):
        if self.nonblocking:
            return self._nonblocking_transfer(self.stream.recv, size)
        return self.stream.recv(size)

    def _nonblocking_transfer(self, operation, value):
        if hasattr(socket, 'MSG_DONTWAIT'):
            return operation(value, socket.MSG_DONTWAIT)
        # Windows has no per-call flag. The embedding owner keeps exclusive
        # use of the socket during the guest call.
        self.stream.setblocking(False)
        try:
            return operation(value)
        finally:
            self.stream.setblocking(True)

    def set_flags(self, caller, fd, flags):
        if not self.valid(fd):
            return BADF
        if flags & ~NONBLOCK or not self.socket_active():
            return INVAL
        self.nonblocking = bool(flags & NONBLOCK)
        return 0

    def clock_time_get(self, caller, clock, precision, out):
        if clock not in CLOCKS:
            return INVAL
        memory = caller.get('memory')
        out = _region(memory, caller, out, 8)
        if out is None:
            return FAULT
        memory.write(caller, struct.pack('<Q', CLOCKS[clock]()), out)
        return 0

    def poll(self, caller, inputs, outputs, count, result):
        # The guest uses a clock alone for sleep or a clock and its granted
        # socket for a timed transfer. Sizes are bounds-checked before waiting.
        if not 1 <= count <= 2:
            return INVAL
        memory = caller.get('memory')
        inputs = _region(memory, caller, inputs, count * 48)
        outputs = _region(memory, caller, outputs, count * 32)
        result = _region(memory, caller, result, 4)
        if inputs is None or outputs is None or result is None:
            return FAULT
        clocks, sockets, events = [], [], []
        for offset in range(inputs, inputs + count * 48, 48):
            sub = memory.read(caller, offset, offset + 48)
            user, kind = struct.unpack_from('<QB', sub)
            if kind == 0:
                clock, deadline, _, flags = struct.unpack_from('<I4xQQH', sub, 16)
                if clock not in CLOCKS or flags not in (0, 1):
                    return INVAL
                now = CLOCKS[clock]
                clocks.append((user, now, deadline if flags else now() + deadline))
            elif kind in (1, 2):
                fd, = struct.unpack_from('<I', sub, 16)
                if not self.valid(fd) or not self.socket_active():
                    events.append((user, BADF, kind))
                else:
                    sockets.append((user, kind))
            else:
                return INVAL
        try:
            while not events:
                remaining = [deadline - now() for _, now, deadline in clocks]
                if remaining and min(remaining) <= 0:
                    events.extend((user, 0, 0) for user, now, deadline in clocks if now() >= deadline)
                    continue
                delay = min(3600, min(remaining) / 1e9) if remaining else None
                if sockets:
                    readers = [self.stream] if any(kind == 1 for _, kind in sockets) else []
                    writers = [self.stream] if any(kind == 2 for _, kind in sockets) else []
                    read, write, _ = select.select(readers, writers, [], delay)
                    events.extend((user, 0, kind) for user, kind in sockets if (read if kind == 1 else write))
                else:
                    time.sleep(delay)
        except OSError:
            return IO
        for index, event in enumerate(events):
            memory.write(caller, struct.pack('<QHB21x', *event), outputs + index * 32)
        memory.write(caller, struct.pack('<I', len(events)), result)
        return 0

    def fd_fdstat_get(self, caller, fd, out):
        if not self.valid(fd):
            return BADF
        memory = caller.get('memory')
        out = _region(memory, caller, out, 24)
        if out is None:
            return FAULT
        memory.write(caller, struct.pack('<BxH4xQQ', SOCKET_STREAM, NONBLOCK if self.nonblocking else 0, SOCKET_RIGHTS, 0), out)
        return 0

    def fd_close(self, caller, fd):
        if not self.valid(fd):
            return BADF
        try:
            self.close()
        except OSError:
            return IO
        return 0

    def transfer(self, caller, fd, vectors, count, flags, result, recv_flags=None):
        if not self.valid(fd):
            return BADF
        if count != 1 or flags:
            return INVAL
        memory = caller.get('memory')
        vectors = _region(memory, caller, vectors, 8)
        result = _region(memory, caller, result, 4)
        if vectors is None or result is None:
            return FAULT
        data, size = struct.unpack('<II', memory.read(caller, vectors, vectors + 8))
        if size > LIMIT:
            return INVAL
        if _region(memory, caller, data, size) is None:
            return FAULT
        try:
            if recv_flags is None:
                payload = memory.read(caller, data, data + size)
                n = self.send(payload) if size else 0
            else:
                recv_flags = _region(memory, caller, recv_flags, 2)
                if recv_flags is None:
                    return FAULT
                chunk = self.recv(size) if size else b''
                n = len(chunk)
                if n:
                    memory.write(caller, chunk, data)
                memory.write(caller, b'\0\0', recv_flags)
        except BlockingIOError:
            return AGAIN
        except OSError:
            return IO
        memory.write(caller, struct.pack('<I', n), result)
        return 0

    def install(self, store, linker):
        linker.allow_shadowing = True
        for name, operation in (('fd_fdstat_get', self.fd_fdstat_get), ('fd_close', self.fd_close),
                                ('sock_recv', self.transfer), ('sock_send', self.transfer),
                                ('fd_fdstat_set_flags', self.set_flags), ('clock_time_get', self.clock_time_get),
                                ('poll_oneoff', self.poll)):
            signature = linker.get(store, MODULE, name).type(store)
            linker.define_func(MODULE, name, signature, operation, access_caller=True)


class _Request(_Socket):
    """Descriptor 4 starts as a one-shot control channel, then carries TCP."""

    def __init__(self, resources, peer, local, timeout):
        from crank_lang.interpreter._network_policy import _NetworkPolicy
        from tools.connected_stream.run import listen_once, outbound_stream

        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('expected a finite positive setup timeout')
        _NetworkPolicy(outbound=[peer]).connect(peer)
        if local is not None:
            _NetworkPolicy(outbound=[local]).connect(local)
            if len(peer) != len(local):
                raise ValueError('listener and peer must use the same address family')
            self.attempt = listen_once(local, _NetworkPolicy(local=[local], peers=[peer]), timeout)
        else:
            self.attempt = outbound_stream(peer, _NetworkPolicy(outbound=[peer]), timeout)
        # One opcode and two length-prefixed 18-byte slots including padding.
        self.expected = struct.pack('<B19p19p', 2 if local else 1, peer, local or b'')
        self.frame = bytearray()
        self.status = None
        self.resources = resources
        self.stream = None
        self.closed = False

    def valid(self, fd):
        return fd == 4 and not self.closed

    def socket_active(self):
        return self.stream is not None and self.status is None

    def close(self):
        self.closed = True
        self.resources.close()

    def send(self, data):
        if self.status is not None:
            raise OSError('guest must consume setup status before sending')
        if self.stream is not None:
            return super().send(data)
        if self.frame is None:
            raise OSError('endpoint grant consumed')
        if len(self.frame) + len(data) > len(self.expected):
            self.frame = None
            self.status = b'\1'
            return len(data)
        self.frame.extend(data)
        if len(self.frame) == len(self.expected):
            frame, self.frame = self.frame, None
            try:
                if frame != self.expected:
                    raise PermissionError('guest request differs from the grant')
                stream = self.resources.enter_context(self.attempt)
                stream.setblocking(True)
                self.stream = stream
                self.status = b'\0'
            except PermissionError:
                self.status = b'\1'
            except TimeoutError:
                self.status = b'\2'
            except (OSError, OverflowError):
                self.status = b'\3'
        return len(data)

    def recv(self, size):
        if self.status is not None:
            status, self.status = self.status, None
            return status
        if self.stream is None:
            raise OSError('no active connection')
        return super().recv(size)


def run(module: Path, stream: socket.socket | None = None, *, peer: bytes | None = None,
        local: bytes | None = None, timeout: float = 15) -> int:
    """Run _start with inherited stdio. The caller retains its socket."""
    import wasmtime

    if local is not None and peer is None:
        raise ValueError('a listener requires an exact peer grant')
    if peer is not None and stream is not None:
        raise ValueError('cannot combine a preconnected socket with a guest request')
    with ExitStack() as stack:
        engine = stack.enter_context(wasmtime.Engine())
        store = stack.enter_context(wasmtime.Store(engine))
        config = wasmtime.WasiConfig()
        config.inherit_stdin()
        config.inherit_stdout()
        config.inherit_stderr()
        store.set_wasi(config)
        linker = stack.enter_context(wasmtime.Linker(engine))
        linker.define_wasi()
        if stream is not None:
            if (stream.family not in (socket.AF_INET, socket.AF_INET6)
                    or stream.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM
                    or stream.gettimeout() is not None
                    or (os.name == 'posix' and not os.get_blocking(stream.fileno()))):
                raise ValueError('expected a blocking TCP socket')
            stream.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)
            stream.getpeername()
            duplicate = stack.enter_context(stream.dup())
            _Socket(duplicate).install(store, linker)
        elif peer is not None:
            resources = stack.enter_context(ExitStack())
            _Request(resources, peer, local, timeout).install(store, linker)
        program = stack.enter_context(wasmtime.Module.from_file(engine, str(module)))
        try:
            instance = linker.instantiate(store, program)
            instance.exports(store)['_start'](store)
        except wasmtime.ExitTrap as exit_status:
            return exit_status.code
        return 0
