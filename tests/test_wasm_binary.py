"""Core binary encoding and validation using Node's built-in Wasm engine."""
import base64
import json
import math
import shutil
import struct
import subprocess
import unittest

from crank_lang.backends.direct_wasm.wasm_binary import (Module, OP, VALTYPE, BLOCK_VOID, uleb, sleb, const,
                         local_get, local_set, local_tee, call, global_get, global_set,
                         memory_op, memory_copy, memory_fill)


def read_uleb(data, offset):
    value, shift = 0, 0
    while True:
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if not byte & 128:
            return value, offset
        shift += 7


def sections(binary):
    result, offset = {}, 8
    while offset < len(binary):
        kind = binary[offset]
        size, offset = read_uleb(binary, offset + 1)
        result[kind] = binary[offset:offset + size]
        offset += size
    return result


class EncodingTests(unittest.TestCase):
    def test_leb_known_vectors_and_bounds(self):
        for value, expected in [(0, '00'), (127, '7f'), (128, '8001'),
                                (624485, 'e58e26'), (2**32-1, 'ffffffff0f')]:
            self.assertEqual(uleb(value).hex(), expected)
        for value, bits, expected in [(0, 32, '00'), (63, 32, '3f'), (64, 32, 'c000'),
                                      (-1, 32, '7f'), (-64, 32, '40'), (-65, 32, 'bf7f'),
                                      (-624485, 32, '9bf159'),
                                      (-2**31, 32, '8080808078'),
                                      (2**31-1, 32, 'ffffffff07'),
                                      (-2**63, 64, '8080808080808080807f')]:
            self.assertEqual(sleb(value, bits).hex(), expected)
        for value in (-1, True, 1.5):
            with self.assertRaises(ValueError):
                uleb(value)
        for value, bits in [(2**31, 32), (-2**31-1, 32), (0, 0), (0, True), (True, 32)]:
            with self.assertRaises(ValueError):
                sleb(value, bits)

    def test_constants_and_index_helpers(self):
        self.assertEqual(const(2**32-1, 'i32'), b'\x41\x7f')
        self.assertEqual(const(2**64-1, 'i64'), b'\x42\x7f')
        self.assertEqual(const(-0.0, 'f32'), b'\x43\x00\x00\x00\x80')
        self.assertEqual(const(1.5, 'f64'), b'\x44' + struct.pack('<d', 1.5))
        self.assertEqual(const(math.inf, 'f32'), b'\x43\x00\x00\x80\x7f')
        self.assertEqual(local_get(128), b'\x20\x80\x01')
        self.assertEqual(local_set(2), b'\x21\x02')
        self.assertEqual(local_tee(2), b'\x22\x02')
        self.assertEqual(call(130), b'\x10\x82\x01')
        for helper in (local_get, local_set, local_tee, call, global_get, global_set):
            for index in (-1, 2**32, True):
                with self.assertRaises(ValueError):
                    helper(index)
        for value, ty in [(2**32, 'i32'), (-2**63-1, 'i64'), (1, 'u32'),
                          (True, 'i32'), ('1', 'f32'), (1e100, 'f32')]:
            with self.assertRaises(ValueError):
                const(value, ty)

    def test_sections_signatures_and_local_order(self):
        module = Module()
        first = module.declare_function(('i32',), 'i32', 'first')
        second = module.declare_function(('i32',), 'i32')
        module.define_function(second, (), local_get(0))
        module.define_function(first, ('i32', 'i32', 'f64', 'i32'), local_get(0))
        encoded = module.encode()
        self.assertEqual(encoded, module.encode())
        self.assertEqual(encoded[:8], b'\0asm\1\0\0\0')
        parts = sections(encoded)
        self.assertEqual(list(parts), [1, 3, 7, 10])
        self.assertEqual(parts[1], b'\x01\x60\x01\x7f\x01\x7f')
        self.assertEqual(parts[3], b'\x02\x00\x00')
        bodies = parts[10]
        count, start = read_uleb(bodies, 0)
        size, start = read_uleb(bodies, start)
        self.assertEqual(count, 2)
        self.assertEqual(bodies[start:start + size], b'\x03\x02\x7f\x01\x7c\x01\x7f\x20\x00\x0b')

    def test_failure_status_calls_get_unlikely_branch_hints(self):
        module = Module()
        status = module.declare_function(('i32',), 'i32')
        caller = module.declare_function(('i32',), None, 'caller')
        module.define_function(status, (), local_get(0))
        module.define_function(caller, ('i32',), local_get(0) + call(status) + OP['if'] + BLOCK_VOID + OP['end'])
        self.assertEqual(list(sections(module.encode())), [1, 3, 7, 10])
        module.failure_status_functions = frozenset({status})
        parts = sections(module.encode())
        self.assertEqual(list(parts), [1, 3, 7, 0, 10])
        name = b'metadata.code.branch_hint'
        # Function 1, one hint: the if sits after the one-group local
        # declaration (3 bytes), local.get 0 and call 0 (2 bytes each).
        self.assertEqual(parts[0], bytes([len(name)]) + name + b'\x01\x01\x01\x07\x01\x00')

    def test_invalid_module_operations_are_rejected_without_partial_declaration(self):
        module = Module()
        first = module.declare_function((), None, 'same')
        for params, result, export in [(('u8',), None, None), ((), 'u8', None),
                                       ((), None, 'same'), ((), None, '\ud800')]:
            with self.assertRaises(ValueError):
                module.declare_function(params, result, export)
        self.assertEqual(module.declare_function((), None), 1)
        for index in (-1, 2, True, 2**32):
            with self.assertRaises(ValueError):
                module.define_function(index, (), b'')
            with self.assertRaises(ValueError):
                module.export_function('bad', index)
        with self.assertRaises(ValueError):
            module.encode()
        with self.assertRaises(ValueError):
            module.define_function(first, ('u8',), b'')
        with self.assertRaises(ValueError):
            module.define_function(first, (), bytearray())
        module.define_function(first, (), b'')
        with self.assertRaises(ValueError):
            module.define_function(first, (), b'')
        with self.assertRaises(ValueError):
            module.export_function('same', 1)
        module.define_function(1, (), b'')
        module.encode()

    def test_memory_global_encoding_and_rejections(self):
        module = Module()
        original = module.encode()
        self.assertEqual(original, b'\0asm\1\0\0\0')
        for minimum, maximum in [(-1, None), (65537, None), (1, 0), (0, 65537), (True, None)]:
            with self.assertRaises(ValueError):
                module.declare_memory(minimum, maximum)
        self.assertEqual(module.encode(), original)
        self.assertEqual(module.declare_memory(1, 2, export='memory'), 0)
        with self.assertRaises(ValueError):
            module.declare_memory(1)
        for ty, value, mutable, export in [('i32', 0, True, 'memory'), ('u8', 0, True, None),
                                            ('i32', 2**32, True, None), ('i32', 0, 1, None)]:
            with self.assertRaises(ValueError):
                module.declare_global(ty, value, mutable, export)
        self.assertEqual(module.declare_global('i32', 65536, export='sp'), 0)
        self.assertEqual(module.declare_global('i64', -1, mutable=False), 1)
        with self.assertRaises(ValueError):
            module.declare_function((), None, 'sp')
        fn = module.declare_function((), None, 'fn')
        module.define_function(fn, (), b'')
        parts = sections(module.encode())
        self.assertEqual(list(parts), [1, 3, 5, 6, 7, 10])
        self.assertEqual(parts[5], b'\x01\x01\x01\x02')
        self.assertEqual(global_get(128), b'\x23\x80\x01')
        self.assertEqual(global_set(0), b'\x24\x00')
        self.assertEqual(memory_op('i64.load', 3, 128), b'\x29\x03\x80\x01')
        self.assertEqual(memory_op('i32.store8'), b'\x3a\x00\x00')
        self.assertEqual(memory_copy(), b'\xfc\x0a\x00\x00')
        self.assertEqual(memory_fill(), b'\xfc\x0b\x00')
        for name, alignment, offset in [('i32.add', 0, 0), ('i32.load8_u', 1, 0),
                                        ('i64.store', 4, 0), ('f32.load', -1, 0),
                                        ('i32.load', 0, 2**32), ('i32.load', 0, -1)]:
            with self.assertRaises(ValueError):
                memory_op(name, alignment, offset)
        for helper in (global_get, global_set):
            with self.assertRaises(ValueError):
                helper(-1)
        unbounded = Module()
        unbounded.declare_memory(0)
        self.assertEqual(sections(unbounded.encode())[5], b'\x01\x00\x00')

    def test_import_indices_signatures_and_rejections(self):
        module = Module()
        for namespace, name, params, result in [(None, 'f', (), None), ('env', '\ud800', (), None),
                                                ('env', 'f', ('u8',), None), ('env', 'f', (), 'u8')]:
            with self.assertRaises(ValueError):
                module.import_function(namespace, name, params, result)
        imported = module.import_function('env', 'f', ('i32',), 'i32')
        self.assertEqual(imported, 0)
        module.export_function('imported', imported)
        parts = sections(module.encode())
        self.assertEqual(list(parts), [1, 2, 7])
        self.assertEqual(parts[2], b'\x01\x03env\x01f\x00\x00')
        with self.assertRaises(ValueError):
            module.define_function(imported, (), local_get(0))
        defined = module.declare_function(('i32',), 'i32', 'defined')
        self.assertEqual(defined, 1)
        with self.assertRaises(ValueError):
            module.import_function('env', 'late', (), None)
        with self.assertRaises(ValueError):
            module.encode()
        module.define_function(defined, (), local_get(0) + call(imported))
        parts = sections(module.encode())
        self.assertEqual(parts[1], b'\x01\x60\x01\x7f\x01\x7f')
        self.assertEqual(parts[3], b'\x01\x00')
        self.assertEqual(parts[10][0], 1)
        with self.assertRaises(ValueError):
            module.import_function('env', 'late', (), None)
        no_imports = Module()
        no_imports.declare_function((), None)
        with self.assertRaises(ValueError):
            no_imports.import_function('env', 'late', (), None)

    def test_data_segment_validation_and_initial_memory_bounds(self):
        for offset, contents in [(-1, b''), (2**32, b''), (True, b''), (0, bytearray()), (0, 'abc')]:
            with self.assertRaises(ValueError):
                Module().add_data(offset, contents)
        missing_memory = Module()
        missing_memory.add_data(0, b'')
        with self.assertRaisesRegex(ValueError, 'require declared memory'):
            missing_memory.encode()
        for offset, contents in [(65536, b'x'), (65537, b''), (65535, b'xy')]:
            module = Module()
            module.declare_memory(1, 2)
            module.add_data(offset, contents)
            with self.assertRaisesRegex(ValueError, 'initial memory'):
                module.encode()
        module = Module()
        module.add_data(65535, b'x')
        module.add_data(65536, b'')
        module.declare_memory(1)
        self.assertEqual(list(sections(module.encode())), [5, 11])
        zero = Module()
        zero.declare_memory(0)
        zero.add_data(0, b'')
        zero.encode()
        # Validate 32-bit arithmetic without allocating a 4 GiB engine memory.
        full = Module()
        full.declare_memory(65536)
        full.add_data(2**32 - 1, b'x')
        self.assertIn(b'\x41\x7f\x0b\x01x', sections(full.encode())[11])
        full.add_data(2**32 - 1, b'xy')
        with self.assertRaises(ValueError):
            full.encode()

    def test_numeric_opcode_ranges(self):
        # Every numeric opcode from eqz through sign-extension appears exactly once.
        numeric = [code for name, code in OP.items()
                   if name.startswith(('i32.', 'i64.', 'f32.', 'f64.')) and len(code) == 1 and 0x41 <= code[0] <= 0xc4]
        self.assertEqual(sorted(numeric), [bytes([code]) for code in range(0x41, 0xc5)])
        self.assertEqual(OP['i32.add'], b'\x6a')
        self.assertEqual(OP['i64.shr_u'], b'\x88')
        self.assertEqual(OP['f64.copysign'], b'\xa6')
        self.assertEqual(OP['i64.extend32_s'], b'\xc4')
        self.assertEqual(OP['i64.trunc_sat_f64_u'], b'\xfc\x07')


