"""Host path bytes remain opaque on POSIX and use strict UTF-8 on Windows."""
import errno
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.interpreter import os_dirs, windows_dirs


ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / 'tests/fixtures/host-file-read.crk'
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')


class FileOpenPathTests(unittest.TestCase):
    def read(self, folder, backend, name, expected, status=0):
        result = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, PROGRAM],
                                cwd=folder, input=name, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, status, result.stderr.decode())
        if status:
            self.assertEqual(result.stdout.splitlines(), expected.splitlines())
        else:
            self.assertEqual(result.stdout, expected)

    def test_bounded_whole_file_read_and_path_errors(self):
        program = ROOT / 'tests/fixtures/fs-read-path-into.crk'
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                files = {'empty': b'', 'café': b'abc', 'short': b'z', 'large': b'defg'}
                for name, content in files.items():
                    (Path(folder) / name).write_bytes(content)
                result = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, program],
                                        cwd=folder, capture_output=True, timeout=120)
                self.assertEqual(result.returncode, 0, (result.stderr, result.stdout))
                self.assertEqual(result.stdout.splitlines(), [b'ok'])
                for name, content in files.items():
                    self.assertEqual((Path(folder) / name).read_bytes(), content)

    def test_utf8_name_round_trips_on_every_backend(self):
        with tempfile.TemporaryDirectory() as folder:
            name = '\ufeffcafé-雪-🦀.bin'
            contents = b'binary\x00\x1a\r\n'
            (Path(folder) / name).write_bytes(contents)
            # Some filesystems ignore U+FEFF when comparing names.
            stripped = Path(folder) / name[1:]
            if not stripped.exists():
                stripped.write_bytes(b'wrong file')
            for backend in BACKENDS:
                with self.subTest(backend=backend):
                    self.read(folder, backend, name.encode(), contents)
                    self.read(folder, backend, name.encode() + b'\x00suffix', b'invalid path\n', 1)

    def test_directory_has_a_distinct_error_on_every_backend(self):
        with tempfile.TemporaryDirectory() as folder:
            name = '資料'
            (Path(folder) / name).mkdir()
            for backend in BACKENDS:
                with self.subTest(backend=backend):
                    self.read(folder, backend, name.encode(), b'path is a directory\n', 1)

    def test_windows_open_errors_require_positive_metadata_evidence(self):
        # The Windows CRT can refuse directories before fstat can classify them.
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'dir').mkdir()
            (Path(folder) / 'file').touch()
            with patch.object(os_dirs.os, 'name', 'nt'), patch.object(
                    os_dirs.os, 'open', side_effect=PermissionError(errno.EACCES, 'denied')):
                for name, expected in [('dir', os_dirs.DIRECTORY), ('file', os_dirs.DENIED),
                                       ('gone', os_dirs.DENIED)]:
                    path = os.path.join(folder, name).encode()
                    self.assertEqual(os_dirs.open_path(path, False), expected)
            # Directory grants use CreateFileW rather than the CRT. Simulate
            # ERROR_ACCESS_DENIED on that API with real metadata on disk.
            with patch.object(os_dirs.os, 'name', 'nt'), patch.object(
                    windows_dirs, '_create', return_value=windows_dirs.HANDLE(-1).value,
                    create=True), patch.object(windows_dirs.c, 'get_last_error', return_value=5, create=True):
                for name, expected in [('dir', os_dirs.DENIED), ('file', os_dirs.NOT_DIRECTORY),
                                       ('gone', os_dirs.DENIED)]:
                    path = os.path.join(folder, name).encode()
                    self.assertEqual(os_dirs.open_path(path, True), expected)
            with patch.object(os_dirs.os, 'name', 'nt'), patch.object(
                    os_dirs.os, 'open', side_effect=FileNotFoundError(errno.ENOENT, 'missing')):
                for name, expected in [('dir', os_dirs.NOT_FOUND), ('file', os_dirs.NOT_DIRECTORY),
                                       ('gone', os_dirs.NOT_FOUND)]:
                    path = os.path.join(folder, name, 'child').encode()
                    self.assertEqual(os_dirs.open_path(path, False), expected)
            script = """
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {syncBuiltinESMExports} from 'node:module';
// Exercise Node's Windows fallback independently of the real host addon.
delete process.env.CRANK_NODE_DIR_ADDON;
Object.defineProperty(process, 'platform', {value: 'win32'});
const {nodeFiles} = await import(process.argv[1]);
for (const code of ['EPERM', 'EACCES']) {
    fs.openSync = () => { throw Object.assign(new Error(), {code}); };
    syncBuiltinESMExports();
    for (const [name, expected] of [['dir', -7], ['file', -5], ['gone', -5]]) {
        assert.equal(nodeFiles.openPath(Buffer.from(name), false), expected);
        assert.equal(nodeFiles.openPath(Buffer.from(name), true), -5);
    }
}
fs.openSync = () => { throw Object.assign(new Error(), {code: 'ENOENT'}); };
syncBuiltinESMExports();
for (const [name, expected] of [['dir/child', -4], ['file/child', -8], ['gone/child', -4]]) {
    assert.equal(nodeFiles.openPath(Buffer.from(name), false), expected);
}
"""
            subprocess.run(['node', '--input-type=module', '-e', script,
                            (ROOT / 'runtime/js/wasm-node-files.mjs').as_uri()],
                           cwd=folder, check=True, timeout=30)

    def test_malformed_name_does_not_open_a_replacement(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'bad-\ufffd').write_bytes(b'wrong file')
            name = b'bad-\xff'
            if sys.platform == 'linux':
                with open(os.path.join(os.fsencode(folder), name), 'wb') as file:
                    file.write(b'raw')
            if sys.platform in ('linux', 'win32'):
                for backend in BACKENDS:
                    with self.subTest(backend=backend):
                        if sys.platform == 'win32':
                            self.read(folder, backend, name, b'invalid path\n', 1)
                        else:
                            self.read(folder, backend, name, b'raw')

            # Also exercise both Windows adapters on hosts without a Windows CRT.
            with patch.object(os_dirs.os, 'name', 'nt'), patch.object(os_dirs.os, 'open') as opened:
                for bad in (name, b'bad-\xed\xa0\x80', b'bad-\xc0\x80'):
                    self.assertEqual(os_dirs.open_path(bad, False), os_dirs.INVALID_PATH)
                opened.assert_not_called()
            script = """
import assert from 'node:assert/strict';
// Exercise Node's Windows fallback independently of the real host addon.
delete process.env.CRANK_NODE_DIR_ADDON;
Object.defineProperty(process, 'platform', {value: 'win32'});
const {nodeFiles} = await import(process.argv[1]);
for (const suffix of [[255], [237, 160, 128], [192, 128]]) {
    const name = Buffer.concat([Buffer.from('bad-'), Buffer.from(suffix)]);
    assert.equal(nodeFiles.openPath(name, false), -10);
}
"""
            subprocess.run(['node', '--input-type=module', '-e', script,
                            (ROOT / 'runtime/js/wasm-node-files.mjs').as_uri()],
                           cwd=folder, check=True, timeout=30)
