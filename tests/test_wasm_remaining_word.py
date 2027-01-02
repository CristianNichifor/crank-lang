"""Checked remaining input before a direct scalar word load."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.shared.wasm_binary import const
from crank_lang.ir.ir_verify import IRInvariantError
import test_wasm_binary
from test_wasm_guarded_suffix import trap_sites
from test_wasm_guarded_word import original
from test_wasm_search_descriptor import emit


PARSER = r"""
fn parse(data: []u8, from: usize) -> u32 {
    mut at = from
    while at < data.len and data[at] == 32 { at += 1 }
    if data.len - at < 4 { return 0 }
    return load_little_endian(data, u32, at)
}
export extern "C" fn entry(start: usize, end: usize) -> u32 {
    let source: []u8 = "  INFO WARN DEBUG"
    return parse(source[0..end], start)
}
"""


class RemainingWord(unittest.TestCase):
    def test_partial_words_short_circuit_and_invalid_starts_trap(self):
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
        assert.equal(e.entry(BigInt(start), BigInt(end)), end - at < 4 ? 0 : input.readUInt32LE(at));
    }
    assert.throws(() => e.entry(BigInt(end + 1), BigInt(end)), WebAssembly.RuntimeError);
    assert.throws(() => e.entry(-1n, BigInt(end)), WebAssembly.RuntimeError);
}
""")

    def test_shorter_proof_and_changed_index_keep_original_traps(self):
        for source, end in (
            (PARSER.replace("at < 4", "at < 3"), 5),
            (PARSER.replace("u32, at)", "u32, at + 1)"), 6),
            (PARSER.replace("return load", "at = data.len return load"), 6),
            (PARSER.replace("fn parse", "fn step(at: mut usize) -> usize { at += 1 return at }\nfn parse")
                   .replace("u32, at)", "u32, step(mut at))"), 6),
        ):
            with self.subTest(source=source):
                actual = emit(source)
                self.assertEqual(actual.encode(), original(source).encode())
                if shutil.which("node"):
                    test_wasm_binary.EngineTests().run_module(actual, f"""
assert.throws(() => e.entry(0n, {end}n), WebAssembly.RuntimeError);
""")

    def test_width_and_signed_load_survive_the_proof(self):
        for ty, width, read in (("i16", 2, "readInt16LE"), ("i32", 4, "readInt32LE"),
                                ("u64", 8, "readBigUInt64LE")):
            with self.subTest(ty=ty):
                source = (PARSER.replace("u32", ty).replace("at < 4", f"at < {width}")
                          .replace("  INFO WARN DEBUG", "   éééé"))
                before, after = original(source), emit(source)
                self.assertEqual(trap_sites(after) + 1, trap_sites(before))
                if shutil.which("node"):
                    for module in (before, after):
                        test_wasm_binary.EngineTests().run_module(module, f"""
const input = Buffer.from("   éééé");
const value = e.entry(3n, {3 + width}n);
assert.equal(typeof value === "bigint" ? BigInt.asUintN(64, value) : value, input.{read}(3));
""")

    def test_trap_reports_and_index_audit(self):
        self.assertEqual(emit(PARSER, trap_reports=True).encode(), original(PARSER, trap_reports=True).encode())
        with patch.object(memory.MemoryEmitter, "proven_index", return_value=const(0, "i64")):
            with self.assertRaisesRegex(IRInvariantError, "unchecked index lacks matching proof bytes"):
                emit(PARSER.replace("data[at] == 32", "at == 0"))
