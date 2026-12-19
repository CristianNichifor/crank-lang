"""Private host probe. Only the exact IPv4 loopback address can reach a socket."""
from contextlib import contextmanager
import socket

from crank_lang.interpreter._network_policy import _NetworkPolicy


_LOOPBACK = b'\x7f\0\0\x01'
_TIMEOUT = 3.0
_LIMIT = 1024


def _loopback(wire):
    if len(wire) != 6 or wire[:4] != _LOOPBACK:
        raise PermissionError("probe requires IPv4 loopback")
    return wire


def _address(checked):
    wire = _loopback(checked)
    return socket.inet_ntoa(wire[:4]), int.from_bytes(wire[4:], 'big')


def _wire(address):
    host, port = address
    return _loopback(socket.inet_pton(socket.AF_INET, host) + port.to_bytes(2, 'big'))


@contextmanager
def _bound(policy: _NetworkPolicy, requested, kind):
    address = _address(policy.bind(requested))
    if kind not in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        raise ValueError("expected TCP or UDP")
    with socket.socket(socket.AF_INET, kind) as sock:
        sock.settimeout(_TIMEOUT)
        sock.bind(address)
        listener = policy.listener(requested, _wire(sock.getsockname()))
        if kind == socket.SOCK_STREAM:
            sock.listen(1)
        yield sock, listener


@contextmanager
def _connect(policy: _NetworkPolicy, remote):
    target = _address(policy.connect(remote))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as stream:
        stream.settimeout(_TIMEOUT)
        stream.connect(target)
        if _wire(stream.getpeername()) != remote:
            raise PermissionError("connected endpoint differs")
        yield stream


@contextmanager
def _accept(server, listener):
    if _wire(server.getsockname()) != listener.local:
        raise PermissionError("listener endpoint differs")
    stream, peer = server.accept()
    with stream:
        stream.settimeout(_TIMEOUT)
        listener.accept(_wire(peer))
        yield stream


def _send_datagram(sock, policy: _NetworkPolicy, remote, data):
    target = _address(policy.connect(remote))
    if type(data) is not bytes or len(data) > _LIMIT:
        raise ValueError("expected a bounded datagram")
    return sock.sendto(data, target)


def _receive_datagram(sock, listener):
    if _wire(sock.getsockname()) != listener.local:
        raise PermissionError("listener endpoint differs")
    # Keep bytes private until the actual sender passes the peer policy.
    data, peer = sock.recvfrom(_LIMIT + 1)
    sender = listener.accept(_wire(peer))
    if len(data) > _LIMIT:
        raise ValueError("oversize datagram")
    return sender, data
