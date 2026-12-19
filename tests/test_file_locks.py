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
        source.write_text('#include "c_file_locks_runtime.h"\n'
                          'int probe(int file) { return uni_file_try_lock(file); }\n')
        wasm = self.root / 'lock.wasm'
        subprocess.run(['clang', '--target=wasm32', '-nostdlib', '-Wl,--no-entry', '-Wl,--export=probe',
                        '-I' + str(ROOT / 'runtime/c'), str(source), '-o', str(wasm)], check=True, timeout=30)
        script = """
const assert = require('node:assert/strict');
const mod = new WebAssembly.Module(require('node:fs').readFileSync(process.argv[1]));
assert.deepEqual(WebAssembly.Module.imports(mod), []);
const {probe} = new WebAssembly.Instance(mod).exports;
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
