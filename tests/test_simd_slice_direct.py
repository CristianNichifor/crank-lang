"""Checked vector access uses unaligned SIMD128 transfers for bundled helpers only."""
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_code import decode_structure
from crank_lang.frontend.modules import ModuleLoader, compile_path
from crank_lang.ir import pass_verify
import test_wasm_binary as wasm


SOURCE = '''import "base:simd"
import "core:simd_slice" as vs

fn position(log: mut u32, at: usize) -> usize {
    log = log * 10 + 1
    return at
}
fn item(log: mut u32, v: simd.Vector(u32, 8)) -> simd.Vector(u32, 8) {
    log = log * 10 + 2
    return v
}

export extern "C" fn copy(start: usize, dest: usize, width: usize) -> u32 {
    mut values = [10]u32 { 0, 1, 2, 3, 4, 5, 6, 7, 8, 9 }
    let before = values
    let v = vs.load(u32, 8, values[0..width], start) catch |why| {
        if why == vs.Error.OutOfRange { return 91 }
        return 81
    }
    mut log: u32 = 0
    vs.store(mut values[0..], position(mut log, dest), item(mut log, v)) catch |why| {
        if log == 12 and why == vs.Error.OutOfRange and values == before { return 92 }
        return 82
    }
    if log != 12 { return 83 }
    for i in 0..10 {
        if i >= dest and i < dest + 8 {
            if values[i] != (start + i - dest) as u32 { return 84 }
        } else if values[i] != before[i] { return 85 }
    }
    return 0
}

export extern "C" fn floating(bits: u64) -> u64 {
    mut values = [4]f64 { 1.0, 2.0, f64_from_bits(bits), 4.0 }
    let v = vs.load(f64, 2, values, 1) catch return 1
    vs.store(mut values[0..], 0, v) catch return 2
    if values[0] != 2.0 or values[3] != 4.0 { return 3 }
    return f64_to_bits(values[1])
}
'''


def generate(integer=True, floating=True, debug=False, project=False):
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "main.crk"
        if project:
            (path.parent / "simd_slice.crk").write_text('''import "base:simd"
pub error Error { OutOfRange = "slice does not contain a full vector at this offset" }
pub fn load(comptime T: Type, comptime N: usize, data: []T, offset: usize) -> Error!simd.Vector(T, N) {
    fail Error.OutOfRange
}
''')
            path.write_text('''import simd_slice.{load}
export extern "C" fn probe() -> u32 {
    let v = load(u32, 4, [4]u32 { repeat 1 }, 0) catch return 42
    return 0
}
''')
        else:
            path.write_text(SOURCE)
        _, checker, diagnostics, _ = compile_path(path)
        if diagnostics:
            raise AssertionError(diagnostics)
        selected = {}
        original = memory.packed_slice_body

        def observe(emitter, params, result):
            body = original(emitter, params, result)
            name = emitter.fn.value.split('__')[1]
            if body is not None:
                selected[name, params[0].attrs["type"].elem.name] = decode_structure(body)
            return body

        with pass_verify.verification("direct-wasm"), patch.object(memory, "packed_slice_body", observe):
            backend = DirectWasmBackend(checker, experimental_v128=integer, experimental_float_v128=floating)
            backend.trap_reports = backend.line_table = debug
            backend.generate()
            return backend.module, selected


class DirectSliceTests(unittest.TestCase):
    def test_feature_gates_and_exact_access_width(self):
        for integer, floating in ((True, False), (False, True)):
            module, selected = generate(integer, floating)
            self.assertTrue(module.uses_simd128)
            lane, chunks = ("u32", 2) if integer else ("f64", 1)
            self.assertEqual(set(selected), {("load", lane), ("store", lane)})
            for code in selected.values():
                ops = [op for op, _, _ in code]
                self.assertEqual(ops.count(0xfd00), chunks)
                self.assertEqual(ops.count(0xfd0b), chunks)
                self.assertNotIn(0x03, ops)  # loop
                self.assertIn(0x56, ops)  # i64.gt_u
                self.assertIn(0x54, ops)  # i64.lt_u

    def test_source_level_debug_and_project_helpers_keep_original_bodies(self):
        self.assertFalse(generate(debug=True)[1])
        module, selected = generate(project=True)
        self.assertFalse(selected)
        if shutil.which("node"):
            wasm.EngineTests().run_module(module, "assert.equal(e.probe(), 42);")

    def test_changed_bundled_source_keeps_its_own_behavior(self):
        # Overlay the real module in memory. Its canonical path, specialization
        # identity, error type and parameter types are unchanged in every case.
        original = ModuleLoader.read_source
        bundled = Path(__file__).resolve().parents[1] / "core/simd_slice.crk"
        changes = (
            ("width <= length - offset", "width < length - offset", set()),
            ("offset <= length and", "offset < length and", set()),
            ("lanes[i] = data[offset + i]", "lanes[i] = data[offset]", {"store"}),
            ("out[offset + i] = lanes[i]", "out[offset + i] = lanes[0]", {"load"}),
            ("if !fits(out.len, offset, N) { fail Error.OutOfRange }",
             "if !fits(out.len, offset, N) { return }", {"load"}),
            ("!fits(data.len, offset, N)", "true", {"store"}),
        )
        for before, after, expected in changes:
            def overlay(loader, path):
                text = original(loader, path)
                if path.resolve() == bundled:
                    self.assertIn(before, text)
                    return text.replace(before, after)
                return text

            with self.subTest(change=before), patch.object(ModuleLoader, "read_source", overlay):
                module, selected = generate()
                self.assertEqual({name for name, lane in selected}, expected)
                if before == "width <= length - offset" and shutil.which("node"):
                    wasm.EngineTests().run_module(module, "assert.equal(e.copy(2n, 2n, 10n), 91);")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_overlap_typed_errors_argument_order_and_float_bits(self):
        for packed in (False, True):
            with self.subTest(packed=packed):
                module, _ = generate(packed, packed)
                wasm.EngineTests().run_module(module, """
for (const src of [0n, 1n, 2n])
    for (const dst of [0n, 1n, 2n]) assert.equal(e.copy(src, dst, 10n), 0);
for (const bad of [3n, 10n, 1n << 32n, -1n]) {
    assert.equal(e.copy(bad, 0n, 10n), 91);
    assert.equal(e.copy(0n, bad, 10n), 92);
}
assert.equal(e.copy(0n, 0n, 0n), 91);
assert.equal(e.copy(0n, 0n, 7n), 91);
assert.equal(e.copy(0n, 0n, 8n), 0);
assert.throws(() => e.copy(0n, 0n, 11n), WebAssembly.RuntimeError);
for (const bits of [0x8000000000000000n, 0x7ff8000000001234n])
    assert.equal(BigInt.asUintN(64, e.floating(bits)), bits);
""")
