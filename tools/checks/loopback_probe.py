"""Private host probe. Only exact numeric loopback addresses can reach a socket."""
from contextlib import contextmanager
import socket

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

    def read_into(self, buffer):
        # A zero result means peer EOF, so never issue a zero-length read.
        stream = self._open()
        if type(buffer) is not bytearray or not 1 <= len(buffer) <= _LIMIT:
            raise ValueError("expected a bounded nonempty bytearray")
        return stream.recv_into(buffer)

    def write(self, data):
        stream = self._open()
        if type(data) is not bytes or not 1 <= len(data) <= _LIMIT:
            raise ValueError("expected bounded nonempty bytes")
        # A short send belongs to the caller. Never retry a partial write.
        return stream.send(data)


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
