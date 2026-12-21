"""The same typed-result SIMD calls under scalar and opt-in vector lowering."""
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import build as clang_build
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.direct_wasm.direct_wasm import build as direct_build
from crank_lang.frontend.modules import compile_path
from tools.profiling.simd_pricing_probe.run import body_counts
from tools.profiling.simd_pricing_probe.accounting import review_prices
from tools.profiling import wasm_instruction_profile as profile


ROOT = Path(__file__).resolve().parents[1]


def integer_case(bits, signed):
    """Use Python's unbounded integer arithmetic as the oracle, including i64."""
    ty = ('i' if signed else 'u') + str(bits)
    n = 128 // bits
    modulus = 1 << bits
    high = modulus // 2

    def lane(x):
        x %= modulus
        return x - modulus if signed and x >= high else x

    def vector(items):
        return f'simd.from_array([{n}]{ty} {{ ' + ', '.join(map(str, items)) + ' })'

    a = [lane(high + 17 * i) for i in range(n)]
    b = [lane(-1 - 7 * i) for i in range(n)]
    # Include equality even with only two lanes and retain a high-bit product.
    b[0] = 3  # Force signed and unsigned ordering to differ across the high bit.
    b[-1] = a[-1]
    add = [lane(x + y) for x, y in zip(a, b)]
    sub = [lane(x - y) for x, y in zip(a, b)]
    mul = [lane(x * y) for x, y in zip(a, b)]
    def clamp(value):
        return min(high - 1, max(-high, value)) if signed else min(modulus - 1, max(0, value))

    less = sum((x < y) << i for i, (x, y) in enumerate(zip(a, b)))
    flags = 0x55aa | 0xffff0000
    chosen = [x if flags & (1 << i) else y for i, (x, y) in enumerate(zip(a, b))]
    return f'''
fn product_{ty}(a: simd.Vector({ty}, {n}), b: simd.Vector({ty}, {n})) -> Probe!simd.Vector({ty}, {n}) {{
    if simd.extract(a, {n-1}) != simd.extract(b, {n-1}) {{ fail Probe.Last }}
    return vi.wrapping_mul(a, b)
}}

fn check_{ty}() -> i32 {{
    let a = {vector(a)}
    let b = {vector(b)}
    let product = product_{ty}(a, b) catch {{ return 1 }}
    if product != {vector(mul)} {{ return 2 }}
    if simd.wrapping_add(a, b) != {vector(add)} {{ return 3 }}
    if vi.wrapping_sub(a, b) != {vector(sub)} {{ return 4 }}
    if vi.saturating_add(a, b) != {vector([clamp(x + y) for x, y in zip(a, b)])} {{ return 15 }}
    if vi.saturating_sub(a, b) != {vector([clamp(x - y) for x, y in zip(a, b)])} {{ return 16 }}
    if vi.saturating_mul(a, b) != {vector([clamp(x * y) for x, y in zip(a, b)])} {{ return 17 }}
    if mask.less(a, b).bits != {less} {{ return 5 }}
    if mask.equal(a, b).bits != {1 << (n-1)} {{ return 6 }}
    if mask.less_equal(a, b).bits != {less | (1 << (n-1))} {{ return 7 }}
    mut pick = mask.equal(a, b)
    pick.bits = {flags}
    if mask.select(pick, a, b) != {vector(chosen)} {{ return 13 }}
    if mask.count(pick) != {n//2} or mask.any(pick) == false or mask.all(pick) {{ return 14 }}
    let changed = simd.replace(b, {n-1}, 0)
    if changed == b {{ return 8 }}
    if simd.extract(simd.splat({ty}, {n}, simd.extract(a, 0)), {n-1}) != {a[0]} {{ return 12 }}
    let unexpected = product_{ty}(a, changed) catch |why| {{
        if why == Probe.Last {{ return 0 }}
        return 9
    }}
    if unexpected == product {{ return 10 }}
    return 11
}}
'''


