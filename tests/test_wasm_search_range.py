"""Half-open ranges ending at a byte search on the same view."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.shared.wasm_binary import const
from crank_lang.ir.ir_verify import IRInvariantError
import test_wasm_binary
from test_wasm_guarded_suffix import trap_sites
from test_wasm_search_descriptor import emit


UNTIL = """
import "core:bytes"
export extern "C" fn entry(start: usize, delim: u8) -> usize {
    let part = bytes.until("/abcdefg/hijklmnop/", delim, start)
    if part.len == 0 { return 0 }
    return part.len * 256 + (part[0] as usize)
}
"""

SCAN = """
fn scan(data: []u8, start: usize) -> usize {
    mut at = start
    if at >= data.len { return 100 }
    return data[at..bytes_find(data, '/', at)].len
}
export extern "C" fn entry(start: usize) -> usize {
    return scan("abc/de/fghijk", start)
}
"""


def original(source):
    with patch.object(memory.MemoryEmitter, "guarded_search_start", return_value=None):
        return emit(source)


class SearchRange(unittest.TestCase):
    def test_until_elides_both_range_guards(self):
        before, after = original(UNTIL), emit(UNTIL)
        self.assertLess(len(after.encode()), len(before.encode()))
        self.assertEqual(trap_sites(after) + 2, trap_sites(before))
        if shutil.which("node"):
            for module in (before, after):
                test_wasm_binary.EngineTests().run_module(module, """
const text = "/abcdefg/hijklmnop/";
for (const delim of [47, 97, 103, 112, 255]) {
    for (let i = 0; i <= text.length + 1; i++) {
        const pos = text.indexOf(String.fromCharCode(delim), i);
        const part = text.slice(i, pos < 0 ? text.length : pos);
        assert.equal(e.entry(BigInt(i), delim),
                     BigInt(part.length * 256 + (part.charCodeAt(0) || 0)));
    }
    assert.equal(e.entry(-1n, delim), 0n);
}
""")

    def test_invalidated_or_mismatched_search_retains_traps(self):
        for source, start in (
            (SCAN.replace("if at >= data.len { return 100 }", ""), 14),
            (SCAN.replace("return data[", "at = 20 return data["), 1),
            (SCAN.replace("return data[", 'let other: []u8 = "a" return data[')
                 .replace("bytes_find(data", "bytes_find(other"), 4),
            (SCAN.replace("'/', at", "'/', 0"), 4),
            ("""fn reset(at: mut usize) -> u8 { at = 0 return '/' }
""" + SCAN.replace("'/', at", "reset(mut at), at"), 4),
        ):
            with self.subTest(source=source):
                candidate = emit(source)
                self.assertEqual(candidate.encode(), original(source).encode())
                if shutil.which("node"):
                    test_wasm_binary.EngineTests().run_module(candidate, f"""
assert.throws(() => e.entry({start}n), WebAssembly.RuntimeError);
""")

    def test_invalid_proof_rejected_in_audited_emission(self):
        with patch.object(memory.MemoryEmitter, "proven_index", return_value=const(0, "i64")):
            with self.assertRaisesRegex(IRInvariantError, "unchecked index lacks matching proof bytes"):
                emit(SCAN)
