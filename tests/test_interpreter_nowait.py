"""Simulate Linux cache misses and time passing without sleeping or using disk."""
import errno
import stat
import unittest
from unittest.mock import Mock, call, patch

from crank_lang.interpreter import os_dirs
from crank_lang.interpreter.runtime import Interpreter


class PositionedNowaitTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.host = Mock(RWF_NOWAIT=8, POSIX_FADV_WILLNEED=3)
        self.host.uname.return_value.release = "5.11.0-test"
        self.host.fstat.return_value.st_mode = stat.S_IFREG
        self.host.pread.return_value = b"f"
        self.time = Mock()
        self.time.monotonic_ns.side_effect = lambda: self.now
        self.time.sleep.side_effect = self.advance
        self.enterContext(patch.multiple(os_dirs, os=self.host, time=self.time, sys=Mock(platform="linux")))
        self.into = bytearray(b"xyz")
        self.offset = 1 << 32

    def advance(self, seconds):
        self.now += round(seconds * 1000000000)

    def dispatch(self, deadline=2500000):
        vm = Mock()
        vm.monotonic_ns = self.time.monotonic_ns
        vm.expr.side_effect = lambda value: value
        args = [7, Mock(children=[self.into]), self.offset, 2 * deadline + 5]
        vm.checker.call_parts.return_value = ("host_file_read_at_cancel", args)
        return Interpreter.dispatch_call(vm, Mock(attrs={}))

    def test_expiry_preserves_destination_and_caps_each_wait(self):
        self.host.preadv.side_effect = BlockingIOError(errno.EAGAIN, "cold")
        self.assertEqual(self.dispatch(), -2)
        self.assertEqual(self.into, b"xyz")
        self.assertEqual(self.time.sleep.call_args_list, [call(.001), call(.001), call(.0005)])
        self.assertEqual(self.host.preadv.call_count, 3)
        self.host.posix_fadvise.assert_called_once_with(7, self.offset, 3, 3)
        self.host.pread.assert_not_called()
        self.host.lseek.assert_not_called()

    def test_short_read_at_same_offset_wins_race_with_expiry(self):
        def read(handle, buffers, offset, flags):
            self.assertEqual((handle, offset, flags), (7, self.offset, 8))
            if self.host.preadv.call_count == 1:
                raise InterruptedError()
            if self.host.preadv.call_count == 2:
                raise BlockingIOError(errno.EAGAIN, "cold")
            self.now = 3000000
            buffers[0][:2] = b"ab"
            return 2

        self.host.preadv.side_effect = read
        self.host.posix_fadvise.side_effect = [InterruptedError(), None]
        self.assertEqual(self.dispatch(), 2)
        self.assertEqual(self.into, b"abz")
        self.assertEqual(self.host.posix_fadvise.call_count, 2)
        self.host.pread.assert_not_called()
        self.host.lseek.assert_not_called()

    def test_eof_and_io_error_do_not_trigger_fallback(self):
        self.host.preadv.side_effect = [0, OSError(errno.EIO, "failed")]
        self.assertEqual(self.dispatch(), 0)
        self.assertEqual(self.dispatch(), -1)
        self.assertEqual(self.into, b"xyz")
        self.host.pread.assert_not_called()
        self.host.posix_fadvise.assert_not_called()

    def test_expired_before_setup_or_during_hint(self):
        self.assertEqual(self.dispatch(0), -2)
        self.host.uname.assert_not_called()
        self.host.fstat.assert_not_called()
        self.host.preadv.side_effect = BlockingIOError(errno.EAGAIN, "cold")
        self.host.posix_fadvise.side_effect = lambda *args: self.advance(.003)
        self.into = bytearray(70000)
        self.assertEqual(self.dispatch(), -2)
        self.host.posix_fadvise.assert_called_once_with(7, self.offset, 65536, 3)
        self.time.sleep.assert_not_called()
        self.host.pread.assert_not_called()

    def test_unsupported_read_or_hint_falls_back_under_the_same_deadline(self):
        for code in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL, errno.EPERM):
            with self.subTest(code=code):
                self.host.preadv.side_effect = OSError(code, "unavailable")
                self.assertEqual(self.dispatch(), 1)
                self.assertEqual(self.into, b"fyz")
        self.host.preadv.side_effect = BlockingIOError(errno.EAGAIN, "cold")
        self.host.posix_fadvise.side_effect = OSError(errno.ENOSYS, "unavailable")
        self.assertEqual(self.dispatch(), 1)
        self.assertEqual(self.host.pread.call_args_list, [call(7, 3, self.offset)] * 5)

        def fail(*args):
            self.now = 2500000
            raise OSError(errno.EOPNOTSUPP, "unavailable")

        self.host.preadv.side_effect = fail
        self.assertEqual(self.dispatch(), -2)
        self.assertEqual(self.host.pread.call_count, 5)

    def test_old_or_unknown_kernel_nonregular_file_and_simulated_clock(self):
        for version in ("5.9.4", "5.10.100", "unknown"):
            self.host.uname.return_value.release = version
            self.assertEqual(self.dispatch(), 1)
        self.host.fstat.assert_not_called()
        self.host.uname.return_value.release = "6.2.0"
        self.host.fstat.return_value.st_mode = stat.S_IFIFO
        self.assertEqual(self.dispatch(), 1)
        self.host.fstat.return_value.st_mode = stat.S_IFREG
        self.assertEqual(os_dirs.read_at(7, 3, 1, token=9, clock=lambda: 0), b"f")
        self.host.preadv.assert_not_called()
