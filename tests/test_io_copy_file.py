"""File to standard stream copies use bounded caller storage and existing rights."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.shared.wasi_target import wasm_imports


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/io-copy-file.crk'
RUNTIME = ROOT / 'runtime/js/wasm-runtime.mjs'


class FileCopyTests(unittest.TestCase):
    def test_limit_then_eof_preserves_binary_data_and_position(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                held = Path(folder) / 'held'
                payload = b'a\0bcde\xfff'
                held.write_bytes(payload)
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, FIXTURE],
                                     cwd=folder, capture_output=True, timeout=120)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, payload[:5])
                # The interpreter appends its timing summary to stderr.
                self.assertTrue(run.stderr.startswith(payload[5:]), run.stderr)
                self.assertEqual(held.read_bytes(), payload)

    def test_short_reads_are_forwarded_before_another_read(self):
        script = """
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const {instantiate} = await import(process.argv[1]);
const module = readFileSync(process.argv[2]);
for (const failure of ['read', 'write', 'none']) {
    const events = [];
    let at = 0, output = '';
    const data = Buffer.from('abcdefgh');
    const files = {
        openPath() { return 73; },
        read(file, into) {
            assert.equal(file, 73);
            events.push('read ' + into.length);
            if (failure === 'read' && at === 2) return -1;
            const chunk = data.subarray(at, at + Math.min(into.length, 2));
            into.set(chunk);
            at += chunk.length;
            return chunk.length;
        },
        close(file) { assert.equal(file, 73); events.push('close'); return 0; },
    };
    const instance = await instantiate(module, text => { output += text; }, {
        files,
        write(view) {
            events.push('out ' + Buffer.from(view).toString());
            return failure === 'write' && at === 4 ? -1 : 0;
        },
        error(view) { events.push('err ' + Buffer.from(view).toString()); return 0; },
    });
    assert.equal(instance.exports.uni_run(), 0);
    const expected = ['read 3', 'out ab', 'read 3'];
    if (failure !== 'read') expected.push('out cd');
    if (failure === 'none')
        expected.push('read 1', 'out e', 'read 3', 'err fg', 'read 3', 'err h', 'read 3', 'read 1');
    assert.deepEqual(events, [...expected, 'close']);
    assert.equal(output.trim(), {read: 'CopyError.ReadFailed', write: 'CopyError.OutputFailed', none: ''}[failure]);
}
"""
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                subprocess.run([sys.executable, ROOT / 'crank', 'build', '--target', 'wasm', '--wasm-backend', backend,
                                '-o', folder, FIXTURE], check=True, capture_output=True, timeout=120)
                subprocess.run(['node', '--input-type=module', '-e', script, RUNTIME.as_uri(),
                                Path(folder) / 'module.wasm'], check=True, timeout=30)

    def test_plain_stream_io_has_no_file_imports(self):
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                subprocess.run([sys.executable, ROOT / 'crank', 'build', '--target', 'wasm', '--wasm-backend', backend,
                                '-o', folder, FIXTURE.with_name('host-stream-read.crk')],
                               check=True, capture_output=True, timeout=120)
                imports = wasm_imports((Path(folder) / 'module.wasm').read_bytes())
                self.assertFalse(any(name.startswith('file_') or name == 'path_open' for _, name in imports), imports)
