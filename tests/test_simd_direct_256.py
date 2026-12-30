"""Portable 256-bit vectors through Direct Wasm's scalar and SIMD128 paths."""
from collections import Counter
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.direct_wasm_memory import v128_wrapping_add
from crank_lang.backends.shared.wasm_binary import Module, local_get
from crank_lang.frontend.modules import compile_path
from crank_lang.ir import pass_verify
from tools.profiling.simd_pricing_probe.run import body_counts
import test_wasm_binary as wasm


SOURCE = '''import "base:simd"
import "core:simd_int" as vi
import "core:simd_float" as vf
import "core:simd_mask" as mask

fn change(a: mut simd.Vector(i32, 8), calls: mut i32, index: usize) -> simd.Vector(i32, 8) {
    calls += 1
    let values = [2]i32 { 3, 5 }
    a = simd.splat(i32, 8, values[index])
    return a
}

export extern "C" fn snapshot(index: usize) -> i32 {
    mut calls: i32 = 0
    mut a = simd.splat(i32, 8, 7)
    let added = simd.wrapping_add(a, change(mut a, mut calls, index))
    if calls != 1 or simd.extract(added, 3) != simd.extract(added, 4) { return -1 }
    return simd.extract(added, 7)
}

export extern "C" fn bytes() -> u32 {
    let zero = simd.splat(u8, 32, 0)
    let low = simd.replace(zero, 15, 255)
    let high = simd.replace(low, 16, 255)
    let both = simd.replace(high, 31, 255)
    if low == high or !(low != high) or high == both or low == zero { return 1 }
    let array = simd.to_array(both)
    if array[15] != 255 or array[16] != 255 or array[31] != 255 { return 2 }
    if simd.from_array(array) != both { return 3 }
    let selected = mask.less(zero, both)
    if mask.count(selected) != 3 or !mask.all(mask.equal(zero, zero)) { return 4 }
    if mask.select(selected, both, zero) != both { return 5 }
    let one = simd.splat(u8, 32, 1)
    if vi.wrapping_mul(both, one) != both { return 6 }
    if simd.extract(simd.wrapping_add(both, one), 31) != 0 { return 7 }
    return mask.bitmask(selected)
}

export extern "C" fn lanes() -> i32 {
    let a = simd.replace(simd.splat(i16, 16, 3), 8, -32768)
    let b = simd.wrapping_add(a, simd.splat(i16, 16, -1))
    if simd.extract(b, 7) != 2 or simd.extract(b, 8) != 32767 { return 1 }
    let c = simd.replace(simd.splat(u64, 4, 6), 2, int.max_value(u64))
    let d = simd.wrapping_add(c, simd.splat(u64, 4, 1))
    if simd.extract(d, 1) != 7 or simd.extract(d, 2) != 0 { return 2 }
    return 0
}

export extern "C" fn floating(bits: u64) -> u64 {
    let a = simd.splat(f64, 4, 0.0)
    let b = simd.replace(a, 2, f64_from_bits(bits))
    if (b == a) != (f64_from_bits(bits) == 0.0) { return 1 }
    return f64_to_bits(simd.extract(simd.from_array(simd.to_array(b)), 2))
}

export extern "C" fn sum() -> f32 {
    let a = simd.replace(simd.splat(f32, 8, 1.0), 7, 5.0)
    return vf.reduce_add(vf.add(a, a))
}
'''


class WideDirectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(SOURCE)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                raise AssertionError(diagnostics)
            cls.modules = []
            for packed in (False, True):
                with pass_verify.verification("direct-wasm"):
                    backend = DirectWasmBackend(checker, experimental_v128=packed, experimental_float_v128=packed)
                    backend.generate()
                    cls.modules.append(backend.module)

    def test_feature_and_two_chunk_operations(self):
        scalar, packed = self.modules
        self.assertFalse(scalar.uses_simd128)
        self.assertFalse(any(counts for _, counts in body_counts(scalar.encode())))
        self.assertTrue(packed.uses_simd128)
        ops = Counter()
        for _, counts in body_counts(packed.encode()):
            ops.update(counts)
        self.assertEqual(ops[0xae], 2)  # i32x4.add
        self.assertEqual(ops[0x6e], 2)  # i8x16.add
        self.assertIn(0x50, ops)  # v128.or combines mismatch masks

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_scalar_and_packed_boundaries_snapshot_traps_and_fallbacks(self):
        for module in self.modules:
            with self.subTest(packed=module.uses_simd128):
                wasm.EngineTests().run_module(module, """
assert.equal(e.snapshot(0n), 10);
assert.throws(() => e.snapshot(2n), WebAssembly.RuntimeError);
assert.equal(e.snapshot(1n), 12);
assert.equal(e.bytes() >>> 0, 0x80018000);
assert.equal(e.lanes(), 0);
for (const bits of [0n, 0x8000000000000000n, 0x7ff8000000001234n, 0x3ff0000000000000n])
    assert.equal(BigInt.asUintN(64, e.floating(bits)), bits);
assert.equal(e.sum(), 24);
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_shifted_output_cannot_clobber_the_second_half(self):
        module = Module()
        module.declare_memory(1, 1, export="memory")
        fn = module.declare_function(("i32", "i32", "i32"), None, export="add")
        module.define_function(fn, (), v128_wrapping_add(8, local_get(0), local_get(1), local_get(2), 2))
        wasm.EngineTests().run_module(module, """
const mem = new Uint8Array(e.memory.buffer);
for (const out of [16, 48, 80, 112]) {
    for (let i = 0; i < 160; ++i) mem[i] = i;
    const expected = mem.slice(0, 160);
    for (let i = 0; i < 32; ++i) expected[out + i] = mem[32 + i] + mem[96 + i];
    e.add(out, 32, 96);
    assert.deepEqual(mem.slice(0, 160), expected);
}
""")
