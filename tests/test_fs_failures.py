"""Failures between open and transfer, and writes that stop making progress."""
import errno
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from crank_lang.interpreter import os_dirs

ROOT = Path(__file__).resolve().parents[1]
SUPPORT = ROOT / 'tests/support'


class FileFailureTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / 'held'
        self.path.write_bytes(b'abc')
        (self.root / 'sub').mkdir()
        (self.root / 'sub/nested').touch()

    def test_interpreter_releases_failed_open_once(self):
        close = os.close

        def late_close(fd):
            close(fd)
            raise InterruptedError()

        with (patch('os.fstat', side_effect=[InterruptedError(), OSError(errno.EIO, 'metadata')]) as query,
              patch('os.close', side_effect=late_close) as release):
            self.assertEqual(os_dirs.open_path(os.fsencode(self.path), False), os_dirs.FAILED)
        self.assertEqual(query.call_count, 2)
        candidate = query.call_args.args[0]
        release.assert_called_once_with(candidate)
        with self.assertRaises(OSError):
            os.fstat(candidate)

    @unittest.skipUnless(os_dirs.SUPPORTED, 'requires descriptor-relative opens')
    def test_interpreter_keeps_directory_after_discarding_candidate(self):
        directory = os.open(self.root, os.O_RDONLY)
        self.addCleanup(os.close, directory)
        stat = os.fstat
        for operation, name, expected in [('fstat', b'held', -1), ('ftruncate', b'held', -1),
                                          ('fchmod', b'fresh', -5)]:
            how = os_dirs.MODE + 0o600 if operation == 'fchmod' else os_dirs.EMPTY
            with (self.subTest(operation=operation),
                  patch('os.' + operation, side_effect=PermissionError(errno.EACCES, 'denied')) as attempt,
                  patch('os.unlink', side_effect=OSError(errno.EIO, 'unlink'))):
                self.assertEqual(os_dirs.create(directory, name, how), expected)
                with self.assertRaises(OSError) as closed:
                    stat(attempt.call_args.args[0])
                self.assertEqual(closed.exception.errno, errno.EBADF)
        os.fstat(directory)
        self.assertEqual(self.path.read_bytes(), b'abc')

    @unittest.skipUnless(os_dirs.SUPPORTED, 'requires descriptor-relative opens')
    def test_interpreter_exhaustion_releases_intermediate_directory(self):
        directory = os.open(self.root, os.O_RDONLY)
        self.addCleanup(os.close, directory)
        open_file = os.open

        def limited(name, *args, **kwargs):
            if name == b'nested':
                raise OSError(errno.EMFILE, 'no descriptors left')
            return open_file(name, *args, **kwargs)

        with patch('os.open', limited), patch('os.close', wraps=os.close) as release:
            self.assertEqual(os_dirs.open_beneath(directory, b'sub/nested', False), os_dirs.FAILED)
        self.assertEqual(release.call_count, 1)
        os.fstat(directory)
        with self.assertRaises(OSError):
            os.fstat(release.call_args.args[0])

    def test_interpreter_write_progress(self):
        for result, expected in [(0, -1), (OSError(errno.EIO, 'write'), -1), (2, 0)]:
            with self.subTest(result=result), patch('os.write', side_effect=[1, InterruptedError(), result]) as write:
                self.assertEqual(os_dirs.write(12, b''), 0)
                self.assertEqual(os_dirs.write(12, b'abc'), expected)
                self.assertEqual([bytes(c.args[1]) for c in write.call_args_list], [b'abc', b'bc', b'bc'])

    def test_interpreter_token_write_rechecks_before_retry(self):
        from crank_lang.interpreter.runtime import Interpreter

        # A live token encodes (deadline + 2) * 2 + 1. The test clock
        # token and uncancellable writes must never query the real clock.
        for token, ticks, results, expected, suffixes in (
                (9, [2], [], -2, []),
                (9, [0, OSError(errno.EIO, 'clock')], [1], -1, [b'abc']),
                (9, [1, 2], [1], -2, [b'abc']),
                (9, [0, 1, 2], [1, InterruptedError()], -2, [b'abc', b'bc']),
                (9, [0, 1], [1, 2], 0, [b'abc', b'bc']),
                (9, [0, 1], [1, OSError(errno.EIO, 'write')], -1, [b'abc', b'bc']),
                (8, [], [1, 2], 0, [b'abc', b'bc']),
                (0, [], [InterruptedError(), 3], 0, [b'abc', b'abc'])):
            with self.subTest(token=token, ticks=ticks, results=results), patch('os.write', side_effect=results) as write:
                vm = Mock()
                vm.checker.call_parts.return_value = ('host_file_write_cancel', [12, b'abc', token])
                vm.expr.side_effect = lambda value: value
                vm.monotonic_ns.side_effect = ticks
                self.assertEqual(Interpreter.dispatch_call(vm, Mock(attrs={})), expected)
                self.assertEqual(vm.monotonic_ns.call_count, len(ticks))
                self.assertEqual([bytes(c.args[1]) for c in write.call_args_list], suffixes)

    @unittest.skipUnless(os.name == 'posix', 'native openat requires POSIX')
    def test_native_interrupted_and_failed_open_checks(self):
        probe = self.root / 'probe'
        subprocess.run(['clang', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-Wno-unused-function',
                        '-I', ROOT / 'runtime/c', SUPPORT / 'fs-failures-probe.c', '-o', probe],
                       check=True, timeout=30)
        subprocess.run([probe], cwd=self.root, check=True, timeout=30)

    @unittest.skipUnless(sys.platform == 'linux', 'native Linux file write deadlines')
    def test_native_token_write_rechecks_before_retry(self):
        probe = self.root / 'token-write'
        subprocess.run(['clang', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-Wno-unused-function',
                        '-I', ROOT / 'runtime/c', SUPPORT / 'file-write-deadline.c', '-o', probe],
                       check=True, timeout=30)
        subprocess.run([probe], cwd=self.root, check=True, timeout=30)

    def test_node_descriptor_cleanup_and_write_progress(self):
        subprocess.run(['node', SUPPORT / 'fs-failures-node.mjs'], cwd=self.root, check=True, timeout=30)

    @unittest.skipUnless(os.name == 'posix', 'requires POSIX no-follow opens')
    def test_darwin_node_uses_only_single_names_in_the_working_directory(self):
        subprocess.run(['node', SUPPORT / 'fs-darwin-node.mjs'], cwd=self.root, check=True, timeout=30)

    @unittest.skipUnless(os.name == 'posix', 'requires descriptor-relative POSIX operations')
    def test_node_addon_keeps_directory_grant_after_rename(self):
        env = os.environ.copy()
        if not env.get('CRANK_NODE_DIR_ADDON'):
            node = Path(subprocess.check_output(['node', '-p', 'process.execPath'], text=True).strip())
            headers = node.parent.parent / 'include/node'
            if not (headers / 'node_api.h').is_file():
                self.skipTest('building the optional Node addon requires Node-API headers')
            addon = self.root / 'dir.node'
            flags = ['-bundle', '-undefined', 'dynamic_lookup'] if os.uname().sysname == 'Darwin' else ['-shared', '-fPIC']
            subprocess.run(['clang', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-Wno-unused-function',
                            *flags, '-I', headers, ROOT / 'runtime/js/wasm-node-dir.c', '-o', addon],
                           check=True, timeout=30)
            env['CRANK_NODE_DIR_ADDON'] = str(addon)
        subprocess.run(['node', SUPPORT / 'fs-node-dir.mjs'], cwd=self.root, env=env, check=True, timeout=30)
