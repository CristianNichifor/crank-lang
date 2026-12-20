"""Private host probe. Only exact numeric loopback addresses can reach a socket."""
from concurrent.futures import CancelledError
from contextlib import ExitStack, contextmanager
import selectors
import socket
from threading import Event, Lock
from time import monotonic_ns

from crank_lang.interpreter._network_policy import _NetworkPolicy


_LOOPBACK6 = bytes(15) + b'\x01'
_LOOPBACK = b'\x7f\0\0\x01'
_TIMEOUT = 3.0
_LIMIT = 1024


def _family(wire):
    if wire[:-2] == _LOOPBACK:
        return socket.AF_INET
    if wire[:-2] == _LOOPBACK6:
        return socket.AF_INET6
    raise PermissionError("probe requires exact loopback")


def _address(checked):
    host = socket.inet_ntop(_family(checked), checked[:-2])
    return host, int.from_bytes(checked[-2:], 'big')


def _wire(address):
    host, port, *extra = address
    if extra and extra != [0, 0]:
        raise PermissionError("flow or scope cannot be represented")
    family = socket.AF_INET6 if extra else socket.AF_INET
    wire = socket.inet_pton(family, host) + port.to_bytes(2, 'big')
    _family(wire)
    return wire


@contextmanager
def _bound(policy: _NetworkPolicy, requested, kind):
    address = _address(policy.bind(requested))
    if kind not in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        raise ValueError("expected TCP or UDP")
    family = _family(requested)
    with socket.socket(family, kind) as sock:
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.settimeout(_TIMEOUT)
        sock.bind(address)
        listener = policy.listener(requested, _wire(sock.getsockname()))
        if kind == socket.SOCK_STREAM:
            sock.listen(1)
            with _TcpListener(sock, listener) as tcp:
                yield sock, tcp
        else:
            yield sock, listener


class _Connection:
    """One checked stream. The enclosing host scope also closes it on unwind."""

    def __init__(self, stream):
        self._socket = stream
        self._busy = Lock()

    @contextmanager
    def _exclusive(self):
        # Nonblocking mode is shared by every borrower of this socket.
        if not self._busy.acquire(blocking=False):
            raise RuntimeError("connection busy")
        try:
            yield
        finally:
            self._busy.release()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        # Let any outstanding bounded call restore the mode before teardown.
        with self._busy:
            self._socket.close()

    def _open(self):
        if self._socket.fileno() == -1:
            raise ValueError("connection closed")
        return self._socket

    def close(self):
        with self._exclusive():
            self._open().close()

    @property
    def local(self):
        with self._exclusive():
            return _wire(self._open().getsockname())

    def _read_socket(self, buffer):
        # A zero result means peer EOF, so never issue a zero-length read.
        stream = self._open()
        if type(buffer) is not bytearray or not 1 <= len(buffer) <= _LIMIT:
            raise ValueError("expected a bounded nonempty bytearray")
        return stream

    def read_into(self, buffer):
        with self._exclusive():
            return self._read_socket(buffer).recv_into(buffer)

    def cancellable_reader(self, deadline_ns=None):
        """Borrow this exact connection with an optional absolute monotonic deadline."""
        self._open()
        return _CancellableReader(self, deadline_ns)

    def cancellable_writer(self, deadline_ns=None):
        self._open()
        return _CancellableWriter(self, deadline_ns)

    def _write_socket(self, data):
        stream = self._open()
        if type(data) is not bytes or not 1 <= len(data) <= _LIMIT:
            raise ValueError("expected bounded nonempty bytes")
        return stream

    def write(self, data):
        # A short send belongs to the caller. Never retry a partial write.
        with self._exclusive():
            return self._write_socket(data).send(data)


class _DeadlineExceeded(TimeoutError):
    """The caller's deadline expired before the socket timeout."""


