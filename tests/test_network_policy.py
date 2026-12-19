"""Numeric policy model. No resolver, socket calls or ambient network rights."""
from ipaddress import ip_address
import unittest

from crank_lang.interpreter._network_policy import _NetworkPolicy


def endpoint(address, port):
    return ip_address(address).packed + port.to_bytes(2, "big")


class NetworkPolicyTests(unittest.TestCase):
    def test_exact_intersection_and_immutable_grants(self):
        first = endpoint("2001:db8::1", 443)
        second = endpoint("192.0.2.1", 443)
        extra = endpoint("192.0.2.1", 80)
        grants = [first, second]
        parent = _NetworkPolicy(outbound=grants)
        grants.append(extra)
        child = parent.restrict(_NetworkPolicy(outbound=[first, extra]))
        expanded = endpoint("2001:db8:0:0:0:0:0:1", 443)
        self.assertIs(child.connect(expanded), expanded)
        self.assertEqual(parent.connect(second), second)
        for wire in (second, extra, endpoint("2001:db8::1", 80)):
            with self.assertRaises(PermissionError):
                child.restrict(parent).connect(wire)
        with self.assertRaises(PermissionError):
            child.bind(first)

    def test_mapped_addresses_require_both_families_for_every_operation(self):
        mapped = endpoint("::ffff:192.0.2.1", 443)
        v4 = endpoint("192.0.2.1", 443)
        local = endpoint("::1", 80)
        for grants in ([], [v4], [mapped], [v4, mapped]):
            policy = _NetworkPolicy(grants, [local, *grants], grants)
            listener = policy.listener(local, local)
            for check in (policy.connect, policy.bind, listener.accept):
                with self.subTest(operation=check.__name__, grants=grants):
                    if len(grants) == 2:
                        self.assertIs(check(mapped), mapped)
                    else:
                        with self.assertRaises(PermissionError):
                            check(mapped)

    def test_ephemeral_assignment_and_separate_peer_restriction(self):
        requested = endpoint("127.0.0.1", 0)
        assigned = endpoint("127.0.0.1", 49152)
        alternate = endpoint("127.0.0.1", 49153)
        changed = endpoint("127.0.0.2", 49152)
        peer = endpoint("192.0.2.9", 50000)
        policy = _NetworkPolicy(local=[requested, assigned, alternate, changed], peers=[peer])
        listener = policy.listener(requested, assigned)
        self.assertEqual(listener.local, assigned)
        self.assertEqual(listener.accept(peer), peer)
        for before, after in ((requested, changed), (assigned, alternate), (requested, requested),
                              (requested, endpoint("127.0.0.1", 49154))):
            with self.assertRaises(PermissionError):
                policy.listener(before, after)
        restricted = policy.restrict(_NetworkPolicy(local=[assigned]))
        with self.assertRaises(PermissionError):
            restricted.listener(requested, assigned)
        with self.assertRaises(PermissionError):
            restricted.listener(assigned, assigned).accept(peer)
        with self.assertRaises(PermissionError):
            policy.connect(peer)

    def test_wildcard_and_zero_port_are_explicit_bind_only(self):
        for wire in (endpoint("::", 80), endpoint("0.0.0.0", 80), endpoint("::1", 0)):
            with self.assertRaises(PermissionError):
                _NetworkPolicy().bind(wire)
            policy = _NetworkPolicy([wire], [wire], [wire])
            self.assertIs(policy.bind(wire), wire)
            with self.assertRaises(PermissionError):
                policy.connect(wire)

    def test_rejects_malformed_or_mutable_wire_values(self):
        for wire in (bytes(5), bytes(17), bytes(19), bytearray(6), "127.0.0.1:443"):
            with self.assertRaises(ValueError):
                _NetworkPolicy(outbound=[wire])
            with self.assertRaises(ValueError):
                _NetworkPolicy().connect(wire)
