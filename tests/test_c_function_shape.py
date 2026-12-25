"""The C backend's shared per-function walk must agree with independent walks."""
from pathlib import Path
import tempfile
import textwrap
import unittest

from crank_lang.backends.c.backend import CBackend, SINGLE_CALL_INLINE_NODES
from crank_lang.semantics.arena_provenance import walk
from crank_lang.semantics.interface_facts import calls_growth
from tools.bench.benchmark_semantic_session import compile_fresh_stable

SOURCE = """
    import "base:mem"

    fn twice(n: i32) -> i32 { return 2 * n }
    fn once(n: i32) -> i32 { return twice(n) + twice(n + 1) }
    fn first(items: []i32) -> i32 { return items[0] }
    fn fill(heap: mut Allocator, n: u32) -> mem.Error!Buffer(u32) {
        mut out = try buffer.reserve(u32, mut heap, 1)
        for i in 0..n { try buffer.push(mut out, i) }
        return move out
    }
    fn main() -> mem.Error!void {
        mut heap = system_allocator()
        let values = try fill(mut heap, 4)
        let table = [2]i32 { 1, 2 }
        print(once(3), first(view(table)), values[3])
    }
"""


class FunctionShapeTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        source = Path(self.directory.name) / "main.crk"
        source.write_text(textwrap.dedent(SOURCE))
        self.ir = compile_fresh_stable(source)

    def expected(self, fn):
        nodes = list(walk(fn))
        return len(nodes), frozenset(self.ir.call_parts(n)[0] for n in nodes if n.kind == "call")

    def test_shape_matches_an_independent_walk_in_either_order(self):
        for prime in (False, True):
            backend = CBackend(self.ir, profile="hosted")
            if prime: backend.single_call_functions()
            for fn in backend.ir.functions.values():
                self.assertEqual(backend.function_shape(fn), self.expected(fn), fn.value)

    def test_linkage_facts_match_the_unshared_definitions(self):
        backend = CBackend(self.ir, profile="hosted")
        functions = backend.ir.functions
        single = backend.single_call_functions()
        self.assertIn("fill", functions)
        for fn in functions.values():
            count, called = self.expected(fn)
            self.assertEqual(backend.grows_storage(fn), calls_growth(backend.ir, fn), fn.value)
            self.assertEqual(calls_growth(backend.ir, fn, called), calls_growth(backend.ir, fn))
            if fn.value in single: self.assertLessEqual(count, SINGLE_CALL_INLINE_NODES)
            if backend.borrowed_lookup(fn): self.assertLessEqual(count, backend.LOOKUP_NODES)
        self.assertNotIn("twice", single)  # two call sites

    def test_a_replaced_function_node_is_walked_again(self):
        backend = CBackend(self.ir, profile="hosted")
        once, twice = backend.ir.functions["once"], backend.ir.functions["twice"]
        backend.function_shape(once)
        backend.__dict__["_function_shape"]["once"] = (twice, 0, frozenset())
        self.assertEqual(backend.function_shape(once), self.expected(once))

    def test_emission_is_repeatable(self):
        first = CBackend(self.ir, profile="hosted").generate()
        self.assertEqual(first, CBackend(self.ir, profile="hosted").generate())


if __name__ == "__main__":
    unittest.main()
