"""Private buffer descriptors may supply the compatible prefix to a slice reader."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import wasm_byte_count
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from test_wasm_byte_count import emit
import test_wasm_binary


TRANSFER = """
fn transfer(items: []u8, target: mut Buffer(u8), amount: u8) {
    mut at: usize = 0
    for item in items {
        target[at] = int.wrapping_add(item, amount)
        at += 1
    }
}
"""

TALLY = """
fn tally(items: []u8) -> usize {
    mut count: usize = 0
    for item in items {
        if item == 10 { count = int.wrapping_add(count, 1) }
    }
    return count
}
"""

SETUP = """
export extern "C" fn entry(n: usize) -> usize {
    mut heap = system_allocator()
    mut values = buffer(u8, mut heap, n) catch return 0
    mut scratch = buffer(u8, mut heap, n) catch return 0
"""

ENTRY = SETUP + """
    transfer(values, mut scratch, 1)
    transfer(scratch, mut values, 2)
    transfer(values, mut scratch, 3)
    transfer(scratch, mut values, 4)
    return tally(values)
}
"""


def descriptor_snapshots(source, *, allow_prefix):
    """Observe the ordinary borrow path, independent of later code folding."""
    snapshots = []
    borrow = MemoryEmitter.borrow
    lend = MemoryEmitter.lends_buffer_prefix

    def observe(emitter, node, target=None):
        if node.attrs["resolved"].name == "buffer":
            snapshots.append(node.value)
        return borrow(emitter, node, target)

    def policy(emitter, *args):
        return allow_prefix and lend(emitter, *args)

    with patch.object(MemoryEmitter, "borrow", observe), patch.object(MemoryEmitter, "lends_buffer_prefix", policy):
        module = emit(source)
    return module, snapshots


class BufferPrefixTests(unittest.TestCase):
    def test_each_reader_borrows_a_private_descriptor(self):
        for reader, invocation in (
            (TALLY, "return tally(values)"),
            (TRANSFER, "transfer(values, mut scratch, 1) return scratch.len"),
        ):
            with self.subTest(invocation=invocation):
                source = reader + SETUP + invocation + " }"
                baseline, copied = descriptor_snapshots(source, allow_prefix=False)
                candidate, borrowed = descriptor_snapshots(source, allow_prefix=True)
                explicit = reader + SETUP + invocation.replace("(values", "(view(values)") + " }"
                viewed, explicit_snapshots = descriptor_snapshots(explicit, allow_prefix=True)
                self.assertEqual(explicit_snapshots, [])
                self.assertEqual(viewed.encode(), candidate.encode())
                self.assertEqual(copied, ["values"])
                self.assertEqual(borrowed, [])
                self.assertLess(len(candidate.encode()), len(baseline.encode()))

    def test_later_call_mutating_a_distinct_buffer_keeps_the_snapshot(self):
        source = TRANSFER + """
fn bump(trace: mut Buffer(u8)) -> u8 {
    trace[0] += 1
    return trace[0]
}
export extern "C" fn entry() -> usize {
    mut heap = system_allocator()
    mut values = buffer(u8, mut heap, 8) catch return 0
    mut scratch = buffer(u8, mut heap, 8) catch return 0
    mut trace = buffer(u8, mut heap, 1) catch return 0
    transfer(values, mut scratch, bump(mut trace))
    return (trace[0] as usize) * 100 + (scratch[7] as usize)
}
"""
        baseline, copied = descriptor_snapshots(source, allow_prefix=False)
        candidate, kept = descriptor_snapshots(source, allow_prefix=True)
        self.assertEqual(copied, ["values"])
        self.assertEqual(kept, copied)
        self.assertEqual(candidate.encode(), baseline.encode())
        if shutil.which("node"):
            test_wasm_binary.EngineTests().run_module(candidate, "assert.equal(e.entry(), 101n);")

    def test_borrowing_removes_more_code_than_the_word_count_adds(self):
        source = TRANSFER + TALLY + ENTRY
        with patch.object(MemoryEmitter, "lends_buffer_prefix", return_value=False), \
                patch.object(wasm_byte_count, "count_prefix", return_value=b""):
            baseline = emit(source)
        candidate = emit(source)
        self.assertLess(len(candidate.encode()), len(baseline.encode()))
        if shutil.which("node"):
            for module in (candidate, baseline):
                test_wasm_binary.EngineTests().run_module(module, """
for (const n of [0n, 1n, 7n, 8n, 9n, 31n, 256n]) assert.equal(e.entry(n), n);
""")

    def test_other_operands_and_reader_calls_keep_the_snapshot(self):
        entry = SETUP + "transfer(values, mut scratch, 1) return scratch.len }"
        forward = """
fn forward(source: ref Buffer(u8), destination: mut Buffer(u8)) {
    transfer(source, mut destination, 1)
}
"""
        sources = (
            TRANSFER + forward + entry.replace("transfer(values, mut scratch, 1)", "forward(values, mut scratch)"),
            TRANSFER.replace("for item in items", "let alias = items for item in alias") + entry,
            TRANSFER.replace("at += 1", "at = next(at)") + "fn next(i: usize) -> usize { return i + 1 }" + entry,
            TRANSFER + "fn step(i: u8) -> u8 { return i }" + entry.replace(", 1)", ", step(1))"),
            TRANSFER.replace("items: []u8", "items: mut []u8") + entry.replace("transfer(", "transfer(mut "),
        )
        for source in sources:
            with self.subTest(source=source):
                with patch.object(MemoryEmitter, "lends_buffer_prefix", return_value=False):
                    baseline = emit(source)
                self.assertEqual(emit(source).encode(), baseline.encode())
