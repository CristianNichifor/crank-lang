"""The canonical ABI shapes, the component encoding, and --component builds on both Wasm backends."""
import importlib.util
import re
import shutil
import unittest

from crank_lang.backends.shared.wasm_component import (PREAMBLE, Enum, Export, List, Record, Result, alignment, core_signature,
                                                       encode_component, field_offsets, flatten, needs_memory, needs_realloc,
                                                       payload_offset, result_in_memory, size)
from tests.test_c_exports import CExportTestCase
from tests.test_c_exports_wasm import BACKENDS

EMPTY_MODULE = b'\0asm\x01\0\0\0'
WIDE = Record('wide', (('tag', 'u8'), ('size', 'u64'), ('half', 'f32')))
PARSE_ERROR = Enum('parse-error', ('empty', 'too-long'))
ADD = Export('add', 'add', (('a', 's32'), ('b', 's32')), 's32')

SOURCE = '''extern "C" type Wide { tag: u8, size: usize, half: f32 }
extern "C" type One { value: f64 }
error ParseError { Empty = "empty", TooLong = "too long" }

export extern "C" fn checksum(data: []u8) -> u32 {
    mut low: u32 = 1
    mut high: u32 = 0
    for byte in data {
        low = (low + (byte as u32)) % 65521
        high = (high + low) % 65521
    }
    return high * 65536 + low
}
export extern "C" fn grow(w: Wide, by: usize) -> Wide { return Wide { tag: w.tag + 1, size: w.size + by, half: w.half / 2.0 } }
export extern "C" fn twice(o: One) -> One { return One { value: o.value * 2.0 } }
export extern "C" fn parse(text: []u8) -> ParseError!u32 {
    if text.len == 0 { fail ParseError.Empty }
    if text.len > 4 { fail ParseError.TooLong }
    return text.len as u32
}
export extern "C" fn add(a: i32, b: i32) -> i32 { return a + b }
'''

# Calls the core functions as a component host would: flattened arguments, lists from cabi_realloc, results by address.
NODE = '''import {readFile} from 'node:fs/promises';
const {instance: {exports: e}} = await WebAssembly.instantiate(await readFile(process.argv[2]), {});
const view = () => new DataView(e.memory.buffer);
const list = text => {
    const bytes = new TextEncoder().encode(text);
    const at = e.cabi_realloc(0, 0, 1, bytes.length);
    new Uint8Array(e.memory.buffer, at, bytes.length).set(bytes);
    return [at, bytes.length];
};
const out = [Object.keys(e).filter(name => /alloc|free/.test(name)).join(',')];
out.push((e.checksum(...list('Wikipedia')) >>> 0).toString(16), e.checksum(...list('')) >>> 0);
let at = e.grow(7, 1n << 40n, 3.0, 2n);
out.push([view().getUint8(at), view().getBigUint64(at + 8, true), view().getFloat32(at + 16, true)].join('/'));
out.push(e.twice(1.25), e.add(40, 2));
for (const text of ['abc', '', 'toolong']) {
    at = e.parse(...list(text));
    out.push([view().getUint8(at), text === 'abc' ? view().getUint32(at + 4, true) : view().getUint8(at + 4)].join(':'));
}
const grown = e.cabi_realloc(...list('abc'), 1, 64);
out.push(new TextDecoder().decode(new Uint8Array(e.memory.buffer, grown, 3)));
console.log(out.join(' '));
'''


class ShapeTests(unittest.TestCase):
    def test_flattening_and_layout(self):
        self.assertEqual(flatten(WIDE), ['i32', 'i64', 'f32'])
        self.assertEqual((size(WIDE), alignment(WIDE), field_offsets(WIDE)), (24, 8, [0, 8, 16]))
        self.assertEqual(flatten(List('u8')), ['i32', 'i32'])
        for ok, flat, layout in [(None, ['i32', 'i32'], (2, 1, 1)), ('u32', ['i32', 'i32'], (8, 4, 4)), ('u64', ['i32', 'i64'], (16, 8, 8)),
                                 ('f32', ['i32', 'i32'], (8, 4, 4)), ('f64', ['i32', 'i64'], (16, 8, 8)), (WIDE, ['i32', 'i32', 'i64', 'f32'], (32, 8, 8))]:
            result = Result(ok, PARSE_ERROR)
            self.assertEqual(flatten(result), flat)
            self.assertEqual((size(result), alignment(result), payload_offset(result)), layout)
        self.assertEqual(size(Enum('big', tuple(f'c{i}' for i in range(257)))), 2)

    def test_core_signatures(self):
        self.assertEqual(core_signature(ADD), (('i32', 'i32'), 'i32'))
        grow = Export('grow', 'grow', (('w', WIDE), ('by', 'u64')), WIDE)
        self.assertEqual(core_signature(grow), (('i32', 'i64', 'f32', 'i64'), 'i32'))
        self.assertTrue(result_in_memory(grow))
        one = Export('twice', 'twice', (('o', Record('one', (('value', 'f64'),))),), Record('one', (('value', 'f64'),)))
        self.assertEqual(core_signature(one), (('f64',), 'f64'))
        parse = Export('parse', 'parse', (('text', List('u8')),), Result('u32', PARSE_ERROR))
        self.assertEqual(core_signature(parse), (('i32', 'i32'), 'i32'))
        self.assertEqual((needs_memory([ADD]), needs_realloc([ADD]), needs_memory([grow]), needs_realloc([grow]), needs_realloc([parse])),
                         (False, False, True, False, True))
        with self.assertRaisesRegex(ValueError, 'more than 16'):
            core_signature(Export('wide', 'wide', tuple((f'p{i}', WIDE) for i in range(6)), None))


