"""Independent execution and differential checks for the direct scalar emitter."""
import json
from pathlib import Path
import random
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which('node')
CLANG = shutil.which('clang')

# Use the production host boundary for both emitters. Compare IEEE bits, including
# signed zero; only NaN payloads are deliberately canonicalized. Traps carry no
# engine-dependent message. Inputs are strings so JSON cannot round u64 values.
RUNNER = r'''
import {readFile} from 'node:fs/promises';
import {readFileSync} from 'node:fs';
const {instantiate} = await import(process.argv[1]);
const directory = process.argv[2];
const casesJSON = readFileSync(0, 'utf8');
const bytes = await readFile(directory + '/module.wasm');
if (!WebAssembly.validate(bytes)) throw new Error('invalid Wasm binary');
const manifest = JSON.parse(await readFile(directory + '/module.json', 'utf8'));
const instance = await instantiate(bytes, () => {});
function normalize(value, type) {
  if (type === 'void') return null;
  if (type === 'f32' || type === 'f64') {
    if (Number.isNaN(value)) return 'nan';
    const buffer = new ArrayBuffer(type === 'f32' ? 4 : 8);
    const view = new DataView(buffer);
    if (type === 'f32') view.setFloat32(0, value);
    else view.setFloat64(0, value);
    return Array.from(new Uint8Array(buffer), x => x.toString(16).padStart(2, '0')).join('');
  }
  if (type === 'u64' || type === 'usize') return String(BigInt.asUintN(64, value));
  if (type === 'u32') return String(value >>> 0);
  return String(value);
}
const results = JSON.parse(casesJSON).map(([name, args]) => {
  const spec = manifest[name];
  if (!spec) throw new Error('missing export: ' + name);
  const values = args.map((value, i) => ['i64', 'u64', 'usize'].includes(spec.params[i])
    ? BigInt(value) : Number(value));
  try { return {value: normalize(instance.exports[spec.symbol](...values), spec.return)}; }
  catch (error) {
    if (!(error instanceof WebAssembly.RuntimeError)) throw error;
    return {trap: true};
  }
});
console.log(JSON.stringify(results));
'''


