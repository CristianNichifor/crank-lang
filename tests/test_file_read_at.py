"""Positioned reads use the held file, including on hosts without os.pread."""
import ctypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from crank_lang.interpreter import os_dirs


ROOT = Path(__file__).resolve().parents[1]


class PositionedReadTests(unittest.TestCase):
    def test_short_read_large_offset_and_sequential_cursor(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                held = Path(folder) / 'held'
                held.write_bytes(b'abcd')
                result = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend,
                                         ROOT / 'tests/fixtures/fs-read-at.crk'],
                                        cwd=folder, capture_output=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                self.assertEqual(result.stdout.splitlines(), [b'ok'])
                # On Windows, an outstanding CRT open can prevent deletion.
                held.unlink()

    def test_windows_handle_ownership_on_failures(self):
        # Exercise the Windows branch on every host without modifying os globally.
        kernel, crt = Mock(), Mock()
        kernel.GetFileType.return_value = 1
        kernel.ReOpenFile.return_value = 93
        crt.get_osfhandle.return_value = 71
        crt.open_osfhandle.return_value = 24
        host = Mock(spec=['name', 'O_RDONLY', 'O_BINARY', 'SEEK_SET', 'lseek', 'read', 'close'])
        host.name, host.O_RDONLY, host.O_BINARY, host.SEEK_SET = 'nt', 0, 0x8000, 0
        with (patch.object(os_dirs, 'os', host), patch.dict(sys.modules, msvcrt=crt),
              patch.object(ctypes, 'WinDLL', return_value=kernel, create=True)):
            with self.assertRaises(OSError):
                os_dirs.read_at(11, 5, 1 << 63)
            crt.get_osfhandle.assert_not_called()
            kernel.GetFileType.return_value = 3  # pipe
            with self.assertRaises(OSError):
                os_dirs.read_at(11, 5, 0)
            kernel.ReOpenFile.assert_not_called()
            kernel.GetFileType.return_value = 1
            crt.open_osfhandle.side_effect = OSError('no free descriptor')
            with self.assertRaises(OSError):
                os_dirs.read_at(11, 5, 0)
            kernel.ReOpenFile.assert_called_once_with(71, 0x80000000, 7, 0)
            kernel.CloseHandle.assert_called_once_with(93)
            host.close.assert_not_called()
            crt.open_osfhandle.side_effect = None
            # A deadline crossing during setup still releases the temporary
            # descriptor. An interrupted read retries without reopening it.
            kernel.ReOpenFile.reset_mock()
            self.assertIsNone(os_dirs.read_at(11, 5, 1, token=9, clock=Mock(side_effect=[0, 2])))
            host.read.assert_not_called()
            host.close.assert_called_once_with(24)
            host.read.side_effect = [InterruptedError(), b"x"]
            self.assertEqual(os_dirs.read_at(11, 5, 1, token=9, clock=Mock(side_effect=[0, 0, 1])), b"x")
            self.assertEqual(kernel.ReOpenFile.call_count, 2)
            self.assertEqual(host.close.call_count, 2)
            host.close.reset_mock()
            host.lseek.reset_mock()
            host.read.side_effect = OSError('read failed')
            with self.assertRaises(OSError):
                os_dirs.read_at(11, 5, 1 << 32)
            host.lseek.assert_called_once_with(24, 1 << 32, os.SEEK_SET)
            host.close.assert_called_once_with(24)
            kernel.CloseHandle.assert_called_once_with(93)


class PositionedDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.vm = Mock()
        self.vm.expr.side_effect = lambda value: value
        self.into = bytearray(b"xyz")
        self.pread = self.enterContext(patch("os.pread", create=True, return_value=b"a"))
        self.seek = self.enterContext(patch("os.lseek"))

    def dispatch(self, ticks, token=9):
        from crank_lang.interpreter.runtime import Interpreter

        # A live token of 9 expires at 2 ns.
        self.vm.monotonic_ns.side_effect = ticks
        args = [12, Mock(children=[self.into]), 1 << 32, token]
        self.vm.checker.call_parts.return_value = ("host_file_read_at_cancel", args)
        result = Interpreter.dispatch_call(self.vm, Mock(attrs={}))
        self.seek.assert_not_called()
        return result

    def test_expiry_before_first_attempt_and_retry_keeps_destination(self):
        self.assertEqual(self.dispatch([2]), -2)
        self.pread.assert_not_called()
        self.pread.side_effect = InterruptedError()
        self.assertEqual(self.dispatch([0, 2]), -2)
        self.pread.assert_called_once_with(12, 3, 1 << 32)
        self.assertEqual(self.into, b"xyz")

    def test_retry_uses_the_same_offset_and_keeps_a_completed_short_read(self):
        self.pread.side_effect = [InterruptedError(), b"ab"]
        self.assertEqual(self.dispatch([0, 1]), 2)
        self.assertEqual([attempt.args for attempt in self.pread.call_args_list], [(12, 3, 1 << 32)] * 2)
        self.assertEqual(self.into, b"abz")

    def test_eof_and_hard_failure_keep_their_status(self):
        self.pread.side_effect = [b"", OSError("read failed")]
        self.assertEqual(self.dispatch([0]), 0)
        self.assertEqual(self.dispatch([1]), -1)
        self.assertEqual(self.into, b"xyz")

    def test_non_linux_sequential_retry_checks_the_original_deadline(self):
        with patch.object(os_dirs, "sys", Mock(platform="darwin")), patch("os.read", side_effect=InterruptedError()) as read:
            self.assertIsNone(os_dirs.read_cancel(12, 3, 9, Mock(side_effect=[0, 2])))
            read.assert_called_once_with(12, 3)

    def test_fixed_clock_and_unbounded_tokens_skip_the_clock(self):
        self.assertEqual(self.dispatch([], token=8), 1)
        self.assertEqual(self.dispatch([], token=0), 1)
        self.vm.monotonic_ns.assert_not_called()
