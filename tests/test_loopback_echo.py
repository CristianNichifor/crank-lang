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
        cls.policy = run.fixture_policy()

    def test_denial_precedes_connect_or_guest_handoff(self):
        for outbound, peers in (([], self.policy.peers), (self.policy.outbound, [])):
            policy = _NetworkPolicy(local=self.policy.local, outbound=outbound, peers=peers)
            with self.subTest(outbound=bool(outbound)):
                with self.assertRaises(PermissionError), run.pair(policy):
                    self.fail("ungranted stream escaped")

    def test_rejects_unexpected_request_before_transfer_and_closes_both_ends(self):
        with self.assertRaisesRegex(ValueError, 'unexpected Crank request'), run.pair(self.policy) as (client, peer):
            with patch.object(socket.socket, 'send', side_effect=AssertionError):
                run._exchange(client, peer, run.REQUEST + b'x', 'echo')
        self.assertEqual(client._socket.fileno(), -1)
        self.assertEqual(peer._socket.fileno(), -1)

    @unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'requires Clang and Node')
    def test_checked_echo_and_guest_rejections_on_all_backends(self):
        expected = {'echo': 0, 'truncated': 2, 'corrupt': 3}
        with tempfile.TemporaryDirectory() as folder:
            results = run.run(folder, expected)
        for mode, status in expected.items():
            with self.subTest(mode=mode):
                self.assertEqual(results[mode], dict.fromkeys(
                    ('interpreter', 'native', 'clang-wasm', 'direct-wasm'), status))
