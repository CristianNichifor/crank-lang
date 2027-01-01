"""Interpreter host_dir_lock owns one description, never an unlinkable marker."""
import errno
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.interpreter import file_locks as locks, os_dirs
from crank_lang.interpreter.runtime import Interpreter


SUPPORTED = sys.platform in ('linux', 'darwin') and os_dirs.SUPPORTED and hasattr(locks.fcntl, 'flock')


class WriterLockTests(unittest.TestCase):
    def test_unavailable_never_opens_or_falls_back(self):
        with patch.object(locks, 'fcntl', None), patch.object(os_dirs, 'beneath') as walk:
            self.assertEqual(locks.open_writer_lock(-1, b'lock'), -15)
            walk.assert_not_called()

    def test_only_working_directory_may_omit_a_descriptor(self):
        with patch.object(os_dirs, 'beneath') as walk:
            for handle in (-2, None, False, 1 << 31):
                self.assertEqual(locks.open_writer_lock(handle, b'lock'), os_dirs.INVALID_PATH)
            walk.assert_not_called()


@unittest.skipUnless(SUPPORTED, 'requires flock and directory descriptors')
class WriterDescriptionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.directory)
        self.path = self.root / 'lock'
        self.vm = Interpreter.__new__(Interpreter)
        self.vm.expr = lambda arg: arg
        self.vm.checker = SimpleNamespace(call_parts=lambda node: (node.name, node.args))

    def host(self, name, *args):
        return self.vm.dispatch_call(SimpleNamespace(name=name, args=args, attrs={}))

    def acquire(self):
        return self.host('host_dir_lock', self.directory, b'lock')

    def test_persistent_name_noninheritance_and_final_close(self):
        self.path.write_bytes(b'preserve')
        held = self.acquire()
        self.assertGreater(held, 2)
        try:
            self.assertFalse(os.get_inheritable(held))
            duplicate = os.dup(held)
            self.addCleanup(os.close, duplicate)
        finally:
            self.assertEqual(self.host('host_file_close', held), 0)
        self.assertEqual(self.acquire(), -14)
        self.assertEqual(self.path.read_bytes(), b'preserve')

    def test_trap_releases_only_live_locks(self):
        def guest(_):
            first = self.acquire()
            self.assertGreater(first, 2)
            self.assertEqual(self.host('host_file_close', first), 0)
            replacement = os.open(self.path, os.O_RDONLY)
            self.addCleanup(os.close, replacement)
            self.replacement = replacement
            self.assertGreater(self.acquire(), 2)
            self.assertEqual(self.acquire(), -14)
            raise RuntimeError('trap')

        self.vm.invoke = guest
        with self.assertRaisesRegex(RuntimeError, 'trap'):
            self.vm.test(None)
        os.fstat(self.replacement)
        held = self.acquire()
        self.assertGreater(held, 2)
        os.close(held)
        self.assertTrue(self.path.is_file())

    def test_rejected_candidates_closed_once(self):
        for code, result in ((errno.EAGAIN, -14), (errno.ENOTSUP, -15),
                             (errno.EACCES, os_dirs.DENIED), (errno.EIO, os_dirs.FAILED)):
            with (self.subTest(code=code), patch.object(locks.fcntl, 'flock',
                  side_effect=[InterruptedError(), OSError(code, 'refused')]) as attempt,
                  patch.object(os, 'close', wraps=os.close) as close):
                self.assertEqual(self.acquire(), result)
                handle, flags = attempt.call_args.args
                self.assertEqual(flags, locks.fcntl.LOCK_EX | locks.fcntl.LOCK_NB)
                close.assert_called_once_with(handle)
                with self.assertRaises(OSError):
                    os.fstat(handle)
                os.fstat(self.directory)

    def test_beneath_rejects_links_and_nonregular_files(self):
        (self.root / 'link').symlink_to(self.path)
        os.mkfifo(self.path)
        for path, expected in ((b'link', os_dirs.LINK), (b'lock', os_dirs.NOT_REGULAR),
                               (b'../lock', os_dirs.INVALID_PATH), (b'/lock', os_dirs.INVALID_PATH)):
            with self.subTest(path=path):
                self.assertEqual(locks.open_writer_lock(self.directory, path), expected)
