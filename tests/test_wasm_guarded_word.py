"""Word reads across a loop's proved byte window."""
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.shared.wasm_binary import const
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir_verify import IRInvariantError
import test_wasm_binary
from test_wasm_guarded_suffix import trap_sites
from test_wasm_search_descriptor import emit


SCAN = """
import "core:bytes"
fn scan(data: []u8, from: usize) -> u32 {
    mut total: u32 = 0
    mut at = from
    while data.len - at >= 8 {
        let low = bytes.read_le(u32, data, at) ^ total
        let high = bytes.read_le(u32, data, at + 4)
        total = low ^ high
        at += 8
    }
    return total
}
export extern "C" fn entry(start: usize, end: usize) -> u32 {
    let source: []u8 = "0123456789abcdefghijklmnop"
    return scan(source[0..end], start)
}
"""


def original(source, **options):
    with patch.object(memory.MemoryEmitter, "guarded_word_load", return_value=None):
        return emit(source, **options)


class GuardedWord(unittest.TestCase):
    def test_paired_reads_drop_three_guards_but_keep_the_distance_check(self):
        with patch.object(memory.MemoryEmitter, "guarded_addition", return_value=None):
            before = original(SCAN)
        # Without word folding the caller can still prove at + 4.
        middle, after = original(SCAN), emit(SCAN)
        self.assertEqual(trap_sites(middle) + 1, trap_sites(before))
        self.assertEqual(trap_sites(after) + 2, trap_sites(middle))
        self.assertLess(len(after.encode()), len(before.encode()))
        if shutil.which("node"):
            for module in (before, middle, after):
                test_wasm_binary.EngineTests().run_module(module, """
const input = Buffer.from("0123456789abcdefghijklmnop");
for (let end = 0; end <= input.length; end++) {
    for (let start = 0; start <= end; start++) {
        let sum = 0;
        for (let at = start; at + 8 <= end; at += 8)
            sum ^= input.readUInt32LE(at) ^ input.readUInt32LE(at + 4);
        assert.equal(e.entry(BigInt(start), BigInt(end)), sum);
    }
    assert.throws(() => e.entry(BigInt(end + 1), BigInt(end)), WebAssembly.RuntimeError);
}
assert.throws(() => e.entry(-1n, 8n), WebAssembly.RuntimeError);
""")

    def test_short_bound_shifted_word_and_reassigned_index_still_trap(self):
        for source, end in (
            (SCAN.replace(">= 8", ">= 7"), 7),
            (SCAN.replace("at + 4", "at + 5"), 8),
            (SCAN.replace("let high", "at = data.len let high"), 8),
            (SCAN.replace("let high", "at = 18446744073709551615 let high"), 8),
            (SCAN.replace("fn scan", "fn step(at: mut usize) -> usize { at += 1 return at }\nfn scan")
                 .replace("at + 4", "step(mut at) + 4"), 8),
        ):
            with self.subTest(source=source):
                for module in (original(source), emit(source)):
                    if shutil.which("node"):
                        test_wasm_binary.EngineTests().run_module(module, f"""
assert.throws(() => e.entry(0n, {end}n), WebAssembly.RuntimeError);
""")

    def test_debug_or_changed_library_keeps_original_call(self):
        self.assertEqual(emit(SCAN, trap_reports=True).encode(), original(SCAN, trap_reports=True).encode())
        read = ModuleLoader.read_source
        bundled = Path(__file__).resolve().parents[1] / "core/bytes.crk"

        def overlay(loader, path):
            text = read(loader, path)
            if path.resolve() == bundled:
                self.assertIn("return load_little_endian(data, T, at)", text)
                return text.replace("return load_little_endian(data, T, at)",
                                    "return load_little_endian(data, T, at + 1)")
            return text

        with patch.object(ModuleLoader, "read_source", overlay):
            candidate = emit(SCAN)
            self.assertEqual(candidate.encode(), original(SCAN).encode())
            if shutil.which("node"):
                test_wasm_binary.EngineTests().run_module(candidate, """
assert.throws(() => e.entry(0n, 8n), WebAssembly.RuntimeError);
""")

    def test_audit_checks_the_emitted_index(self):
        with patch.object(memory.MemoryEmitter, "proven_index", return_value=const(0, "i64")):
            with self.assertRaisesRegex(IRInvariantError, "unchecked index lacks matching proof bytes"):
                emit(SCAN)
