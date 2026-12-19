"""Private numeric endpoint policy experiment. No Host token or socket adapter.

Inputs use core:net_address's six- and eighteen-byte wire formats. The trusted
host would supply the initial policy. A policy alone grants no OS access.
"""
from dataclasses import dataclass


def _endpoint(wire):
    if type(wire) is not bytes or len(wire) not in (6, 18):
        raise ValueError("expected an immutable numeric endpoint")
    return wire


def _check(grants, wire, *, binding=False):
    """Return precisely the immutable bytes the adapter may consume."""
    wire = _endpoint(wire)
    mapped = len(wire) == 18 and wire[:12] == bytes(10) + b'\xff\xff'
    if wire not in grants or (mapped and wire[-6:] not in grants):
        raise PermissionError("endpoint not granted")
    address = wire[-6:-2] if mapped else wire[:-2]
    if not binding and (not any(address) or wire[-2:] == b'\0\0'):
        raise PermissionError("wildcard or zero port outside bind")
    return wire


@dataclass(frozen=True)
class _NetworkPolicy:
    outbound: frozenset[bytes] = frozenset()
    local: frozenset[bytes] = frozenset()
    peers: frozenset[bytes] = frozenset()

    def __post_init__(self):
        # Snapshot grants so a host-side list mutation cannot enlarge rights.
        for field in ("outbound", "local", "peers"):
            object.__setattr__(self, field, frozenset(_endpoint(x) for x in getattr(self, field)))

    def restrict(self, requested):
        return _NetworkPolicy(self.outbound & requested.outbound,
                              self.local & requested.local, self.peers & requested.peers)

    def connect(self, wire):
        return _check(self.outbound, wire)

    def bind(self, wire):
        return _check(self.local, wire, binding=True)

    def listener(self, requested, assigned):
        """Check the OS-selected endpoint before exposing a listener."""
        self.bind(requested)
        self.bind(assigned)
        if requested[:-2] != assigned[:-2] or assigned[-2:] == b'\0\0':
            raise PermissionError("assigned address changed or port missing")
        if requested[-2:] != b'\0\0' and requested != assigned:
            raise PermissionError("assigned port changed")
        return _ListenerPolicy(assigned, self.peers)


@dataclass(frozen=True)
class _ListenerPolicy:
    local: bytes
    peers: frozenset[bytes]

    def accept(self, wire):
        return _check(self.peers, wire)
