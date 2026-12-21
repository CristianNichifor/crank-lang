"""Packed Direct Wasm arithmetic on bundled SIMD helpers and scalar fallbacks."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_binary import call
from crank_lang.backends.direct_wasm.wasm_code import Unsupported, decode, decode_structure
from crank_lang.frontend.modules import compile_path
from tools.profiling.simd_pricing_probe.run import body_counts


FIXTURE = Path(__file__).parent / 'fixtures/simd-direct-packed/main.crk'
INTEGER = {0x71, 0x91, 0xb1, 0xd1, 0x95, 0xb5, 0xd5, 0x9e, 0x9f, 0x0d}
FLOAT = {0xe0, *range(0xe3, 0xeb), 0xec, *range(0xef, 0xf7)}
FLOAT_OPS = ('abs', 'square_root', 'add', 'sub', 'mul', 'div', 'min', 'max', 'select_less')


def float_source():
    source = 'import "base:simd"\nimport "core:simd_float" as vf\n'
    for bits, count in ((32, 4), (64, 2)):
        for name in FLOAT_OPS:
            args = 'a' if name in ('abs', 'square_root') else 'a, b'
            source += f'''
export extern "C" fn {name}_{bits}(x: u{bits}, y: u{bits}) -> u{bits} {{
    let a = simd.splat(f{bits}, {count}, f{bits}_from_bits(x))
    let b = simd.splat(f{bits}, {count}, f{bits}_from_bits(y))
    return f{bits}_to_bits(simd.extract(vf.{name}({args}), {count - 1}))
}}
'''
    return source


class PackedDirectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def checker(self, source=None):
        path = FIXTURE
        if source is not None:
            path = self.root / 'main.crk'
            path.write_text(source)
        _, checker, diagnostics, _ = compile_path(path)
        self.assertEqual(diagnostics, [])
        return checker

    def module(self, checker, integer=False, floating=False):
        binary, _ = DirectWasmBackend(checker, experimental_v128=integer,
                                     experimental_float_v128=floating).generate()
        path = self.root / f'packed-{integer}-{floating}.wasm'
        path.write_bytes(binary)
        return path, {op for _, counts in body_counts(binary) for op in counts}

    def node(self, script, *paths):
        subprocess.run(['node', '-e', '''
const assert = require('node:assert/strict');
const load = path => new WebAssembly.Instance(
    new WebAssembly.Module(require('node:fs').readFileSync(path))).exports;
const [scalar, packed] = process.argv.slice(1).map(load);
''' + script, *paths], check=True, timeout=30)

    def test_integer_and_float_gates_are_independent(self):
        checker = self.checker()
        for integer in (False, True):
            for floating in (False, True):
                with self.subTest(integer=integer, floating=floating):
                    path, ops = self.module(checker, integer, floating)
                    self.assertEqual(ops & INTEGER, INTEGER if integer else set())
                    self.assertEqual(ops & FLOAT, FLOAT if floating else set())
                    self.assertEqual(bool(ops), integer or floating)
                    if shutil.which('node'):
                        self.node('assert.equal(scalar.verify(), 0);', path)

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_float_raw_bits_match_scalar(self):
        checker = self.checker(float_source())
        scalar, _ = self.module(checker)
        packed, _ = self.module(checker, floating=True)
        self.node('''
for (const bits of [32, 64]) {
    const sign = 1n << BigInt(bits - 1);
    const inf = bits === 32 ? 0x7f800000n : 0x7ff0000000000000n;
    const quiet = bits === 32 ? 0x400000n : 0x8000000000000n;
    const values = [0n, 1n, quiet * 2n, inf - 1n, inf, inf + 37n, inf + quiet + 1n,
                    bits === 32 ? 0x3fc00000n : 0x3ff8000000000000n];
    const args = values.concat(values.map(x => x | sign)).map(x => bits === 32 ? Number(x) : x);
    const operations = Object.entries(scalar).filter(([name]) => name.endsWith('_' + bits));
    assert.equal(operations.length, 9);
    for (const [name, run] of operations) {
        const raw = value => BigInt.asUintN(bits, BigInt(value));
        for (const x of args) for (const y of args) {
            const expected = raw(run(x, y));
            const got = raw(packed[name](x, y));
            const label = name + '(' + x + ', ' + y + ')';
            if ((expected & ~sign) > inf && !/^(abs|select_less)_/.test(name)) {
                // Arithmetic may choose another NaN payload, but must quiet it.
                assert.equal(got & (inf | quiet), inf | quiet, label);
            } else {
                assert.equal(got, expected, label);
            }
        }
    }
}
''', scalar, packed)

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_snapshots_and_argument_traps_survive_specialization(self):
        checker = self.checker('''import "base:simd"
import "core:simd_int" as vi

fn change(a: mut simd.Vector(i32, 4), index: usize) -> simd.Vector(i32, 4) {
    let source = [2]i32 { 3, 5 }
    a = simd.splat(i32, 4, source[index])
    return a
}

export extern "C" fn probe(index: usize) -> i32 {
    mut a = simd.splat(i32, 4, 7)
    return simd.extract(vi.wrapping_mul(a, change(mut a, index)), 3)
}
''')
        scalar, _ = self.module(checker)
        packed, ops = self.module(checker, integer=True)
        self.assertIn(0xb5, ops)
        self.node('''
for (const instance of [scalar, packed]) {
    assert.equal(instance.probe(0n), 21);
    assert.throws(() => instance.probe(2n), WebAssembly.RuntimeError);
    assert.equal(instance.probe(1n), 35);
}
''', scalar, packed)

    def test_project_generic_with_bundled_name_keeps_its_body(self):
        (self.root / 'simd_int.crk').write_text('''import "base:simd"
pub fn wrapping_mul(comptime T: Type, comptime N: usize, a: simd.Vector(T, N), b: simd.Vector(T, N)) -> simd.Vector(T, N) {
    return b
}
''')
        checker = self.checker('''import "base:simd"
import simd_int.{wrapping_mul}
export extern "C" fn verify() -> i32 {
    let a = simd.splat(i32, 4, 7)
    return simd.extract(wrapping_mul(a, a), 1)
}
''')
        path, ops = self.module(checker, integer=True)
        self.assertFalse(ops & INTEGER)
        if shutil.which('node'):
            self.node('assert.equal(scalar.verify(), 7);', path)

    def test_shuffle_boundaries_and_scalar_optimizer_isolation(self):
        shuffle = b'\xfd\x0d' + bytes(range(0, 32, 2))
        code = shuffle + call(17)
        self.assertEqual(decode_structure(code), [[0xfd0d, None, shuffle], [0x10, 17, call(17)]])
        with self.assertRaises(Unsupported):
            decode(code)
        for malformed in (shuffle[:-1], shuffle[:-1] + b'\x20'):
            with self.assertRaises(Unsupported):
                decode_structure(malformed)
