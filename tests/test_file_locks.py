"""Private whole-file lock adapters contend on the held object across processes."""
import errno
import os
import selectors
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.interpreter import file_locks as locks

ROOT = Path(__file__).resolve().parents[1]
SUPPORTED = sys.platform in ('linux', 'darwin')
C_PROBE = r'''
#define _DEFAULT_SOURCE 1
#define _CRT_SECURE_NO_WARNINGS 1
#include <stdio.h>
#ifdef _WIN32
#include <io.h>
#define fileno _fileno
#endif
#include "c_file_locks_runtime.h"
int main(int argc, char **argv) {
#if defined(__linux__) || defined(__APPLE__)
    /* Node passes an inherited copy of the held file as descriptor 3. */
    if (argc == 1) {
        printf("%d\n", uni_file_try_lock(3));
        return 0;
    }
#endif
    if (argc != 2 && argc != 3) return 2;
    FILE *file = fopen(argv[1], "r+b");
    if (!file) return 2;
    int handle = fileno(file);
    if (fseek(file, 1, SEEK_SET)) return 3;
    int status = uni_file_try_lock(handle);
    if (ftell(file) != 1) return 3;
    printf("%d\n", status); fflush(stdout);
    if (argc == 3 && getchar() == EOF) return 4;
    if (fclose(file)) return 5;
    printf("closed\n"); fflush(stdout);
    if (argc == 3 && getchar() == EOF) return 4;
    if (uni_file_try_lock(-1) != UNI_LOCK_FAILED) return 6;
#if defined(__linux__) || defined(__APPLE__)
    if (uni_file_try_lock(handle) != UNI_LOCK_FAILED) return 6;
#endif
    return 0;
}
'''


class FileLockPrototypeTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.path = self.root / 'file.bin'
        self.path.write_bytes(b'abc')

    def compile_probe(self):
        source = self.root / 'probe.c'
        source.write_text(C_PROBE)
        exe = self.root / ('probe.exe' if os.name == 'nt' else 'probe')
        run = subprocess.run(['clang', '-std=c11', '-Wall', '-Wextra', '-Werror',
                              '-I' + str(ROOT / 'runtime/c'), str(source), '-o', str(exe)],
                             capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr.decode())
        return exe

    def probe(self, exe, path):
        run = subprocess.run([exe, path], capture_output=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr.decode())
        return run.stdout.splitlines()

    def test_interpreter_and_native_contend_until_close(self):
        exe = self.compile_probe()
        with self.path.open('r+b') as handle:
            handle.seek(1)
            status = locks.try_lock(handle.fileno())
            if not SUPPORTED:
                self.assertEqual(status, locks.UNAVAILABLE)
                self.assertEqual(self.probe(exe, self.path), [b'-2', b'closed'])
                return
            self.assertEqual(status, locks.ACQUIRED)
            self.assertEqual(locks.try_lock(handle.fileno()), locks.ACQUIRED)
            self.assertEqual(handle.tell(), 1)
            self.assertEqual(self.probe(exe, self.path), [b'1', b'closed'])
            # The lock applies to an open object, even after moving its path.
            moved = self.root / 'moved.bin'
            self.path.rename(moved)
            self.path.write_bytes(b'other')
            self.assertEqual(self.probe(exe, moved), [b'1', b'closed'])
            self.assertEqual(self.probe(exe, self.path), [b'0', b'closed'])
            self.assertEqual(moved.read_bytes(), b'abc')
        self.assertEqual(self.probe(exe, moved), [b'0', b'closed'])

    def test_duplicate_keeps_description_locked_until_final_close(self):
        exe = self.compile_probe()
        with self.path.open('r+b') as handle:
            if not SUPPORTED:
                self.assertEqual(locks.try_lock(handle.fileno()), locks.UNAVAILABLE)
                self.assertEqual(self.probe(exe, self.path), [b'-2', b'closed'])
                return
            self.assertEqual(locks.try_lock(handle.fileno()), locks.ACQUIRED)
            duplicate = os.dup(handle.fileno())
            try:
                handle.close()
                self.assertEqual(self.probe(exe, self.path), [b'1', b'closed'])
            finally:
                os.close(duplicate)
        self.assertEqual(self.probe(exe, self.path), [b'0', b'closed'])

    @unittest.skipUnless(SUPPORTED, 'requires POSIX descriptor inheritance')
    def test_inherited_lock_contends_through_hardlink_until_child_exits(self):
        exe = self.compile_probe()
        alias = self.root / 'alias.bin'
        alias.hardlink_to(self.path)
        with self.path.open('r+b') as handle:
            fd = handle.fileno()
            self.assertEqual(locks.try_lock(fd), locks.ACQUIRED)
            child = 'import os, sys; os.fstat(int(sys.argv[1])); sys.stdin.buffer.read(1)'
            with subprocess.Popen([sys.executable, '-c', child, str(fd)], pass_fds=(fd,),
                                  stdin=subprocess.PIPE) as held:
                try:
                    handle.close()
                    self.path.unlink()
                    self.assertEqual(self.probe(exe, alias), [b'1', b'closed'])
                    held.communicate(b'x', timeout=10)
                    self.assertEqual(held.returncode, 0)
                finally:
                    if held.poll() is None:
                        held.kill()
        self.assertEqual(self.probe(exe, alias), [b'0', b'closed'])
        self.assertEqual(alias.read_bytes(), b'abc')

    def test_wasm_lock_unavailable_without_host_imports(self):
        source = self.root / 'lock.c'
        source.write_text('#include "c_file_update_runtime.h"\n'
                          'int probe(int file) { return uni_file_try_lock(file); }\n'
                          'int update(int dir, int rights) { int fd=-1;\n'
                          '    int status=uni_open_locked_update(dir,rights,0,0,&fd);\n'
                          '    int other=uni_open_locked_empty(dir,rights,0,0,&fd);\n'
                          '    int append=uni_open_locked_append(dir,rights,0,0,&fd);\n'
                          '    return fd==-1 && status==other && status==append ? status : 0; }\n')
        wasm = self.root / 'lock.wasm'
        subprocess.run(['clang', '--target=wasm32', '-nostdlib', '-Wl,--no-entry', '-Wl,--export=probe', '-Wl,--export=update',
                        '-I' + str(ROOT / 'runtime/c'), str(source), '-o', str(wasm)], check=True, timeout=30)
        script = """
const assert = require('node:assert/strict');
const mod = new WebAssembly.Module(require('node:fs').readFileSync(process.argv[1]));
assert.deepEqual(WebAssembly.Module.imports(mod), []);
const {probe, update} = new WebAssembly.Instance(mod).exports;
assert.equal(update(3, 1), -5);
assert.equal(update(-1, 3), -1);
assert.equal(update(3, 3), -2);
assert.equal(probe(-1), -1);
assert.equal(probe(0), -2);
assert.equal(probe(4), -2);
"""
        subprocess.run(['node', '-e', script, wasm], check=True, timeout=15)

    def test_node_provider_results_and_errors(self):
        adapter = ROOT / 'runtime/js/wasm-node-locks.mjs'
        script = """
import assert from 'node:assert/strict';
import {openSync, closeSync} from 'node:fs';
const {tryFileLock} = await import(process.argv[1]);
const fd = openSync('file.bin', 'r+');
try {
    assert.equal(tryFileLock(fd), -2);
    for (const invalid of [-1, 1.5, 0x80000000]) {
        assert.equal(tryFileLock(invalid, () => 0), -1);
    }
    for (const status of [0, 1, -1, -2, -5]) {
        assert.equal(tryFileLock(fd, held => held === fd ? status : 17), status);
    }
    for (const expected of [0, 1, -5]) {
        let attempts = 0;
        const result = tryFileLock(fd, held => {
            assert.equal(held, fd);
            if (++attempts <= 2) throw {code: 'EINTR'};
            if (expected === 1) throw {code: 'EAGAIN'};
            if (expected === -5) throw {code: 'EACCES'};
            return 0;
        });
        assert.equal(result, expected);
        assert.equal(attempts, 3);
    }
    for (const invalid of [false, 17, '0', undefined]) {
        assert.equal(tryFileLock(fd, () => invalid), -1);
    }
    for (const [code, expected] of [['EACCES', -5], ['EPERM', -5], ['EROFS', -5],
                                  ['ENOSYS', -2], ['ENOTSUP', -2], ['EOPNOTSUPP', -2],
                                  ['EIO', -1], ['EAGAIN', 1], ['EWOULDBLOCK', 1]]) {
        assert.equal(tryFileLock(fd, () => { throw {code}; }), expected);
    }
} finally {
    closeSync(fd);
}
assert.equal(tryFileLock(fd, () => 0), -1);
"""
        subprocess.run(['node', '--input-type=module', '-e', script, adapter.as_uri()],
                       cwd=self.root, check=True, timeout=20)

    @unittest.skipUnless(SUPPORTED, 'requires POSIX descriptor inheritance')
    def test_node_provider_locks_the_inherited_description(self):
        exe = self.compile_probe()
        adapter = ROOT / 'runtime/js/wasm-node-locks.mjs'
        script = """
import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {openSync, closeSync, readSync} from 'node:fs';
const {tryFileLock} = await import(process.argv[1]);
const lock = fd => {
    const run = spawnSync(process.argv[2], [], {stdio: ['ignore', 'pipe', 'pipe', fd]});
    assert.equal(run.status, 0);
    assert.match(run.stdout.toString(), /^(0|1)$/m);
    return Number(run.stdout);
};
const a = openSync('file.bin', 'r+'), b = openSync('file.bin', 'r+');
const byte = Buffer.alloc(1);
assert.equal(readSync(a, byte), 1);
assert.equal(tryFileLock(a, lock), 0);
assert.equal(tryFileLock(a, lock), 0);
assert.equal(tryFileLock(b, lock), 1);
assert.equal(readSync(a, byte), 1);
assert.equal(byte.toString(), 'b');
closeSync(a);
assert.equal(tryFileLock(a, lock), -1);
assert.equal(tryFileLock(b, lock), 0);
closeSync(b);
"""
        subprocess.run(['node', '--input-type=module', '-e', script, adapter.as_uri(), exe],
                       cwd=self.root, check=True, timeout=20)
        self.assertEqual(self.probe(exe, self.path), [b'0', b'closed'])

    def test_node_locked_update_and_empty(self):
        if sys.platform == 'linux':
            os.mkfifo(self.root / 'fifo')
        subprocess.run(['node', ROOT / 'tests/support/file-lock-node.mjs', self.compile_probe()],
                       cwd=self.root, check=True, timeout=30)

    def test_native_close_releases_before_process_exit(self):
        exe = self.compile_probe()
        if not SUPPORTED:
            self.assertEqual(self.probe(exe, self.path), [b'-2', b'closed'])
            return
        with subprocess.Popen([exe, self.path, 'hold'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as held:
            try:
                # Wait for the child to acquire and later close its descriptor,
                # without assuming a scheduling delay or waiting indefinitely.
                with selectors.DefaultSelector() as ready:
                    ready.register(held.stdout, selectors.EVENT_READ)
                    self.assertTrue(ready.select(10), 'native acquisition timed out')
                    self.assertEqual(held.stdout.readline(), b'0\n')
                    with self.path.open('r+b') as contender:
                        self.assertEqual(locks.try_lock(contender.fileno()), locks.BUSY)
                        held.stdin.write(b'\n')
                        held.stdin.flush()
                        self.assertTrue(ready.select(10), 'native close timed out')
                        self.assertEqual(held.stdout.readline(), b'closed\n')
                        self.assertIsNone(held.poll())
                        self.assertEqual(locks.try_lock(contender.fileno()), locks.ACQUIRED)
                    held.stdin.write(b'\n')
                    held.stdin.flush()
                    self.assertEqual(held.wait(timeout=10), 0)
            finally:
                if held.poll() is None:
                    held.kill()

    @unittest.skipUnless(SUPPORTED or os.name == 'nt', 'requires flock or Windows byte-range locks')
    def test_native_lock_contract(self):
        source = ROOT / 'tests/support/file-lock-contract.c'
        exe = self.root / 'contract.exe'
        subprocess.run(['clang', '-std=c11', '-Wall', '-Wextra', '-Werror',
                        '-I', ROOT / 'runtime/c', source, '-o', exe], check=True, timeout=30)
        subprocess.run([exe], cwd=self.root, check=True, timeout=10)
        self.assertEqual(self.path.read_bytes(), b'abc')

    def test_invalid_lock_inputs_fail_before_host_calls(self):
        from crank_lang.interpreter import os_dirs
        with mock.patch.object(os, 'fstat') as stat, mock.patch.object(os_dirs, 'beneath') as walk:
            for handle in (None, True, 3.5, '3', -1, 1 << 31):
                with self.subTest(handle=handle):
                    self.assertEqual(locks.try_lock(handle), locks.FAILED)
                    self.assertEqual(locks._open_locked_empty(handle, 3, b'file'), (locks.FAILED, None))
            for rights in (3.0, '3'):
                with self.subTest(rights=rights):
                    self.assertEqual(locks._open_locked_empty(3, rights, b'file'), (locks.DENIED, None))
            stat.assert_not_called()
            walk.assert_not_called()

    def test_invalid_and_unavailable_never_acquire(self):
        self.assertEqual(locks.try_lock(-1), locks.FAILED)
        with self.path.open('r+b') as handle:
            closed = handle.fileno()
            with mock.patch.object(locks, 'fcntl', None):
                self.assertEqual(locks.try_lock(closed), locks.UNAVAILABLE)
        if SUPPORTED:
            self.assertEqual(locks.try_lock(closed), locks.FAILED)
            with self.path.open('r+b') as handle:
                with mock.patch.object(locks.fcntl, 'flock', side_effect=OSError(errno.ENOTSUP, 'unsupported')):
                    self.assertEqual(locks.try_lock(handle.fileno()), locks.UNAVAILABLE)
                with mock.patch.object(locks.fcntl, 'flock', side_effect=OSError(errno.EACCES, 'denied')):
                    self.assertEqual(locks.try_lock(handle.fileno()), locks.DENIED)
                with mock.patch.object(locks.fcntl, 'flock', side_effect=[InterruptedError(), None]) as flock:
                    self.assertEqual(locks.try_lock(handle.fileno()), locks.ACQUIRED)
                    self.assertEqual(flock.call_count, 2)
            with open('/dev/null', 'rb') as device:
                self.assertEqual(locks.try_lock(device.fileno()), locks.FAILED)


@unittest.skipUnless(SUPPORTED, 'requires POSIX directory handles and flock')
class LockedUpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.exe = Path(folder.name) / 'update'
        subprocess.run(['clang', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-Wno-unused-function',
                        '-I', ROOT / 'runtime/c', ROOT / 'tests/support/file-update-probe.c', '-o', cls.exe],
                       check=True, timeout=30)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.directory)
        (self.root / 'sub').mkdir()
        self.file = self.root / 'sub/file'
        self.file.write_bytes(b'abc')

    def native(self, path=b'sub/file', rights=3, *, mode=None):
        command = [self.exe, str(self.directory), str(rights), path]
        if mode:
            command.append(mode)
        result = subprocess.run(command, pass_fds=(self.directory,), capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return int(result.stdout)

    def test_contended_update_preserves_bytes_and_close_releases(self):
        status, held = locks._open_locked_update(self.directory, 3, b'sub/file')
        self.assertEqual(status, locks.ACQUIRED)
        with os.fdopen(held, 'r+b', buffering=0) as owner:
            self.assertFalse(os.get_inheritable(held))
            self.assertEqual(owner.tell(), 0)
            self.assertEqual(owner.read(1), b'a')
            self.assertEqual(self.native(), locks.BUSY)
            self.assertEqual(self.file.read_bytes(), b'abc')
            self.assertEqual(owner.tell(), 1)
            owner.write(b'Y')
            self.assertEqual(self.file.read_bytes(), b'aYc')
            moved = self.root / 'moved'
            self.file.rename(moved)
            self.file.write_bytes(b'abc')
            self.assertEqual(self.native(b'moved'), locks.BUSY)
            self.assertEqual(self.native(), locks.ACQUIRED)
            self.assertEqual(self.file.read_bytes(), b'aXc')
            owner.write(b'Z')
            self.assertEqual(moved.read_bytes(), b'aYZ')
        self.assertEqual(self.native(b'moved'), locks.ACQUIRED)
        self.assertEqual(moved.read_bytes(), b'aXZ')

    def test_denial_precedes_lookup_and_never_creates_or_follows_links(self):
        from crank_lang.interpreter import os_dirs
        for rights in (0, 1, 2):
            with self.subTest(rights=rights), mock.patch.object(os_dirs, 'beneath') as walk:
                self.assertEqual(locks._open_locked_update(self.directory, rights, b'missing'), (locks.DENIED, None))
                walk.assert_not_called()
                self.assertEqual(self.native(b'missing', rights), locks.DENIED)
                self.assertEqual(self.native(b'sub/file', rights), locks.DENIED)
        self.assertEqual(locks._open_locked_update(-1, 3, b'sub/file'), (locks.FAILED, None))
        (self.root / 'link').symlink_to(self.file)
        (self.root / 'dir-link').symlink_to(self.file.parent)
        for path, expected in ((b'missing', os_dirs.NOT_FOUND), (b'link', os_dirs.LINK),
                               (b'dir-link/file', os_dirs.LINK), (b'../file', os_dirs.INVALID_PATH)):
            with self.subTest(path=path):
                self.assertEqual(locks._open_locked_update(self.directory, 3, path), (expected, None))
                self.assertEqual(self.native(path), expected)
        os.mkfifo(self.root / 'fifo')
        for path in (b'sub', b'fifo'):
            with self.subTest(path=path):
                self.assertLess(self.native(path), 0)
                status, handle = locks._open_locked_update(self.directory, 3, path)
                self.assertLess(status, 0)
                self.assertIsNone(handle)
        self.assertFalse((self.root / 'missing').exists())
        self.assertEqual(self.file.read_bytes(), b'abc')

    def test_unsuccessful_lock_closes_only_the_candidate(self):
        for status in (locks.BUSY, locks.DENIED, locks.UNAVAILABLE, locks.FAILED):
            with self.subTest(status=status), mock.patch.object(locks, 'try_lock', return_value=status) as attempt:
                self.assertEqual(locks._open_locked_update(self.directory, 3, b'sub/file'), (status, None))
                with self.assertRaises(OSError) as closed:
                    os.fstat(attempt.call_args.args[0])
                self.assertEqual(closed.exception.errno, errno.EBADF)
                os.fstat(self.directory)
                self.assertEqual(self.file.read_bytes(), b'abc')

    def test_walk_close_failure_preserves_candidate_and_lookup_results(self):
        from crank_lang.interpreter import os_dirs

        deep = self.root / 'sub/deep'
        deep.mkdir()
        (deep / 'file').hardlink_to(self.file)
        close = os.close
        recycled = []

        def late_directory_error(fd):
            if not os.path.isdir(fd):
                return close(fd)
            self.assertNotEqual(fd, self.directory)
            close(fd)
            # Simulate another opener reclaiming the slot before close reports EINTR.
            recycled.append(os.dup2(self.directory, fd, inheritable=False))
            raise InterruptedError(errno.EINTR, 'late close failure')

        def locked_open(name):
            try:
                with mock.patch.object(os, 'close', side_effect=late_directory_error):
                    result = locks._open_locked_update(self.directory, 3, name)
                self.assertEqual(len(recycled), 2)
                for fd in recycled:
                    self.assertTrue(os.path.sameopenfile(self.directory, fd))
                return result
            finally:
                for fd in set(recycled):
                    close(fd)
                recycled.clear()

        status, held = locked_open(b'sub/deep/file')
        self.assertEqual(status, locks.ACQUIRED)
        with os.fdopen(held, 'r+b') as owner:
            self.assertEqual(self.native(b'sub/deep/file'), locks.BUSY)
            self.assertEqual(locked_open(b'sub/deep/file'), (locks.BUSY, None))
            self.assertEqual(locked_open(b'sub/deep/missing'), (os_dirs.NOT_FOUND, None))
            self.assertEqual(owner.read(), b'abc')
        self.assertEqual(self.native(b'sub/deep/file'), locks.ACQUIRED)

    def test_locked_empty_contends_through_alias_before_truncating(self):
        alias = self.root / 'alias'
        alias.hardlink_to(self.file)
        with self.file.open('r+b') as owner:
            self.assertEqual(locks.try_lock(owner.fileno()), locks.ACQUIRED)
            self.assertEqual(self.native(b'alias', mode='empty'), locks.BUSY)
            with mock.patch.object(os, 'ftruncate') as truncate:
                self.assertEqual(locks._open_locked_empty(self.directory, 3, b'alias'), (locks.BUSY, None))
                truncate.assert_not_called()
            self.assertEqual(owner.read(), b'abc')
        self.assertEqual(self.native(b'alias', mode='empty'), locks.ACQUIRED)
        self.assertEqual(self.file.read_bytes(), b'X')
        self.assertTrue(alias.samefile(self.file))

    def test_locked_empty_follows_held_file_across_rename(self):
        truncate = os.ftruncate
        moved = self.root / 'moved'

        def replace_before_truncate(fd, size):
            if not moved.exists():
                self.file.rename(moved)
                self.file.write_bytes(b'replacement')
                raise InterruptedError(errno.EINTR, 'interrupted')
            self.assertEqual(self.native(b'moved', mode='empty'), locks.BUSY)
            self.assertEqual(moved.read_bytes(), b'abc')
            truncate(fd, size)

        with mock.patch.object(os, 'ftruncate', side_effect=replace_before_truncate) as attempt:
            status, held = locks._open_locked_empty(self.directory, 3, b'sub/file')
        self.assertEqual(status, locks.ACQUIRED)
        with os.fdopen(held, 'r+b', buffering=0) as owner:
            self.assertEqual(attempt.call_args_list, [mock.call(held, 0)] * 2)
            self.assertEqual(owner.tell(), 0)
            self.assertEqual(owner.read(), b'')
            owner.write(b'new')
            self.assertEqual(self.native(b'moved', mode='empty'), locks.BUSY)
            self.assertEqual(moved.read_bytes(), b'new')
        self.assertEqual(self.native(b'moved', mode='empty'), locks.ACQUIRED)
        self.assertEqual(self.file.read_bytes(), b'replacement')

    def test_locked_empty_failure_transfers_nothing_and_releases_lock(self):
        from crank_lang.interpreter import os_dirs
        for path, rights, expected in ((b'sub/file', 1, locks.DENIED), (b'missing', 3, os_dirs.NOT_FOUND)):
            with self.subTest(path=path):
                self.assertEqual(self.native(path, rights, mode='empty'), expected)
                self.assertEqual(locks._open_locked_empty(self.directory, rights, path), (expected, None))
        self.assertFalse((self.root / 'missing').exists())
        self.assertEqual(self.native(mode='deny'), locks.DENIED)
        with mock.patch.object(os, 'ftruncate', side_effect=[
                InterruptedError(errno.EINTR, 'interrupted'), OSError(errno.EACCES, 'denied')]) as attempt:
            self.assertEqual(locks._open_locked_empty(self.directory, 3, b'sub/file'), (locks.DENIED, None))
        with self.assertRaises(OSError) as closed:
            os.fstat(attempt.call_args.args[0])
        self.assertEqual(closed.exception.errno, errno.EBADF)
        self.assertEqual(self.file.read_bytes(), b'abc')
        self.assertEqual(self.native(mode='empty'), locks.ACQUIRED)

    def test_standard_slot_close_failure_discards_the_moved_candidate(self):
        from crank_lang.interpreter import os_dirs
        with (mock.patch.object(os_dirs, 'beneath', return_value=0),
              mock.patch.object(locks, 'fcntl') as provider,
              mock.patch.object(os, 'close', side_effect=[OSError(errno.EIO, 'close failed'), None]) as cleanup,
              mock.patch.object(locks, 'try_lock') as attempt):
            provider.fcntl.return_value = 41
            self.assertEqual(locks._open_locked_update(self.directory, 3, b'file'), (locks.FAILED, None))
            self.assertEqual(cleanup.call_args_list, [mock.call(0), mock.call(41)])
            attempt.assert_not_called()

    def test_refused_candidate_close_is_never_retried_on_a_reused_slot(self):
        (self.root / 'alias').hardlink_to(self.file)
        close = os.close
        for refused in ('lock', 'truncate'):
            with self.subTest(refused=refused):
                recycled = []

                def late_error(fd):
                    close(fd)
                    # Another opener may already own the number when close reports an error.
                    if not recycled:
                        recycled.append(os.dup2(self.directory, fd, inheritable=False))
                        raise InterruptedError(errno.EINTR, 'late close failure')

                expected = locks.BUSY if refused == 'lock' else locks.DENIED
                fault = (mock.patch.object(locks, 'try_lock', return_value=locks.BUSY)
                         if refused == 'lock' else
                         mock.patch.object(os, 'ftruncate', side_effect=PermissionError(errno.EACCES, 'denied')))
                try:
                    with fault, mock.patch.object(os, 'close', side_effect=late_error) as cleanup:
                        result = locks._open_locked_empty(self.directory, 3, b'alias')
                    self.assertEqual(result, (expected, None))
                    cleanup.assert_called_once_with(recycled[0])
                    self.assertTrue(os.path.sameopenfile(self.directory, recycled[0]))
                finally:
                    if recycled:
                        close(recycled[0])
                self.assertEqual(self.file.read_bytes(), b'abc')

    def test_locked_append_never_reads_or_overwrites_existing_bytes(self):
        alias = self.root / 'alias'
        alias.hardlink_to(self.file)
        status, held = locks._open_locked_append(self.directory, 3, b'sub/file')
        self.assertEqual(status, locks.ACQUIRED)
        try:
            self.assertFalse(os.get_inheritable(held))
            with self.assertRaises(OSError) as refused:
                os.read(held, 1)
            self.assertEqual(refused.exception.errno, errno.EBADF)
            for mode in ('append', 'empty', None):
                self.assertEqual(self.native(b'alias', mode=mode), locks.BUSY)
            self.assertEqual(self.file.read_bytes(), b'abc')
            os.lseek(held, 0, os.SEEK_SET)
            with alias.open('ab') as outsider:
                outsider.write(b'd')
            os.write(held, b'Y')
            self.assertEqual(self.file.read_bytes(), b'abcdY')
        finally:
            os.close(held)
        self.assertEqual(self.native(b'alias', mode='append'), locks.ACQUIRED)
        self.assertEqual(self.file.read_bytes(), b'abcdYX')

    def test_locked_append_requires_existing_file_and_full_directory_rights(self):
        from crank_lang.interpreter import os_dirs
        (self.root / 'link').symlink_to(self.file)
        for rights, path, expected in ((1, b'sub/file', locks.DENIED), (2, b'sub/file', locks.DENIED),
                                       (3, b'missing', os_dirs.NOT_FOUND), (3, b'link', os_dirs.LINK)):
            with self.subTest(rights=rights, path=path):
                self.assertEqual(locks._open_locked_append(self.directory, rights, path), (expected, None))
                self.assertEqual(self.native(path, rights, mode='append'), expected)
        self.assertFalse((self.root / 'missing').exists())
        self.assertEqual(self.file.read_bytes(), b'abc')
