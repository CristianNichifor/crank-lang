"""One post-rewrite name inventory suffices to decide which heap handles survive."""
from collections import Counter
import unittest
from unittest.mock import patch

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir import allocator_lowering
from crank_lang.ir.ir import lower, _lower_owned_fresh
from crank_lang.ir.pass_verify import verification
from tools.bench.edit_support import canonical_ir_sha256


SOURCE = """
import "base:mem"
type Pair { first: Buffer(u8), second: Buffer(u8) }
fn new_bytes(a: mut Allocator) -> mem.Error!Buffer(u8) {
    return buffer.reserve(u8, mut a, 8)
}
fn pair() -> mem.Error!Pair {
    mut heap = system_allocator()
    return Pair {
        first: try buffer.reserve(u8, mut heap, 8),
        second: try buffer.reserve(u8, mut heap, 4),
    }
}
fn mixed() -> mem.Error!Pair {
    mut heap = system_allocator()
    return Pair {
        first: try new_bytes(mut heap),
        second: try buffer.reserve(u8, mut heap, 4),
    }
}
fn nested(flag: bool) -> mem.Error!Buffer(u8) {
    mut kept = system_allocator()
    if flag {
        mut local = system_allocator()
        return buffer.reserve(u8, mut local, 7)
    } else {
        return new_bytes(mut kept)
    }
}
fn main() -> mem.Error!void {
    let a = try pair()
    let b = try mixed()
    let c = try nested(true)
    print(a.first.len, b.second.len, c.len)
}
"""


def handles(fn):
    return [node.value for node in nodes_of(fn) if allocator_lowering._heap_handle(node)]


class AllocatorWalkTests(unittest.TestCase):
    def checked(self, source=SOURCE):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [], [d.message for d in diagnostics])
        return checker

    def test_each_allocating_function_walked_once(self):
        walks = Counter()

        def trace(fn):
            walks[fn.value] += 1
            yield from nodes_of(fn)

        with patch.object(allocator_lowering, "nodes_of", trace):
            ir = lower(self.checked())
        self.assertEqual({name: walks[name] for name in ("pair", "mixed", "nested", "new_bytes", "main")},
                         {"pair": 1, "mixed": 1, "nested": 1, "new_bytes": 1, "main": 0})
        self.assertEqual(handles(ir.functions["pair"]), [])
        self.assertEqual(handles(ir.functions["mixed"]), ["heap"])
        self.assertEqual(handles(ir.functions["nested"]), ["kept"])

    def test_heap_read_before_or_after_erasure_is_retained(self):
        before = "first: try new_bytes(mut heap),\n        second: try buffer.reserve(u8, mut heap, 4),"
        after = "first: try buffer.reserve(u8, mut heap, 4),\n        second: try new_bytes(mut heap),"
        self.assertIn(before, SOURCE)
        for source in (SOURCE, SOURCE.replace(before, after)):
            with self.subTest(source=source), verification("native"):
                copied = lower(self.checked(source))
                owned = _lower_owned_fresh(self.checked(source))
                self.assertEqual(handles(copied.functions["mixed"]), ["heap"])
                self.assertEqual(canonical_ir_sha256(copied), canonical_ir_sha256(owned))

    def test_move_diagnostic_stays_at_the_read(self):
        source = SOURCE.replace("let b = try mixed()", "let b = move a")
        for run in (lower, _lower_owned_fresh):
            with self.subTest(entry=run.__name__), self.assertRaises(Fault) as caught:
                run(self.checked(source))
            diagnostic = caught.exception.diagnostic
            self.assertEqual(diagnostic.code, "E160")
            self.assertEqual(diagnostic.token.start, source.index("a.first"))
            self.assertEqual(diagnostic.notes[0][1].start, source.index("move a"))
