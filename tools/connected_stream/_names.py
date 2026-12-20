"""Private host adapter for exact local service records. No OS resolver."""
import re
from types import MappingProxyType

from tools.connected_stream.run import EndpointGrant, endpoint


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

    def dial_grant(self, name, family, port, *, peer):
        """Narrow an independently supplied numeric host grant before launch."""
        answer = self.resolve(name, family, port)
        grant = EndpointGrant(peer, None)
        if answer != grant.peer:
            raise PermissionError('service address differs from outbound grant')
        # The launcher checks the guest request before opening a socket and
        # checks the actual peer after connect. It never uses the name again.
        return grant