class EncodingTests(unittest.TestCase):
    def test_empty_world(self):
        self.assertEqual(PREAMBLE.hex(), '0061736d0d000100')
        self.assertEqual(encode_component(EMPTY_MODULE, []).hex(), PREAMBLE.hex() + '0108' + EMPTY_MODULE.hex() + '020401000000')

    def test_one_function(self):
        binary = encode_component(EMPTY_MODULE, [ADD])
        self.assertEqual(binary[len(PREAMBLE) + 16:].hex(), ''.join([
            '0609' '01' '0000' '01' '00' '03616464',  # alias: core func, export of core instance 0, "add"
            '070b' '01' '40' '02' '01617a' '01627a' '007a',  # type: func (a: s32, b: s32) -> s32
            '0806' '01' '0000' '00' '00' '00',  # canon lift: core func 0, no options, type 0
            '0b09' '01' '00' '03616464' '01' '00' '00']))  # export "add": func 0, no ascribed type

    def test_named_types_are_exported_before_their_use(self):
        grow = Export('grow', 'grow', (('w', WIDE), ('by', 'u64')), WIDE)
        parse = Export('parse', 'parse', (('text', List('u8')),), Result('u32', PARSE_ERROR))
        binary = encode_component(EMPTY_MODULE, [grow, parse])
        name = lambda text: f'{len(text):02x}' + text.encode().hex()
        self.assertEqual(binary[len(PREAMBLE) + 16:].hex(), ''.join([
            '0630' '04', '000001' '00' + name('grow'), '000001' '00' + name('parse'),  # core functions 0 and 1
            '000201' '00' + name('memory'), '000001' '00' + name('cabi_realloc'),  # core memory 0, core function 2
            '0714' '01' '72' '03', name('tag') + '7d', name('size') + '77', name('half') + '76',  # type 0: the record
            '0b0a' '01' '00' + name('wide') + '03' '00' '00',  # its export is type 1
            '070c' '01' '40' '02', name('w') + '01', name('by') + '77', '00' '01',  # type 2: func (w: wide, by: u64) -> wide
            '080a' '01' '0000' '00' '02' '0300' '0402' '02',  # lift core function 0 with memory 0 and realloc 2 as type 2
            '0b0a' '01' '00' + name('grow') + '01' '00' '00',  # function 0 exported, which is function 1
            '0714' '02' '70' '7d', '6d' '02' + name('empty') + name('too-long'),  # type 3: list<u8>, type 4: the enum
            '0b11' '01' '00' + name('parse-error') + '03' '04' '00',  # its export is type 5
            '0710' '02' '6a' '0179' '0105', '40' '01' + name('text') + '03', '00' '06',  # types 6 and 7: the result, the function
            '080a' '01' '0000' '01' '02' '0300' '0402' '07',
            '0b0b' '01' '00' + name('parse') + '01' '02' '00']))

    def test_rejections(self):
        with self.assertRaisesRegex(ValueError, 'twice'): encode_component(EMPTY_MODULE, [ADD, ADD])
        importing = EMPTY_MODULE + bytes.fromhex('0104016000000208010165016600' '00')
        with self.assertRaisesRegex(ValueError, 'without imports'): encode_component(importing, [])

    @unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs the wasmtime Python bindings')
    def test_the_empty_world_loads(self):
        import wasmtime
        from wasmtime import component
        engine = wasmtime.Engine()
        loaded = component.Component(engine, encode_component(EMPTY_MODULE, []))
        component.Linker(engine).instantiate(wasmtime.Store(engine), loaded)


