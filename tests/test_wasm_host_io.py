"""Both Wasm emitters against byte and callback oracles independent of the guest."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import build as build_clang
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.interpreter.runtime import Interpreter, shortest_float_text

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/pass/wasm-host-io.crk'
NODE = shutil.which('node')
GJS = shutil.which('gjs')

EXPECTED_TEXT = (
    '\ufeffhé\0🙂 true false 255 -2147483648 4294967295\n'
    '-9223372036854775808 18446744073709551615 42\n'
    '-0.0 1.5 1e-08 1e+20 1.0019531 1.0000076293945312\n'
    '[] [0, 255] [0, 255] Entry {flag: true, nums: [-7, 42]} Item.Empty '
    'Item.Value(Entry {flag: true, nums: [-7, 42]})\n\n'
)

PRELUDE = """
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const {instantiate} = await import(process.argv[1]);
const bytes = readFileSync(process.argv[2]);
const create = (write, io) => instantiate(bytes, write, io);
"""


@unittest.skipUnless(NODE and shutil.which('clang'), 'Node and Clang needed for host differential')
class WasmHostIOTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.paths = [Path(temp.name) / name for name in ('clang', 'direct')]
        cls.ir = checked(FIXTURE)
        build_clang(cls.ir, cls.paths[0], target='wasm', optimize=True)
        build_direct(cls.ir, cls.paths[1])

    def engines(self, script, flags=()):
        for directory in self.paths:
            with self.subTest(backend=directory.name):
                result = subprocess.run(
                    [NODE, *flags, '--unhandled-rejections=strict', '--input-type=module',
                     '-e', PRELUDE + script, (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(),
                     directory / 'module.wasm'], capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_exact_print_bytes(self):
        lines = []
        Interpreter(self.ir, output=lines.append).run('format_values')
        self.assertEqual(''.join(line + '\n' for line in lines), EXPECTED_TEXT)
        self.engines("""
            const chunks = [];
            const instance = await create(s => chunks.push(s));
            instance.exports.format_values();
            assert.equal(chunks.join(''), EXPECTED);
        """.replace('EXPECTED', json.dumps(EXPECTED_TEXT)))

    def test_chunked_binary_text_order_and_read_errors(self):
        self.engines("""
            // Includes invalid UTF-8, a NUL and bytes on both sides of the
            // initial guest allocation boundary.
            const input = Buffer.alloc(4103, 0xff);
            input[0] = 0;
            input[4096] = 0x7f;
            let position = 0, fail = false;
            const output = [];
            const guest = (await create(s => output.push(Buffer.from(s)), {
                read(target) {
                    if (fail && position >= 17) return -1;
                    const count = Math.min(input.length - position, target.length, 17);
                    target.set(input.subarray(position, position + count)); position += count;
                    return count;
                },
                write(data) { output.push(Buffer.from(data)); return 0; },
            })).exports;
            assert.equal(guest.uni_run(), 0);
            assert.deepEqual(Buffer.concat(output),
                Buffer.concat([Buffer.from('before 4103\\n'), input, Buffer.from('after\\n')]));
            for (let i = 0; i < 3; i++) {
                position = 0; fail = true;
                assert.equal(guest.length(), -1n);
                position = 0; fail = false;
                assert.equal(guest.length(), 4103n);
                assert.equal(guest.length(), 0n);
            }
            const absent = (await create(() => {})).exports;
            assert.equal(absent.write_failed(), 1);
            assert.equal(absent.length(), -1n);
        """)

    def test_read_boundary_and_growth_failure(self):
        self.engines("""
            const limit = 64 * 1024 * 1024;
            let total = 0, extra = 0;
            const guest = (await create(() => {}, {read(dst) {
                if (total === limit) { assert.equal(dst.length, 1); return extra; }
                total += dst.length;
                assert.ok(total <= limit);
                return dst.length;
            }})).exports;
            for (const [probe, expected] of [[0, BigInt(limit)], [1, -2n], [-1, -1n]]) {
                total = 0; extra = probe;
                assert.equal(guest.length(), expected);
                assert.equal(total, limit);
            }
            total = 0; extra = 2;
            assert.throws(() => guest.length(), WebAssembly.RuntimeError);
            assert.equal(guest.probe(), 73);
        """)
        self.engines("""
            let fill = true, readBytes = 0;
            const guest = (await create(() => {}, {read(dst) {
                if (!fill) return 0;
                readBytes += dst.length;
                return dst.length;
            }})).exports;
            for (let i = 0; i < 3; i++) {
                fill = true;
                assert.equal(guest.length(), -2n);
                assert.ok(readBytes > 0);
                fill = false; readBytes = 0;
                assert.equal(guest.length(), 0n);
            }
        """, flags=['--wasm-max-mem-pages=8'])

    def test_host_contract(self):
        self.engines("""
            for (const bad of [() => undefined, () => 1.5, () => NaN, () => true,
                               () => 1n, () => 2 ** 32, () => Promise.reject(Error())]) {
                const guest = (await create(bad, {read: bad, write: bad})).exports;
                for (const invoke of [guest.write_failed, guest.length])
                    assert.throws(() => invoke(), TypeError);
                assert.equal(guest.probe(), 73);
            }
            const deferred = (await create(() => Promise.reject(Error()))).exports;
            assert.throws(() => deferred.text(), TypeError);
            const thrown = Error('host callback failed');
            const failing = (await create(() => { throw thrown; })).exports;
            assert.throws(() => failing.text(), error => error === thrown);
            assert.equal(failing.probe(), 73);
            const other = (await create(() => {})).exports;
            let reenter = true, cached;
            const host = () => {
                assert.equal(other.probe(), 73);
                if (reenter) cached();
                return 0;
            };
            const e = (await create(host, {read: host, write: host})).exports;
            cached = e.probe;
            for (const callback of [e.text, e.length, e.write_failed]) {
                assert.throws(() => callback(), WebAssembly.RuntimeError);
                assert.equal(cached(), 73);
            }
            reenter = false;
            assert.equal(e.write_failed(), 0);
            const oversized = (await create(() => {}, {read: target => target.length + 1})).exports;
            assert.throws(() => oversized.length(), WebAssembly.RuntimeError);
            await new Promise(resolve => setImmediate(resolve));
        """)

    def test_worker_combines_bytes_before_decoding(self):
        self.engines(r"""
            const {decodeOutput} = await import(process.argv[1]);
            const padded = Uint8Array.of(9, 239,187,191, 239,187,191, 0, 0xc3,0xa9, 9);
            assert.equal(decodeOutput(padded.subarray(1, -1)), '\uFEFF\uFEFF\0é');
            // Exercise the real worker message handler, including stdoutBytes.
            let reply;
            globalThis.self = {postMessage: value => { reply = value; }};
            await import(new URL('./wasm-worker.mjs', process.argv[1]));
            const manifest = {main: {symbol:'uni_run', params:[], return:'i32'}};
            const input = '\uFEFF\0🙂';
            await self.onmessage({data: {bytes, manifest, name: 'main', input}});
            assert.equal(reply.ok, true, reply.error);
            const expected = 'before 8\n' + input + 'after\n';
            assert.equal(reply.stdout, expected);
            assert.deepEqual(Buffer.from(reply.stdoutBytes), Buffer.from(expected));
            manifest.split = {symbol:'split_text', params:[], return:'void'};
            await self.onmessage({data: {bytes, manifest, name:'split'}});
            assert.equal(reply.ok, true, reply.error);
            assert.equal(reply.stdout, '\uFEFF🙂!\n');
            assert.deepEqual([...reply.stdoutBytes], [239,187,191,240,159,153,130,33,10]);
        """)

    def test_guest_classifies_negative_counts_after_growth_and_recovers(self):
        self.engines("""
            const module = new WebAssembly.Module(bytes);
            let error, reads;
            const guest = new WebAssembly.Instance(module, {env: {
                write() {}, integer() {}, number() {}, write_bytes() { return 0; }, write_error() { return 0; },
                read(ptr, capacity) {
                    if (++reads === 1) return capacity;
                    return error;
                },
            }}).exports;
            for (error of [-2147483648, -1, 0]) {
                reads = 0;
                const length = guest.length();
                assert.equal(reads, 2);
                if (error) assert.equal(length, -1n);
                else assert.ok(length > 0n);
            }
        """)

    def test_guest_checks_read_count_without_js_adapter(self):
        self.engines("""
            const module = new WebAssembly.Module(bytes);
            let finalProbe = false, consumed = 0;
            const imports = {env: {
                write() {}, integer() {}, number() {}, write_bytes() { return 0; }, write_error() { return 0; },
                read(ptr, capacity) {
                    if (!finalProbe || consumed === 64 * 1024 * 1024) return capacity + 1;
                    consumed += capacity;
                    return capacity;
                },
            }};
            for (const final of [false, true]) {
                finalProbe = final;
                const guest = new WebAssembly.Instance(module, imports).exports;
                assert.throws(() => guest.length(), WebAssembly.RuntimeError);
                assert.equal(guest.probe(), 73);
            }
            assert.equal(consumed, 64 * 1024 * 1024);
        """)

    @unittest.skipUnless(GJS, 'GJS/SpiderMonkey unavailable')
    def test_spidermonkey_host_parity(self):
        def render(events):
            chunks = []
            for event in events:
                if isinstance(event, list):
                    chunks.append(bytes(event))
                elif 'integer' in event:
                    chunks.append(event['integer'].encode('ascii'))
                else:
                    text = shortest_float_text(float(event['float']), event['precision'])
                    chunks.append(text.encode('ascii'))
            return b''.join(chunks)

        for directory in self.paths:
            with self.subTest(backend=directory.name):
                result = subprocess.run([GJS, '-m', ROOT / 'tests/wasm-spidermonkey.mjs',
                                         directory / 'module.wasm'], text=True, capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                data = json.loads(result.stdout)
                self.assertEqual(render(data['formatted']), EXPECTED_TEXT.encode())
                self.assertEqual(render(data['echo']), b'before 3\n\x00\xff\x80after\n')
                self.assertEqual(data['status'], 0)
