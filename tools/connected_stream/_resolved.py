"""Authorize one DNS lookup and a bounded choice of numeric TCP peers."""
import ipaddress
import time

if __package__:
    from ._names import _host_port, _name
    from ._resolver import system_lookup
    from .run import _NetworkPolicy, outbound_stream
else:
    from _names import _host_port, _name
    from _resolver import system_lookup
    from run import _NetworkPolicy, outbound_stream


def remaining(deadline):
    budget = deadline - time.monotonic()
    if budget <= 0:
        raise TimeoutError('resolved stream exceeded --timeout')
    return budget


def addresses(reply, family):
    if len(reply) != 130:
        raise ValueError('invalid resolver reply')
    status, count = reply[:2]
    if status == 3:
        raise OSError('resolver returned no addresses')
    if status == 4:
        raise OSError('resolver returned more than eight addresses')
    if status == 5:
        raise TimeoutError('resolver lookup timed out')
    if status:
        raise OSError('resolver lookup failed')
    if not 1 <= count <= 8 or any(reply[2 + count * 16:]):
        raise ValueError('invalid resolver reply')

    width = 4 if family == 4 else 16
    found = []
    for offset in range(2, 2 + count * 16, 16):
        address = ipaddress.ip_address(reply[offset:offset + width])
        if (any(reply[offset + width:offset + 16])
                or family == 6 and address.ipv4_mapped is not None
                or address in found):
            raise ValueError('invalid resolver address')
        found.append(address)
    return found


class ResolveGrant:
    def __init__(self, request, allowed, attempts):
        self.name, self.port = _host_port(request)
        self.query = _name(self.name)
        if not allowed or any('%' in address for address in allowed):
            raise ValueError('use --allow-address with an unscoped IP address or CIDR')
        self.allowed = tuple(ipaddress.ip_network(address) for address in allowed)
        self.family = self.allowed[0].version
        if any(network.version != self.family for network in self.allowed):
            raise ValueError('--allow-address entries must use the same address family')
        if not 1 <= attempts <= 8:
            raise ValueError('--resolve-attempts must be between 1 and 8')
        self.attempts = attempts

    def connect(self, session, deadline):
        reply = system_lookup(self.query, self.family, timeout=remaining(deadline))
        remaining(deadline)
        candidates = [address for address in addresses(reply, self.family)
                      if not address.is_unspecified and any(address in network for network in self.allowed)]
        if not candidates:
            raise PermissionError('resolver returned no addresses covered by --allow-address')

        for address in candidates[:self.attempts]:
            peer = address.packed + self.port.to_bytes(2, 'big')
            policy = _NetworkPolicy(outbound=[peer])
            budget = remaining(deadline)
            try:
                return session.enter_context(outbound_stream(peer, policy, budget))
            except PermissionError:
                raise
            except OSError as exc:
                last_error = exc
        remaining(deadline)
        raise last_error
