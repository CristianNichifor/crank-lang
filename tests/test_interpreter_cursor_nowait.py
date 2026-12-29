"""Script Linux sequential deadline reads without real descriptors or sleeps."""
import errno
import stat
import unittest
from unittest.mock import Mock, call, patch

from crank_lang.interpreter import os_dirs
from crank_lang.interpreter.runtime import Interpreter


class CursorNowaitTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.host = Mock(RWF_NOWAIT=8, POSIX_FADV_WILLNEED=3, SEEK_CUR=1)
        self.host.uname.return_value.release = "5.11.0"
        self.host.fstat.return_value.st_mode = stat.S_IFREG
        self.host.read.return_value = b"f"
        self.host.lseek.return_value = 1 << 33
        self.time = Mock()
        self.time.monotonic_ns.side_effect = lambda: self.now
        self.time.sleep.side_effect = self.advance
        self.enterContext(patch.multiple(os_dirs, os=self.host, time=self.time, sys=Mock(platform="linux")))
        self.into = bytearray(b"xyz")

    def advance(self, seconds):
        self.now += round(seconds * 1000000000)

    def dispatch(self, deadline=1500000):
        vm = Mock()
        vm.monotonic_ns = self.time.monotonic_ns
        vm.expr.side_effect = lambda value: value
        args = [7, Mock(children=[self.into]), 2 * deadline + 5]
        vm.checker.call_parts.return_value = ("host_file_read_cancel", args)
        result = Interpreter.dispatch_call(vm, Mock(attrs={}))
        self.host.set_blocking.assert_not_called()
        self.host.pread.assert_not_called()
        return result

    def test_expiry_after_misses_keeps_destination_and_never_seeks_to_hint(self):
        self.host.preadv.side_effect = BlockingIOError(errno.EAGAIN, "cold")
        self.assertEqual(self.dispatch(), -2)
        self.assertEqual(self.into, b"xyz")
        self.assertEqual(self.time.sleep.call_args_list, [call(.001), call(.0005)])
        self.assertEqual(self.host.preadv.call_count, 2)
        self.host.fstat.assert_called_once_with(7)
        self.host.lseek.assert_called_once_with(7, 0, 1)
        self.host.posix_fadvise.assert_called_once_with(7, 1 << 33, 3, 3)
        self.host.read.assert_not_called()

    def test_retry_uses_the_current_cursor_even_after_hint_and_interruption(self):
        def read(handle, buffers, offset, flags):
            self.assertEqual((handle, offset, flags), (7, -1, 8))
            if self.host.preadv.call_count == 1:
                raise BlockingIOError(errno.EAGAIN, "cold")
            if self.host.preadv.call_count == 2:
                raise InterruptedError()
            self.now = 2000000
            buffers[0][:2] = b"ab"
            return 2

        self.host.preadv.side_effect = read
        self.host.lseek.side_effect = [InterruptedError(), 19]
        self.assertEqual(self.dispatch(), 2)
        self.assertEqual(self.into, b"abz")
        self.assertEqual(self.host.lseek.call_args_list, [call(7, 0, 1)] * 2)
        self.host.posix_fadvise.assert_called_once_with(7, 19, 3, 3)
        self.host.read.assert_not_called()

    def test_expiry_while_querying_cursor_stops_before_hint_or_fallback(self):
        self.host.preadv.side_effect = BlockingIOError(errno.EAGAIN, "cold")
        self.host.lseek.side_effect = lambda *args: self.advance(.002) or 3
        self.assertEqual(self.dispatch(), -2)
        self.host.posix_fadvise.assert_not_called()
        self.host.read.assert_not_called()

    def test_failure_to_observe_cursor_or_probe_support_uses_ordinary_read(self):
        self.host.preadv.side_effect = [OSError(errno.EOPNOTSUPP, "unsupported"),
                                       BlockingIOError(errno.EAGAIN, "cold")]
        self.host.lseek.side_effect = OSError(errno.ESPIPE, "no cursor")
        self.assertEqual(self.dispatch(), 1)
        self.host.lseek.assert_not_called()
        self.assertEqual(self.dispatch(), 1)
        self.assertEqual(self.host.read.call_args_list, [call(7, 3)] * 2)
        self.host.posix_fadvise.assert_not_called()

    def test_eof_and_io_error_do_not_trigger_retry_or_hint(self):
        self.host.preadv.side_effect = [0, OSError(errno.EIO, "failed")]
        self.assertEqual(self.dispatch(), 0)
        self.assertEqual(self.dispatch(), -1)
        self.host.read.assert_not_called()
        self.host.lseek.assert_not_called()
        self.assertEqual(self.into, b"xyz")


class LiveCursorTests(unittest.TestCase):
    def test_sequential_and_positioned_reads_share_a_descriptor(self):
        import os
        import sys
        import tempfile
        import time

        if sys.platform != "linux":
            self.skipTest("Linux deadline reads")
        with tempfile.TemporaryFile(buffering=0) as stream:
            stream.write(b"abcdefgh")
            stream.seek(1)
            handle = stream.fileno()
            token = 2 * (time.monotonic_ns() + 5000000000) + 5
            self.assertEqual(os_dirs.read_cancel(handle, 2, token, time.monotonic_ns), b"bc")
            self.assertEqual(stream.tell(), 3)
            self.assertEqual(os_dirs.read_at(handle, 2, 0, token=token, clock=time.monotonic_ns), b"ab")
            self.assertEqual(stream.tell(), 3)
            self.assertIsNone(os_dirs.read_cancel(handle, 2, 5, time.monotonic_ns))
            self.assertEqual(stream.tell(), 3)
            self.assertEqual(stream.read(2), b"de")