def float_case(bits):
    ty = f'f{bits}'
    n = 128 // bits
    sign = 1 << (bits - 1)
    nan = (0x7f800000 if bits == 32 else 0x7ff0000000000000) | 37
    pair = ('1e20, 1.0, -1e20, 1.0' if bits == 32 else '1.0, 2.0')
    expected = '0.0' if bits == 32 else '3.0'
    return f'''
fn check_{ty}() -> i32 {{
    let zero = simd.splat({ty}, {n}, 0.0)
    let negative = simd.splat({ty}, {n}, {ty}_from_bits({sign}))
    let tiny = simd.replace(negative, 0, {ty}_from_bits(1))
    let a = simd.replace(tiny, {n-1}, {ty}_from_bits({nan}))
    let doubled = vf.add(a, a)
    if {ty}_to_bits(simd.extract(doubled, 0)) != 2 {{ return 1 }}
    let unordered = simd.extract(doubled, {n-1})
    if unordered == unordered {{ return 2 }}
    if negative != zero or a == a {{ return 3 }}
    if mask.equal(a, zero).bits != {(1 << (n-1)) - 2} {{ return 4 }}
    if mask.less(zero, a).bits != 1 {{ return 5 }}
    if mask.less_equal(zero, a).bits != {(1 << (n-1)) - 1} {{ return 6 }}
    let chosen = mask.select(mask.less(zero, a), negative, a)
    if {ty}_to_bits(simd.extract(chosen, 0)) != {sign} {{ return 7 }}
    if {ty}_to_bits(simd.extract(chosen, {n-1})) != {nan} {{ return 8 }}
    if {ty}_to_bits(simd.extract(vf.min(negative, zero), 0)) != {sign} {{ return 9 }}
    if {ty}_to_bits(simd.extract(vf.max(negative, zero), 0)) != 0 {{ return 10 }}
    let pair = simd.from_array([{n}]{ty} {{ {pair} }})
    if vf.reduce_add(pair) != {expected} {{ return 11 }}
    if {ty}_to_bits(vf.reduce_add(negative)) != {sign} {{ return 12 }}
    let mixed = simd.replace(negative, {n-1}, 0.0)
    if {ty}_to_bits(vf.reduce_min(mixed)) != {sign} {{ return 13 }}
    if {ty}_to_bits(vf.reduce_max(mixed)) != 0 {{ return 14 }}
    let min_nan = vf.reduce_min(a)
    let max_nan = vf.reduce_max(a)
    if min_nan == min_nan or max_nan == max_nan {{ return 15 }}
    let ones = simd.splat({ty}, {n}, 1.0)
    let mul_nan = vf.reduce_mul(a)
    let dot_nan = vf.dot(ones, a)
    if mul_nan == mul_nan or dot_nan == dot_nan {{ return 16 }}
    if {ty}_to_bits(vf.dot(negative, ones)) != {sign} {{ return 17 }}
    if {ty}_to_bits(vf.reduce_mul(mixed)) != {sign} {{ return 18 }}
    if vf.dot(pair, ones) != {expected} {{ return 19 }}
    if vf.reduce_mul(simd.splat({ty}, {n}, 2.0)) != {2**n}.0 {{ return 20 }}
    return 0
}}
'''


def program():
    source = '''import "base:simd"
import "core:simd_int" as vi
import "core:simd_float" as vf
import "core:simd_mask" as mask

error Probe { Last = "last lane changed" }
'''
    names = []
    for bits in (8, 16, 32, 64):
        for signed in (True, False):
            source += integer_case(bits, signed)
            names.append(('i' if signed else 'u') + str(bits))
    for bits in (32, 64):
        source += float_case(bits)
        names.append(f'f{bits}')
    source += '\nexport extern "C" fn verify() -> i32 {\n'
    for i, name in enumerate(names, 1):
        source += f'    let r{i} = check_{name}()\n    if r{i} != 0 {{ return {100*i} + r{i} }}\n'
    return source + '    return 0\n}\n\nfn main() { assert_equal(verify(), 0) }\n'


class LaneParityTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / 'main.crk'
        self.source.write_text(program(), encoding='utf-8')
        _, self.checker, errors, _ = compile_path(self.source)
        self.assertEqual(errors, [])

    def test_interpreter(self):
        subprocess.run([sys.executable, ROOT / 'crank', 'run', self.source, '--backend', 'interpreter'],
                       check=True, timeout=60)

    @unittest.skipUnless(shutil.which('clang') and platform.machine().lower() in
                         {'x86_64', 'amd64', 'arm64', 'aarch64'}, 'requires native SIMD target')
    def test_native(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                folder = self.root / 'native'
                clang_build(self.checker, folder, target='native', native_artifact='exe', optimize=True, native_simd=enabled)
                subprocess.run([folder / host_target().program_name], check=True, timeout=30)

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_wasm(self):
        for mode in ('clang', 'direct', 'vector'):
            with self.subTest(mode=mode):
                folder = self.root / mode
                enabled = mode == 'vector'
                if mode == 'clang':
                    clang_build(self.checker, folder, target='wasm', optimize=True)
                else:
                    direct_build(self.checker, folder, experimental_simd=enabled,
                                 experimental_float_v128=enabled, line_table=enabled,
                                 trap_reports=enabled, dwarf=enabled)
                path = folder / 'module.wasm'
                binary = path.read_bytes()
                bodies = [counts for _, counts in body_counts(binary)]
                seen = {op for counts in bodies for op in counts}
                if enabled:
                    # Require every Direct specialization, including signed and unsigned
                    # narrow extracts. Ambient Clang opcodes are a separate inventory.
                    prices = review_prices(packed=True)
                    additional = {
                        0x25: "i8x16.lt_s", 0x26: "i8x16.lt_u", 0x29: "i8x16.le_s", 0x2a: "i8x16.le_u",
                        0x2f: "i16x8.lt_s", 0x30: "i16x8.lt_u", 0x33: "i16x8.le_s", 0x34: "i16x8.le_u",
                        0x39: "i32x4.lt_s", 0x3a: "i32x4.lt_u", 0x3d: "i32x4.le_s", 0x3e: "i32x4.le_u",
                        0xd8: "i64x2.lt_s", 0xda: "i64x2.le_s",
                        0x43: "f32x4.lt", 0x45: "f32x4.le", 0x49: "f64x2.lt", 0x4b: "f64x2.le",
                        0x6f: "i8x16.add_sat_s", 0x70: "i8x16.add_sat_u",
                        0x72: "i8x16.sub_sat_s", 0x73: "i8x16.sub_sat_u",
                        0x8f: "i16x8.add_sat_s", 0x90: "i16x8.add_sat_u",
                        0x92: "i16x8.sub_sat_s", 0x93: "i16x8.sub_sat_u",
                        0x64: "i8x16.bitmask", 0x84: "i16x8.bitmask",
                        0xa4: "i32x4.bitmask", 0xc4: "i64x2.bitmask",
                        0x4e: "v128.and", 0x51: "v128.xor", 0x52: "v128.bitselect",
                    }
                    self.assertEqual(seen - prices.keys(), additional.keys())
                    # The packed reductions pair arithmetic with shuffles in
                    # the same body, unlike element-wise arithmetic.
                    for opcode in (0xe4, 0xe6, 0xe8, 0xe9):
                        self.assertTrue(any(body[0x0d] >= 2 and opcode in body for body in bodies))
                    for opcode in (0xf0, 0xf2, 0xf4, 0xf5):
                        self.assertTrue(any(body[0x0d] == 1 and opcode in body for body in bodies))
                    names = {prices[op][0] for op in seen - additional.keys()}
                    required = {'v128.load32_splat', 'v128.load', 'v128.store', 'v128.any_true', 'v128.const'}
                    for shape in ('i8x16', 'i16x8', 'i32x4', 'i64x2', 'f32x4', 'f64x2'):
                        required.update(f'{shape}.{op}' for op in ('splat', 'replace_lane', 'ne', 'eq'))
                        if shape.startswith('i'):
                            required.update((shape + '.add', shape + '.sub'))
                            if shape != 'i8x16':
                                required.add(shape + '.mul')
                        else:
                            required.update(f'{shape}.{op}' for op in ('add', 'mul', 'min', 'max'))
                        if shape in ('i8x16', 'i16x8'):
                            required.update((shape + '.extract_lane_s', shape + '.extract_lane_u'))
                        else:
                            required.add(shape + '.extract_lane')
                    required.update(('i16x8.extmul_low_i8x16_u', 'i16x8.extmul_high_i8x16_u', 'i8x16.shuffle'))
                    self.assertEqual(names, required)
                    profile.instrument(binary)
                    with self.assertRaisesRegex(ValueError, 'Unpriced SIMD'):
                        profile.instrument(binary, simd_model="simd-v1")
                else:
                    self.assertFalse(seen)
                subprocess.run(['node', '-e', """
                    const module = new WebAssembly.Module(require('fs').readFileSync(process.argv[1]));
                    const assert = require('assert/strict');
                    if (process.argv[2] === 'vector') {
                        for (const section of ['.debug_line', '.debug_info'])
                            assert.equal(WebAssembly.Module.customSections(module, section).length, 1);
                    }
                    assert.equal(new WebAssembly.Instance(module).exports.verify(), 0);
                """, path, mode], check=True, timeout=30)
