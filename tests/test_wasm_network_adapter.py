"""The JS network grant is separate from stdio, affine and synchronous."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.direct_wasm.wasm_binary import Module


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which('node')


@unittest.skipUnless(NODE, 'requires Node')
class NetworkAdapterTests(unittest.TestCase):
    def run_guest(self, script):
        module = Module()
        for name, arity in [('take', 0), ('read', 2), ('write', 2), ('close', 1)]:
            function = module.import_function('env', 'net_' + name, ('i32',) * arity, 'i32')
            module.export_function(name, function)
        for name in ('read_cancel', 'write_cancel'):
            function = module.import_function('env', 'net_' + name, ('i32', 'i32', 'i64'), 'i32')
            module.export_function(name, function)
        module.declare_memory(2, 3, export='memory')
        setup = """
            import assert from 'node:assert/strict';
            import {readFileSync} from 'node:fs';
            const {instantiate} = await import(process.argv[1]);
            const wasm = readFileSync(process.argv[2]);
            const load = async io => (await instantiate(wasm, undefined, io)).exports;
            const grant = {take: () => 0, read: () => 0, write: bytes => bytes.length, close: () => 0};
        """
        with tempfile.TemporaryDirectory() as folder:
            filename = Path(folder) / 'net.wasm'
            filename.write_bytes(module.encode())
            run = subprocess.run([NODE, '--unhandled-rejections=strict', '--input-type=module', '-e',
                                  setup + script, (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(), filename],
                                 capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr.decode())

    def test_live_deadline_never_falls_back_to_an_unbounded_transfer(self):
        self.run_guest("""
            const clock = () => 10n;
            const plain = await load({network: grant, monotonic_ns: clock});
            assert.equal(plain.take(), 0);
            assert.equal(plain.write_cancel(0, 4, 0n), 4);   // never cancelled
            assert.equal(plain.write_cancel(0, 4, 26n), 4);  // deterministic clock
            assert.equal(plain.write_cancel(0, 4, 25n), -2); // deadline now
            assert.equal(plain.write_cancel(0, 4, 27n), -1); // no timed provider
            assert.equal(plain.read_cancel(0, 4, 27n), -1);
            const guest = await load({monotonic_ns: clock, network: {...grant,
                readUntil(data, until) {
                    assert.equal(until, 11n);
                    data.fill(7);
                    return -2;
                },
                writeUntil(data, until) {
                    assert.equal(until, 11n);
                    return data.length + 1;
                },
            }});
            assert.equal(guest.take(), 0);
            assert.equal(guest.read_cancel(0, 4, 27n), -2);
            assert.equal(new Uint8Array(guest.memory.buffer)[0], 0);
            assert.throws(() => guest.write_cancel(0, 4, 27n), TypeError);
        """)

    def test_explicit_single_claim_and_consuming_close(self):
        self.run_guest("""
            const unexpected = () => assert.fail('unexpected callback');
            for (const io of [{read: unexpected, write: unexpected}, Object.create({network: grant}),
                              {network: {take: unexpected}}]) {
                const guest = await load(io);
                assert.equal(guest.take(), -1);
                assert.equal(guest.read(0, 1), -1);
                assert.equal(guest.write(0, 1), -1);
                assert.equal(guest.close(1), -1);
            }
            for (const mode of [-1, 0, 1, 2, 3]) {
                let takes = 0, closes = 0;
                const io = {network: {...grant, take() { takes++; return mode; },
                    close(h) { closes++; assert.equal(h, 1); return -1; }}};
                const guest = await load(io);
                assert.equal(guest.write(0, 1), -1);
                assert.equal(guest.read(0, 1), -1);
                assert.equal(guest.close(1), -1);
                assert.equal(guest.take(), mode);
                assert.equal(guest.take(), -1);
                assert.equal(takes, 1);
                io.network = {close: unexpected};
                assert.equal(guest.close(2), -1);
                assert.equal(guest.write(0, 1), mode < 0 ? -1 : 1);
                assert.equal(guest.close(1), -1);
                assert.equal(guest.close(1), -1);
                assert.equal(guest.take(), -1);
                assert.equal(guest.read(0, 1), -1);
                assert.equal(closes, mode < 0 ? 0 : 1);
            }
        """)

    def test_bounded_snapshots_and_partial_progress(self):
        self.run_guest("""
            let input, output;
            const guest = await load({network: {...grant,
                read(bytes) { input = bytes; bytes.fill(7); return 2; },
                write(bytes) { output = bytes; return 3; }}});
            assert.equal(guest.take(), 0);
            const memory = new Uint8Array(guest.memory.buffer);
            memory.fill(9);
            for (const call of [guest.read, guest.write]) {
                assert.equal(call(memory.length, 0), 0);
                for (const [ptr, len] of [[-1, 1], [1, -1], [131071, 2], [65536, 65537]])
                    assert.throws(() => call(ptr, len), WebAssembly.RuntimeError);
            }
            assert.equal(input, undefined);
            assert.equal(output, undefined);
            assert.equal(guest.read(1, 100000), 2);
            assert.equal(input.length, 65536);
            input.fill(10);
            assert.deepEqual([...memory.slice(0, 4)], [9, 7, 7, 9]);
            assert.equal(guest.write(1, 100000), 3);
            assert.equal(output.length, 65536);
            assert.deepEqual([...output.slice(0, 3)], [7, 7, 9]);
            output.fill(2);
            assert.deepEqual([...memory.slice(0, 4)], [9, 7, 7, 9]);
            assert.equal(guest.close(1), 0);
        """)

    def test_failure_eof_and_nested_callbacks_do_not_publish_bytes(self):
        self.run_guest("""
            for (const result of [-1, 0]) {
                const guest = await load({network: {...grant, read(bytes) {
                    bytes.fill(33);
                    assert.throws(() => guest.close(1), /Reentrant/);
                    return result;
                }}});
                assert.equal(guest.take(), 0);
                assert.equal(guest.read(0, 4), result);
                assert.equal(new Uint8Array(guest.memory.buffer)[0], 0);
                assert.equal(guest.close(1), 0);
            }
            for (const op of ['read', 'write']) {
                const guest = await load({network: {...grant, [op](bytes) {
                    structuredClone(bytes.buffer, {transfer: [bytes.buffer]});
                    return 1;
                }}});
                assert.equal(guest.take(), 0);
                assert.throws(() => guest[op](0, 1), WebAssembly.RuntimeError);
                assert.equal(guest.memory.buffer.byteLength, 131072);
                assert.equal(guest.close(1), 0);
            }
        """)

    def test_reject_invalid_async_and_memory_changing_callbacks(self):
        self.run_guest("""
            for (const [op, args, bad] of [['take', [], 4], ['close', [1], 1],
                                          ['read', [0, 1], 2], ['write', [0, 1], 2]]) {
                for (const result of [bad, -2, 0.1, null, NaN, 2 ** 32, '0', false, 1n, undefined, 'async']) {
                    const guest = await load({network: {...grant, [op](bytes) {
                        if (op === 'read') bytes.fill(123);
                        return result === 'async' ? Promise.reject(Error()) : result;
                    }}});
                    if (op !== 'take') assert.equal(guest.take(), 0);
                    assert.throws(() => guest[op](...args), TypeError);
                    assert.equal(new Uint8Array(guest.memory.buffer)[0], 0);
                    assert.equal(guest.take(), -1);
                    if (op === 'close') assert.equal(guest.close(1), -1);
                }
            }
            for (const op of ['read', 'write']) {
                const guest = await load({network: {...grant, [op]() { guest.memory.grow(1); return 1; }}});
                assert.equal(guest.take(), 0);
                assert.throws(() => guest[op](0, 1), WebAssembly.RuntimeError);
            }
        """)
