"""Checked usize values following a proved cursor window."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.ir.ir_verify import IRInvariantError
import test_wasm_binary
from test_wasm_guarded_suffix import trap_sites
from test_wasm_search_descriptor import emit


PARSER = """
fn parse(data: []u8, from: usize) -> usize {
    mut at = from
    while at < data.len and data[at] == 32 { at += 1 }
    if data.len - at < 4 { return 0 }
    mut level_end = at + 4
    return level_end
}
export extern "C" fn entry(start: usize, end: usize) -> usize {
    let source: []u8 = "  INFO WARN DEBUG"
    return parse(source[0..end], start)
}
"""


def original(source, **options):
    with patch.object(memory.MemoryEmitter, "guarded_addition", return_value=None):
        return emit(source, **options)


class GuardedAddition(unittest.TestCase):
    def test_remaining_window_covers_cursor_addition_but_keeps_underflow(self):
        before, after = original(PARSER), emit(PARSER)
        self.assertEqual(trap_sites(after) + 1, trap_sites(before))
        self.assertLess(len(after.encode()), len(before.encode()))
        if shutil.which("node"):
            for module in (before, after):
                test_wasm_binary.EngineTests().run_module(module, """
const input = Buffer.from("  INFO WARN DEBUG");
for (let end = 0; end <= input.length; end++) {
    for (let start = 0; start <= end; start++) {
        let at = start;
        while (at < end && input[at] === 32) ++at;
        assert.equal(e.entry(BigInt(start), BigInt(end)), BigInt(end - at < 4 ? 0 : at + 4));
    }
    assert.throws(() => e.entry(BigInt(end + 1), BigInt(end)), WebAssembly.RuntimeError);
    assert.throws(() => e.entry(-1n, BigInt(end)), WebAssembly.RuntimeError);
}
""")

    def test_writes_different_operand_and_large_delta_keep_overflow_traps(self):
        reset = PARSER.replace("fn parse", "fn reset(v: mut usize) { v = 18446744073709551615 }\nfn parse")
        for source, start in (
            (PARSER.replace("mut level_end", "at = 18446744073709551615 mut level_end"), 0),
            (reset.replace("mut level_end", "reset(mut at) mut level_end"), 0),
            (PARSER.replace("at + 4", "at + 18446744073709551615"), 0),
            (PARSER.replace("mut at = from", "mut at: usize = 0").replace("at + 4", "from + 4"), -1),
        ):
            with self.subTest(source=source):
                actual = emit(source)
                self.assertEqual(actual.encode(), original(source).encode())
                if shutil.which("node"):
                    test_wasm_binary.EngineTests().run_module(actual, f"""
assert.throws(() => e.entry({start}n, 8n), WebAssembly.RuntimeError);
""")

    def test_debug_and_audit(self):
        self.assertEqual(emit(PARSER, trap_reports=True).encode(), original(PARSER, trap_reports=True).encode())
        with patch.object(memory, "exact_step", side_effect=lambda n, facts: n.value == "+="):
            with self.assertRaisesRegex(IRInvariantError, "unchecked increment lacks a live upper bound"):
                emit(PARSER.replace("at + 4", "at + 18446744073709551615"))
