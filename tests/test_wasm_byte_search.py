"""Word-search control flow, including a final overlapping word at the end of memory."""
import shutil
import subprocess
from types import SimpleNamespace
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import FunctionEmitter
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.direct_wasm.wasm_tidy import tidy
from crank_lang.backends.shared.wasm_binary import Module, OP

NODE = shutil.which("node")


def bodies():
    # A descriptor at address zero holds data at +0, length at +8.
    layout = SimpleNamespace(offset={"data": 0, "len": 8}.__getitem__)
    layouts = SimpleNamespace(layout=lambda ty, target: layout)
    slots = iter(range(3, 8))
    emitter = SimpleNamespace(backend=SimpleNamespace(layouts=layouts),
                              eager_slots=lambda args: (b"", (0, 1, 2)), local=lambda ty: next(slots))
    code = FunctionEmitter.find_byte(emitter, [SimpleNamespace(attrs={"resolved": None})])
    locals_ = ("i64",) * 4 + ("i32",)
    return (code, locals_), tidy(code, 3, 1, locals_, None)


class ByteSearchTests(unittest.TestCase):
    def test_only_misses_advance_the_word_loop(self):
        for code, _ in bodies():
            ops = bytes(op for op, _, _ in decode(code))
            self.assertIn(OP["i64.eqz"] + OP["if"], ops)
            self.assertNotIn(OP["i64.eqz"] + OP["i32.eqz"], ops)
            self.assertLess(ops.index(OP["i64.ctz"]), ops.index(OP["else"]))

    @unittest.skipUnless(NODE, "Node.js is required")
    def test_first_hit_or_end_across_word_and_scalar_paths(self):
        module = Module()
        module.declare_memory(1, export="memory")
        for name, (body, slots) in zip(("original", "tidied"), bodies()):
            index = module.declare_function(("i32", "i32", "i64"), "i64", name)
            module.define_function(index, slots, body)
        script = """
const assert = require("node:assert/strict");
const e = new WebAssembly.Instance(new WebAssembly.Module(require("node:fs").readFileSync(0))).exports;
const view = new DataView(e.memory.buffer);
for (let n = 0; n <= 33; ++n) {
    const data = new Uint8Array(view.buffer, view.byteLength - n);
    view.setUint32(0, data.byteOffset, true);
    view.setBigUint64(8, BigInt(n), true);
    for (let hit = 0; hit <= n; ++hit) {
        data.fill(254);
        if (hit < n) data[hit] = 255;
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
