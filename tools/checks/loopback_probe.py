"""Private host probe. Only exact numeric loopback addresses can reach a socket."""
from concurrent.futures import CancelledError
from contextlib import contextmanager
import selectors
import socket
from threading import Event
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
        yield sock, listener


class _Connection:
    """One checked stream. The enclosing host scope also closes it on unwind."""

    def __init__(self, stream):
        self._socket = stream

    def _open(self):
        if self._socket.fileno() == -1:
            raise ValueError("connection closed")
        return self._socket

    def close(self):
        self._open().close()

    def _read_socket(self, buffer):
        # A zero result means peer EOF, so never issue a zero-length read.
        stream = self._open()
        if type(buffer) is not bytearray or not 1 <= len(buffer) <= _LIMIT:
            raise ValueError("expected a bounded nonempty bytearray")
        return stream

    def read_into(self, buffer):
        return self._read_socket(buffer).recv_into(buffer)

    def cancellable_reader(self, deadline_ns=None):
        """Borrow this exact connection with an optional absolute monotonic deadline."""
        self._open()
        return _CancellableReader(self, deadline_ns)

    def write(self, data):
        stream = self._open()
        if type(data) is not bytes or not 1 <= len(data) <= _LIMIT:
            raise ValueError("expected bounded nonempty bytes")
        # A short send belongs to the caller. Never retry a partial write.
        return stream.send(data)


class _DeadlineExceeded(TimeoutError):
    """The caller's deadline expired before the socket timeout."""


class _CancellableReader:
    """Exclusive stream access during read_into. Only cancel can run concurrently.

    Check a sticky signal at most 20 ms of requested wait apart, without
    opening another socket. Scheduling delays can extend that interval.
    """

    def __init__(self, connection, deadline_ns):
        if deadline_ns is not None and (type(deadline_ns) is not int or deadline_ns < 0):
            raise ValueError("expected a nonnegative monotonic deadline in nanoseconds")
        self._connection = connection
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
            raise TimeoutError("socket read timed out")
        return timeout_ns - now

    def read_into(self, buffer):
        stream = self._connection._read_socket(buffer)
        timeout = stream.gettimeout()
        timeout_ns = monotonic_ns() + int(timeout * 1_000_000_000)
        # A stopped read needs no selector and leaves socket mode untouched.
        self._remaining(timeout_ns)
        with selectors.DefaultSelector() as selector:
            selector.register(stream, selectors.EVENT_READ)
            stream.setblocking(False)
            try:
                while True:
                    remaining = self._remaining(timeout_ns)
                    if not selector.select(min(remaining, 20_000_000) / 1_000_000_000):
                        continue
                    self._remaining(timeout_ns)
                    try:
                        # Once consumed, report bytes or EOF even if cancellation races.
                        return stream.recv_into(buffer)
                    except BlockingIOError:
                        # Readiness can go stale. Keep both absolute time limits.
                        continue
            finally:
                stream.settimeout(timeout)


@contextmanager
def _connect(policy: _NetworkPolicy, remote):
    target = _address(policy.connect(remote))
    with socket.socket(_family(remote), socket.SOCK_STREAM) as stream:
        stream.settimeout(_TIMEOUT)
        stream.connect(target)
        if _wire(stream.getpeername()) != remote:
            raise PermissionError("connected endpoint differs")
        yield _Connection(stream)


@contextmanager
def _connect_resolved(policy, resolver, host, service):
    # Check the whole answer under the caller's possibly narrower grants.
    answers = resolver.resolve(host, service)
    for endpoint in answers:
        _family(policy.connect(endpoint))
    with _connect(policy, answers[0]) as stream:
        yield stream


@contextmanager
def _accept(server, listener):
    if _wire(server.getsockname()) != listener.local:
        raise PermissionError("listener endpoint differs")
    stream, peer = server.accept()
    with stream:
        stream.settimeout(_TIMEOUT)
        listener.accept(_wire(peer))
        yield _Connection(stream)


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
