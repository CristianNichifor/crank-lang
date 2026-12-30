"""Word-search control flow, including a final overlapping word at the end of memory."""
import shutil
import subprocess
from types import SimpleNamespace
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import FunctionEmitter
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.direct_wasm.wasm_tidy import tidy
from crank_lang.backends.shared.wasm_binary import Module, OP, const, local_set

NODE = shutil.which("node")


def bodies(zero_start=False):
    # A descriptor at address zero holds data at +0, length at +8.
    layout = SimpleNamespace(offset={"data": 0, "len": 8}.__getitem__)
    layouts = SimpleNamespace(layout=lambda ty, target: layout)
    slots = []
    def allocate(ty):
        slots.append("i64" if ty.name == "u64" else "i32")
        return 2 + len(slots)
    start = SimpleNamespace(kind="literal", value=0) if zero_start else SimpleNamespace(kind="name")
    setup = const(0, "i64") + local_set(2) if zero_start else b""
    emitter = SimpleNamespace(backend=SimpleNamespace(layouts=layouts),
                              eager_slots=lambda args: (setup, (0, 1, 2)), local=allocate)
    code = FunctionEmitter.find_byte(emitter, [SimpleNamespace(attrs={"resolved": None}), None, start])
    locals_ = tuple(slots)
    return (code, locals_), tidy(code, 3, 1, locals_, None)


class ByteSearchTests(unittest.TestCase):
    def test_dynamic_word_load_uses_absolute_cursor_after_unsigned_guard(self):
        for code, _ in bodies():
            ops = bytes(op for op, _, _ in decode(code))
            before, loop = ops.split(OP["loop"], 1)
            self.assertIn(OP["i64.load32_u"], before)
            _, setup = before.split(OP["i64.le_u"] + OP["i32.and"] + OP["if"])
            self.assertEqual(setup.count(OP["i64.add"]), 2)
            self.assertTrue(loop.startswith(OP["local.get"] + OP["i32.wrap_i64"] + OP["i64.load"]))
            self.assertIn(OP["i64.sub"] + OP["local.get"] + OP["i64.ctz"], loop)

    def test_only_misses_advance_the_word_loop(self):
        for code, _ in bodies():
            ops = bytes(op for op, _, _ in decode(code))
            self.assertIn(OP["i64.eqz"] + OP["if"], ops)
            self.assertNotIn(OP["i64.eqz"] + OP["i32.eqz"], ops)
            self.assertLess(ops.index(OP["i64.ctz"]), ops.index(OP["else"]))

    def test_literal_zero_skips_only_the_start_guard(self):
        for (dynamic, _), (zero, _) in zip(bodies(), bodies(zero_start=True)):
            def ops(code):
                return bytes(op for op, _, _ in decode(code))
            self.assertIn(OP["i64.ge_u"] + OP["if"], ops(zero))
            self.assertIn(OP["i64.le_u"] + OP["i32.and"] + OP["if"], ops(dynamic))
            self.assertEqual(ops(zero).count(OP["i64.le_u"]), 1)  # word-loop back edge
            self.assertEqual(ops(dynamic).count(OP["i64.le_u"]), 2)

    def test_short_search_guards_entry_and_branches_on_the_incremented_cursor(self):
        for zero in (False, True):
            for code, _ in bodies(zero_start=zero):
                ops = bytes(op for op, _, _ in decode(code)).split(OP["else"], 1)[1]
                guard, loop = ops.split(OP["loop"])
                self.assertIn(OP["i64.eqz"] if zero else OP["i64.ge_u"], guard)
                self.assertIn(OP["i32.load8_u"] + OP["local.get"] + OP["i32.eq"] + OP["br_if"], loop)
                self.assertIn(OP["i64.add"] + OP["local.tee"] + OP["local.get"] + OP["i64.ne"] + OP["br_if"], loop)
                self.assertNotIn(OP["br"], loop)

    @unittest.skipUnless(NODE, "Node.js is required")
    def test_first_hit_or_end_across_word_and_scalar_paths(self):
        module = Module()
        module.declare_memory(1, export="memory")
        for name, (body, slots) in zip(("original", "tidied", "zero", "zeroTidied"), bodies() + bodies(zero_start=True)):
            index = module.declare_function(("i32", "i32", "i64"), "i64", name)
            module.define_function(index, slots, body)
        script = """
const assert = require("node:assert/strict");
const e = new WebAssembly.Instance(new WebAssembly.Module(require("node:fs").readFileSync(0))).exports;
const view = new DataView(e.memory.buffer);
// End after a full word and after overlapping tails at a nonzero start.
// A nonzero padding word must never enter the wasm32 data address.
view.setUint32(4, 0xffffffff, true);
for (let n = 0; n <= 65; ++n) {
    const data = new Uint8Array(view.buffer, view.byteLength - n);
    view.setUint32(0, data.byteOffset, true);
    view.setBigUint64(8, BigInt(n), true);
    for (let hit = 0; hit <= n; ++hit) {
        data.fill(254);
        if (hit < n) data[hit] = 255;
        for (const find of [e.zero, e.zeroTidied]) {
            assert.equal(find(0, 255, 0xffffffffffffffffn), BigInt(hit));
        }
        for (const find of [e.original, e.tidied]) {
            assert.equal(find(0, 255, 0xffffffffffffffffn), BigInt(n));
        }
        for (let start = 0; start <= n + 1; ++start) {
            const expected = BigInt(start <= hit ? hit : n);
            for (const find of [e.original, e.tidied]) {
                assert.equal(find(0, 255, BigInt(start)), expected);
            }
        }
    }
}
"""
        subprocess.run([NODE, "-e", script], input=module.encode(), timeout=10, check=True)
