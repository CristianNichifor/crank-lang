"""Differential checks for the first explicit SIMD operations."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/simd-operations/main.crk'
IMPORT = 'import "base:simd"\n'
INTEGERS = tuple((signedness + str(bits), 128 // bits, bits, signedness == 'i')
                 for bits in (8, 16, 32, 64) for signedness in ('i', 'u'))


def fixed_array(ty, values):
    return f'[{len(values)}]{ty} {{ ' + ', '.join(map(str, values)) + ' }'


def shape_test(ty, count, bits=None, signed=False):
    """Build a test with an independent scalar oracle for every lane."""
    values = list(range(1, count + 1))
    original = fixed_array(ty, values)
    replacement = 31
    lines = [
        f'test "{ty} operations" {{',
        f'    let source = {original}',
        '    let a = simd.from_array(source)',
        f'    let filled = simd.splat({ty}, {count}, {replacement})',
        '    assert(a == simd.from_array(simd.to_array(a)))',
        '    assert(a != filled)',
        '    assert(!(a != a))',
        '    let array = simd.to_array(a)',
        f'    for i in 0..{count} {{',
        '        assert_equal(array[i], source[i])',
        f'        assert_equal(simd.to_array(filled)[i], {replacement} as {ty})',
        '    }',
        '    mut changed = a',
    ]
    for lane in range(count):
        lines.extend((
            f'    assert_equal(simd.extract(a, {lane}), {values[lane]} as {ty})',
            f'    changed = simd.replace(changed, {lane}, {replacement})',
            f'    assert_equal(simd.extract(changed, {lane}), {replacement} as {ty})',
            f'    assert_equal(simd.extract(a, {lane}), {values[lane]} as {ty})',
        ))
    lines.append('    assert(changed == filled)')
    if bits is not None:
        maximum = (1 << (bits - 1 if signed else bits)) - 1
        minimum = -(1 << (bits - 1)) if signed else 0
        left = [maximum if lane % 2 == 0 else minimum for lane in range(count)]
        right = [1 if lane % 2 == 0 else (-1 if signed else maximum)
                 for lane in range(count)]
        expected = [minimum if lane % 2 == 0 else maximum for lane in range(count)]
        lines.extend((
            f'    let left = simd.from_array({fixed_array(ty, left)})',
            f'    let right = simd.from_array({fixed_array(ty, right)})',
            '    let sum = simd.wrapping_add(left, right)',
            f'    let expected = {fixed_array(ty, expected)}',
            f'    for i in 0..{count} {{ assert_equal(simd.to_array(sum)[i], expected[i]) }}',
            '    assert(sum == simd.from_array(expected))',
        ))
    lines.append('}')
    return '\n'.join(lines)


# Quiet and signalling NaNs, signed zero, finite encodings. Equality must
# follow scalar equality while lane movement preserves the underlying bits.
def float_test(ty, count, zero_sign, nan, signalling):
    return f"""test "{ty} bit preservation and equality" {{
    let positive = simd.splat({ty}, {count}, 0.0)
    let negative = simd.splat({ty}, {count}, {ty}_from_bits({zero_sign}))
    assert(positive == negative)
    assert(!(positive != negative))
    let changed = simd.replace(positive, 0, {ty}_from_bits({nan}))
    assert(changed != changed)
    assert(!(changed == changed))
    assert_equal({ty}_to_bits(simd.extract(changed, 0)), {nan})
    let carried = simd.replace(negative, 1, {ty}_from_bits({signalling}))
    let array = simd.to_array(carried)
    assert_equal({ty}_to_bits(array[0]), {zero_sign})
    assert_equal({ty}_to_bits(array[1]), {signalling})
    let roundtrip = simd.from_array(array)
    assert_equal({ty}_to_bits(simd.extract(roundtrip, 0)), {zero_sign})
    assert_equal({ty}_to_bits(simd.extract(roundtrip, 1)), {signalling})
    let splatted = simd.splat({ty}, {count}, {ty}_from_bits({signalling}))
    let bits = simd.to_array(splatted)
    for i in 0..{count} {{ assert_equal({ty}_to_bits(bits[i]), {signalling}) }}
}}"""


class SimdOperationTests(unittest.TestCase):
    def run_backends(self, path, count):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                if backend == 'native' and sys.platform == 'win32':
                    from native_fixture import run_passing_tests
                    run_passing_tests(path, count)
                    continue
                result = subprocess.run([sys.executable, str(ROOT / 'crank'), 'test',
                                         str(path), '--backend', backend],
                                        capture_output=True, text=True, timeout=300, cwd=ROOT)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f'{count}/{count} tests passed', result.stdout)

    def test_shape_operations_on_all_backends(self):
        tests = [shape_test(*shape) for shape in INTEGERS] + [
            shape_test('f32', 4), shape_test('f64', 2),
            float_test('f32', 4, 2147483648, 2143289345, 2139095041),
            float_test('f64', 2, 9223372036854775808, 9221120237041090561, 9218868437227405313),
        ]
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'shapes.crk'
            source.write_text(IMPORT + '\n\n'.join(tests), encoding='utf-8')
            self.run_backends(source, len(tests))

    def test_storage_and_generic_calls_on_all_backends(self):
        self.run_backends(FIXTURE, 3)

    def test_bare_vector_does_not_claim_equal_bound(self):
        self.diagnostic("""fn same(comptime T: Type, a: T, b: T) -> bool where T: Equal {
    return a == b
}
fn main() {
    let v = simd.splat(i32, 4, 7)
    assert(same(v, v))
}
""", 'E223')

    def diagnostic(self, source, expected):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(IMPORT + source, encoding='utf-8')
            try:
                _, checker, diagnostics, _ = compile_path(path)
                if not diagnostics:
                    lower(checker)
            except Fault as fault:
                diagnostics = [fault.diagnostic]
            self.assertTrue(diagnostics, source)
            self.assertEqual(diagnostics[0].code, expected, diagnostics)

    def test_reject_invalid_operands(self):
        for expression, expected in (
            ('simd.splat(i32, 16, 1)', 'E385'),
            ('simd.extract(simd.splat(i32, 8, 1), 8)', 'E386'),
            ('simd.wrapping_add(a, simd.splat(i32, 8, 1))', 'E388'),
            ('simd.from_array([2]i32 { 1, 2 })', 'E385'),
            ('simd.from_array(1)', 'E103'),
            ('simd.from_array(view([4]i32 { 1, 2, 3, 4 }))', 'E103'),
            ('simd.splat(i32, 4, true)', 'E103'),
            ('simd.splat(i32, 4)', 'E108'),
            ('simd.to_array(a, a)', 'E108'),
            ('simd.extract(a, index)', 'E386'),
            ('simd.extract(a, 4)', 'E386'),
            ('simd.extract(a, -1)', 'E386'),
            ('simd.replace(a, index, 1)', 'E386'),
            ('simd.replace(a, 4, 1)', 'E386'),
            ('simd.replace(a, 1, true)', 'E103'),
            ('simd.wrapping_add(f, f)', 'E387'),
            ('a + a', 'E387'),
            ('simd.wrapping_add(a, b)', 'E388'),
            ('a == b', 'E388'),
            ('a != b', 'E388'),
        ):
            with self.subTest(expression=expression):
                self.diagnostic(
                    'fn bad(a: simd.Vector(i32, 4), b: simd.Vector(u32, 4), '
                    'f: simd.Vector(f32, 4), index: usize) {\n'
                    f'    let value = {expression}\n'
                    '}\nfn main() {}\n',
                    expected)

    def test_invalid_generic_lane_specialization(self):
        self.diagnostic("""
fn pick(comptime L: usize, v: simd.Vector(i32, 4)) -> i32 {
    return simd.extract(v, L)
}
fn call(v: simd.Vector(i32, 4)) -> i32 { return pick(4, v) }
fn main() {}
""", 'E386')


if __name__ == '__main__':
    unittest.main()
