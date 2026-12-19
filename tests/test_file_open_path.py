"""Host path bytes remain opaque on POSIX and use strict UTF-8 on Windows."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.interpreter import os_dirs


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
