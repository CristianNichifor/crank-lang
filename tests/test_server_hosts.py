"""Server launcher and compiler boundaries without opening sockets or changing host limits."""
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from crank_lang.frontend.frontend import Fault, Token
from crank_lang.frontend.target_files import require_target_modules
from tools.connected_stream import _listen


class ServerHostTests(unittest.TestCase):
    def setUp(self):
        self.limits = Mock(RLIMIT_NOFILE=7, RLIM_INFINITY=-1)
        replacement = patch.dict(sys.modules, resource=self.limits)
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_only_the_macos_server_reserves_a_wake_pipe(self):
        self.limits.getrlimit.return_value = (64, 256)
        for host, needed in (("linux", 80), ("darwin", 82)):
            with self.subTest(host=host), patch.object(sys, "platform", host):
                self.limits.setrlimit.reset_mock()
                _listen.allow_descriptors(16)
                self.limits.setrlimit.assert_called_once_with(7, (needed, 256))

    def test_macos_keeps_a_sufficient_limit_and_reports_shortages(self):
        with patch.object(sys, "platform", "darwin"):
            for soft in (-1, 82, 100):
                self.limits.getrlimit.return_value = (soft, -1)
                _listen.allow_descriptors(16)
            self.limits.getrlimit.return_value = (80, 81)
            with self.assertRaisesRegex(ValueError, "needs 82 open descriptors, and the hard limit is 81"):
                _listen.allow_descriptors(16)
            self.limits.setrlimit.assert_not_called()
            self.limits.getrlimit.return_value = (80, -1)
            self.limits.setrlimit.side_effect = ValueError("system ceiling")
            with self.assertRaisesRegex(ValueError, "needs 82 open descriptors.*system ceiling"):
                _listen.allow_descriptors(16)

    def test_other_hosts_refuse_server_before_observing_limits(self):
        for host in ("win32", "freebsd14"):
            with self.subTest(host=host), patch.object(sys, "platform", host):
                with self.assertRaisesRegex(ValueError, "Linux and macOS only.*NoBackend"):
                    _listen.allow_descriptors(16)
        self.limits.getrlimit.assert_not_called()

    def test_target_diagnostic_points_to_both_native_hosts(self):
        token = Token("str", "core:server", 7, 20, 1, 8, "main.crk")
        checker = SimpleNamespace(target_restricted_imports={"core:server": token})
        require_target_modules(checker, "native")
        require_target_modules(checker, "wasm")  # hosted Wasm reports NoBackend at runtime
        for options in ({"wasi": True}, {"component": True}, {"profile": "freestanding"}):
            with self.subTest(options=options), self.assertRaises(Fault) as caught:
                require_target_modules(checker, "wasm", **options)
            diagnostic = caught.exception.diagnostic
            self.assertEqual(diagnostic.code, "E209")
            self.assertIs(diagnostic.token, token)
            self.assertIn("Linux or macOS (experimental)", diagnostic.hint)
            self.assertIn("crank-stream --listen", diagnostic.hint)
