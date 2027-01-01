"""A literal split inside a loop can branch before constructing its payload."""
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.wasm_code import CALL, MEMORY_FILL
from crank_lang.backends.shared.wasm_binary import OP
from crank_lang.frontend.modules import ModuleLoader
import test_wasm_binary
from test_wasm_search_descriptor import emit
from test_wasm_search_match import measure


SPLIT = r"""
import "core:bytes"
import "core:option"

fn sum(data: []u8) -> usize {
    mut total: usize = 0
    for byte in data { total += byte as usize }
    return total
}

export extern "C" fn entry(limit: usize) -> usize {
    let source: []u8 = "=a|no|last=|a=b=c|==|longer-key=xyz|="
    let rows = bytes.split(source[0..limit], '|')
    mut total: usize = 0
    for row in rows {
        match bytes.split_once(row, '=') {
            option.Option.Some(parts) {
                total += 1000 * parts.left.len + 100 * parts.right.len
                total += sum(parts.left) + sum(parts.right)
            }
            option.Option.None { total += 1 }
        }
    }
    return total
}
"""


class SplitMatch(unittest.TestCase):
    def test_no_option_fill_and_no_extra_word_loop(self):
        with patch.object(memory, "matched_byte_search", return_value=None):
            old, before = measure(SPLIT)
        new, after = measure(SPLIT)
        self.assertLess(len(new.encode()), len(old.encode()))
        self.assertEqual(after.count(CALL) + 1, before.count(CALL))
        self.assertEqual(after.count(MEMORY_FILL) + 1, before.count(MEMORY_FILL))
        self.assertLess(after.count(OP["i64.store"][0]), before.count(OP["i64.store"][0]))
        self.assertEqual(after.count(OP["i64.ctz"][0]), before.count(OP["i64.ctz"][0]))

    def test_debug_and_multiple_sites_keep_the_wrapper(self):
        site = "match bytes.split_once(row, '=')"
        twice = SPLIT.replace(site, site + " { _ { total += 1 } } " + site)
        for source, debug in ((SPLIT, True), (twice, False)):
            with self.subTest(debug=debug):
                with patch.object(memory, "matched_byte_search", return_value=None):
                    original = emit(source, trap_reports=debug)
                self.assertEqual(emit(source, trap_reports=debug).encode(), original.encode())

    def test_computed_separator_runs_once_per_row_and_can_trap(self):
        source = SPLIT.replace("row, '='", "row, separator(mut total, limit)") + """
fn separator(total: mut usize, limit: usize) -> u8 {
    total += 7
    if limit == 2 { assert(false) }
    return '='
}
"""
        with patch.object(memory, "matched_byte_search", return_value=None):
            control = emit(source)
        candidate = emit(source)
        self.assertEqual(candidate.encode(), control.encode())
        if shutil.which("node"):
            test_wasm_binary.EngineTests().run_module(candidate, """
assert.equal(e.entry(0n), 8n);
assert.equal(e.entry(1n), 7n);
assert.throws(() => e.entry(2n), WebAssembly.RuntimeError);
assert.equal(e.entry(3n), 212n);
""")

    def test_library_edits_keep_their_own_boundaries_and_checks(self):
        original = ModuleLoader.read_source
        bundled = Path(__file__).resolve().parents[1] / "core/bytes.crk"
        for before, after in (("data[at + 1..data.len]", "data[at..data.len]"),
                              ("left: data[0..at]", "left: data[0..0]"),
                              ("bytes_find(data, separator, 0)", "bytes_find(data, separator, 1)")):
            def overlay(loader, path):
                text = original(loader, path)
                if path.resolve() == bundled:
                    self.assertIn(before, text)
                    return text.replace(before, after)
                return text

            with self.subTest(before=before), patch.object(ModuleLoader, "read_source", overlay):
                with patch.object(memory, "matched_byte_search", return_value=None):
                    control = emit(SPLIT)
                self.assertEqual(emit(SPLIT).encode(), control.encode())

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_all_prefixes_both_arm_orders_and_trap(self):
        reverse = SPLIT.replace("option.Option.None { total += 1 }", "").replace(
            "option.Option.Some(parts)", "option.Option.None { total += 1 } option.Option.Some(parts)")
        for source in (SPLIT, reverse):
            test_wasm_binary.EngineTests().run_module(emit(source), """
const input = "=a|no|last=|a=b=c|==|longer-key=xyz|=";
function value(row) {
    const at = row.indexOf("=");
    if (at < 0) return 1;
    let score = at * 1000 + (row.length - at - 1) * 100;
    for (let i=0; i<row.length; i++) if (i !== at) score += row.charCodeAt(i);
    return score;
}
for (let n=0; n<=input.length; n++) {
    const expected = input.slice(0, n).split("|").reduce((v, row) => v + value(row), 0);
    assert.equal(e.entry(BigInt(n)), BigInt(expected));
}
assert.throws(() => e.entry(-1n), WebAssembly.RuntimeError);
assert.equal(e.entry(1n), 0n);
""")
