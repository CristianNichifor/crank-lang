"""Core binary encoding and validation using Node's built-in Wasm engine."""
import base64
import json
import math
import shutil
import struct
import subprocess
import unittest

from wasm_binary import (Module, OP, VALTYPE, BLOCK_VOID, uleb, sleb, const,
                         local_get, local_set, local_tee, call)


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
        for helper in (local_get, local_set, local_tee, call):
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

    def test_numeric_opcode_ranges(self):
        # Every numeric opcode from eqz through sign-extension appears exactly once.
        numeric = [code for name, code in OP.items()
                   if name.startswith(('i32.', 'i64.', 'f32.', 'f64.')) and len(code) == 1]
        self.assertEqual(sorted(numeric), [bytes([code]) for code in range(0x41, 0xc5)])
        self.assertEqual(OP['i32.add'], b'\x6a')
        self.assertEqual(OP['i64.shr_u'], b'\x88')
        self.assertEqual(OP['f64.copysign'], b'\xa6')
        self.assertEqual(OP['i64.extend32_s'], b'\xc4')
        self.assertEqual(OP['i64.trunc_sat_f64_u'], b'\xfc\x07')


@unittest.skipUnless(shutil.which('node'), 'Node is not installed')
class EngineTests(unittest.TestCase):
    def run_module(self, module, script):
        encoded = base64.b64encode(module.encode()).decode('ascii')
        program = '''
const assert = require('node:assert/strict');
const bytes = Buffer.from(JSON.parse(require('node:fs').readFileSync(0, 'utf8')), 'base64');
assert.equal(WebAssembly.validate(bytes), true);
const instance = new WebAssembly.Instance(new WebAssembly.Module(bytes));
const e = instance.exports;
''' + script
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
            if '.' not in name or name.split('.')[0] not in VALTYPE or name.endswith('.const'):
                continue
            ty, operation = name.split('.')
            result = 'i32' if operation in comparisons else ty
            source = next((t for t in VALTYPE if t in operation), ty)
            arity = 1 if operation in unary or source != ty else 2
            index = module.declare_function((source,) * arity, result)
            module.define_function(index, (), b''.join(local_get(i) for i in range(arity)) + opcode)
        self.run_module(module, '')

    def test_empty_module(self):
        self.run_module(Module(), 'assert.deepEqual(Object.keys(e), []);')


if __name__ == '__main__':
    unittest.main()
