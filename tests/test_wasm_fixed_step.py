"""A zero-based word loop and its masked table addresses."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import wasm_tidy
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.shared.wasm_binary import Module, OP, const, local_get, local_set, local_tee, memory_op
import test_wasm_binary
from test_wasm_guarded_suffix import trap_sites
from test_wasm_guarded_word import SCAN
from test_wasm_search_descriptor import emit
from test_wasm_tidy import BLOCK, LOOP, IF, END, TRAP, br, br_if, clean


INIT = const(0, "i64") + local_set(1)
READS = local_get(0) + local_get(1)
CHECK = READS + OP["i64.lt_u"] + IF + TRAP + END
WIDTH = const(8, "i64")
TEST = READS + OP["i64.sub"] + WIDTH + OP["i64.lt_u"] + br_if(1)
STEP = local_get(1) + WIDTH + OP["i64.add"] + local_set(1)
BODY = INIT + BLOCK + LOOP + CHECK + TEST + STEP + br(0) + END + END + CHECK + local_get(1)


class FixedStepTests(unittest.TestCase):
    def test_only_same_zero_based_step_and_exit_are_proved(self):
        def rewrite(code):
            return b"".join(item[2] for item in wasm_tidy._fixed_step_guards(decode(code)))

        self.assertEqual(rewrite(BODY), BODY.replace(CHECK, b""))
        # A write after the loop prevents reusing the proof at the tail.
        tail = const(-1, "i64") + local_set(1) + CHECK + local_get(1)
        changed = BODY.replace(CHECK + local_get(1), tail)
        self.assertEqual(rewrite(changed), changed.replace(CHECK, b"", 1))
        for code in (
            BODY.replace(INIT, const(1, "i64") + local_set(1)),
            BODY.replace(INIT, BLOCK + br(0) + INIT + END),
            BODY.replace(STEP, STEP.replace(WIDTH, const(9, "i64"))),
            BODY.replace(TEST, TEST.replace(br_if(1), br_if(0))),
            BODY.replace(TEST, TEST.replace(READS, local_get(0) * 2)),
            BODY.replace(STEP, const(1, "i64") + local_set(0) + STEP),
            BODY.replace(STEP, const(-1, "i64") + local_tee(1) + OP["drop"] + STEP),
            BODY.replace(STEP, LOOP + STEP + END),
            BODY.replace(STEP, STEP + STEP),
            BODY.replace(CHECK, CHECK.replace(IF, IF + const(1, "i64") + local_set(0))),
        ):
            with self.subTest(code=code):
                self.assertEqual(rewrite(code), code)

    def test_tail_and_bypassed_initialization_through_full_tidy(self):
        module = Module()
        # A branch can leave the block before the zero write.
        bypass = BODY.replace(INIT, BLOCK + local_get(2) + br_if(0) + INIT + END)
        for label, code in (("normal", BODY), ("bypass", bypass)):
            optimized = clean(code, params=3, results=1)[0]
            if label == "normal":
                self.assertNotIn(TRAP, [row[2] for row in decode(optimized)])
            for prefix, body in (("before", code), ("after", optimized)):
                fn = module.declare_function(("i64", "i64", "i32"), "i64", prefix + label)
                module.define_function(fn, (), body)
        if shutil.which("node"):
            test_wasm_binary.EngineTests().run_module(module, """
for (const prefix of ["before", "after"]) {
    for (let len = 0n; len <= 33n; len++) {
        assert.equal(e[prefix + "normal"](len, -1n, 1), len - len % 8n);
        assert.equal(e[prefix + "bypass"](len, -1n, 0), len - len % 8n);
        assert.throws(() => e[prefix + "bypass"](len, -1n, 1), WebAssembly.RuntimeError);
    }
}
""")

    def test_first_and_partial_words_and_nonzero_start(self):
        zero = SCAN.replace("mut at = from", "mut at: usize = 0")
        for source, saved in ((zero, 1), (SCAN, 0)):
            with patch.object(wasm_tidy, "_fixed_step_guards", side_effect=lambda code: code):
                before = emit(source)
            after = emit(source)
            self.assertEqual(trap_sites(after) + saved, trap_sites(before))
            if shutil.which("node"):
                for module in (before, after):
                    test_wasm_binary.EngineTests().run_module(module, """
const input = Buffer.from("0123456789abcdefghijklmnop");
for (let end = 0; end <= input.length; end++) {
    let sum = 0;
    for (let at = 0; at + 8 <= end; at += 8)
        sum ^= input.readUInt32LE(at) ^ input.readUInt32LE(at + 4);
    assert.equal(e.entry(0n, BigInt(end)), sum);
}
""" + ("" if saved else "assert.throws(() => e.entry(-1n, 8n), WebAssembly.RuntimeError);"))

    def test_index_sum_keeps_address_wrap_and_memory_traps(self):
        module = Module()
        module.declare_memory(1, export="memory")
        for suffix, extend, base, extract in (
            ("unsigned", "i64.extend_i32_u", 0x1ffffffff, b""),
            ("signed", "i64.extend_i32_s", -1, b""),
            ("masked", "i64.extend_i32_u", 0x10000fff0,
             const(8, "i32") + OP["i32.shr_u"] + const(255, "i32") + OP["i32.and"]),
        ):
            body = (const(base, "i64") + local_get(0) + extract + OP[extend] + OP["i64.add"]
                    + OP["i32.wrap_i64"] + memory_op("i32.load8_u"))
            folded = clean(body, params=1, results=1)[0]
            self.assertEqual(len(decode(body)) - len(decode(folded)), 2)
            for name, code in (("before", body), ("after", folded)):
                fn = module.declare_function(("i32",), "i32", name + suffix)
                module.define_function(fn, (), code)
        if shutil.which("node"):
            test_wasm_binary.EngineTests().run_module(module, """
const data = new Uint8Array(e.memory.buffer);
data[0] = 123;
data[65535] = 45;
for (const suffix of ["unsigned", "signed", "masked"]) {
    for (const x of [0, 1, -1, 0x80000000, 65535, 65536, 65537, 15 << 8, 16 << 8]) {
        let expected;
        try { expected = e["before" + suffix](x); }
        catch { assert.throws(() => e["after" + suffix](x), WebAssembly.RuntimeError); continue; }
        assert.equal(e["after" + suffix](x), expected);
    }
}
""")
