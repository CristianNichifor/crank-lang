"""One fixed-size Crank frame via borrowed streams and a real TCP peer."""
import shutil
import socket
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.interpreter._network_policy import _NetworkPolicy
from tools.checks.loopback_echo import run


class LoopbackEchoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policies = {family: run.fixture_policy(family) for family in (socket.AF_INET, socket.AF_INET6)}

    def test_denial_precedes_connect_even_with_other_family_granted(self):
        for family, policy in self.policies.items():
            other = socket.AF_INET if family == socket.AF_INET6 else socket.AF_INET6
            for outbound in ([], self.policies[other].outbound):
                denied = _NetworkPolicy(local=policy.local, outbound=outbound, peers=policy.peers)
                with self.subTest(family=family, other_granted=bool(outbound)):
                    with patch.object(socket.socket, 'connect', side_effect=AssertionError) as connect:
                        with self.assertRaises(PermissionError), run.pair(denied, family):
                            self.fail("ungranted stream escaped")
                        connect.assert_not_called()

    def test_peer_denial_precedes_guest_handoff(self):
        for family, policy in self.policies.items():
            denied = _NetworkPolicy(local=policy.local, outbound=policy.outbound)
            with self.subTest(family=family), self.assertRaises(PermissionError), run.pair(denied, family):
                self.fail("ungranted peer escaped")

    def test_rejects_unexpected_request_before_transfer_and_closes_both_ends(self):
        for family, policy in self.policies.items():
            with self.subTest(family=family):
                with self.assertRaisesRegex(ValueError, 'unexpected Crank request'), run.pair(policy, family) as pair:
                    client, peer = pair
                    with patch.object(socket.socket, 'send', side_effect=AssertionError):
                        run._exchange(client, peer, run.REQUEST + b'x', 'echo')
                self.assertEqual(client._socket.fileno(), -1)
                self.assertEqual(peer._socket.fileno(), -1)

    @unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'requires Clang and Node')
    def test_checked_echo_and_guest_rejections_on_all_backends(self):
        expected = {'echo': 0, 'truncated': 2, 'corrupt': 3}
        families = []

        def exchange(client, peer, request, mode):
            family = client._socket.family
            self.assertEqual(peer._socket.family, family)
            self.assertEqual(client._socket.getpeername(), peer._socket.getsockname())
            self.assertEqual(client._socket.getpeername()[0], '::1' if family == socket.AF_INET6 else '127.0.0.1')
            families.append(family)
            original(client, peer, request, mode)

        original = run._exchange
        with tempfile.TemporaryDirectory() as folder, patch.object(run, '_exchange', exchange):
            results = run.run(folder, expected)
        backends = ('interpreter', 'native', 'clang-wasm', 'direct-wasm')
        self.assertEqual(set(results), set(self.policies))
        for family in self.policies:
            self.assertEqual(families.count(family), len(backends) * len(expected))
            for mode, status in expected.items():
                with self.subTest(family=family, mode=mode):
                    self.assertEqual(results[family][mode], dict.fromkeys(backends, status))
