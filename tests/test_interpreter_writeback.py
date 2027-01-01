"""Interpreter parity for advisory range writeback and data-only sync."""
import errno
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from crank_lang.interpreter import os_dirs
from crank_lang.interpreter.runtime import Interpreter


class FileBarrierTests(unittest.TestCase):
    def setUp(self):
        self.host = Mock()
        self.platform = Mock(platform="linux")
        self.libc = Mock()
        self.ctypes = Mock()
        self.ctypes.CDLL.return_value = self.libc
        self.submit = self.libc.sync_file_range
        self.submit.return_value = 0
        self.enterContext(patch.multiple(os_dirs, os=self.host, sys=self.platform))
        self.enterContext(patch.dict(sys.modules, {"ctypes": self.ctypes}))
        os_dirs._range_writer.cache_clear()
        self.addCleanup(os_dirs._range_writer.cache_clear)

    def tearDown(self):
        self.host.fsync.assert_not_called()
        self.host.lseek.assert_not_called()
        self.host.open.assert_not_called()
        self.host.close.assert_not_called()

    def dispatch(self, name, *args):
        vm = Mock()
        vm.expr.side_effect = lambda value: value
        vm.checker.call_parts.return_value = (name, args)
        result = Interpreter.dispatch_call(vm, Mock(attrs={}))
        self.assertEqual(vm.expr.call_args_list, [call(arg) for arg in args])
        return result

    def test_submit_only_and_retry_same_large_range(self):
        offset, length = 1 << 40, (1 << 63) - 1 - (1 << 40)
        self.submit.side_effect = [-1, 0]
        self.ctypes.get_errno.return_value = errno.EINTR
        self.assertEqual(self.dispatch("host_file_writeback", 7, offset, length), 0)
        self.ctypes.CDLL.assert_called_once_with(None, use_errno=True)
        self.assertEqual(self.submit.argtypes, (self.ctypes.c_int, self.ctypes.c_int64,
                                                self.ctypes.c_int64, self.ctypes.c_uint))
        self.assertEqual(self.submit.call_args_list, [call(7, offset, length, 2)] * 2)
        self.host.fdatasync.assert_not_called()

    def test_data_sync_retries_the_held_descriptor_only(self):
        self.host.fdatasync.side_effect = [InterruptedError(), None]
        self.assertEqual(self.dispatch("host_file_sync_data", 71), 0)
        self.assertEqual(self.host.fdatasync.call_args_list, [call(71)] * 2)
        self.ctypes.CDLL.assert_not_called()

    def test_failure_is_distinct_from_unsupported(self):
        self.submit.return_value = -1
        for code, expected in ((errno.ENOSYS, -13), (errno.EINVAL, -13),
                               (getattr(errno, "EOPNOTSUPP", errno.ENOSYS), -13),
                               (errno.EIO, -1), (errno.EBADF, -1), (errno.EPERM, -1)):
            with self.subTest(code=code):
                self.ctypes.get_errno.return_value = code
                self.host.fdatasync.side_effect = OSError(code, "failed")
                self.assertEqual(os_dirs.writeback(3, 5, 6), expected)
                self.assertEqual(os_dirs.sync_data(3), expected)
        self.assertEqual(self.submit.call_count, 6)
        self.assertEqual(self.host.fdatasync.call_count, 6)

    def test_invalid_ranges_and_handles_precede_platform_checks(self):
        for platform in ("linux", "win32", "darwin"):
            self.platform.platform = platform
            for offset, length in ((0, 0), (-1, 1), (1, -1), (1 << 63, 1),
                                   (0, 1 << 63), ((1 << 63) - 1, 1), (1, (1 << 64) - 1)):
                self.assertEqual(os_dirs.writeback(11, offset, length), -1)
            for handle in (-1, 1 << 31):
                self.assertEqual(os_dirs.writeback(handle, 0, 1), -1)
                self.assertEqual(os_dirs.sync_data(handle), -1)
        self.ctypes.CDLL.assert_not_called()
        self.host.fdatasync.assert_not_called()

    def test_missing_platform_and_providers_do_not_sync(self):
        for platform in ("darwin", "win32"):
            self.platform.platform = platform
            self.assertEqual(os_dirs.writeback(7, 0, 1), -13)
            self.assertEqual(os_dirs.sync_data(7), -13)
        self.ctypes.CDLL.assert_not_called()
        self.host.fdatasync.assert_not_called()
        self.platform.platform = "linux"
        del self.libc.sync_file_range
        del self.host.fdatasync
        self.assertEqual(os_dirs.writeback(7, 0, 1), -13)
        self.assertEqual(os_dirs.sync_data(7), -13)


class HeldFileTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Linux file operations")
    def test_regular_file_preserves_position_and_contents(self):
        with tempfile.TemporaryFile() as file:
            file.write(b"abcdef")
            file.flush()
            file.seek(4)
            handle = file.fileno()
            self.assertIn(os_dirs.writeback(handle, 1, 2), (0, -13))
            self.assertEqual(os.lseek(handle, 0, os.SEEK_CUR), 4)
            self.assertIn(os_dirs.sync_data(handle), (0, -13))
            self.assertEqual(os.lseek(handle, 0, os.SEEK_CUR), 4)
            self.assertEqual(os.pread(handle, 6, 0), b"abcdef")