class _CancellableTransfer:
    """Exclusive stream access during each transfer. Only cancel can run concurrently.

    Check a sticky signal at most 20 ms of requested wait apart, without
    opening another socket. Scheduling delays can extend that interval.
    """

    def __init__(self, owner, deadline_ns):
        if deadline_ns is not None and (type(deadline_ns) is not int or deadline_ns < 0):
            raise ValueError("expected a nonnegative monotonic deadline in nanoseconds")
        self._owner = owner
        self._deadline_ns = deadline_ns
        self._cancelled = Event()

    def cancel(self):
        self._cancelled.set()

    def _remaining(self, timeout_ns):
        # Match the private file-read probe's priority at each checkpoint.
        if self._cancelled.is_set():
            raise CancelledError
        now = monotonic_ns()
        if self._deadline_ns is not None and self._deadline_ns <= timeout_ns:
            if now >= self._deadline_ns:
                raise _DeadlineExceeded
            return self._deadline_ns - now
        if now >= timeout_ns:
            raise TimeoutError("socket transfer timed out")
        return timeout_ns - now

    def _transfer(self, stream, event, operation, *args):
        timeout = stream.gettimeout()
        timeout_ns = monotonic_ns() + int(timeout * 1_000_000_000)
        # A stopped transfer needs no selector and leaves socket mode untouched.
        self._remaining(timeout_ns)
        with selectors.DefaultSelector() as selector:
            selector.register(stream, event)
            stream.setblocking(False)
            try:
                while True:
                    remaining = self._remaining(timeout_ns)
                    if not selector.select(min(remaining, 20_000_000) / 1_000_000_000):
                        continue
                    self._remaining(timeout_ns)
                    try:
                        result = operation(*args)
                    except BlockingIOError:
                        # Readiness can go stale. Keep both absolute time limits.
                        continue
                    # Completion wins a racing cancellation. An exact transfer
                    # returns None between fragments, keeping both budgets.
                    if result is not None:
                        return result
            finally:
                stream.settimeout(timeout)


class _CancellableReader(_CancellableTransfer):
    def read_into(self, buffer):
        with self._owner._exclusive():
            stream = self._owner._read_socket(buffer)
            return self._transfer(stream, selectors.EVENT_READ, stream.recv_into, buffer)

    def read_exact_into(self, buffer):
        """Fill one bounded buffer, preserving the received prefix on failure.

        EOFError, CancelledError and socket errors (including timeouts) carry
        bytes_read so callers know how far the stream has advanced.
        """
        with self._owner._exclusive():
            stream = self._owner._read_socket(buffer)
            received = 0
            with memoryview(buffer) as data:
                def fragment():
                    nonlocal received
                    with data[received:] as rest:
                        count = stream.recv_into(rest)
                    if count == 0:
                        raise EOFError("peer closed before buffer was filled")
                    received += count
                    if received == len(data):
                        return received
                    return None

                try:
                    return self._transfer(stream, selectors.EVENT_READ, fragment)
                except (EOFError, CancelledError, OSError) as error:
                    error.bytes_read = received
                    raise


class _CancellableWriter(_CancellableTransfer):
    def write(self, data):
        with self._owner._exclusive():
            stream = self._owner._write_socket(data)
            return self._transfer(stream, selectors.EVENT_WRITE, stream.send, data)

    def write_all(self, data):
        """Send a bounded buffer. Transfer errors carry bytes_written."""
        with self._owner._exclusive():
            stream = self._owner._write_socket(data)
            written = 0

            def fragment():
                nonlocal written
                count = stream.send(data[written:])
                if count == 0:
                    raise ConnectionError("no progress writing to peer")
                written += count
                if written == len(data):
                    return written
                return None

            try:
                return self._transfer(stream, selectors.EVENT_WRITE, fragment)
            except (CancelledError, OSError) as error:
                error.bytes_written = written
                raise


@contextmanager
def _connect(policy: _NetworkPolicy, remote):
    target = _address(policy.connect(remote))
    with socket.socket(_family(remote), socket.SOCK_STREAM) as stream:
        stream.settimeout(_TIMEOUT)
        stream.connect(target)
        if _wire(stream.getpeername()) != remote:
            raise PermissionError("connected endpoint differs")
        with _Connection(stream) as connection:
            yield connection


@contextmanager
def _connect_resolved(policy, resolver, host, service):
    # Check the whole answer under the caller's possibly narrower grants.
    answers = resolver.resolve(host, service)
    for endpoint in answers:
        _family(policy.connect(endpoint))
    with _connect(policy, answers[0]) as stream:
        yield stream


