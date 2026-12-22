"""Timestamp adapters and guest queries of held regular files."""
import errno
import os
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

from crank_lang.interpreter import os_dirs
from scripts.check_wasi import wasi_command

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / 'tests/support/fs-timestamps-probe.c'
NODE_FILES = ROOT / 'runtime/js/wasm-node-files.mjs'
TIMES = (1_234_567_890, -123_456_789, -1)


def held_file(folder, requested):
    path = folder / 'held'
    path.write_bytes(b'abc')
    os.utime(path, ns=(requested, requested))
    return path, path.stat().st_mtime_ns


class FileTimestampTests(unittest.TestCase):
    def test_guest_signed_metadata_and_position(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                requested = -123456789 if sys.platform == 'linux' else 1234567890125000000
                path, expected = held_file(Path(folder), requested)
                output = self.run_ok([sys.executable, ROOT / 'crank', 'run', '--backend', backend,
                                      ROOT / 'tests/fixtures/fs-modified.crk'], folder)
                self.assertEqual(output, f'3 {expected}\n'.encode())
                self.assertEqual(path.read_bytes(), b'abc')

    def test_guest_wasi_preopen_and_no_grant(self):
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                out = Path(folder) / 'out'
                self.run_ok([sys.executable, ROOT / 'crank', 'build', ROOT / 'tests/fixtures/fs-modified.crk',
                             '--target', 'wasm', '--wasm-backend', backend, '--wasi', '-o', out], folder)
                _, expected = held_file(Path(folder), 1234567890125000000)
                runner = ['node', ROOT / 'tools/wasi-run.mjs']
                module = out / 'module.wasm'
                self.assertEqual(self.run_ok([*runner, f'--dir={folder}::.', module], folder),
                                 f'3 {expected}\n'.encode())
                denied = subprocess.run([*runner, module], cwd=folder, capture_output=True, timeout=60)
                self.assertEqual(denied.returncode, 1)
                self.assertIn(b'no access to this path', denied.stdout)

    def test_guest_provider_errors_and_endpoints(self):
        script = """
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const {instantiate} = await import(process.argv[1]);
const module = readFileSync(process.argv[2]);
const limit = 1n << 63n;
for (const [result, expected] of [
    [undefined, 'Error.Unavailable'],
    [{status: -5}, 'Error.PermissionDenied'],
    [{status: -1}, 'Error.ReadFailed'],
    [{status: 0, nanos: limit}, 'Error.Unavailable'],
    [{status: 0, nanos: -limit - 1n}, 'Error.Unavailable'],
    [{status: 0, nanos: -limit}, '3 -9223372036854775808'],
    [{status: 0, nanos: limit - 1n}, '3 9223372036854775807'],
    [{status: 0, nanos: -1n}, '3 -1'],
]) {
    let output = '', closed = 0;
    const files = {
        openPath() { return 73; },
        read(fd, into) { into[0] = 98; return 1; },
        size(fd) { assert.equal(fd, 73); return 3n; },
        close(fd) { assert.equal(fd, 73); ++closed; return 0; },
    };
    if (result) files.modifiedNs = fd => { assert.equal(fd, 73); return result; };
    const instance = await instantiate(module, text => { output += text; }, {files});
    assert.equal(instance.exports.uni_run(), 0);
    assert.equal(output.trim(), expected);
    assert.equal(closed, 1);
}
"""
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                out = Path(folder) / 'out'
                self.run_ok([sys.executable, ROOT / 'crank', 'build', ROOT / 'tests/fixtures/fs-modified.crk',
                             '--target', 'wasm', '--wasm-backend', backend, '-o', out], folder)
                self.run_ok(['node', '--input-type=module', '-e', script,
                             (NODE_FILES.parent / 'wasm-runtime.mjs').as_uri(), out / 'module.wasm'], folder)

    def run_ok(self, command, folder):
        run = subprocess.run(command, cwd=folder, stdin=subprocess.DEVNULL,
                             capture_output=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr.decode())
        return run.stdout

    def compile_probe(self, folder, wasm=False):
        target = folder / ('probe.wasm' if wasm else 'probe.exe' if os.name == 'nt' else 'probe')
        flags = ['--target=wasm32', '-nostdlib', '-ffreestanding', '-fno-builtin',
                 '-Wl,--no-entry', '-Wl,--export=_start', '-Wl,--export-memory'] if wasm else []
        self.run_ok(['clang', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                     *flags, '-I', ROOT / 'runtime/c', PROBE, '-o', target], folder)
        return target

    def test_interpreter_reads_held_object_with_no_position_change(self):
        for requested in TIMES:
            with self.subTest(requested=requested), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                path, expected = held_file(folder, requested)
                with path.open('rb') as rd, os.fdopen(os.open(path, os.O_WRONLY), 'wb') as wr:
                    self.assertEqual(rd.read(1), b'a')
                    wr.seek(2)
                    self.assertEqual(os_dirs.modified_ns(rd.fileno()), (0, expected))
                    self.assertEqual(os_dirs.modified_ns(wr.fileno()), (0, expected))
                    self.assertEqual(wr.tell(), 2)
                    if os.name != 'nt':
                        path.rename(folder / 'old')
                        path.write_bytes(b'replacement')
                        self.assertEqual(os_dirs.modified_ns(rd.fileno()), (0, expected))
                    self.assertEqual(rd.read(1), b'b')
                    fd = rd.fileno()
                self.assertEqual(os_dirs.modified_ns(fd), (-1, None))
        self.assertEqual(os_dirs.modified_ns(-1), (-1, None))

    def test_interpreter_retries_only_interrupted_metadata_queries(self):
        with patch('os.fstat') as query:
            for handle in (True, None, 1.5, '3', 1 << 31):
                with self.subTest(handle=handle):
                    self.assertEqual(os_dirs.modified_ns(handle), (-1, None))
            query.assert_not_called()
        info = SimpleNamespace(st_mode=stat.S_IFREG, st_mtime_ns=-1)
        for outcome, expected in ((info, (0, -1)), (PermissionError(errno.EACCES, 'denied'), (-5, None)),
                                  (OSError(errno.EBADF, 'closed'), (-1, None))):
            with self.subTest(expected=expected), patch('os.fstat', side_effect=[
                    InterruptedError(), InterruptedError(), outcome]) as query:
                self.assertEqual(os_dirs.modified_ns(3), expected)
                self.assertEqual(query.call_args_list, [call(3)] * 3)

    def test_interpreter_descriptor_reuse_and_surviving_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            path, expected = held_file(folder, TIMES[0])
            other = folder / 'other'
            other.write_bytes(b'xyz')
            os.utime(other, ns=(60_000_000_000, 60_000_000_000))
            replacement = other.stat().st_mtime_ns
            self.assertNotEqual(expected, replacement)
            with path.open('rb', buffering=0) as original, other.open('rb', buffering=0) as source:
                slot = original.fileno()
                self.assertEqual(original.read(1), b'a')
                self.assertEqual(os_dirs.modified_ns(slot), (0, expected))
                with os.fdopen(os.dup(slot), 'rb', buffering=0) as retained:
                    os.dup2(source.fileno(), slot, inheritable=False)
                    self.assertEqual(os_dirs.modified_ns(slot), (0, replacement))
                    self.assertEqual(original.read(1), b'x')
                    self.assertEqual(source.read(1), b'y')
                    self.assertEqual(os_dirs.modified_ns(retained.fileno()), (0, expected))
                    self.assertEqual(retained.read(1), b'b')

    def test_interpreter_unsupported_and_failed_queries(self):
        for code, expected in ((errno.EACCES, -5), (errno.EPERM, -5), (errno.EROFS, -5),
                               (errno.ENOSYS, -2), (errno.ENOTSUP, -2), (errno.EOVERFLOW, -2),
                               (errno.EIO, -1)):
            with self.subTest(errno=code), patch('os.fstat', side_effect=OSError(code, 'probe')):
                self.assertEqual(os_dirs.modified_ns(3), (expected, None))
        with patch('os.fstat', side_effect=OverflowError('timestamp overflow')):
            self.assertEqual(os_dirs.modified_ns(3), (-2, None))
        for value in (None, 1 << 63, -(1 << 63) - 1):
            with self.subTest(value=value), patch('os.fstat', return_value=SimpleNamespace(st_mode=stat.S_IFREG, st_mtime_ns=value)):
                self.assertEqual(os_dirs.modified_ns(3), (-2, None))
        with patch('os.fstat', return_value=SimpleNamespace(st_mode=stat.S_IFDIR, st_mtime_ns=0)):
            self.assertEqual(os_dirs.modified_ns(3), (-2, None))
        for value in (-(1 << 63), -1, 0, (1 << 63) - 1):
            with self.subTest(value=value), patch('os.fstat', return_value=SimpleNamespace(st_mode=stat.S_IFREG, st_mtime_ns=value)):
                self.assertEqual(os_dirs.modified_ns(3), (0, value))

    def test_windows_descriptor_adapter_with_mock_crt_and_handles(self):
        mock = PROBE.parent / 'win-time-mock'
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            exe = folder / 'check.exe'
            self.run_ok(['clang', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                         '-I', mock, '-I', ROOT / 'runtime/c', mock / 'check.c', '-o', exe], folder)
            self.run_ok([exe], folder)

    def test_native_conversion_and_held_file(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            probe = self.compile_probe(folder)
            result = self.run_ok([probe], folder).strip()
            if os.name == 'nt' and result == b'conversion-only':
                self.skipTest('Windows descriptor checks require the Microsoft CRT')
            self.assertEqual(result, b'ok')
            for requested in TIMES:
                with self.subTest(requested=requested), tempfile.TemporaryDirectory() as files:
                    root = Path(files)
                    path, expected = held_file(root, requested)
                    self.assertEqual(self.run_ok([probe, str(expected)], root).strip(), b'ok')
                    if os.name == 'nt':
                        self.assertEqual(path.read_bytes(), b'abc')
                    else:
                        self.assertEqual(path.read_bytes(), b'replacement')
                        self.assertEqual((root / 'old').read_bytes(), b'abc')

    def test_node_retries_only_interrupted_metadata_queries(self):
        script = """
import assert from 'node:assert/strict';
const {fileModifiedNs} = await import(process.argv[1]);
for (const handle of [true, null, 1.5, '3', 0x80000000]) {
    let calls = 0;
    assert.deepEqual(fileModifiedNs(handle, () => { ++calls; }), {status: -1});
    assert.equal(calls, 0);
}
assert.deepEqual(fileModifiedNs(3, () => { throw null; }), {status: -1});
for (const [code, expected] of [[null, {status: 0, nanos: -1n}], ['EACCES', {status: -5}], ['EBADF', {status: -1}]]) {
    const attempts = [];
    const result = fileModifiedNs(3, (held, options) => {
        attempts.push([held, options.bigint]);
        if (attempts.length <= 2) throw {code: 'EINTR'};
        if (code) throw {code};
        return {isFile: () => true, mtimeNs: -1n};
    });
    assert.deepEqual(result, expected);
    assert.deepEqual(attempts, [[3, true], [3, true], [3, true]]);
}
"""
        self.run_ok(['node', '--input-type=module', '-e', script, NODE_FILES.as_uri()], ROOT)

    def test_node_held_descriptor_and_status_mapping(self):
        script = """
import assert from 'node:assert/strict';
import {openSync, closeSync, readSync, writeFileSync, renameSync, constants, fstatSync} from 'node:fs';
const {fileModifiedNs} = await import(process.argv[1]);
const expected = BigInt(process.argv[2]);
const fd = openSync('held', 'r');
const writeFd = openSync('held', constants.O_WRONLY);
const byte = Buffer.alloc(1);
assert.equal(readSync(fd, byte), 1);
assert.equal(byte.toString(), 'a');
for (const handle of [fd, writeFd]) {
    const raw = fstatSync(handle, {bigint: true}).mtimeNs;
    if (process.platform === 'win32' && expected < 0n && raw !== expected) {
        assert.equal(raw, expected + (1n << 32n) * 1000000000n);
        assert.deepEqual(fileModifiedNs(handle), {status: -2});
    } else {
        assert.deepEqual(fileModifiedNs(handle), {status: 0, nanos: expected});
    }
}
const limit = (1n << 31n) * 1000000000n;
for (const nanos of [limit - 1n, limit, 2n * limit - 1n, 2n * limit]) {
    const stat = () => ({isFile: () => true, mtimeNs: nanos});
    const ambiguous = nanos >= limit && nanos < 2n * limit;
    assert.deepEqual(fileModifiedNs(3, stat, 'win32'), ambiguous ? {status: -2} : {status: 0, nanos});
    assert.deepEqual(fileModifiedNs(3, stat, 'linux'), {status: 0, nanos});
}
if (process.platform !== 'win32') {
    renameSync('held', 'old');
    writeFileSync('held', 'replacement');
    assert.deepEqual(fileModifiedNs(fd), {status: 0, nanos: expected});
}
assert.equal(readSync(fd, byte), 1);
assert.equal(byte.toString(), 'b');
closeSync(writeFd);
closeSync(fd);
assert.deepEqual(fileModifiedNs(fd), {status: -1});
assert.deepEqual(fileModifiedNs(-1), {status: -1});
for (const [code, status] of [['EACCES', -5], ['EPERM', -5], ['EROFS', -5],
                              ['ENOSYS', -2], ['ENOTSUP', -2], ['EOVERFLOW', -2], ['EIO', -1]]) {
    assert.deepEqual(fileModifiedNs(3, () => { throw Object.assign(new Error(), {code}); }), {status});
}
for (const nanos of [undefined, 1n << 63n, -(1n << 63n) - 1n]) {
    assert.deepEqual(fileModifiedNs(3, () => ({isFile: () => true, mtimeNs: nanos})), {status: -2});
}
assert.deepEqual(fileModifiedNs(3, () => ({isFile: () => false, mtimeNs: 0n})), {status: -2});
for (const nanos of [-(1n << 63n), -1n, 0n, (1n << 63n) - 1n]) {
    assert.deepEqual(fileModifiedNs(3, () => ({isFile: () => true, mtimeNs: nanos})), {status: 0, nanos});
}
"""
        for requested in TIMES:
            with self.subTest(requested=requested), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                _, expected = held_file(root, requested)
                self.run_ok(['node', '--input-type=module', '-e', script, NODE_FILES.as_uri(), str(expected)], root)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux wide filesystem timestamps')
    def test_held_file_at_signed_timestamp_boundary(self):
        script = """
import assert from 'node:assert/strict';
import {openSync, closeSync, readSync} from 'node:fs';
const {fileModifiedNs} = await import(process.argv[1]);
const nanos = BigInt(process.argv[2]);
const fd = openSync('held', 'r');
const bytes = Buffer.alloc(2);
assert.equal(readSync(fd, bytes, 0, 1, null), 1);
assert.deepEqual(fileModifiedNs(fd), nanos >= (1n << 63n) ? {status: -2} : {status: 0, nanos});
assert.equal(readSync(fd, bytes, 1, 1, null), 1);
assert.equal(bytes.toString(), 'ab');
closeSync(fd);
"""
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            native = self.compile_probe(folder)
            wasm = self.compile_probe(folder, wasm=True)
            node = ['node', ROOT / 'tools/wasi-run.mjs', f'--dir={folder}::.', wasm]
            preferred = wasi_command(wasm, folder=folder)
            commands = [node] if preferred[0] == 'node' else [node, preferred]
            for requested in ((1 << 63) - 1, 1 << 63):
                # Some filesystems clamp the requested value to their own maximum.
                path, actual = held_file(folder, requested)
                overflow = actual >= 1 << 63
                with self.subTest(requested=requested, actual=actual):
                    with path.open('rb', buffering=0) as rd:
                        self.assertEqual(rd.read(1), b'a')
                        self.assertEqual(os_dirs.modified_ns(rd.fileno()), (-2, None) if overflow else (0, actual))
                        self.assertEqual(rd.read(1), b'b')
                    self.run_ok(['node', '--input-type=module', '-e', script, NODE_FILES.as_uri(), str(actual)], folder)
                    for command in commands:
                        result = struct.unpack('<QQqq', self.run_ok(command, folder))
                        self.assertEqual(result, (0, actual, -2, 42) if overflow else (0, actual, 0, actual))
                    self.run_ok([native, 'overflow' if overflow else str(actual)], folder)

    def test_wasi_pre_epoch_provider_behavior(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            probe = self.compile_probe(folder, wasm=True)
            node = ['node', ROOT / 'tools/wasi-run.mjs', f'--dir={folder}::.', probe]
            preferred = wasi_command(probe, folder=folder)
            commands = [node] if preferred[0] == 'node' else [node, preferred]
            for requested in (*TIMES[1:], 0):
                # FILETIME has 100 ns ticks. Use the actual filesystem value
                # even if a request just before the epoch rounded to zero.
                _, expected = held_file(folder, requested)
                for command in commands:
                    with self.subTest(requested=requested, expected=expected, host=command[0]):
                        cause, raw, status, value = struct.unpack('<QQqq', self.run_ok(command, folder))
                        if cause:
                            self.assertLess(expected, 0)
                            self.assertIn(status, (-1, -2, -5))
                            self.assertEqual(value, 42)
                        elif expected >= 0:
                            self.assertEqual((raw, status, value), (expected, 0, expected))
                        elif command is not node and raw == 0:
                            # Wasmtime 51 clamps negative mtimes to the epoch.
                            self.assertEqual((status, value), (0, 0))
                        elif os.name == 'nt' and command is node and raw == expected + (1 << 32) * 10**9:
                            # Windows Node can widen negative seconds to u32.
                            # Preview 1 cannot distinguish this from a future date.
                            self.assertEqual((status, value), (0, raw))
                        else:
                            self.assertEqual((raw, status, value), (expected % (1 << 64), -2, 42))

    def test_wasi_positive_timestamp(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            probe = self.compile_probe(folder, wasm=True)
            _, expected = held_file(folder, TIMES[0])
            node = ['node', ROOT / 'tools/wasi-run.mjs', f'--dir={folder}::.', probe]
            for command in (node, wasi_command(probe, folder=folder)):
                with self.subTest(host=command[0]):
                    cause, raw, status, value = struct.unpack('<QQqq', self.run_ok(command, folder))
                    self.assertEqual((cause, raw, status, value), (0, expected, 0, expected))


if __name__ == '__main__':
    unittest.main()
