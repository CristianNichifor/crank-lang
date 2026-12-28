"""One generic caller reads memory, an open file and stdin through core:io_source."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/io-source.crk'
RUNTIME = ROOT / 'runtime/js/wasm-runtime.mjs'


class InputSourceTests(unittest.TestCase):
    def test_binary_sources_preserve_bounds_and_unread_suffixes(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                held = Path(folder) / 'held'
                file_data = b'\xfefile\0\n'
                stdin = b'\r\n\xff\0!'
                held.write_bytes(file_data)
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, FIXTURE],
                                     cwd=folder, input=stdin, capture_output=True, timeout=120)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, b'\0\xffABC' + file_data + stdin)
                self.assertEqual(held.read_bytes(), file_data)

    def test_each_short_read_reaches_the_caller_before_the_next_request(self):
        # A controlled host makes the timing of partial reads deterministic.
        # Fail before any byte, after one chunk or in place of EOF on each source.
        script = """
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const {instantiate} = await import(process.argv[1]);
const module = readFileSync(process.argv[2]);
const chunks = {file: ['ab', 'c'], stdin: ['d', 'ef']};
for (const failure of [null, 'file', 'stdin']) {
    for (const boundary of failure ? [0, 1, 2] : [2]) {
        const events = [], expected = ['00ff41', '4243'];
        const calls = {file: 0, stdin: 0};
        function read(which, into) {
            assert.equal(into.length, 3);
            events.push(which);
            const index = calls[which]++;
            assert.ok(index <= 2, 'unexpected retry');
            if (which === failure && index === boundary) return -1;
            if (index === 2) return 0;
            const data = Buffer.from(chunks[which][index]);
            into.set(data);
            return data.length;
        }
        let message = '';
        const instance = await instantiate(module, text => { message += text; }, {
            read(into) { return read('stdin', into); },
            write(bytes) { events.push(Buffer.from(bytes).toString('hex')); return 0; },
            files: {
                openPath() { return 73; },
                read(handle, into) { assert.equal(handle, 73); return read('file', into); },
                close(handle) { assert.equal(handle, 73); events.push('close'); return 0; },
            },
        });
        assert.equal(instance.exports.uni_run(), 0);
        for (const which of ['file', 'stdin']) {
            const count = which === failure ? boundary : 2;
            for (const chunk of chunks[which].slice(0, count))
                expected.push(which, Buffer.from(chunk).toString('hex'));
            expected.push(which);
            if (which === failure) break;
        }
        assert.deepEqual(events, [...expected, 'close']);
        assert.equal(message.trim(), failure === 'file' ? 'Error.ReadFailed' : failure === 'stdin' ? 'Error.InputFailed' : '');
    }
}
"""
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                subprocess.run([sys.executable, ROOT / 'crank', 'build', '--target', 'wasm', '--wasm-backend', backend,
                                '-o', folder, FIXTURE], check=True, capture_output=True, timeout=120)
                subprocess.run(['node', '--input-type=module', '-e', script, RUNTIME.as_uri(),
                                Path(folder) / 'module.wasm'], check=True, timeout=30)