class _TcpListener:
    """Bind all ordinary and cancellable accepts to the same checked socket."""

    def __init__(self, server, policy):
        self._server = server
        self._policy = policy
        self._busy = Lock()

    @property
    def local(self):
        return self._policy.local

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        # A waiter must restore socket mode before its listener is closed.
        with self._busy:
            self._server.close()

    def cancellable_accept(self, deadline_ns=None):
        return _CancellableAccept(self, deadline_ns)

    @contextmanager
    def _accept(self, waiter=None, *, expected=None):
        with ExitStack() as resources:
            def take_peer():
                # Own the new descriptor even if restoring listener mode fails.
                stream, peer = self._server.accept()
                resources.enter_context(stream)
                return stream, peer

            if not self._busy.acquire(blocking=False):
                raise RuntimeError("listener busy")
            try:
                if self._server.fileno() == -1:
                    raise ValueError("listener closed")
                if _wire(self._server.getsockname()) != self.local:
                    raise PermissionError("listener endpoint differs")
                if waiter is None:
                    stream, peer = take_peer()
                else:
                    stream, peer = waiter._transfer(self._server, selectors.EVENT_READ, take_peer)
            finally:
                self._busy.release()
            # A completed accept wins a racing cancel, subject to the peer grant.
            reported = self._policy.accept(_wire(peer))
            if expected is not None:
                if reported != expected or _wire(stream.getpeername()) != expected:
                    raise PermissionError("accepted peer differs")
                if _wire(stream.getsockname()) != self.local:
                    raise PermissionError("accepted local endpoint differs")
            stream.settimeout(_TIMEOUT)
            with _Connection(stream) as connection:
                yield connection


class _CancellableAccept(_CancellableTransfer):
    def accept(self):
        return self._owner._accept(self)


def _accept(server, listener):
    if not isinstance(listener, _TcpListener) or server is not listener._server:
        raise PermissionError("listener socket differs")
    return listener._accept()


class _SingleUse:
    """Entering an attempt spends the grant, including on failure."""

    def __init__(self):
        # A permanent claim shared even by shallow copies of the grant.
        self._claimed = Lock()

    def _claim(self):
        if not self._claimed.acquire(blocking=False):
            raise PermissionError("TCP grant already consumed")


class _DialGrant(_SingleUse):
    """The host chooses one checked destination. The holder cannot redirect it."""

    def __init__(self, policy: _NetworkPolicy, remote):
        super().__init__()
        self._remote = policy.connect(remote)
        _family(self._remote)
        self._policy = _NetworkPolicy(outbound=[self._remote])

    @contextmanager
    def dial(self):
        self._claim()
        with _connect(self._policy, self._remote) as connection:
            yield connection


class _ListenGrant(_SingleUse):
    """One ephemeral TCP bind, with the host's assignment and peer restrictions."""

    def __init__(self, policy: _NetworkPolicy, requested):
        super().__init__()
        self._requested = policy.bind(requested)
        _family(self._requested)
        if self._requested[-2:] != bytes(2):
            raise PermissionError("expected an ephemeral bind")
        # Keep the assignment set and peer restrictions, never outbound rights.
        self._policy = _NetworkPolicy(local=policy.local, peers=policy.peers)

    @contextmanager
    def listen(self):
        self._claim()
        with _bound(self._policy, self._requested, socket.SOCK_STREAM) as (_, listener):
            yield _AcceptGrant(listener)


class _AcceptGrant(_SingleUse):
    """Narrow the host's peer set to one exact client for one accept attempt."""

    def __init__(self, listener):
        super().__init__()
        self._listener = listener

    @property
    def local(self):
        return self._listener.local

    @contextmanager
    def accept(self, expected):
        self._claim()
        with ExitStack() as resources:
            # Drop the listening socket before handing off even a valid stream.
            with self._listener:
                peer = self._listener._policy.accept(expected)
                if _family(peer) != _family(self.local):
                    raise PermissionError("peer address family differs")
                stream = resources.enter_context(self._listener._accept(expected=peer))
            yield stream


def _require_datagram(sock):
    # A connected stream can ignore sendto's checked destination.
    if sock.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_DGRAM:
        raise PermissionError("expected a datagram socket")


def _send_datagram(sock, policy: _NetworkPolicy, remote, data):
    target = _address(policy.connect(remote))
    _require_datagram(sock)
    if sock.family != _family(remote):
        raise PermissionError("datagram address family differs")
    if type(data) is not bytes or len(data) > _LIMIT:
        raise ValueError("expected a bounded datagram")
    return sock.sendto(data, target)


def _receive_datagram(sock, listener):
    _require_datagram(sock)
    if _wire(sock.getsockname()) != listener.local:
        raise PermissionError("listener endpoint differs")
    # Keep bytes private until the actual sender passes the peer policy.
    data, peer = sock.recvfrom(_LIMIT + 1)
    sender = listener.accept(_wire(peer))
    if len(data) > _LIMIT:
        raise ValueError("oversize datagram")
    return sender, data
