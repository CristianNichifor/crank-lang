"""Server launcher and compiler boundaries without opening sockets or changing host limits."""
from contextlib import nullcontext, redirect_stderr
from io import StringIO
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from crank_lang.frontend.frontend import Fault, Token
from crank_lang.frontend.target_files import require_target_modules
from tools.connected_stream import _listen, run


class ServerHostTests(unittest.TestCase):
    def setUp(self):
        self.limits = Mock(RLIMIT_NOFILE=7, RLIM_INFINITY=-1)
        replacement = patch.dict(sys.modules, resource=self.limits)
        replacement.start()
        self.addCleanup(replacement.stop)

    def launcher(self, host, places, *options, server=True):
        self.output = StringIO()
        self.listener = Mock()
        self.listener.fileno.return_value = 18
        self.listener.getsockname.return_value = ("127.0.0.1", 9000)
        typed = SimpleNamespace(source_native_only_token=None)
        with (
            patch.object(sys, "platform", host),
            patch.object(_listen.signal, "signal"),
            patch.object(_listen, "lowered", return_value=(typed, {"listen"})),
            patch.object(_listen, "serves", return_value=server),
            patch.object(run, "guest_directory", return_value=nullcontext(".")),
            patch.object(_listen, "built") as self.build,
            patch.object(_listen, "bound_listener", return_value=nullcontext(self.listener)) as self.bind,
            patch.object(_listen, "launch", return_value=0) as self.launch,
            redirect_stderr(self.output),
        ):
            return _listen.main(["--listen", "127.0.0.1:0", "--accept-from", "127.0.0.0/8",
                                 "--max-connections", str(places), "--files", ".", "main.crk", *options])

    def test_linux_maximum_reaches_the_server_grant_without_narrowing(self):
        for options, each in (((), 1_000_000), (("--max-per-address", "250000"), 250_000)):
            with self.subTest(each=each):
                self.limits.getrlimit.return_value = (1024, 1_000_064)
                self.limits.setrlimit.reset_mock()
                self.assertEqual(self.launcher("linux", 1_000_000, *options), 0)
                self.limits.setrlimit.assert_called_once_with(7, (1_000_064, 1_000_064))
                self.assertEqual(self.bind.call_args.args[-1], 1_000_000)
                self.assertEqual(self.launch.call_args.args[4:7], (
                    f"2,18,1000000,{each},9000,127.0.0.1,127.0.0.0/8", None, "CRANK_SERVE"))

    def test_macos_keeps_its_ten_thousand_places_with_wake_pipe(self):
        self.limits.getrlimit.return_value = (64, 10_066)
        self.assertEqual(self.launcher("darwin", 10_000), 0)
        self.limits.setrlimit.assert_called_once_with(7, (10_066, 10_066))
        self.assertEqual(self.launch.call_args.args[4], "2,18,10000,10000,9000,127.0.0.1,127.0.0.0/8")

    def test_windows_grant_requires_opt_in_and_respects_the_limited_table(self):
        flag = "--experimental-windows-server"
        self.assertEqual(self.launcher("win32", 512, flag, "--max-per-address", "3"), 0)
        self.assertEqual(self.bind.call_args.args[-1], 512)
        # start_windows replaces this listener descriptor with its share pipe
        # and adds a stop event once the child is launched.
        self.assertEqual(self.launch.call_args.args[4:7], (
            "2,18,512,3,9000,127.0.0.1,127.0.0.0/8", None, "CRANK_SERVE"))
        self.limits.getrlimit.assert_not_called()
        self.limits.setrlimit.assert_not_called()

    def test_windows_experiment_rejects_bad_requests_before_build_or_bind(self):
        flag = "--experimental-windows-server"
        for host, places, options, server, message in (
                ("win32", 8, (), True, flag),
                ("win32", 513, (flag,), True, "up to 512)"),
                ("win32", 8, (flag,), False, "requires core:server"),
                ("linux", 8, (flag,), True, "requires native Windows"),
                ("darwin", 8, (flag,), True, "requires native Windows")):
            with self.subTest(host=host, places=places, server=server):
                with self.assertRaises(SystemExit):
                    self.launcher(host, places, *options, server=server)
                self.assertIn(message, self.output.getvalue())
                self.build.assert_not_called()
                self.bind.assert_not_called()
                self.launch.assert_not_called()

    def test_limits_are_checked_before_changing_descriptors_or_binding(self):
        for host, places, options, server, message in (
                ("linux", 1_000_001, (), True, "up to 1000000)"),
                ("darwin", 10_001, (), True, "up to 10000)"),
                ("linux", 9, (), False, "1 <= N <= 8"),
                ("linux", 1_000_000, ("--max-per-address", "1000001"), True, "--max-per-address N needs"),
                ("linux", 1_000_000, ("--accept-from", "0.0.0.0/0"), True, "requires --max-per-address")):
            with self.subTest(host=host, places=places, options=options):
                with self.assertRaises(SystemExit) as failed:
                    self.launcher(host, places, *options, server=server)
                self.assertEqual(failed.exception.code, 2)
                self.assertIn(message, self.output.getvalue())
                self.build.assert_not_called()
                self.bind.assert_not_called()
        self.limits.getrlimit.assert_not_called()
        self.limits.setrlimit.assert_not_called()

    def test_linux_descriptor_shortage_stops_before_build_and_bind(self):
        self.limits.getrlimit.return_value = (1024, 1_000_063)
        with self.assertRaises(SystemExit) as failed:
            self.launcher("linux", 1_000_000)
        self.assertEqual(failed.exception.code, 1)
        self.assertIn("needs 1000064 open descriptors, and the hard limit is 1000063", self.output.getvalue())
        self.limits.setrlimit.assert_not_called()
        self.build.assert_not_called()
        self.bind.assert_not_called()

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

    def test_target_diagnostic_names_native_hosts_and_windows_opt_in(self):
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
            self.assertIn("--experimental-windows-server", diagnostic.hint)
