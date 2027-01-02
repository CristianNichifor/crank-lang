"""Complementary integer comparisons in Direct Wasm, as in level parsing."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import wasm_tidy
from crank_lang.backends.shared.wasm_binary import OP, call, const, local_get, local_set, local_tee, memory_op
import test_wasm_binary
from test_wasm_guarded_suffix import trap_sites
from test_wasm_search_descriptor import emit
from test_wasm_tidy import IF_I32, ELSE, END, clean


FLAG, VALUE = local_get(0), local_get(1)
ONE, ZERO = const(1, "i32"), const(0, "i32")


def comparison(left, right, test, *, first=FLAG, again=FLAG, value=VALUE, other=None):
    return (first + IF_I32 + VALUE + left + test + ELSE + ZERO + END
            + IF_I32 + ONE + ELSE + again + OP["i32.eqz"]
            + IF_I32 + value + right + (other or test) + ELSE + ZERO + END + END)


def rewrite(code):
    return clean(code, params=3, results=1, arity=lambda _: (0, 1))[0]


SOURCE = """
fn accept(failed: bool, bytes: []u8, index: usize) -> bool {
    let last = bytes[index]
    if (failed and last != 'R') or (!failed and last != 'G') { return false }
    return true
}
export extern "C" fn entry(failed: bool, index: usize) -> bool {
    return accept(failed, "RGX", index)
}
"""


class SelectedComparisonTests(unittest.TestCase):
    def test_selects_the_constant_before_the_integer_comparison(self):
        for ty in ("i32", "i64"):
            left, right = const(82, ty), const(71, ty)
            for op in ("eq", "ne", "lt_u", "ge_s"):
                test = OP[ty + "." + op]
                expected = VALUE + left + right + FLAG + OP["select"] + test
                self.assertEqual(rewrite(comparison(left, right, test)), expected)
                # The flag write remains visible to a subsequent read.
                saved = comparison(left, right, test, first=local_get(2) + local_tee(0))
                tail = FLAG + OP["i32.or"]
                self.assertEqual(rewrite(saved + tail), local_get(2) + local_set(0) + expected + tail)

    def test_rejects_mismatched_guards_operands_and_trapping_arms(self):
        get = local_get(2)
        left, right, test = const(82, "i32"), const(71, "i32"), OP["i32.ne"]
        for code in (
            comparison(left, right, test, again=get),
            comparison(left, right, test, value=get),
            comparison(left, right, test, other=OP["i32.eq"]),
            comparison(left, get + memory_op("i32.load8_u"), test),
            comparison(call(1), right, test),
            comparison(left, right, OP["i32.div_u"]),
            comparison(left, right, test).replace(ELSE + ZERO, ELSE + ONE),
            comparison(left, right, test).replace(FLAG + OP["i32.eqz"], FLAG),
        ):
            with self.subTest(code=code):
                self.assertEqual(rewrite(code), code)

    def test_release_preserves_the_load_and_its_bounds_trap(self):
        with patch.object(wasm_tidy, "_fold_selected_comparison", return_value=False):
            before = emit(SOURCE)
            debug = emit(SOURCE, trap_reports=True)
        after = emit(SOURCE)
        self.assertLess(len(after.encode()), len(before.encode()))
        self.assertGreater(trap_sites(after), 0)
        self.assertEqual(trap_sites(before), trap_sites(after))
        self.assertEqual(debug.encode(), emit(SOURCE, trap_reports=True).encode())
        if shutil.which("node"):
            for module in (before, after):
                test_wasm_binary.EngineTests().run_module(module, """
for (const flag of [0, 1]) {
    assert.equal(e.entry(flag, 0n), flag);
    assert.equal(e.entry(flag, 1n), 1 - flag);
    assert.equal(e.entry(flag, 2n), 0);
    assert.throws(() => e.entry(flag, 3n), WebAssembly.RuntimeError);
    assert.throws(() => e.entry(flag, -1n), WebAssembly.RuntimeError);
}
""")
