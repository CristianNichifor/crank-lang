"""Checked tails after a proved byte position, including an empty tail."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.shared.wasm_binary import OP, _code_start, const
from crank_lang.ir.ir_verify import IRInvariantError
import test_wasm_binary
from test_wasm_search_descriptor import SPLIT, emit


TAIL = """
fn tail(data: []u8, from: usize, stop: usize) -> usize {
    mut at = bytes_find(data, '/', from)
    if at >= data.len { return 100 }
    return data[at + 1..data.len].len
}
export extern "C" fn entry(from: usize, stop: usize) -> usize {
    return tail("abc/defghij/", from, stop)
}
"""


def original(source):
    with patch.object(memory.MemoryEmitter, "guarded_suffix_start", return_value=None):
        return emit(source)


def trap_sites(module):
    return sum(raw == OP["unreachable"] for body in module._bodies.values()
               for _, _, raw in decode(body[_code_start(body):-1]))


class GuardedSuffix(unittest.TestCase):
    def test_split_loses_one_guard_after_late_passes(self):
        for source in (SPLIT, TAIL, TAIL.replace("..data.len", "..")):
            with self.subTest(source=source):
                before, after = original(source), emit(source)
                self.assertLess(len(after.encode()), len(before.encode()))
                self.assertEqual(trap_sites(after) + 1, trap_sites(before))
                if source != SPLIT and shutil.which("node"):
                    test_wasm_binary.EngineTests().run_module(after, """
assert.equal(e.entry(0n, 0n), 8n);
assert.equal(e.entry(4n, 0n), 0n);
assert.equal(e.entry(12n, 0n), 100n);
assert.equal(e.entry(-1n, 0n), 100n);
""")

    def test_weaker_bounds_other_end_and_overwritten_position_keep_traps(self):
        for source, start, stop in (
            (TAIL.replace("at >=", "at >"), 12, 12),
            (TAIL.replace("..data.len", "..stop"), 0, 3),
            (TAIL.replace("at + 1", "at + 2"), 4, 12),
            (TAIL.replace("return data[", "at = data.len return data["), 0, 12),
            (TAIL.replace("return data[", "at = 18446744073709551615 return data["), 0, 12),
        ):
            with self.subTest(source=source):
                candidate = emit(source)
                self.assertEqual(candidate.encode(), original(source).encode())
                if shutil.which("node"):
                    test_wasm_binary.EngineTests().run_module(candidate, f"""
assert.throws(() => e.entry({start}n, {stop}n), WebAssembly.RuntimeError);
""")

    def test_invalid_proof_must_not_remove_a_guard_in_audited_emission(self):
        with patch.object(memory.MemoryEmitter, "proven_index", return_value=const(0, "i64")):
            with self.assertRaisesRegex(IRInvariantError, "unchecked index lacks matching proof bytes"):
                emit(TAIL)
