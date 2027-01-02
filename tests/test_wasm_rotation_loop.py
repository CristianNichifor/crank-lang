"""One loop test per round, including signed exits and zero trips."""
import shutil
import unittest

from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.direct_wasm.wasm_induction import latch_rotation_loop
from crank_lang.backends.direct_wasm.wasm_tidy import _HEIGHT
from crank_lang.backends.shared.wasm_binary import (
    Module, OP, const, local_get, local_set, memory_op,
)
import test_wasm_binary
from test_wasm_tidy import BLOCK, LOOP, END, br, br_if, clean


# First and last are parameters. Rotation counts and accumulators are locals.
INIT = const(31, "i64") + local_set(2) + const(13, "i32") + local_set(3)
CHECK = local_get(0) + local_get(1) + OP["i64.ge_s"] + br_if(1)
WIDE = (local_get(4) + local_get(0) + OP["i64.xor"]
        + local_get(2) + OP["i64.rotl"] + local_set(4))
NARROW = (local_get(5) + local_get(0) + OP["i32.wrap_i64"] + OP["i32.add"]
          + local_get(3) + OP["i32.rotr"] + local_set(5))
STEP = local_get(0) + const(1, "i64") + OP["i64.add"] + local_set(0)
RESULT = local_get(4) + local_get(5) + OP["i64.extend_i32_u"] + OP["i64.xor"]
BODY = INIT + BLOCK + LOOP + CHECK + WIDE + NARROW + STEP + br(0) + END + END + RESULT
LOCALS = ("i64", "i32", "i64", "i32")


class RotationLoop(unittest.TestCase):
    def test_move_counts_into_loop_and_keep_signed_entry_test(self):
        folded, slots = clean(BODY, params=2, results=1, locals_=LOCALS)
        self.assertLess(len(folded), len(BODY))
        self.assertEqual(len(slots), 2)
        self.assertTrue(folded.startswith(BLOCK + CHECK[:-2] + br_if(0) + LOOP))
        self.assertIn(OP["i64.lt_s"] + br_if(0) + END + END, folded)
        self.assertNotIn(OP["br"], [row[2] for row in decode(folded)])

    def test_other_backedges_and_nonprivate_counts_keep_original_loop(self):
        for code in (
            BODY.replace(WIDE, br(0) + WIDE),
            BODY.replace(STEP, OP["call"] + b"\x00" + STEP),
            BODY.replace(WIDE, const(9, "i32") + WIDE),
            BODY.replace(WIDE, const(1, "i32") + br_if(0) + WIDE),
            BODY.replace(WIDE, BLOCK + WIDE + END),
            BODY.replace(WIDE, const(3, "i64") + local_set(2) + WIDE),
            BODY.replace(STEP, STEP + local_get(3) + OP["drop"]),
            BODY.replace(INIT, BLOCK + br(0) + INIT + END),
            BODY.replace(CHECK, CHECK.replace(br_if(1), br_if(2))),
            BODY.replace(STEP, STEP.replace(local_set(0), local_set(1))),
            BODY.replace(OP["i64.ge_s"], OP["i64.gt_s"]),
        ):
            with self.subTest(code=code):
                self.assertEqual(latch_rotation_loop(decode(code), _HEIGHT), decode(code))

    def test_surplus_operand_still_discarded_by_unconditional_branch(self):
        code = BODY.replace(WIDE, const(9, "i32") + WIDE)
        folded, slots = clean(code, params=2, results=1, locals_=LOCALS)
        self.assertIn(br(0), [row[2] for row in decode(folded)])
        module = Module()
        for name, body, locals_ in (("before", code, LOCALS), ("after", folded, slots)):
            fn = module.declare_function(("i64", "i64"), "i64", name)
            module.define_function(fn, locals_, body)
        if shutil.which("node"):
            test_wasm_binary.EngineTests().run_module(module, """
for (const n of [0n, 1n, 2n, 17n]) assert.equal(e.before(0n, n), e.after(0n, n));
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_limits_and_trapping_loads_match(self):
        module = Module()
        module.declare_memory(1)
        read = local_get(0) + OP["i32.wrap_i64"] + memory_op("i32.load8_u") + OP["drop"]
        for label, code in (("signed", BODY), ("unsigned", BODY.replace(OP["i64.ge_s"], OP["i64.ge_u"])),
                            ("load", BODY.replace(WIDE, read + WIDE))):
            folded, slots = clean(code, params=2, results=1, locals_=LOCALS)
            self.assertLess(len(folded), len(code))
            for prefix, body, locals_ in (("before", code, LOCALS), ("after", folded, slots)):
                fn = module.declare_function(("i64", "i64"), "i64", prefix + label)
                module.define_function(fn, locals_, body)
        test_wasm_binary.EngineTests().run_module(module, """
const top = (1n << 63n) - 1n;
for (const [low, high] of [[0n, 0n], [0n, 1n], [0n, 257n], [-5n, -1n],
                           [top - 3n, top], [-top, -top + 8n], [20n, 19n]]) {
    for (const kind of ["signed", "unsigned"])
        assert.equal(e["before" + kind](low, high), e["after" + kind](low, high));
}
assert.equal(e.aftersigned(0n, -1n), 0n);
assert.equal(e.afterunsigned(-1n, 1n), 0n);
assert.equal(e.afterload(65536n, 65536n), 0n);
assert.equal(e.afterload(65535n, 65536n), e.beforeload(65535n, 65536n));
for (const fn of [e.beforeload, e.afterload])
    assert.throws(() => fn(65535n, 65537n), WebAssembly.RuntimeError);
""")
