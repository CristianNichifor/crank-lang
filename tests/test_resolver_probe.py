"""Injected answers only. Neither DNS nor a socket is needed by these tests."""
from ipaddress import ip_address
import unittest
from unittest.mock import Mock

from crank_lang.interpreter._network_policy import _NetworkPolicy
from tools.checks.resolver_probe import _Resolver


def endpoint(address, port=443):
    return ip_address(address).packed + port.to_bytes(2, 'big')


QUERY = ('api.example', 443)
V4 = endpoint('192.0.2.1')
V6 = endpoint('2001:db8::1')


class ResolverProbeTests(unittest.TestCase):
    def test_exact_pair_checked_before_lookup(self):
        lookup = Mock(return_value=[V4])
        grants = [QUERY, ('other.example', 80)]
        resolver = _Resolver(grants, _NetworkPolicy(outbound=[V4]), lookup)
        grants.append(('api.example', 80))
        for denied in [('api.example', 80), ('other.example', 443), ('API.example', 443),
                       ('sub.api.example', 443), ('example', 443)]:
            with self.subTest(query=denied), self.assertRaises(PermissionError):
                resolver.resolve(*denied)
        lookup.assert_not_called()
        self.assertEqual(resolver.resolve(*QUERY), (V4,))
        lookup.assert_called_once_with(*QUERY)

    def test_malformed_grants_and_requests(self):
        lookup = Mock()
        policy = _NetworkPolicy()
        resolver = _Resolver([QUERY], policy, lookup)
        for query in [('', 443), ('api.example.', 443), ('*.example', 443), ('a..b', 443),
                      ('a\0b', 443), ('é.example', 443), ('a' * 64, 443), ('a', True),
                      ('a', 'https'), ('a', 0), ('a', 65536), ('a', 443.0)]:
            with self.subTest(query=query):
                with self.assertRaises(ValueError):
                    resolver.resolve(*query)
                with self.assertRaises(ValueError):
                    _Resolver([query], policy, lookup)
        lookup.assert_not_called()

    def test_restriction_cannot_restore_queries_or_numeric_destinations(self):
        other = ('other.example', 443)
        lookup = Mock(return_value=[V4])
        broad = _NetworkPolicy(outbound=[V4, V6])
        parent = _Resolver([QUERY, other], broad, lookup)
        child = parent.restrict([QUERY], _NetworkPolicy(outbound=[V6]))
        again = child.restrict(parent.queries, broad)
        with self.assertRaises(PermissionError):
            again.resolve(*other)
        lookup.assert_not_called()
        with self.assertRaises(PermissionError):
            again.resolve(*QUERY)
        self.assertEqual(parent.resolve(*other), (V4,))
        lookup.return_value = [V6]
        self.assertEqual(again.resolve(*QUERY), (V6,))

    def test_all_candidates_checked_before_any_can_be_consumed(self):
        wrong_service = endpoint('192.0.2.1', 80)
        wildcard = endpoint('::')
        denied = endpoint('192.0.2.2')
        policy = _NetworkPolicy(outbound=[V4, wrong_service, wildcard], local=[denied], peers=[denied])
        for bad, expected in [(wrong_service, PermissionError), (wildcard, PermissionError),
                              (denied, PermissionError), (bytes(5), ValueError), (bytearray(V4), ValueError)]:
            with self.subTest(answer=bad):
                resolver = _Resolver([QUERY], policy, Mock(return_value=iter([V4, bad])))
                consumed = []
                with self.assertRaises(expected):
                    consumed.extend(resolver.resolve(*QUERY))
                self.assertEqual(consumed, [])

    def test_mapped_ipv6_does_not_bypass_dual_grant(self):
        mapped = endpoint('::ffff:192.0.2.1')
        lookup = Mock(return_value=[mapped])
        for allowed in ([mapped], [V4]):
            with self.assertRaises(PermissionError):
                _Resolver([QUERY], _NetworkPolicy(outbound=allowed), lookup).resolve(*QUERY)
        resolver = _Resolver([QUERY], _NetworkPolicy(outbound=[mapped, V4]), lookup)
        self.assertIs(resolver.resolve(*QUERY)[0], mapped)

    def test_snapshot_and_changed_answers(self):
        answers = [V6, V4]
        lookup = Mock(return_value=answers)
        resolver = _Resolver([QUERY], _NetworkPolicy(outbound=answers), lookup)
        first = resolver.resolve(*QUERY)
        answers[:] = [endpoint('192.0.2.2')]
        self.assertEqual(first, (V6, V4))
        lookup.assert_called_once_with(*QUERY)
        with self.assertRaises(PermissionError):
            resolver.resolve(*QUERY)

    def test_answer_limit_counts_duplicates_and_stops_after_one_lookahead(self):
        consumed = []

        def repeated():
            for i in range(66):
                consumed.append(i)
                yield V4

        lookup = Mock(side_effect=[(V4 for _ in range(64)), repeated()])
        resolver = _Resolver([QUERY], _NetworkPolicy(outbound=[V4]), lookup)
        self.assertEqual(resolver.resolve(*QUERY), (V4,) * 64)
        with self.assertRaisesRegex(ValueError, "too many"):
            resolver.resolve(*QUERY)
        self.assertEqual(len(consumed), 65)

    def test_no_fallback_for_empty_or_failed_response(self):
        def interrupted():
            yield V4
            raise TimeoutError

        lookup = Mock(side_effect=[[], interrupted()])
        resolver = _Resolver([QUERY], _NetworkPolicy(outbound=[V4]), lookup)
        with self.assertRaises(LookupError):
            resolver.resolve(*QUERY)
        with self.assertRaises(TimeoutError):
            resolver.resolve(*QUERY)
        self.assertEqual(lookup.call_count, 2)