@unittest.skipUnless(shutil.which('node'), 'Node is not installed')
class EngineTests(unittest.TestCase):
    def run_module(self, module, script, imports='{}'):
        encoded = base64.b64encode(module.encode()).decode('ascii')
        program = '''
const assert = require('node:assert/strict');
const bytes = Buffer.from(JSON.parse(require('node:fs').readFileSync(0, 'utf8')), 'base64');
assert.equal(WebAssembly.validate(bytes), true);
const instance = new WebAssembly.Instance(new WebAssembly.Module(bytes));
const e = instance.exports;
'''.replace('new WebAssembly.Module(bytes));', 'new WebAssembly.Module(bytes), ' + imports + ');') + script
        result = subprocess.run(['node', '-e', program], input=json.dumps(encoded),
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_forward_calls_locals_structured_control_and_scalar_constants(self):
        module = Module()
        entry = module.declare_function(('i32',), 'i32', 'entry')
        later = module.declare_function(('i32',), 'i32')
        module.define_function(entry, ('i32',), local_get(0) + call(later) + local_set(1)
                               + local_get(1) + const(1, 'i32') + OP['i32.add'])
        module.define_function(later, (), local_get(0) + const(2, 'i32') + OP['i32.mul'])
        module.export_function('alias', entry)
        for name, ty, value in [('min64', 'i64', -2**63), ('unsigned64', 'i64', 2**64-1),
                                ('float32', 'f32', 1.25), ('negativeZero', 'f64', -0.0),
                                ('infinity', 'f64', math.inf), ('nan', 'f32', math.nan)]:
            index = module.declare_function((), ty, name)
            module.define_function(index, (), const(value, ty))
        branch = module.declare_function(('i32',), 'i32', 'branch')
        module.define_function(branch, (), local_get(0) + OP['if'] + VALTYPE['i32']
                               + const(7, 'i32') + OP['else'] + const(9, 'i32') + OP['end'])
        nothing = module.declare_function((), None, 'nothing')
        module.define_function(nothing, (), OP['block'] + BLOCK_VOID + OP['end'])
        self.run_module(module, '''
assert.equal(e.entry(20), 41); assert.equal(e.alias(2), 5);
assert.equal(e.min64(), -(2n ** 63n)); assert.equal(e.unsigned64(), -1n);
assert.equal(e.float32(), 1.25); assert(Object.is(e.negativeZero(), -0));
assert.equal(e.infinity(), Infinity); assert(Number.isNaN(e.nan()));
assert.equal(e.branch(0), 9); assert.equal(e.branch(1), 7);
assert.equal(e.nothing(), undefined);
''')

    def test_large_indices_sections_and_utf8_exports(self):
        module = Module()
        for _ in range(131):
            index = module.declare_function((), 'i32')
            module.define_function(index, (), const(index, 'i32'))
        name = 'λ' * 100
        module.export_function(name, 130)
        caller = module.declare_function((), 'i32', 'caller')
        module.define_function(caller, (), call(130))
        self.run_module(module, f'assert.equal(e[{json.dumps(name)}](), 130); assert.equal(e.caller(), 130);')

    def test_all_numeric_instructions_validate(self):
        module = Module()
        comparisons = {'eqz', 'eq', 'ne', 'lt', 'gt', 'le', 'ge', 'lt_s', 'lt_u',
                       'gt_s', 'gt_u', 'le_s', 'le_u', 'ge_s', 'ge_u'}
        unary = {'eqz', 'clz', 'ctz', 'popcnt', 'abs', 'neg', 'ceil', 'floor',
                 'trunc', 'nearest', 'sqrt', 'extend8_s', 'extend16_s', 'extend32_s'}
        for name, opcode in OP.items():
            if '.' not in name or name.split('.')[0] not in VALTYPE or name.endswith('.const') or opcode[0] < 0x45:
                continue
            ty, operation = name.split('.')
            result = 'i32' if operation in comparisons else ty
            source = next((t for t in VALTYPE if t in operation), ty)
            arity = 1 if operation in unary or source != ty else 2
            index = module.declare_function((source,) * arity, result)
            module.define_function(index, (), b''.join(local_get(i) for i in range(arity)) + opcode)
        self.run_module(module, '')

    def test_memory_globals_bulk_ops_and_bounds(self):
        module = Module()
        module.declare_memory(1, 1, export='memory')
        sp = module.declare_global('i32', 65536, export='sp')
        module.declare_global('i64', 2**64-1, mutable=False, export='wide')
        module.declare_global('f32', 1.25, mutable=False, export='fraction')
        module.declare_global('f64', -0.0, mutable=False, export='zero')
        adjust = module.declare_function(('i32',), 'i32', 'adjust')
        module.define_function(adjust, (), global_get(sp) + local_get(0) + OP['i32.sub']
                               + global_set(sp) + global_get(sp))
        store = module.declare_function(('i32', 'i32'), None, 'store')
        module.define_function(store, (), local_get(0) + local_get(1) + memory_op('i32.store', 2, 4))
        load = module.declare_function(('i32',), 'i32', 'load')
        module.define_function(load, (), local_get(0) + memory_op('i32.load', 2, 4))
        for name, instruction in [('copy', memory_copy()), ('fill', memory_fill())]:
            index = module.declare_function(('i32', 'i32', 'i32'), None, name)
            module.define_function(index, (), local_get(0) + local_get(1) + local_get(2) + instruction)
        self.run_module(module, """
assert.equal(e.memory.buffer.byteLength, 65536);
assert.equal(e.sp.value, 65536); assert.equal(e.adjust(16), 65520);
assert.equal(e.wide.value, -1n); assert.equal(e.fraction.value, 1.25);
assert(Object.is(e.zero.value, -0));
e.store(12, 0x12345678); assert.equal(e.load(12), 0x12345678);
const memoryBytes = new Uint8Array(e.memory.buffer);
assert.deepEqual(Array.from(memoryBytes.slice(16, 20)), [0x78, 0x56, 0x34, 0x12]);
e.fill(20, 0xab, 4); assert.deepEqual(Array.from(memoryBytes.slice(20, 24)), [171,171,171,171]);
e.copy(17, 16, 4); assert.deepEqual(Array.from(memoryBytes.slice(16, 21)), [0x78,0x78,0x56,0x34,0x12]);
assert.throws(() => e.load(65532), WebAssembly.RuntimeError);
assert.throws(() => e.fill(65535, 0, 2), WebAssembly.RuntimeError);
assert.throws(() => e.copy(65535, 0, 2), WebAssembly.RuntimeError);
assert.throws(() => e.memory.grow(1), RangeError);
""")

    def test_all_load_store_instructions_validate(self):
        module = Module()
        module.declare_memory(1)
        for name in OP:
            if '.load' in name:
                ty = name.split('.')[0]
                index = module.declare_function(('i32',), ty)
                module.define_function(index, (), local_get(0) + memory_op(name))
            elif '.store' in name:
                ty = name.split('.')[0]
                index = module.declare_function(('i32', ty), None)
                module.define_function(index, (), local_get(0) + local_get(1) + memory_op(name))
        self.run_module(module, '')

    def test_imported_calls_forward_definitions_and_static_utf8(self):
        module = Module()
        write = module.import_function('env', 'write', ('i32', 'i32'), None)
        double = module.import_function('数学', '倍', ('i32',), 'i32')
        main = module.declare_function((), 'i32', 'main')
        forward = module.declare_function(('i32',), 'i32')
        self.assertEqual((write, double, main, forward), (0, 1, 2, 3))
        payload = 'error: λ\0雪'.encode('utf-8')
        module.add_data(65536, payload)
        module.add_data(131071, b'Z')
        module.add_data(131072, b'')
        module.declare_memory(2, 2, export='memory')
        module.define_function(main, (), const(65536, 'i32') + const(len(payload), 'i32')
                               + call(write) + const(21, 'i32') + call(forward))
        module.define_function(forward, (), local_get(0) + call(double))
        module.export_function('double', double)
        imports = """{env: {write(ptr, len) {
            globalThis.observed = Array.from(new Uint8Array(instance.exports.memory.buffer, ptr, len));
        }}, '数学': {'倍': x => x * 2}}"""
        self.run_module(module, f"""
assert.equal(e.main(), 42);
assert.equal(e.double(3), 6);
assert.deepEqual(globalThis.observed, {list(payload)});
assert.equal(new Uint8Array(e.memory.buffer)[131071], 90);
assert.deepEqual(WebAssembly.Module.imports(new WebAssembly.Module(bytes)).map(x => x.kind), ['function','function']);
""", imports)

    def test_import_only_module_and_data_overlap_order(self):
        imports = Module()
        index = imports.import_function('env', 'identity', ('i64',), 'i64')
        imports.export_function('identity', index)
        self.run_module(imports, 'assert.equal(e.identity(42n), 42n);', '{env: {identity: x => x}}')
        data = Module()
        data.declare_memory(1, export='memory')
        data.add_data(0, b'abc\0')
        data.add_data(1, b'Z')
        data.add_data(65536, b'')
        self.run_module(data, "assert.deepEqual(Array.from(new Uint8Array(e.memory.buffer, 0, 4)), [97,90,99,0]);")

    def test_empty_module(self):
        self.run_module(Module(), 'assert.deepEqual(Object.keys(e), []);')

    def debug_module(self):
        module = Module()
        first = module.declare_function(("i32",), "i32")
        second = module.declare_function(("i32", "i64"), "i32", export="second")
        module.define_function(first, (), local_get(0))
        module.define_function(second, (), local_get(0))
        return module, first, second

    def custom_sections(self, binary):
        """[(name, payload)] of the custom sections, in file order, and the ids of all sections."""
        found, kinds, offset = [], [], 8
        while offset < len(binary):
            kind = binary[offset]
            size, offset = read_uleb(binary, offset + 1)
            kinds.append(kind)
            if kind == 0:
                length, start = read_uleb(binary, offset)
                found.append((binary[start:start + length].decode(), binary[start + length:offset + size]))
            offset += size
        return found, kinds

    def test_a_module_without_debug_data_has_no_custom_section(self):
        module, _, _ = self.debug_module()
        self.assertEqual(self.custom_sections(module.encode())[0], [])

    def test_debug_data_is_a_name_section_and_places(self):
        module, first, second = self.debug_module()
        module.set_debug_data({second: "second", first: "first"}, {second: {1: "wide", 0: "count"}, first: {}},
                              {second: "a.crk:7:1"})
        found, kinds = self.custom_sections(module.encode())
        self.assertEqual([name for name, _ in found], ["crank.places", "name"])
        # The name section is the last one, after code and data.
        self.assertEqual(kinds[-1], 0)
        self.assertEqual(dict(found)["crank.places"], b"\x01\x01\x09a.crk:7:1")
        functions = b"\x02\x00\x05first\x01\x06second"
        locals_ = b"\x01\x01\x02\x00\x05count\x01\x04wide"
        self.assertEqual(dict(found)["name"], b"\x01" + bytes([len(functions)]) + functions
                         + b"\x02" + bytes([len(locals_)]) + locals_)
        # The engine validates the module with its custom sections.
        self.run_module(module, "assert.equal(e.second(5, 1n), 5);")
        with self.assertRaises(ValueError):
            module.set_debug_data({9: "missing"})

    def source_lines(self, binary):
        """[(module offset, file or None, line)] of "crank.lines"."""
        payload = dict(self.custom_sections(binary)[0])["crank.lines"]
        count, at = read_uleb(payload, 0)
        files = []
        for _ in range(count):
            length, at = read_uleb(payload, at)
            files.append(payload[at:at + length].decode())
            at += length
        count, at = read_uleb(payload, at)
        rows, offset = [], 0
        for _ in range(count):
            step, at = read_uleb(payload, at)
            file, at = read_uleb(payload, at)
            line, at = read_uleb(payload, at)
            offset += step
            rows.append((offset, files[file - 1] if file else None, line))
        return rows

    def lined_module(self):
        module = Module()
        plain = module.declare_function((), None)
        lined = module.declare_function((), None, export="lined")
        module.define_function(plain, (), b"")
        code = const(1, "i32") + OP["drop"]
        module.define_function(lined, ("i32",), code + call(plain) + OP["unreachable"],
                               lines=[(0, "a.crk", 3), (len(code), "a.crk", 4), (len(code) + 2, "b.crk", 9)])
        return module, plain, lined

    def test_lines_are_module_offsets_of_statements(self):
        module, _, _ = self.lined_module()
        binary = module.encode()
        rows = self.source_lines(binary)
        # Each body starts with an entry without a line; the first one is the empty body.
        self.assertEqual([row[1:] for row in rows],
                         [(None, 0), (None, 0), ("a.crk", 3), ("a.crk", 4), ("b.crk", 9)])
        self.assertEqual([binary[offset] for offset, _, _ in rows[2:]], [0x41, 0x10, 0x00])
        # The second body starts at its local declarations: one group of i32.
        self.assertEqual(binary[rows[1][0]:rows[1][0] + 3], b"\x01\x01\x7f")
        self.assertEqual([offset for offset, _, _ in rows], sorted(offset for offset, _, _ in rows))

    def test_lines_follow_removed_functions(self):
        module = Module()
        dead = module.declare_function((), None)
        plain = module.declare_function((), None)
        lined = module.declare_function((), None, export="lined")
        module.define_function(dead, (), b"")
        module.define_function(plain, (), b"")
        module.define_function(lined, (), call(plain) + OP["unreachable"], lines=[(0, "a.crk", 3), (2, "a.crk", 4)])
        module.remove_functions({dead})
        binary = module.encode()
        rows = self.source_lines(binary)
        self.assertEqual([row[1:] for row in rows], [(None, 0), (None, 0), ("a.crk", 3), ("a.crk", 4)])
        self.assertEqual([binary[offset] for offset, _, _ in rows[2:]], [0x10, 0x00])

    def test_debug_data_follows_removed_functions(self):
        module, first, second = self.debug_module()
        module.set_debug_data({first: "first", second: "second"}, {first: {0: "n"}, second: {0: "count"}},
                              {first: "a.crk:1:1", second: "a.crk:7:1"})
        module.remove_functions({first})
        found, _ = self.custom_sections(module.encode())
        self.assertEqual(dict(found)["crank.places"], b"\x01\x00\x09a.crk:7:1")
        self.assertNotIn(b"first", dict(found)["name"])
        self.assertIn(b"\x00\x06second", dict(found)["name"])


if __name__ == '__main__':
    unittest.main()
