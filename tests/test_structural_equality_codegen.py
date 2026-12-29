"""Scalar leaves of structural equality use typed Wasm comparisons directly."""
from pathlib import Path
import unittest
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import compile_source
from tools.checks.conformance import checked
import test_direct_wasm as direct_tests
import test_wasm_binary as wasm_binary_tests
from crank_lang.backends.direct_wasm.wasm_numeric import comparison
from crank_lang.backends.shared.wasm_binary import local_get, OP
from crank_lang.backends.direct_wasm.wasm_abi import SCALARS as _WASM_SCALARS

# A function value ('fn') is a table slot, not a numeric leaf.
SCALARS = {name: kind for name, kind in _WASM_SCALARS.items() if name != 'fn'}

ROOT = Path(__file__).resolve().parents[1]
# fn and EnvPtr are function-value words, not values a program compares structurally.
COMPARABLE = {name: value for name, value in SCALARS.items() if name not in {"fn", "EnvPtr"}}


class StructuralEqualityCodegenTests(unittest.TestCase):
    def test_a_nan_inside_data_differs_from_itself_on_four_backends(self):
        import shutil
        import tempfile
        if not (shutil.which('node') and shutil.which('clang')): self.skipTest('Node and Clang are required')
        from tools.checks import fuzz_differential as fuzz
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute((ROOT / 'tests' / 'pass' / 'nan-inside-data.crk').read_text(), folder)
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results['interpreter']['output'].decode().splitlines(), [
            'true true false', 'true true', 'true false true true false', 'true',
            'false false true', 'false false', 'false true false true false', 'false', 'true'])

    def test_numeric_helpers_are_exact_inline_equivalent(self):
        for name, value_type in COMPARABLE.items():
            with self.subTest(name=name):
                helper = comparison('==', 'i32' if name == 'bool' else name)
                self.assertEqual(helper.locals, ())
                self.assertEqual(helper.params, (value_type, value_type))
                self.assertEqual(helper.result, 'i32')
                self.assertEqual(helper.code, local_get(0) + local_get(1) + OP[value_type + '.eq'])

    def test_structural_leaves_do_not_request_comparison_helpers(self):
        for name in COMPARABLE:
            with self.subTest(name=name):
                source = f'export extern "C" fn equal(a: {name}, b: {name}) -> bool {{ return [1]{name} {{a}} == [1]{name} {{b}} }}'
                _, _, checker, diagnostics = compile_source(source)
                self.assertEqual(diagnostics, [])
                backend = DirectWasmBackend(checker)
                backend.generate()
                # u8 sequences compare through the shared bytes_equal helper.
                self.assertTrue(backend.equalities or ('bytes_equal',) in backend.helpers)
                self.assertFalse(any(key[0] == 'comparison' for key in backend.numeric_forms))

    def test_scalar_edges_match_clang(self):
        runner = direct_tests.DirectWasmTests()
        for name, values in {
            'u8': [('0','0'),('0','255'),('255','255')],
            'bool': [('0','0'),('0','1'),('1','1')],
            'i32': [('-2147483648','-2147483648'),('-1','2147483647')],
            'u32': [('4294967295','4294967295'),('0','4294967295')],
            'i64': [('-9223372036854775808','-9223372036854775808'),('-1','9223372036854775807')],
            'u64': [('18446744073709551615','18446744073709551615'),('0','18446744073709551615'),('18446744073709551614','18446744073709551615')],
            'usize': [('18446744073709551615','18446744073709551615'),('0','18446744073709551615'),('18446744073709551614','18446744073709551615')],
            'f32': [('0','-0'),('NaN','NaN'),('Infinity','Infinity'),('Infinity','-Infinity'),('1','2')],
            'f64': [('0','-0'),('NaN','NaN'),('Infinity','Infinity'),('Infinity','-Infinity'),('1','2')],
        }.items():
            with self.subTest(name=name):
                source = f'export extern "C" fn equal(a: {name}, b: {name}) -> bool {{ return [2]{name} {{a,b}} == [2]{name} {{b,a}} }}'
                checker = runner.checked(source)
                actual = runner.differential(checker, [('equal', list(pair)) for pair in values])
                decode = float if name in {'f32', 'f64'} else int
                expected = [{'value': str(int(decode(a) == decode(b)))} for a,b in values]
                self.assertEqual(actual, expected)

    def test_tail_offsets_feed_the_first_load_directly(self):
        from crank_lang.backends.direct_wasm.direct_wasm_memory import bytes_equality_code
        from crank_lang.backends.direct_wasm.wasm_code import decode
        from crank_lang.backends.shared.wasm_binary import const, local_tee, memory_op

        code = bytes_equality_code()
        instructions = decode(code)
        self.assertEqual(sum(raw == local_get(3) for _, _, raw in instructions), 3)
        for width, op in ((2, 'i32.load16_u'), (4, 'i32.load'), (8, 'i64.load')):
            with self.subTest(width=width):
                offset = local_get(2) + const(width, 'i64') + OP['i64.sub'] + OP['i32.wrap_i64']
                read = OP['i32.add'] + memory_op(op)
                self.assertIn(local_get(0) + offset + local_tee(3) + read + local_get(1) + local_get(3) + read, code)

    @unittest.skipUnless(direct_tests.NODE, "Node is not installed")
    def test_byte_equality_at_linear_memory_end(self):
        _, _, checker, diagnostics = compile_source('fn main() {}')
        self.assertEqual(diagnostics, [])
        backend = DirectWasmBackend(checker)
        backend.module.declare_memory(1, 1, export='memory')
        backend.module.export_function('equal', backend.bytes_equality())
        wasm_binary_tests.EngineTests().run_module(backend.module, """
const data = new Uint8Array(e.memory.buffer);
const end = data.length;
assert.equal(e.equal(end, end, 0n), 1);
for (let length = 1; length <= 65; ++length) {
    const left = 129;
    const right = end - length;
    for (let i = 0; i < length; ++i) {
        data[left + i] = data[right + i] = (length + i * 19) & 255;
    }
    assert.equal(e.equal(left, right, BigInt(length)), 1, `length ${length}`);
    assert.equal(e.equal(right, left, BigInt(length)), 1, `length ${length}, reversed`);
    for (let i = 0; i < length; ++i) {
        data[right + i] ^= 0x80;
        assert.equal(e.equal(left, right, BigInt(length)), 0, `length ${length}, difference at ${i}`);
        data[right + i] ^= 0x80;
    }
}
// Overlapping views ending at a page boundary. Only one side includes
// the leading byte, and only the other side includes the final byte.
for (const length of [7, 8, 9, 15, 16, 17, 24, 25, 32, 33]) {
    const left = end - length - 1;
    const right = left + 1;
    const n = BigInt(length);
    data.fill(0x7f, left);
    assert.equal(e.equal(left, right, n), 1);
    assert.equal(e.equal(right, right, n), 1);
    for (const i of [left, end - 1]) {
        data[i] ^= 0x80;
        assert.equal(e.equal(left, right, n), 0);
        assert.equal(e.equal(right, left, n), 0);
        data[i] ^= 0x80;
    }
}
""")

    def test_lengths_effects_padding_and_float_semantics_fixture(self):
        runner = direct_tests.DirectWasmTests()
        checker = checked(ROOT / 'tests/pass/native-byte-equality.crk')
        self.assertEqual(runner.differential(checker, [('__run', []), ('__test_0', [])]),
                         [{'value': '0'}, {'value': None}])


if __name__ == '__main__':
    unittest.main()