class ComponentBuildTests(CExportTestCase):
    def component(self, backend):
        self.crank('build', self.source(SOURCE), '--target', 'wasm', *(['--wasm-backend', 'direct'] if backend == 'direct' else []),
                   '--component', '-o', self.out)
        return self.out / 'module.component.wasm'

    def test_module_wit_and_the_component_have_the_same_names(self):
        from crank_lang.backends.shared.wasm_binary import _read_uleb
        def sections(binary):
            at = 8
            while at < len(binary):
                length, start = _read_uleb(binary, at + 1)
                yield binary[at], binary[start:start + length]
                at = start + length
        def name(data, at):
            length, at = _read_uleb(data, at)
            return data[at:at + length].decode(), at + length
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                binary = self.component(backend).read_bytes()
                wit = (self.out / 'module.wit').read_text()
                stated = ({('type', text) for text in re.findall(r'^  (?:record|enum) %?([a-z0-9-]+) \{$', wit, re.M)}
                          | {('func', text) for text in re.findall(r'^  export %?([a-z0-9-]+): func\(', wit, re.M)})
                embedded, core = set(), set()
                for kind, payload in sections(binary):
                    if kind == 11:  # exports of the component: 0, name, sort, index, no type
                        count, at = _read_uleb(payload, 0)
                        for _ in range(count):
                            text, at = name(payload, at + 1)
                            embedded.add(({1: 'func', 3: 'type'}[payload[at]], text))
                            at = _read_uleb(payload, at + 1)[1] + 1
                    elif kind == 1:
                        self.assertEqual(payload, (self.out / 'module.wasm').read_bytes())
                        for core_kind, core_payload in sections(payload):
                            if core_kind != 7: continue
                            count, at = _read_uleb(core_payload, 0)
                            for _ in range(count):
                                text, at = name(core_payload, at)
                                core.add(text)
                                at = _read_uleb(core_payload, at + 1)[1]
                self.assertEqual(embedded, stated)
                self.assertEqual(len(stated), 8)
                # Only the canonical entry points: no crank_alloc or crank_free beside them.
                self.assertEqual(core - {'_initialize', '__indirect_function_table', 'trap_report'},
                                 {'memory', 'cabi_realloc', 'add', 'checksum', 'grow', 'twice', 'parse', 'main_ParseError_message'})

    def test_what_wit_cannot_state_writes_nothing(self):
        source = self.source('export extern "C" fn clear(data: mut []u8) { for mut b in data { b = 0 } }\n', 'fill.crk')
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                done = self.crank('build', source, '--target', 'wasm', *(['--wasm-backend', 'direct'] if backend == 'direct' else []),
                                  '--component', '-o', self.out, status=1)
                self.assertRegex(done, r'E217: [^\n]*fill\.crk:1: parameter data of clear is mut \[\]u8')
                self.assertEqual([path.name for path in self.out.glob('module.*')], [])

    def test_a_component_needs_an_export(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                done = self.crank('build', self.source('fn main() { }\n', 'none.crk'), '--target', 'wasm', '--wasm-backend', backend,
                                  '--component', '-o', self.out, status=1)
                self.assertIn('E217: --component needs an export extern "C" fn', done)

    @unittest.skipUnless(shutil.which('node'), 'needs node')
    def test_canonical_entry_points(self):
        host = self.source(NODE, 'host.mjs')
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                self.component(backend)
                done = self.run_tool('node', host, self.out / 'module.wasm')
                self.assertEqual((done.returncode, done.stdout),
                                 (0, 'cabi_realloc 11e60398 1 8/1099511627778/1.5 2.5 42 0:3 1:0 1:1 abc\n'), done.stderr)

    @unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs the wasmtime Python bindings')
    def test_wasmtime_calls_the_component(self):
        import types
        import wasmtime
        from wasmtime import component
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                engine = wasmtime.Engine()
                store = wasmtime.Store(engine)
                instance = component.Linker(engine).instantiate(store, component.Component.from_file(engine, str(self.component(backend))))
                def call(name, *arguments):
                    function = instance.get_func(store, name)
                    try: return function(store, *arguments)
                    finally: function.post_return(store)
                self.assertEqual(call('checksum', b'Wikipedia'), 0x11e60398)
                self.assertEqual(call('checksum', b''), 1)
                self.assertEqual(call('add', 40, 2), 42)
                self.assertEqual(vars(call('grow', types.SimpleNamespace(tag=7, size=1 << 40, half=3.0), 2)),
                                 {'tag': 8, 'size': (1 << 40) + 2, 'half': 1.5})
                self.assertEqual(vars(call('twice', types.SimpleNamespace(value=1.25))), {'value': 2.5})
                self.assertEqual([call('parse', text) for text in (b'abc', b'', b'toolong')], [3, 'empty', 'too-long'])


if __name__ == '__main__':
    unittest.main()
