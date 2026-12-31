"""Private record readers can return the next state over the old one."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.backends.direct_wasm.wasm_code import MEMORY_COPY, decode
from crank_lang.backends.shared.wasm_binary import const
from crank_lang.frontend.frontend import compile_source
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower
from test_wasm_byte_count import emit
from test_wasm_search_descriptor import SPLIT
import test_wasm_binary


ROTATE = """
type Pair { left: u64, right: u64 }
fn rotate(old: Pair) -> Pair {
    return Pair { left: old.right, right: old.left + 1 }
}
export extern "C" fn entry(seed: u64) -> u64 {
    mut state = Pair { left: seed, right: 71 }
    state = rotate(state)
    return state.right
}
export extern "C" fn probe() -> u64 { return entry(41) }
"""


def snapshots(source):
    copies = []
    generate = MemoryEmitter.generate

    def track(emitter):
        code = generate(emitter)
        if emitter.fn.value == "entry":
            rows = decode(code)
            copies.extend(rows[i - 1][2] for i, row in enumerate(rows) if row[0] == MEMORY_COPY)
        return code

    with patch.object(MemoryEmitter, "generate", track):
        module = emit(source)
    return module, copies


class RecordReplacement(unittest.TestCase):
    def test_cursor_advance_skips_one_full_copy(self):
        for source in (SPLIT, ROTATE):
            with self.subTest(source=source):
                with patch.object(MemoryEmitter, "replace_private_record", return_value=None):
                    original, before = snapshots(source)
                candidate, after = snapshots(source)
                self.assertEqual(before.count(const(16, "i32")), after.count(const(16, "i32")) + 1)
                self.assertLess(len(candidate.encode()), len(original.encode()))

    def test_fallbacks_keep_the_result_snapshot(self):
        extra = "fn observe(p: ref Pair) -> u64 { return p.left }"
        for source in (
            ROTATE.replace("state = rotate(state)", "assert_equal(observe(state), seed) state = rotate(state)") + extra,
            ROTATE.replace("state = rotate(state)", "let other = state state = rotate(other)"),
            ROTATE.replace("return Pair", "if old.left == 1 { return old } return Pair"),
            ROTATE.replace("old.left + 1", "extra(old.left)") + "fn extra(n: u64) -> u64 { return n + 1 }",
        ):
            with self.subTest(source=source):
                with patch.object(MemoryEmitter, "replace_private_record", return_value=None):
                    baseline = emit(source)
                self.assertEqual(emit(source).encode(), baseline.encode())
        with patch.object(MemoryEmitter, "replacement_fields", return_value=None):
            baseline = emit(ROTATE, debug=True)
        self.assertEqual(emit(ROTATE, debug=True).encode(), baseline.encode())

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_second_field_reads_old_value_and_still_traps(self):
        _, _, checker, diagnostics = compile_source(ROTATE)
        self.assertFalse(diagnostics)
        self.assertEqual(Interpreter(lower(checker), limit=1000).run("probe"), 42)
        with patch.object(MemoryEmitter, "replacement_fields", return_value=None):
            baseline = emit(ROTATE)
        for module in (baseline, emit(ROTATE)):
            test_wasm_binary.EngineTests().run_module(module, """
assert.equal(e.probe(), 42n);
assert.equal(e.entry(0n), 1n);
assert.throws(() => e.entry(-1n), WebAssembly.RuntimeError);
assert.equal(e.entry(8n), 9n);
""")
