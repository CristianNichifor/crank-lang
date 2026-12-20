"""export extern "C" fn under its own name on both Wasm backends, called from Node and Wasmtime."""
import importlib.util
import json
from pathlib import Path
import shutil
import struct
import unittest

from tests.test_c_exports import BORDER, CHECKSUM, CLANG, ROOT, CExportTestCase

BACKENDS = ('direct', *(['clang'] if CLANG else []))

SOURCE = CHECKSUM + BORDER + '''
extern "C" type Wide { tag: u8, size: usize, half: f32 }

export extern "C" fn grow(w: Wide, by: usize) -> Wide { return Wide { tag: w.tag + 1, size: w.size + by, half: w.half / 2.0 } }

export extern "C" fn keep(data: []u8) -> i64 {
    mut heap = system_allocator()
    let copy = buffer.fill(mut heap, data.len, 1 as u8) catch { return -1 }
    return copy.len as i64
}
'''

NODE = '''import {readFile} from 'node:fs/promises';
import {instantiate} from '%(runtime)s';
const {exports: e} = await instantiate(await readFile(process.argv[2]));
const bytes = new TextEncoder().encode('Wikipedia');
const at = e.crank_alloc(64);
const view = () => new DataView(e.memory.buffer);
new Uint8Array(e.memory.buffer, at, 9).set(bytes);
const out = [(e.checksum(at, 9) >>> 0).toString(16), e.checksum(0, 0)];
view().setFloat64(at, 1, true); view().setFloat64(at + 8, 2, true);
e.flip(at, at);
out.push(view().getFloat64(at, true), view().getFloat64(at + 8, true));
e.scale(at, 1, 3);
out.push(view().getFloat64(at, true), e.small(-3, 4, 1, 5n, 9), e.small(-3, 4, 0, 5n, 9), e.is_even(4));
e.crank_free(at);
console.log(out.join(' '));
for (const call of [() => e.checksum(0, 4), () => e.flip(0, at), () => e.flip(at, 0)])
  try { call(); console.log('no trap'); } catch (error) { console.log(error.message); }
console.log(e.checksum(0, 0));
'''


class WasmExportTests(CExportTestCase):
    def wasm(self, text, backend, *options):
        self.crank('build', self.source(text), '--target', 'wasm', *(['--wasm-backend', 'direct'] if backend == 'direct' else []),
                   '-o', self.out, *options)
        return self.out / 'module.wasm'

    @unittest.skipUnless(shutil.which('node'), 'needs node')
    def test_node(self):
        runtime = (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri()
        host = self.source(NODE % {'runtime': runtime}, 'host.mjs')
        for backend in BACKENDS:
            for release in (False, True):
                with self.subTest(backend=backend, release=release):
                    done = self.run_tool('node', host, self.wasm(SOURCE, backend, *(['--release'] if release else [])))
                    self.assertEqual(done.returncode, 0, done.stderr)
                    lines = done.stdout.splitlines()
                    self.assertEqual(lines[0], '11e60398 1 2 1 6 6 9 1')
                    self.assertEqual(lines[-1], '1')
                    for line, message in zip(lines[1:-1], (
                            'data is null but its length is not 0', 'the pointer for the result is null',
                            'the pointer for p is null'), strict=True):
                        self.assertNotEqual(line, 'no trap')
                        if not release: self.assertIn(f'error[R012]: {message}', line)

    @unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs the wasmtime Python bindings')
    def test_wasmtime(self):
        import wasmtime
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                store = wasmtime.Store()
                module = wasmtime.Module.from_file(store.engine, str(self.wasm(SOURCE, backend)))
                self.assertEqual(list(module.imports), [])
                e = wasmtime.Instance(store, module, []).exports(store)
                memory = e['memory']
                at = e['crank_alloc'](store, 64)
                self.assertGreater(at, 0)
                memory.write(store, b'Wikipedia', at)
                self.assertEqual(e['checksum'](store, at, 9), 0x11e60398)
                # A host's block and a guest's do not meet: keep allocates and frees its own.
                self.assertEqual(e['keep'](store, at, 9), 9)
                self.assertEqual(e['checksum'](store, at, 9), 0x11e60398)
                e['clear'](store, at, 4)
                self.assertEqual(memory.read(store, at, at + 9), b'\0\0\0\0pedia')
                memory.write(store, struct.pack('<hhh', 1, -2, 5), at)
                memory.write(store, struct.pack('<QQ', 10, 1 << 40), at + 16)
                self.assertEqual(e['total'](store, at, 3, at + 16, 2), 14 + (1 << 40))
                memory.write(store, struct.pack('<B7xQf', 7, 1 << 40, 3.0), at)
                e['grow'](store, at + 32, at, 2)
                self.assertEqual(struct.unpack('<B7xQf', memory.read(store, at + 32, at + 52)), (8, (1 << 40) + 2, 1.5))
                with self.assertRaises(wasmtime.Trap): e['checksum'](store, 0, 4)
                self.assertEqual(e['checksum'](store, 0, 0), 1)

    def test_scalars_need_no_memory_helpers(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                binary = self.wasm('export extern "C" fn add(a: i32, b: i32) -> i32 { return a + b }\n', backend).read_bytes()
                self.assertNotIn(b'crank_alloc', binary)
                self.assertEqual(json.loads((self.out / 'module.json').read_text()), {
                    'add': {'symbol': 'add', 'params': ['i32', 'i32'], 'return': 'i32', 'c_export': True}})
                if shutil.which('node'):
                    done = self.run_tool('node', ROOT / 'runtime/js/wasm-call.mjs', self.out, 'add', '40', '2')
                    self.assertEqual((done.returncode, done.stdout), (0, '42\n'), done.stderr)

    def test_a_freestanding_module_leaves_memory_to_the_host(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                binary = self.wasm(CHECKSUM.split('test ')[0], backend, '--profile', 'freestanding')
                self.assertNotIn(b'crank_alloc', binary.read_bytes())
                if not shutil.which('node'): continue
                host = self.source('''import {readFile} from 'node:fs/promises';
const {instance: {exports: e}} = await WebAssembly.instantiate(await readFile(process.argv[2]), {});
const at = e.memory.grow(1) * 65536;
new Uint8Array(e.memory.buffer, at, 9).set(new TextEncoder().encode('Wikipedia'));
console.log((e.checksum(at, 9) >>> 0).toString(16));
''', 'free.mjs')
                done = self.run_tool('node', host, binary)
                self.assertEqual((done.returncode, done.stdout), (0, '11e60398\n'), done.stderr)


if __name__ == '__main__':
    unittest.main()
