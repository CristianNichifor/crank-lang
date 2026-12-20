"""Numeric endpoints and pinned host service records. No OS resolver."""
import ipaddress
import re
from types import MappingProxyType


def _host_port(text):
    host, sep, port = text.rpartition(':')
    if (not sep or not port.isascii() or not port.isdecimal() or port.startswith('0')
            or len(port) > 5 or int(port) > 65535):
        raise ValueError('expected an endpoint with a port from 1 to 65535')
    return host, int(port)


def endpoint(text):
    host, port = _host_port(text)
    if '%' in host:
        raise ValueError('scoped endpoints are unsupported')
    if host.startswith('[') and host.endswith(']'):
        address = ipaddress.IPv6Address(host[1:-1])
        if address.ipv4_mapped is not None:
            raise ValueError('mapped IPv6 endpoints require separate IPv4 authority')
    else:
        address = ipaddress.IPv4Address(host)
    if address.is_unspecified:
        raise ValueError('wildcard addresses are unsupported')
    return address.packed + port.to_bytes(2, 'big')


_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')


def _name(value):
    """ASCII service labels only. No search suffix, trailing dot or IDNA."""
    if type(value) is not str or not 1 <= len(value) <= 253 or not value.isascii():
        raise ValueError('expected an ASCII service name')
    folded = value.lower()
    labels = folded.split('.')
    if labels[-1].isdecimal() or not all(_LABEL.fullmatch(label) for label in labels):
        raise ValueError('invalid service name')
    return folded


class NameGrants:
    """Immutable snapshot of one numeric answer per exact name, family and port."""

    def __init__(self, records=()):
        table = {}
        for name, peer in records:
            if type(peer) is not str or len(peer) > 53:
                raise ValueError('expected a numeric peer')
            wire = endpoint(peer)
            key = _name(name), 4 if len(wire) == 6 else 6, int.from_bytes(wire[-2:], 'big')
            if key in table:
                raise ValueError('duplicate service record')
            table[key] = wire
        self._table = MappingProxyType(table)

    def resolve(self, name, family, port):
        """Return core:net_address bytes. A record conveys no TCP rights."""
        if type(family) is not int or family not in (4, 6):
            raise ValueError('expected address family 4 or 6')
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError('expected port from 1 to 65535')
        answer = self._table.get((_name(name), family, port))
        if answer is None:
            raise PermissionError('service lookup not granted')
        return answer

    def require_peer(self, name, family, port, allowed):
        if self.resolve(name, family, port) != allowed:
            raise PermissionError('service address differs from outbound grant')

    def dial_grant(self, name, family, port, *, peer):
        """Narrow an independently supplied numeric host grant before launch."""
        if __package__:
            from .run import EndpointGrant
        else:
            from run import EndpointGrant
        grant = EndpointGrant(peer, None)
        self.require_peer(name, family, port, grant.peer)
        # The launcher checks the guest request before opening a socket and
        # checks the actual peer after connect. It never uses the name again.
        return grant


def named_target(request, records, peer):
    """Check all records before selecting the independently granted family."""
    entries = []
    for record in records:
        name, sep, address = record.partition('=')
        if not sep:
            raise ValueError('expected --name-record NAME=ENDPOINT')
        entries.append((name, address))
    name, port = _host_port(request)
    allowed = endpoint(peer)
    NameGrants(entries).require_peer(name, 4 if len(allowed) == 6 else 6, port, allowed)
    # Preserve the numeric launcher's capability and connected-peer checks.
    return peer
