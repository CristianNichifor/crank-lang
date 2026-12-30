"""One live byte comparator returning directly from a repeated lookup."""
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import wasm_inline
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.direct_wasm_memory import bytes_equality_code
from crank_lang.backends.direct_wasm.wasm_code import CALL, decode
from crank_lang.backends.shared.wasm_binary import Module, OP, call, const, local_get, memory_op
from crank_lang.ir import pass_verify
from tools.checks.conformance import checked


PARAMS = ("i32", "i32", "i64", "i64")
LEFT, RIGHT, LENGTH, OTHER = map(local_get, range(4))
GUARD = LENGTH + OTHER + OP["i64.eq"] + b"\x04\x7f"
ARGS = LEFT + RIGHT + memory_op("i32.load", offset=4) + LENGTH
TAIL = OP["else"] + const(0, "i32") + OP["end"] + OP["return"] + OP["unreachable"]
COMPARE = GUARD + ARGS + call(0) + TAIL
INVOKE = LEFT + RIGHT + LENGTH + OTHER + call(1) + OP["drop"]
HOT = b"\x03\x40" + INVOKE + OP["end"]


def move(compare=COMPARE, caller=HOT, *, extra=(), locals_=(), helper=0, **options):
    functions = {1: wasm_inline.Function(PARAMS, "i32", locals_, compare),
                 2: wasm_inline.Function(PARAMS, None, (), caller)}
    functions.update(extra)
    _, dead = wasm_inline.inline_calls(functions, set(functions), byte_equality=helper, **options)
    return functions[1], dead


class TailEqualityTests(unittest.TestCase):
    def test_move_removes_one_call_and_keeps_right_load_under_guard(self):
        function, dead = move()
        self.assertEqual(dead, {0})
        self.assertEqual(function.locals, ["i32", "i32"])
        self.assertTrue(function.code.startswith(GUARD + RIGHT + memory_op("i32.load", offset=4)))
        self.assertFalse(any(op == CALL for op, _, _ in decode(function.code)))
        self.assertLess(len(function.code), len(COMPARE) + len(bytes_equality_code()))

    def test_only_one_complete_hot_tail_with_short_slots(self):
        other = wasm_inline.Function(PARAMS, "i32", (), COMPARE)
        unknown = wasm_inline.Function((), None, (), b"\xff")
        for options in (dict(caller=INVOKE), dict(extra={3: other}), dict(extra={3: unknown}),
                        dict(compare=ARGS + call(0) + OP["drop"] + COMPARE),
                        dict(compare=COMPARE.replace(TAIL, OP["i32.eqz"] + TAIL)),
                        dict(compare=COMPARE.replace(LEFT, const(12, "i32"))),
                        dict(compare=COMPARE.replace(LENGTH + call(0), OTHER + LENGTH + OP["i64.add"] + call(0))),
                        dict(locals_=["i32"] * 123), dict(helper=None), dict(limit=128),
                        dict(hot_limit=64), dict(debug=object())):
            with self.subTest(options=options):
                function, dead = move(**options)
                self.assertEqual(dead, set())
                self.assertEqual(function.code, options.get("compare", COMPARE))

    @unittest.skipUnless(shutil.which("node"), "Node is required for Wasm execution")
    def test_short_circuit_load_order_memory_end_and_overlapping_tails(self):
        module = Module()
        module.declare_memory(1, export="memory")
        helper = module.declare_function(("i32", "i32", "i64"), "i32")
        module.define_function(helper, ("i32",), bytes_equality_code())
        moved, _ = move()
        for name, slots, code in (("original", (), COMPARE), ("moved", moved.locals, moved.code)):
            index = module.declare_function(PARAMS, "i32", name)
            module.define_function(index, tuple(slots), code)
        script = """
const assert = require("node:assert/strict");
const e = new WebAssembly.Instance(new WebAssembly.Module(require("node:fs").readFileSync(0))).exports;
const bytes = new Uint8Array(e.memory.buffer);
const right = new DataView(e.memory.buffer);
for (const compare of [e.original, e.moved]) {
  assert.equal(compare(65536, 65536, 4n, 3n), 0);
  assert.throws(() => compare(65536, 65536, 4n, 4n), WebAssembly.RuntimeError);
  for (let n = 0; n <= 65; n++) {
    const end = bytes.length - n;
    right.setUint32(4, end, true);
    for (let i = 0; i < n; i++) bytes[end + i] = bytes[100 + i] = 3 * i;
    assert.equal(compare(100, 0, BigInt(n), BigInt(n)), 1);
    for (let i = 0; i < n; i++) {
      bytes[end + i] ^= 1;
      assert.equal(compare(100, 0, BigInt(n), BigInt(n)), 0);
      bytes[end + i] ^= 1;
    }
  }
}
"""
        subprocess.run(["node", "-e", script], input=module.encode(), timeout=10, check=True)

    def test_audited_map_reuses_hot_site_and_shrinks_module(self):
        with TemporaryDirectory() as work:
            path = Path(work) / "lookup.crk"
            path.write_text("""import "core:map"
fn count(data: []u8) -> map.Error!u64 {
    mut heap = system_allocator()
    mut slots = try map.new(u64, mut heap, 5)
    mut hits: u64 = 0
    for i in 0..data.len {
        let key = data[i..i+1]
        let n = mut try map.get_or_add(mut slots, key, 0)
        n += 1
        hits += n
    }
    return hits
}
export extern "C" fn entry() -> u64 { return count("ababeffd") catch 0 }
""")
            with pass_verify.verification("direct-wasm"):
                with patch.object(wasm_inline, "move_tail_equality", return_value=False):
                    reference = DirectWasmBackend(checked(path))
                    before = reference.generate()[0]
                candidate = DirectWasmBackend(checked(path))
                after = candidate.generate()[0]
        self.assertIn(("bytes_equal",), reference.helpers)
        self.assertNotIn(("bytes_equal",), candidate.helpers)
        self.assertLess(len(after), len(before))
        if shutil.which("node"):
            script = """
const e = new WebAssembly.Instance(new WebAssembly.Module(require("node:fs").readFileSync(0))).exports;
require("node:assert/strict").equal(e.entry(), 11n);
"""
            for data in (before, after):
                subprocess.run(["node", "-e", script], input=data, timeout=10, check=True)
