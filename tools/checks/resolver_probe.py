"""Private offline resolution probe. Only the harness supplies an answer source."""
from collections.abc import Callable, Iterable
from dataclasses import dataclass
import re

from crank_lang.interpreter._network_policy import _NetworkPolicy


_MAX_ANSWERS = 64


def _query(host, service):
    # The probe uses exact ASCII labels and a numeric service. No suffix
    # search, wildcard expansion, IDNA conversion or service database.
    if (type(host) is not str or not 1 <= len(host) <= 253 or
            not all(re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label)
                    for label in host.split('.'))):
        raise ValueError("invalid host")
    if type(service) is not int or not 1 <= service <= 65535:
        raise ValueError("expected a nonzero numeric service")
    return host, service


def _grants(queries):
    return frozenset(_query(host, service) for host, service in queries)


@dataclass(frozen=True)
class _Resolver:
    queries: frozenset[tuple[str, int]]
    _policy: _NetworkPolicy
    _lookup: Callable[[str, int], Iterable[bytes]]

    def __post_init__(self):
        object.__setattr__(self, "queries", _grants(self.queries))
        object.__setattr__(self, "_policy", _NetworkPolicy(outbound=self._policy.outbound))

    def restrict(self, queries, policy):
        return _Resolver(self.queries & _grants(queries), self._policy.restrict(policy), self._lookup)

    def resolve(self, host, service):
        if _query(host, service) not in self.queries:
            raise PermissionError("lookup not granted")
        # No partial answer escapes, even when a later candidate is denied
        # or the provider raises while producing the rest of the response.
        checked = []
        port = service.to_bytes(2, 'big')
        for answer in self._lookup(host, service):
            # One lookahead distinguishes an exact fit from overflow. Count
            # duplicates too, so a repeating iterator cannot avoid the bound.
            if len(checked) == _MAX_ANSWERS:
                raise ValueError("too many resolver answers")
            wire = self._policy.connect(answer)
            if wire[-2:] != port:
                raise PermissionError("service changed")
            checked.append(wire)
        if not checked:
            raise LookupError("no endpoints")
        return tuple(checked)