class DirectWasmTests(unittest.TestCase):
    def checked(self, source):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [], '\n'.join(d.message for d in diagnostics))
        return checker

    def generate(self, checker):
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        data, manifest = DirectWasmBackend(checker).generate()
        self.assertIsInstance(data, bytes)
        self.assertEqual(data[:8], b'\x00asm\x01\x00\x00\x00')
        return data, manifest

    def execute(self, directory, cases, *, timeout=20):
        if not NODE:
            self.skipTest('Node is not installed')
        result = subprocess.run(
            [NODE, '--input-type=module', '-e', RUNNER,
             (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(), str(directory)],
            # Large differential vectors exceed the Windows command line limit.
            input=json.dumps(cases), capture_output=True, text=True, timeout=timeout)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def direct(self, checker, cases):
        data, manifest = self.generate(checker)
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / 'module.wasm').write_bytes(data)
            (directory / 'module.json').write_text(json.dumps(manifest))
            return self.execute(directory, cases)

    def differential(self, checker, cases):
        from crank_lang.backends.c.backend import build
        direct = self.direct(checker, cases)
        if not CLANG:
            self.skipTest('Clang is not installed for differential execution')
        with tempfile.TemporaryDirectory() as temp:
            build(checker, temp, target='wasm')
            clang = self.execute(Path(temp), cases)
        self.assertEqual(direct, clang, f'cases: {cases}')
        return direct

    def test_example_control_flow_and_interpreter(self):
        checker = self.checked((ROOT / 'examples/direct-scalar.crk').read_text())
        typed = lower(checker)
        vm = Interpreter(typed, limit=10000)
        for test in typed.tests:
            vm.test(test)
        self.assertEqual(vm.run(), 0)
        cases = [('factorial', ['5']), ('forward', ['21']), ('nested', ['9']),
                 ('shadow', ['5']), ('shadow', ['-5']), ('short_circuit', []),
                 ('__run', []), ('__test_0', []), ('__test_1', [])]
        expected = [{'value': str(v)} for v in (120, 42, 172, 17, -13, 1, 0)]
        expected += [{'value': None}, {'value': None}]
        self.assertEqual(self.differential(checker, cases), expected)
        self.assertEqual(self.generate(checker), self.generate(typed))

    def test_manifest_and_build_without_compiler(self):
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.backends.direct_wasm.direct_wasm import build
        checker = self.checked('export fn same(x: u64) -> u64 { return x } fn main() {} '
                               'test "first" { assert(true) } test "second" { assert_equal(1,1) }')
        data, manifest = self.generate(checker)
        self.assertEqual(manifest, CBackend(checker).generate()[1])
        with tempfile.TemporaryDirectory() as temp:
            with patch('shutil.which', return_value=None), patch(
                    'subprocess.run', side_effect=AssertionError('compiler invoked')):
                artifacts, built_manifest = build(lower(checker), temp)
            directory = Path(temp).resolve()
            self.assertEqual(built_manifest, manifest)
            self.assertEqual(json.loads((directory / 'module.json').read_text()), manifest)
            self.assertEqual((directory / 'module.wasm').read_bytes(), data)
            self.assertIn(directory / 'module.wasm', [Path(p) for p in artifacts])
            self.assertEqual(self.execute(directory, [('__run', [])]), [{'value': '0'}])

    def test_nonzero_main_exit_status(self):
        checker = self.checked('fn main() -> i32 { return 6 }')
        self.assertEqual(self.differential(checker, [('__run', [])]), [{'value': '6'}])
        from crank_lang.backends.direct_wasm.direct_wasm import build
        with tempfile.TemporaryDirectory() as temp:
            build(checker, temp)
            result = subprocess.run([NODE, str(ROOT / 'runtime/js/wasm-call.mjs'), temp, '__run'],
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 6, result.stderr)

    def test_float_negation_preserves_signed_zero(self):
        checker = self.checked('export extern "C" fn neg32(x: f32) -> f32 { return -x } '
                               'export extern "C" fn neg64(x: f64) -> f64 { return -x }')
        cases = [('neg32', ['0']), ('neg32', ['-0']), ('neg64', ['0']), ('neg64', ['-0'])]
        expected = [{'value': bits} for bits in
                    ('80000000', '00000000', '8000000000000000', '0000000000000000')]
        self.assertEqual(self.differential(checker, cases), expected)

    def test_imports_and_specialized_generics(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / 'maths.crk').write_text(
                'fn twice(x: i32) -> i32 { return x * 2 } '
                'export fn apply(x: i32) -> i32 { return twice(x) } '
                'export fn id(comptime T: Type, x: T) -> T { return x }')
            entry = directory / 'main.crk'
            entry.write_text('import maths.{apply,id}\n'
                             'export extern "C" fn answer(x: i32) -> i32 { return id(i32,apply(x)) }')
            _, checker, diagnostics, _ = compile_path(entry)
            self.assertEqual(diagnostics, [])
            self.assertEqual(self.differential(checker, [('answer', ['21'])]), [{'value': '42'}])

    def test_seeded_scalar_programs(self):
        rng = random.Random(20261203)
        functions, cases, expected = [], [], []
        for i in range(16):
            a, b, cutoff = rng.randint(1, 7), rng.randint(-9, 9), rng.randint(-8, 8)
            functions.append(f'export extern "C" fn sample_{i}(x: i32) -> i32 {{ '
                             f'mut y = x * {a} if x < {cutoff} {{ y += {b} }} '
                             f'else {{ y -= {b} }} return y }}')
            for x in (-11, cutoff, 13):
                cases.append((f'sample_{i}', [str(x)]))
                expected.append({'value': str(x * a + (b if x < cutoff else -b))})
        self.assertEqual(self.differential(self.checked('\n'.join(functions)), cases), expected)

    def test_checked_integer_arithmetic_and_unsigned_results(self):
        functions, cases, expected = [], [], []
        for ty, bits, signed in [('u8', 8, False), ('i32', 32, True), ('u32', 32, False),
                                 ('i64', 64, True), ('u64', 64, False), ('usize', 64, False)]:
            lo, hi = (-(1 << (bits - 1)) if signed else 0), (1 << (bits - int(signed))) - 1
            for label, op in [('add', '+'), ('sub', '-'), ('mul', '*'), ('div', '/'),
                              ('rem', '%'), ('left', '<<'), ('right', '>>')]:
                name = f'{label}_{ty}'
                functions.append(f'export extern "C" fn {name}(a: {ty}, b: {ty}) -> {ty} {{ return a {op} b }}')
                probes = {'add': [(hi, 0, hi), (hi, 1, None)],
                          'sub': [(hi, 1, hi - 1), (lo, 1, None)],
                          'mul': [(hi, 1, hi), (hi, 2, None)],
                          'div': [(hi, 1, hi), (1, 0, None)],
                          'rem': [(hi, 1, 0), (1, 0, None)],
                          'left': [(1, bits - 2, 1 << (bits - 2)), (hi, 1, None), (1, bits, None)],
                          'right': [(hi, 0, hi), (1, bits, None)]}[label]
                if signed and label == 'mul':
                    probes.extend([(lo, 1, lo), (lo, -1, None), (-7, -3, 21),
                                   (-7, 3, -21), (lo, 0, 0)])
                if signed and label == 'left':
                    probes.extend([(-1, bits - 1, lo), (-2, bits - 1, None)])
                if signed and label == 'right':
                    probes.append((lo, bits - 1, -1))
                if signed and label in ('div', 'rem'):
                    probes.append((lo, -1, 0 if label == 'rem' else None))
                if signed and label in ('left', 'right'):
                    probes.append((1, -1, None))
                for a, b, value in probes:
                    cases.append((name, [str(a), str(b)]))
                    expected.append({'trap': True} if value is None else {'value': str(value)})
        self.assertEqual(self.differential(self.checked('\n'.join(functions)), cases), expected)

    def test_all_numeric_cast_pairs(self):
        types = ('u8', 'i32', 'u32', 'i64', 'u64', 'usize', 'f32', 'f64')
        functions, cases = [], []
        for source in types:
            for target in types:
                name = f'cast_{source}_{target}'
                functions.append(f'export extern "C" fn {name}(x: {source}) -> {target} {{ return x as {target} }}')
                inputs = ['0', '1', '127', '255']
                if source in ('i32', 'i64', 'f32', 'f64'):
                    inputs += ['-1', '-128']
                if source in ('f32', 'f64'):
                    inputs += ['-0', '-0.75', '255.99', 'NaN', 'Infinity', '-Infinity',
                               '2147483648', '4294967296', '9223372036854775808',
                               '18446744073709551616']
                if source in ('u64', 'usize'):
                    inputs += ['18446744073709551615', '9223372036854775808']
                if source == 'i64':
                    inputs += ['-9223372036854775808', '9223372036854775807']
                if source == 'u32':
                    inputs += ['4294967295']
                cases.extend((name, [value]) for value in inputs)
        self.differential(self.checked('\n'.join(functions)), cases)

    def test_bitwise_comparisons_and_unary_negation(self):
        functions, cases, expected = [], [], []
        for ty in ('u8', 'i32', 'u32', 'i64', 'u64', 'usize'):
            for label, op, result in [('and', '&', 2), ('or', '|', 7), ('xor', '^', 5),
                                      ('lt', '<', 0), ('le', '<=', 0), ('gt', '>', 1),
                                      ('ge', '>=', 1), ('eq', '==', 0), ('ne', '!=', 1)]:
                ret = ty if label in ('and', 'or', 'xor') else 'bool'
                name = f'op_{label}_{ty}'
                functions.append(f'export extern "C" fn {name}(a: {ty}, b: {ty}) -> {ret} {{ return a {op} b }}')
                cases.append((name, ['6', '3']))
                expected.append({'value': str(result)})
        for ty, minimum in [('i32', '-2147483648'), ('i64', '-9223372036854775808')]:
            name = f'neg_{ty}'
            functions.append(f'export extern "C" fn {name}(x: {ty}) -> {ty} {{ return -x }}')
            cases.extend([(name, ['7']), (name, [minimum])])
            expected.extend([{'value': '-7'}, {'trap': True}])
        self.assertEqual(self.differential(self.checked('\n'.join(functions)), cases), expected)

    def test_float_bits_casts_and_traps(self):
        source = '''
        export extern "C" fn divide(a: f64, b: f64) -> f64 { return a / b }
        export extern "C" fn narrow(a: f64) -> f32 { return a as f32 }
        export extern "C" fn byte(a: f64) -> u8 { return a as u8 }
        export extern "C" fn to_signed(a: u64) -> i64 { return a as i64 }
        export extern "C" fn to_unsigned(a: i64) -> u64 { return a as u64 }
        export extern "C" fn root(a: f64) -> f64 { return float.sqrt(a) }
        export extern "C" fn check(a: i32) { assert_equal(a, 7) }
        '''
        cases = [('divide', ['-0', '1']), ('divide', ['1', '0']),
                 ('divide', ['1', '-0']), ('divide', ['NaN', '1']),
                 ('narrow', ['-0']), ('narrow', ['1.0000000596046448']),
                 ('byte', ['-0.75']), ('byte', ['255.99']), ('byte', ['256']),
                 ('byte', ['NaN']), ('byte', ['Infinity']),
                 ('to_signed', ['9223372036854775808']), ('to_unsigned', ['-1']),
                 ('root', ['-0']), ('root', ['81']), ('root', ['-1']),
                 ('check', ['7']), ('check', ['8'])]
        outcomes = self.differential(self.checked(source), cases)
        self.assertEqual(outcomes[0], {'value': '8000000000000000'})
        self.assertEqual(outcomes[4], {'value': '80000000'})
        self.assertEqual(outcomes[6:9], [{'value': '0'}, {'value': '255'}, {'trap': True}])
        self.assertEqual(outcomes[-2:], [{'value': None}, {'trap': True}])

    def test_generic_validation_follows_concrete_ir(self):
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        template = 'fn template(comptime T: Type, x: T) { let a = [0][1048576][1048576]T {} } '
        checker = self.checked(template + 'export extern "C" fn answer() -> i32 { return 42 }')
        typed = lower(checker)
        self.assertEqual(self.generate(checker), self.generate(typed))
        for program in (checker, typed):
            with self.subTest(instantiated=False, input=type(program).__name__):
                self.assertEqual(self.differential(program, [('answer', [])]), [{'value': '42'}])

        checker = self.checked(template +
                               'export extern "C" fn answer() -> i32 { template(i32, 1) return 42 }')
        for program in (checker, lower(checker)):
            with self.subTest(instantiated=True, input=type(program).__name__):
                with self.assertRaises(Fault) as caught:
                    DirectWasmBackend(program).generate()
                self.assertEqual(caught.exception.diagnostic.code, 'W001')

    def test_f32_overflow_literals_match_clang_and_interpreter(self):
        checker = self.checked('export extern "C" fn positive() -> f32 { return 1e39 } '
                               'export extern "C" fn negative() -> f32 { return -1e39 }')
        cases = [('positive', []), ('negative', [])]
        expected = [{'value': '7f800000'}, {'value': 'ff800000'}]
        vm = Interpreter(lower(checker), limit=1000)
        interpreted = [{'value': struct.pack('>f', vm.run(name)).hex()} for name, _ in cases]
        self.assertEqual(interpreted, expected)
        self.assertEqual(self.differential(checker, cases), interpreted)

    def test_boolean_evaluation_and_mutual_recursion(self):
        source = """
        fn even(n: i32) -> bool { if n == 0 { return true } return odd(n - 1) }
        fn odd(n: i32) -> bool { if n == 0 { return false } return even(n - 1) }
        export extern "C" fn parity(n: i32) -> bool { return even(n) }
        fn explode() -> bool { assert(false) return false }
        export extern "C" fn both(a: bool) -> bool { return a and explode() }
        export extern "C" fn either(a: bool) -> bool { return a or explode() }
        export extern "C" fn invert(a: bool) -> bool { return !a }
        """
        cases = [('parity', ['12']), ('parity', ['11']), ('both', ['0']),
                 ('both', ['1']), ('either', ['1']), ('either', ['0']),
                 ('invert', ['0']), ('invert', ['1'])]
        expected = [{'value': '1'}, {'value': '0'}, {'value': '0'}, {'trap': True},
                    {'value': '1'}, {'trap': True}, {'value': '1'}, {'value': '0'}]
        self.assertEqual(self.differential(self.checked(source), cases), expected)

    def test_unsupported_public_signatures_and_internal_layouts(self):
        sources = {
            'oversize unused argument': 'fn unused(x: [1048576][1048576]i32) {}',
            'capability main': 'fn main() using IO {}',
        }
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        for label, source in sources.items():
            with self.subTest(feature=label):
                checker = self.checked(source + '\nexport fn answer() -> i32 { return 42 }')
                for program in (checker, lower(checker)):
                    with self.assertRaises(Fault) as caught:
                        DirectWasmBackend(program).generate()
                    self.assertEqual(caught.exception.diagnostic.code, 'W001')


if __name__ == '__main__':
    unittest.main()
